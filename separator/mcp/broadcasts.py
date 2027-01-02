"""Broadcast tools of the MCP server: check, launch, state and cancellation of a WhatsApp template broadcast.

A broadcast cannot be taken back and the client pays Meta for it, so there are two steps with the same arguments:
broadcast_preview sends and saves nothing, broadcast_launch checks everything again and starts. The rules of the limit,
the start and the cancellation are those of the site's page (separator/waba/broadcasts.py).
"""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.contrib.admin.models import ADDITION
from django.db.models import Count
from django.utils import timezone

import separator.waba.utils as waba_utils
from separator.waba import broadcast_csv, broadcasts
from separator.waba.models import MEDIA_FORMATS, Phone, Template, TemplateBroadcast

from .channels import _iso, _number, _phone
from .data import MAX_BIGINT
from .tools import READS_OUTSIDE, Refused, Tool, any_client, audit, string, writes


BROADCAST_ERRORS_LIMIT = 10
RECIPIENTS_LIMIT = 1000
SKIPPED_SHOWN = 20
# An agent that lost the answer launches again: within this time it gets the broadcast it has already launched.
REPEATED_WITHIN = timedelta(minutes=10)
# Meta keeps the uploaded file of a header for 30 days.
LATEST_START = timedelta(days=28)
# What the send form fills in; a carousel, a coupon code or a product list needs more.
PARTS = {"HEADER", "BODY", "FOOTER", "BUTTONS"}
HEADERS = {None, "TEXT", "LOCATION", *MEDIA_FORMATS}
BUTTONS_WITH_PARAMETERS = {"COPY_CODE", "MPM", "SPM", "ORDER_DETAILS"}
MEDIA_TYPES = {"IMAGE": "image/", "VIDEO": "video/", "GIF": "video/"}
LAUNCH_PERMISSION = "waba.add_templatebroadcast"


# State --------------------------------------------------------------------------------------------


def _broadcast(call, arguments, lock=False):
    rows = call.owned(TemplateBroadcast.objects.all())
    if lock:
        rows = rows.select_for_update()
    broadcast = rows.filter(pk=arguments["broadcast_id"]).first()
    if not broadcast:
        raise Refused(
            "broadcast_not_found", "The client has no broadcast with this id. See id in client_read waba_broadcasts.",
        )
    return broadcast


def _recipient_error(error):
    """Code and text of error_json: Meta's answer to the request, an item of its status webhook, or our own text."""
    details = error.get("error") if isinstance(error, dict) else error
    if isinstance(error, dict) and isinstance(error.get("errors"), list) and error["errors"]:
        details = error["errors"][0]
    if not isinstance(details, dict):
        return None, str(details)[:300]
    data = details.get("error_data")
    more = data.get("details") if isinstance(data, dict) else None
    return details.get("code"), str(more or details.get("message") or details.get("title"))[:300]


def _broadcast_state(broadcast):
    recipients = broadcast.recipients
    errors = Counter(
        _recipient_error(error)
        for error in recipients.filter(error_json__isnull=False).values_list("error_json", flat=True).iterator()
    )
    return {
        "id": broadcast.pk,
        "name": broadcast.name,
        "status": broadcast.status,
        "phone": broadcast.phone.phone,
        "template": broadcast.template.name if broadcast.template else None,
        "text": broadcast.text,
        "free": broadcast.free,
        "created_at": _iso(broadcast.created_at),
        "scheduled_at": _iso(broadcast.scheduled_at),
        "recipients_count": broadcast.recipients_count,
        "recipients": dict(
            recipients.order_by("status").values_list("status").annotate(count=Count("pk")).values_list("status", "count")
        ),
        "errors": [
            {"code": code, "message": message, "recipients": count}
            for (code, message), count in errors.most_common(BROADCAST_ERRORS_LIMIT)
        ],
    }


def _broadcast_read(call, arguments):
    return _broadcast_state(_broadcast(call, arguments))


def _broadcast_cancel(call, arguments):
    broadcast = _broadcast(call, arguments, lock=True)
    if not broadcasts.cancel(broadcast):
        raise Refused(
            "not_pending", "Only a broadcast that has not started can be cancelled.", status=broadcast.status,
        )
    audit(call, "broadcast_cancel", broadcast, arguments)
    return _broadcast_state(broadcast)


# Check and launch ---------------------------------------------------------------------------------


@dataclass
class Plan:
    """A checked broadcast. Values are named as the fields of the site's send form, which the message is built from."""

    phone: Phone
    template: Template
    shared: dict  # values of every recipient
    values: dict  # {recipient: all text values}
    personal: bool  # recipients have values of their own
    skipped: list

    def text(self):
        """The text kept with the broadcast; values of single recipients are not in it."""
        return waba_utils.build_broadcast_text(self.template, self.shared)

    def first_text(self):
        """What the first recipient gets."""
        return waba_utils.build_broadcast_text(self.template, {**self.shared, **next(iter(self.values.values()))})

    def components(self, values, media=None):
        return waba_utils.build_template_components_payload(
            self.template, {**self.shared, **values}, {}, self.phone, check_tariff=False, header_media=media,
        )

    def rows(self, media=None):
        own = {number: self.components(values, media) for number, values in self.values.items()} if self.personal else {}
        return broadcasts.recipient_rows(self.values, own)

    def skipped_state(self):
        return {"skipped_count": len(self.skipped), "skipped": self.skipped[:SKIPPED_SHOWN]}


def _sendable_template(phone, arguments):
    template = Template.objects.filter(
        waba=phone.waba, name=arguments["template"].strip(), lang=arguments["lang"].strip(),
    ).first()
    if not template:
        raise Refused(
            "template_not_found", "The account of this number has no template with this name and lang. See "
            "template_list with this waba_id; a new one appears after template_sync.", waba_id=phone.waba.waba_id,
        )
    if template.status != "APPROVED":
        raise Refused("template_not_approved", "Meta sends only approved templates.", status=template.status)
    buttons = {button["type"] for part in template.parts for button in part["buttons"]}
    if (
        {part["type"] for part in template.parts} - PARTS
        or template.header_format not in HEADERS
        or buttons & BUTTONS_WITH_PARAMETERS
    ):
        raise Refused("unsupported_template", "Broadcasts cannot fill in a carousel, a coupon code or products.")
    return template


def _header_values(template, arguments):
    """Values of a location header; the file of a media header goes to Meta only at the launch."""
    wanted = template.header_format
    needed = "media_url" if wanted in MEDIA_FORMATS else "location" if wanted == "LOCATION" else None
    given = {key for key in ("media_url", "location") if key in arguments}
    if given != ({needed} if needed else set()):
        raise Refused(
            "invalid_header", f"The template has a {wanted} header: pass {needed}." if needed
            else "The template has no file or location in its header: pass neither media_url nor location.",
        )
    if needed != "location":
        return {}
    index = _header_index(template)
    return {f"location__{index}__{key}": str(value) for key, value in arguments["location"].items()}


def _header_index(template):
    return next(part["index"] for part in template.parts if part["type"] == "HEADER")


def _plan(call, arguments):
    phone = _phone(call, arguments, "waba__app__fallback_app", "knot")
    if not phone.waba or not phone.waba.app:
        raise Refused("app_not_connected", "App is not connected to the WABA account of this number.")
    template = _sendable_template(phone, arguments)
    header = _header_values(template, arguments)

    fields = dict(broadcast_csv.csv_columns(template))
    shared, recipients = arguments.get("variables", {}), arguments["recipients"]
    given = set(shared).union(*(item.get("variables", {}) for item in recipients))
    unknown, missing = sorted(given - set(fields)), [name for name in fields if name not in given]
    if unknown or missing:
        raise Refused(
            "invalid_variables", "Pass a value of every variable of the template, for all recipients or for each.",
            variables=list(fields), missing=missing, unknown=unknown,
        )

    def texts(variables):
        return {fields[name]: waba_utils._sanitize_template_param_text(value) for name, value in variables.items()}

    values, skipped = {}, []
    for item in recipients:
        number = broadcast_csv.normalize_phone(item["phone"].strip())
        row = texts({**shared, **item.get("variables", {})})
        empty = [name for name, field in fields.items() if not row.get(field)]
        reason = (
            "invalid phone number" if not number
            else "repeated phone number" if number in values
            else f"no value of {', '.join(empty)}" if empty
            else None
        )
        if reason:
            skipped.append({"phone": item["phone"], "reason": reason})
        else:
            values[number] = row
    plan = Plan(
        phone=phone, template=template, shared={**texts(shared), **header}, values=values,
        personal=any(item.get("variables") for item in recipients), skipped=skipped,
    )
    if not values:
        raise Refused("no_recipients", "No recipient can get this message.", **plan.skipped_state())
    return plan


def _over_limit(exc, plan):
    return Refused(
        "limit_exceeded", "The number may send fewer messages this month: take fewer recipients, or renew its tariff.",
        broadcasts_left=exc.left, limit=exc.limit, recipients_count=len(plan.values),
    )


def _check_limit(call, plan):
    try:
        broadcasts.check_limit(plan.phone, call.owner.site_id, len(plan.values))
    except broadcasts.LimitExceeded as exc:
        raise _over_limit(exc, plan) from None


def _check_media(url, header):
    """The link gives a file of the header's kind; the file itself is not read."""
    try:
        with waba_utils.request_media_url(url, public_only=True) as response:
            response.raise_for_status()
            kind = response.headers.get("Content-Type", "").lower()
            size = int(response.headers.get("Content-Length") or 0)
    except (ValueError, OSError) as exc:  # OSError: every error of requests and of the name lookup
        raise Refused("media_error", f"The file cannot be loaded: {exc}"[:500]) from None
    if kind.startswith("text/html") or not kind.startswith(MEDIA_TYPES.get(header, "")):
        raise Refused("media_error", f"The link gives {kind or 'an unknown type'}, the header needs {header}: pass a "
                                     "direct link to the file, not to a page with it.")
    if size > waba_utils.TEMPLATE_MEDIA_MAX_BYTES:
        raise Refused("media_error", "The file is larger than 25 MB.")


def _client(call):
    """Whose account sends it: an agent that works with any client must show the user which one it is."""
    owner = call.owner
    if not any_client(call.user, LAUNCH_PERMISSION):
        return {}
    contact = {"email": owner.email} if owner.email else {"phone": str(owner.phone_number or "") or None}
    return {"client": {"name": owner.name, **contact}}


def _broadcast_preview(call, arguments):
    plan = _plan(call, arguments)
    _check_limit(call, plan)
    if "media_url" in arguments:
        _check_media(arguments["media_url"], plan.template.header_format)
    return {
        **_client(call),
        "phone": plan.phone.phone,
        "template": plan.template.name,
        "category": plan.template.category,
        "text": plan.first_text(),
        "recipients_count": len(plan.values),
        "broadcasts_left": broadcasts.messages_left([plan.phone], call.owner.site_id)[plan.phone.id],
        **plan.skipped_state(),
    }


def _start_time(arguments):
    if "scheduled_at" not in arguments:
        return None
    try:
        start = datetime.fromisoformat(arguments["scheduled_at"].strip())
    except ValueError:
        start = None
    if start is None or start.tzinfo is None:
        raise Refused("invalid_time", "Use ISO 8601 with the UTC offset of the user, e.g. 2027-01-15T10:00:00+05:00.")
    if not timezone.now() < start <= timezone.now() + LATEST_START:
        raise Refused("invalid_time", f"The time must be in the next {LATEST_START.days} days; omit it to send now.")
    return start


def _upload_media(plan, arguments):
    """The header with the file uploaded to Meta: once for the whole broadcast."""
    if "media_url" not in arguments:
        return None
    _check_media(arguments["media_url"], plan.template.header_format)
    form = {f"media__{_header_index(plan.template)}": arguments["media_url"]}
    try:
        media = waba_utils.upload_header_media(
            plan.template, form, {}, plan.phone, check_tariff=False, public_only=True,
        )
    except Exception as exc:
        raise Refused("media_error", f"The file is not uploaded to Meta: {exc}"[:500]) from None
    if not media:
        raise Refused("media_error", "The file is empty.")
    return media


def _broadcast_launch(call, arguments):
    scheduled_at = _start_time(arguments)
    plan = _plan(call, arguments)
    what = (call.owner, plan.phone, plan.template)
    broadcast, created = broadcasts.find_repeated(
        *what, plan.text(), scheduled_at, plan.rows(), REPEATED_WITHIN,
    ), False
    if not broadcast:
        _check_limit(call, plan)
        media = _upload_media(plan, arguments)
        try:
            broadcast, created = broadcasts.start(
                *what, plan.rows(media), text=plan.text(), scheduled_at=scheduled_at, within=REPEATED_WITHIN,
                components=None if plan.personal else plan.components({}, media),
            )
        except broadcasts.LimitExceeded as exc:
            raise _over_limit(exc, plan) from None
    if created:
        audit(call, "broadcast_launch", broadcast, {**arguments, "recipients": len(plan.values)}, ADDITION)
    return {**_client(call), "created": created, **_broadcast_state(broadcast), **plan.skipped_state()}


# Declarations -------------------------------------------------------------------------------------


# For the agent's instructions (server.py): what it says before it asks the user for anything.
BROADCAST_INSTRUCTIONS = (
    " When the user asks how to send a WhatsApp broadcast, or wants to send one, go in this order. "
    "1) client_read waba_phones: tell the user at once which numbers they have and how many broadcast messages each may "
    "still send this month (broadcasts_left; null: no limit), and ask which one to send from; with one number just name "
    "its limit. A number with 0 left can send again from the 1st of the next month or after its tariff is renewed: say "
    "so, and ask for no recipients. 2) template_list of the number's waba_id: the user chooses the template. "
    "3) Recipients and values of the variables, no more recipients than the number has messages left. "
    "4) broadcast_preview: show its text, the number of recipients and those skipped. "
    "5) After an explicit yes, broadcast_launch."
)
STAFF_BROADCAST_INSTRUCTIONS = (
    " Before that yes also name the client whose account sends the broadcast and will hold it: name and email, or phone "
    "(client in the answer of broadcast_preview)."
)
_SAME_ERRORS = (
    "phone_not_found, app_not_connected, template_not_found, template_not_approved, unsupported_template, invalid_header, "
    "invalid_variables (missing, unknown), no_recipients (skipped), limit_exceeded (broadcasts_left), media_error"
)
BROADCAST_PREVIEW_DESCRIPTION = (
    "Check a WhatsApp template broadcast before the launch; it sends and saves nothing.\n"
    "Use this before every broadcast_launch, with the same arguments. Before asking the user for recipients, tell them how "
    "many messages the number may still send (client_read waba_phones, broadcasts_left). A list longer than "
    f"{RECIPIENTS_LIMIT}: the page /waba/broadcast/ of the site takes a CSV file.\n"
    "Returns:\n"
    "- client (only when the call names one): whose account sends it; name it to the user.\n"
    "- text: what the first recipient gets; show it to the user.\n"
    "- recipients_count: who gets the message; skipped: phone and reason of the first "
    f"{SKIPPED_SHOWN} of skipped_count (invalid or repeated phone, no value of a variable).\n"
    "- broadcasts_left: messages the number may send this month, this broadcast not counted; null: no limit. Meta "
    "charges the client for the messages by its own price list.\n"
    f"Errors: invalid_arguments, {_SAME_ERRORS}."
)
BROADCAST_LAUNCH_DESCRIPTION = (
    "Send a WhatsApp template broadcast now, or at scheduled_at.\n"
    "Use this only after broadcast_preview, with the same arguments. Sent messages cannot be taken back, and Meta charges "
    "the client for them. broadcast_read shows the progress; broadcast_cancel works until the sending starts.\n"
    "Before calling, show the user the text, the number of recipients, the sender and the time from broadcast_preview, and "
    "get an explicit yes to exactly this broadcast.\n"
    "Returns the broadcast, as in broadcast_read, with its id. created=false: the same broadcast (number, template, "
    f"values, recipients, time) was launched less than {REPEATED_WITHIN.seconds // 60} minutes ago, this is it and "
    "nothing was sent again.\n"
    f"Errors: invalid_arguments, invalid_time, {_SAME_ERRORS}."
)
BROADCAST_READ_DESCRIPTION = (
    "Read one WhatsApp template broadcast: its status, recipients and errors.\n"
    "Use this to see how a broadcast goes or went. Its id is in client_read waba_broadcasts, which lists the "
    "broadcasts.\n"
    "Returns the broadcast:\n"
    "- status: pending (not started: scheduled_at is ahead, or it is in the queue), sent, delivered, failed (the last "
    "handled recipient failed, see recipients), cancelled.\n"
    "- recipients: how many are in each status: pending, sending (the request to Meta is under way or its outcome is "
    "unknown), sent, delivered, read, failed, cancelled. free=true: sent within the free limit with an unpaid number, "
    "statuses after sent are not tracked.\n"
    f"- errors: the {BROADCAST_ERRORS_LIMIT} most frequent errors with Meta's code, message and the number of recipients.\n"
    "Errors: invalid_arguments, broadcast_not_found."
)
BROADCAST_CANCEL_DESCRIPTION = (
    "Cancel a WhatsApp template broadcast that has not started.\n"
    "Use this only while its status is pending, as the button on its page does. A cancelled broadcast cannot be "
    "resumed.\n"
    "Before calling, tell the user the broadcast's template, recipients and time, and get an explicit yes.\n"
    "Returns the broadcast, as in broadcast_read.\n"
    "Errors: invalid_arguments, broadcast_not_found, not_pending (it has started or is already cancelled: status)."
)

BROADCAST_ID = {"broadcast_id": {
    "type": "integer", "minimum": 1, "maximum": MAX_BIGINT, "description": "id from client_read waba_broadcasts",
}}


def _variables(description):
    return {
        "type": "object", "description": description, "maxProperties": 50,
        "additionalProperties": {"type": "string", "maxLength": 1024},
    }


MESSAGE = {
    "phone": _number("Sender: the client's WhatsApp Cloud API number in international format"),
    "template": string("Template name from template_list", max_length=255),
    "lang": string("Template language from template_list", max_length=10),
    "recipients": {
        "type": "array", "minItems": 1, "maxItems": RECIPIENTS_LIMIT,
        "items": {
            "type": "object", "required": ["phone"], "additionalProperties": False,
            "properties": {
                "phone": string("International format with the country code"),
                "variables": _variables("Values for this recipient only; they win over the common ones"),
            },
        },
    },
    "variables": _variables("Values for all recipients by the names of `variables` in template_list"),
    "media_url": string("File of an IMAGE, VIDEO or DOCUMENT header: a public https link to the file itself, up to 25 MB",
                        max_length=2048),
    "location": {
        "type": "object", "description": "Point of a LOCATION header", "additionalProperties": False,
        "required": ["latitude", "longitude", "name", "address"],
        "properties": {
            "latitude": {"type": "number", "minimum": -90, "maximum": 90},
            "longitude": {"type": "number", "minimum": -180, "maximum": 180},
            "name": string("Name of the place"),
            "address": string("Address of the place", max_length=300),
        },
    },
}
MESSAGE_REQUIRED = ("phone", "template", "lang", "recipients")

BROADCAST_TOOLS = {
    "broadcast_preview": Tool(
        run=_broadcast_preview, permission=LAUNCH_PERMISSION, title="Broadcasts: preview",
        description=BROADCAST_PREVIEW_DESCRIPTION,
        properties=MESSAGE, required=MESSAGE_REQUIRED, annotations=READS_OUTSIDE,
    ),
    "broadcast_launch": Tool(
        run=_broadcast_launch, permission=LAUNCH_PERMISSION, title="Broadcasts: launch",
        description=BROADCAST_LAUNCH_DESCRIPTION,
        properties={**MESSAGE, "scheduled_at": string(
            "When to send, ISO 8601 with the UTC offset, at most 28 days ahead; omit to send now",
        )},
        required=MESSAGE_REQUIRED, annotations=writes(destructive=True, idempotent=False, outside=True),
    ),
    "broadcast_read": Tool(
        run=_broadcast_read, permission="waba.view_templatebroadcast", title="Broadcasts: read",
        description=BROADCAST_READ_DESCRIPTION,
        properties=BROADCAST_ID, required=("broadcast_id",),
    ),
    "broadcast_cancel": Tool(
        run=_broadcast_cancel, permission="waba.change_templatebroadcast", title="Broadcasts: cancel",
        description=BROADCAST_CANCEL_DESCRIPTION,
        properties=BROADCAST_ID, required=("broadcast_id",),
        annotations=writes(destructive=True, idempotent=False),
    ),
}
