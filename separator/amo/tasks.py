import logging

from celery import shared_task

from separator.waba import calling
from separator.waba.models import WebCall, WebCallRecording
from separator.waba.retry import RETRY_KWARGS

from . import chats, client
from .models import Installation, Route, Source, WriteFirstChat

logger = logging.getLogger("django")

SUBSCRIPTION_EXPIRED = "Message not sent: the «{app}» subscription for this channel has expired"
NO_NUMBER = "Message not sent: no «{app}» number is connected to this amoCRM account"


@shared_task(queue="amo", **RETRY_KWARGS)
def send_chat_messages(installation_id, payloads):
    """Import channel messages into amoCRM chats. A rejected message is reported, not retried."""
    installation = Installation.objects.select_related("app", "account").get(pk=installation_id)
    results = []
    for payload in payloads:
        try:
            results.append(chats.new_message(installation, payload))
        except client.AmoError as error:
            logger.warning("amo: chat message %s rejected: %s", payload.get("msgid"), error)
            return {"error": str(error), "results": results}
        if payload.get("conversation_ref_id"):
            # amoCRM has linked the chat now: later messages need no reference.
            WriteFirstChat.objects.filter(
                source__installation=installation,
                source__external_id=(payload.get("source") or {}).get("external_id"),
                conversation_id=payload["conversation_id"],
            ).delete()
    return {"results": results}


def _hook_files(body):
    if body.get("type") == "text" or not body.get("media"):
        return []
    name = body.get("file_name") or "file"
    from .target import message_type
    import mimetypes

    return [{
        "name": name,
        "link": body["media"],
        "download_link": body["media"],
        "source_link": body["media"],
        "type": message_type(name),
        "mime": mimetypes.guess_type(name)[0] or "",
        "size": body.get("file_size"),
    }]


@shared_task(queue="amo", bind=True, **RETRY_KWARGS)
def process_chat_hook(self, scope_id, data):
    """Manager message from amoCRM (Chats API v2 hook) -> the channel of its source."""
    from separator.knot import channels as knot_channels
    from separator.knot import crm as knot_crm

    message = data.get("message") or {}
    body = message.get("message") or {}
    external_id = str((message.get("source") or {}).get("external_id") or "")
    sources = Source.objects.select_related("installation__app", "installation__account").filter(
        installation__scope_id=scope_id
    )
    # A source of no number (amoCRM's own source of the channel, a stale one): the account's default number.
    source = sources.filter(external_id=external_id).first() or sources.filter(is_default=True).first()
    if not source:
        installation = Installation.objects.select_related("app", "account").filter(scope_id=scope_id).first()
        if installation and body.get("id"):
            try:
                chats.delivery_status(installation, body["id"], -1, 905, NO_NUMBER.format(app=installation.app.name))
            except client.AmoError as error:
                logger.warning("amo: delivery status for %s failed: %s", body["id"], error)
        return {"status": "skipped", "reason": f"no number for source {external_id!r}"}
    knot = getattr(source, "knot", None)
    crm = knot_crm.target(knot) if knot else None
    if not crm:
        return {"status": "skipped", "reason": f"no channel for source {external_id!r}"}

    conversation = message.get("conversation") or {}
    receiver = message.get("receiver") or {}
    client_id = conversation.get("client_id") or receiver.get("client_id")
    if not client_id:
        # "Write first": amoCRM sends no client_id, only the phone the manager picked (chat-webhooks).
        client_id = "".join(ch for ch in str(receiver.get("phone") or "") if ch.isdigit())
        if not client_id:
            return {"status": "skipped", "reason": "no client in the hook"}
        if conversation.get("id"):
            WriteFirstChat.objects.update_or_create(
                source=source, conversation_id=client_id, defaults={"amo_conversation_id": conversation["id"]}
            )
    text = body.get("text") or ""
    if knot.is_expired():
        # Not an error: tell the manager in amoCRM and finish (AGENTS.md).
        expired = SUBSCRIPTION_EXPIRED.format(app=source.installation.app.name)
        crm.send_error(client_id, expired, sync=True)
        if body.get("id"):
            try:
                chats.delivery_status(source.installation, body["id"], -1, 905, expired)
            except client.AmoError as error:
                logger.warning("amo: delivery status for %s failed: %s", body["id"], error)
        return {"status": "subscription ended"}
    result = knot_channels.send_from_crm(self, knot, crm, {
        "client": client_id,
        "chat_id": client_id,
        "text": text,
        "raw_text": text,
        "shortcode_text": text,
        "files": _hook_files(body),
        "crm_user_id": (message.get("sender") or {}).get("id"),
    })
    if body.get("id"):
        failed = isinstance(result, dict) and "error" in result
        try:
            if failed:
                chats.delivery_status(source.installation, body["id"], -1, 905, str(result.get("error"))[:255])
            else:
                chats.delivery_status(source.installation, body["id"], 1)
        except client.AmoError as error:
            logger.warning("amo: delivery status for %s failed: %s", body["id"], error)
    return result

# amoCRM call_status: 4 - conversation held, 6 - could not reach
STATUS_HELD = 4
STATUS_NOT_REACHED = 6
SOURCE = "separator"
NOT_ANSWERED = "WhatsApp: no answer"
MISSED = "WhatsApp: missed call"
HELD_NOTE = "WhatsApp: conversation"


def _responsible(call, installation):
    """amoCRM user who answered or placed the call in the widget of this installation, or None."""
    from .calls import parse_operator

    installation_id, user_id = parse_operator(call.operator)
    return user_id if installation_id == str(installation.pk) else None


def call_payload(call, installation, link=None):
    held = call.status == WebCall.Status.COMPLETED
    outgoing = call.direction == WebCall.Direction.OUTBOUND
    unreached = NOT_ANSWERED if outgoing else MISSED
    item = {
        "direction": call.direction,
        # an outgoing call Meta refused has no WhatsApp call id
        "uniq": call.wa_call_id or str(call.pk),
        "duration": call.duration if held else 0,
        "source": SOURCE,
        "phone": call.client,
        "call_status": STATUS_HELD if held else STATUS_NOT_REACHED,
        "call_result": call.note or (HELD_NOTE if held else unreached),
        "created_at": int(call.created_at.timestamp()),
    }
    responsible = _responsible(call, installation)
    if responsible:
        item["call_responsible"] = responsible
    if link:
        item["link"] = link
    return item


@shared_task(queue="amo", **RETRY_KWARGS)
def notify_call(call_id, users=None):
    """amoCRM incoming call card for the given users (all users when empty)."""
    from .calls import route_of

    # A call id of the previous release (amo.Call) is not a softphone call.
    call = WebCall.objects.filter(pk=call_id).first()
    route = route_of(call) if call else None
    if not route or call.status != WebCall.Status.RINGING:
        return {"status": "skipped"}
    return client.notify_call(route.installation, call.client, users=users)


@shared_task(queue="amo", **RETRY_KWARGS)
def log_call(call_id):
    """Write the finished call to the amoCRM call log, with the recording put into the amoCRM file storage."""
    from .calls import route_of

    call = WebCall.objects.select_related("phone").filter(pk=call_id).first()
    route = route_of(call) if call else None
    if not route:
        return {"status": "no amoCRM route"}
    return _log_with_contact(call, route, _store_recording(call, route.installation))


@shared_task(queue="amo")
def ring_all(call_id):  # compat: amo-call-tasks
    """Sent by the previous release for its amo.Call; amoCRM calls ring through the softphone now."""
    return {"status": "skipped"}


@shared_task(queue="amo")
def check_alive(call_id):  # compat: amo-call-tasks
    """Sent by the previous release for its amo.Call; the softphone watches its own calls now."""
    return {"status": "skipped"}


def _store_recording(call, installation):
    """The softphone recording -> the amoCRM file storage as {call id}.webm; the download link or None."""
    recording = WebCallRecording.objects.filter(call=call).first()
    if not recording:
        return None
    stored = client.upload_file(installation, f"{call.pk}.webm", bytes(recording.data), "audio/webm")
    return stored["_links"]["download"]["href"]


def unsorted_sip_payload(call, installation, link=None):
    """Incoming call from an unknown number as an Unsorted lead (POST /api/v4/leads/unsorted/sip)."""
    phone = calling.e164(call.client)
    metadata = {
        "is_call_event_needed": True,
        "uniq": call.wa_call_id,
        "duration": call.duration if call.status == WebCall.Status.COMPLETED else 0,
        "service_code": SOURCE,
        "phone": phone,
        "called_at": int(call.created_at.timestamp()),
        "from": "WhatsApp",
    }
    responsible = _responsible(call, installation)
    if responsible:
        metadata["call_responsible"] = responsible
    if link:
        metadata["link"] = link
    return {
        "source_name": f"WhatsApp {call.phone.phone}",
        "source_uid": f"{SOURCE}-{call.phone_id}",
        "created_at": int(call.created_at.timestamp()),
        "_embedded": {
            "leads": [{"name": f"WhatsApp call {phone}"}],
            "contacts": [{
                "name": call.client_name or phone,
                "custom_fields_values": [{"field_code": "PHONE", "values": [{"value": phone, "enum_code": "WORK"}]}],
            }],
        },
        "metadata": metadata,
    }


def _log_with_contact(call, route, link=None):
    """amoCRM attaches calls only to an existing contact. For an unknown number the number's setting decides:
    nothing, a new contact, or (incoming calls) an Unsorted lead carrying the call."""
    installation = route.installation
    payload = [call_payload(call, installation, link)]
    try:
        result = client.log_call(installation, payload)
    except client.AmoError as error:
        if not client.is_entity_not_found(error):
            raise
        if route.unknown_number == Route.UnknownNumber.NOTHING:
            return {"status": "skipped", "reason": "no contact with this phone"}
        if route.unknown_number == Route.UnknownNumber.UNSORTED and call.direction == WebCall.Direction.INBOUND:
            return client.add_unsorted_sip(installation, [unsorted_sip_payload(call, installation, link)])
        # amoCRM takes only incoming calls into Unsorted: an outgoing call gets a contact.
        client.create_contact(installation, calling.e164(call.client), call.client_name)
        return client.log_call(installation, payload)
    try:
        _name_contact(call, installation, result)
    except client.AmoError as error:
        # The call is already in the log: a naming failure (e.g. contact still in "Incoming leads") must not
        # fail the task, or a retry would log the call twice.
        logger.warning("amo: could not name contact for call %s: %s", call.wa_call_id, error)
    return result


def _name_contact(call, installation, result):
    """Give the WhatsApp profile name to a nameless contact the call was attached to; never overwrite a name."""
    if not call.client_name:
        return
    for item in (result.get("_embedded") or {}).get("calls") or []:
        if item.get("entity_type") != "contact" or not item.get("entity_id"):
            continue
        path = f"/api/v4/contacts/{item['entity_id']}"
        contact = client.request(installation, "GET", path)
        if not (contact.get("name") or "").strip():
            client.request(installation, "PATCH", path, json={"name": call.client_name})


@shared_task(queue="amo", **RETRY_KWARGS)
def get_account_info(installation_id=None):
    """Scheduled token upkeep, like bitrix get_app_info: without an id, one task per active installation; with an id,
    GET /api/v4/account. The request refreshes an expired access token (client._send), and every refresh issues a new
    refresh token, so a daily run keeps installations that only use chats (amojo, no OAuth token) from losing it."""
    installations = Installation.objects.filter(active=True, refresh_token__isnull=False)
    if installation_id is None:
        for pk in installations.values_list("pk", flat=True):
            get_account_info.delay(str(pk))
        return None

    installation = installations.select_related("account", "app").filter(pk=installation_id).first()
    if not installation:
        return None
    try:
        info = client.request(installation, "GET", "/api/v4/account")
    except client.AmoError as error:
        # A dead refresh token or a revoked app: the disconnect hook deactivates installations, not this task.
        logger.warning("amo: account info of %s failed: %s", installation.account.domain, error)
        return {"status": "error", "error": str(error)}
    return {"status": "ok", "account_id": info.get("id")}
