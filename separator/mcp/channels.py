"""Channel tools of the MCP server: live state of numbers, accounts and calls, message templates."""

import requests
from django.contrib.admin.models import ADDITION, CHANGE
from django.db.models import Exists, OuterRef
from django.utils import timezone

import separator.waba.utils as waba_utils
from separator.amo import client as amo_client
from separator.amo.models import Installation as AmoInstallation
from separator.amo.models import Route as AmoRoute
from separator.bitrix.crest import call_method
from separator.bitrix.models import AppInstance, Bitrix
from separator.bitrix.models import CallRoute as BitrixCallRoute
from separator.bitrix.utils import get_line_app_instance
from separator.knot.models import Knot
from separator.twenty.models import TwentyCallRoute
from separator.waba import broadcast_csv, softphone, template_management
from separator.waba.models import Phone, Template, Waba, WebCall, WebCallRecording

from .data import digits, portal_url
from .tools import READS_OUTSIDE, Refused, Tool, audit, string, writes


AMO_CALLS_LIMIT = 20
SOFTPHONE_CALLS_LIMIT = 20
BITRIX_CHANNELS_LIMIT = 20
BITRIX_LINES_LIMIT = 100
BITRIX_TIMEOUT = (5, 10)  # connect, read: one call of the tool makes many requests
TEMPLATES_LIMIT = 50


# WhatsApp numbers and accounts --------------------------------------------------------------------


def _meta_part(call, target):
    """Run one Meta Graph API request and return Meta's response as is; a failure never breaks the other parts."""
    if target is None:
        return {"error": "no_waba", "message": "Phone is not linked to a WABA account."}
    try:
        return call(target)
    except waba_utils.WabaAppNotConnected:
        return {"error": "app_not_connected", "message": "App is not connected to this WABA account."}
    except Exception as exc:
        details = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else str(exc)
        return {"error": "meta_api_error", "details": details}


def _our_app(waba):
    """Our Meta app ids for this WABA; when a fallback app is set, it is the one subscribed to the webhooks."""
    app = waba.app if waba else None
    if not app:
        return None
    fallback = app.fallback_app if app.fallback_app_id else None
    return {
        "app_id": app.client_id,
        "fallback_app_id": fallback.client_id if fallback else None,
        "expected_subscribed_app_id": (fallback or app).client_id,
    }


def _waba_parts(waba):
    return {
        "our_app": _our_app(waba),
        "waba": _meta_part(waba_utils.get_waba_status, waba),
        "subscribed_apps": _meta_part(waba_utils.get_waba_subscribed_apps, waba),
    }


def _subscription(phone):
    date_end = phone.knot.date_end
    return {
        "date_end": date_end.isoformat() if date_end else None,
        "expired": bool(date_end and timezone.now() > date_end),
    }


def _phone(call, arguments, *related):
    """The number of the client by the phone argument."""
    rows = call.owned(Phone.objects.select_related(*related))
    phone = rows.filter(phone=f"+{digits(arguments['phone'])}").first()
    if not phone:
        raise Refused("phone_not_found", "The client has no WhatsApp Cloud API number with this phone.")
    return phone


def _waba(call, arguments, *related):
    """The WhatsApp Business account of the client by the waba_id argument."""
    waba = call.owned(Waba.objects.select_related(*related)).filter(waba_id=arguments["waba_id"].strip()).first()
    if not waba:
        raise Refused("waba_not_found", "The client has no WhatsApp Business account with this id.")
    return waba


def _phone_check(call, arguments):
    phone = _phone(call, arguments, "waba__app__fallback_app")
    waba = phone.waba
    return {
        "subscription": _subscription(phone),
        "phone": _meta_part(waba_utils.get_phone_status, phone if waba else None),
        "routing_roles": _meta_part(waba_utils.get_phone_routing_roles, phone if waba else None),
        "waba_id": waba.waba_id if waba else None,
        **_waba_parts(waba),
    }


def _waba_check(call, arguments):
    return _waba_parts(_waba(call, arguments, "app__fallback_app"))


def _call_permission_check(call, arguments):
    phone = _phone(call, arguments, "waba__app")
    user_phone = f"+{digits(arguments['user_phone'])}"
    return {
        "subscription": _subscription(phone),
        "calling": {
            "calling": phone.calling,
            "callback_permission_status": phone.callback_permission_status,
            "call_dest": phone.call_dest,
        },
        "permission": _meta_part(
            lambda target: waba_utils.get_call_permissions(target, user_phone), phone if phone.waba else None,
        ),
    }


# SIP ----------------------------------------------------------------------------------------------


def _sip_check(call, arguments):
    phone = _phone(call, arguments, "knot__line__portal", "sip_extensions__server", "waba__app__fallback_app")
    return {
        "subscription": _subscription(phone),
        "call_dest": phone.call_dest,
        "meta": _meta_part(waba_utils.get_phone_call_settings, phone if phone.waba else None),
        "routing_roles": _meta_part(waba_utils.get_phone_routing_roles, phone if phone.waba else None),
        "proxy": _proxy_sip_part(phone),
        "bitrix": _bitrix_sip_part(phone),
        "bitrix_connector": _bitrix_connector_part(phone),
    }


def _proxy_sip_part(phone):
    """Our SIP proxy status.php response for the phone's extension, as is; a non-2xx response becomes an error."""
    extension = phone.sip_extensions
    if not extension or not extension.server:
        return {"error": "no_extension", "message": "No SIP extension on our server is linked to this number."}
    domain = extension.server.domain
    try:
        response = requests.get(
            f"https://{domain}/status.php",
            params={"user": f"{extension.number}@{domain}"},
            timeout=(5, 10),
            allow_redirects=False,
        )
    except Exception as exc:
        return {"error": "proxy_api_error", "message": str(exc)}
    try:
        body = response.json()
    except ValueError:
        body = response.text
    if 200 <= response.status_code < 300 and not isinstance(body, str):
        return body
    return {"error": "proxy_api_error", "status": response.status_code, "details": body}


NO_BITRIX_ROUTE = {"error": "no_bitrix_route", "message": "Calls of the number do not go to a Bitrix24 portal."}


def _bitrix_route_call(route, method, params):
    """Bitrix24 REST response for the portal the phone's calls go to, as is."""
    try:
        return call_method(route.app_instance, method, params)
    except Exception as exc:
        return {"error": "bitrix_api_error", "message": str(exc)}


def _bitrix_sip_part(phone):
    """Bitrix24 voximplant.sip.status response for the phone's SIP line, as is."""
    route = BitrixCallRoute.objects.select_related("app_instance").filter(phone=phone).first()
    if not route:
        return NO_BITRIX_ROUTE
    if not route.voximplant_reg_id:
        return {"error": "not_registered", "message": "The number is not added to Bitrix24 telephony as a SIP line."}
    return _bitrix_route_call(route, "voximplant.sip.status", {"REG_ID": route.voximplant_reg_id})


def _bitrix_connector_part(phone):
    """Bitrix24 voximplant.sip.connector.status response for the portal the phone's calls go to, as is."""
    route = BitrixCallRoute.objects.select_related("app_instance").filter(phone=phone).first()
    if not route:
        return NO_BITRIX_ROUTE
    return _bitrix_route_call(route, "voximplant.sip.connector.status", {})


# Calls in the browser softphone -------------------------------------------------------------------


def _iso(value):
    return value.isoformat() if value else None


def _amo_route(route):
    return {
        "account": route.installation.account.domain,
        "routing": route.routing,
        "responsible_timeout": route.responsible_timeout,
        "recording": route.phone.web_recording,
        "unknown_number": route.unknown_number,
    }


def _amo_online(route):
    keys = softphone.online_operators(f"amo:{route.installation_id}:")
    return None if keys is None else sorted(int(key.rsplit(":", 1)[1]) for key in keys)


def _web_call(call):
    return {
        "id": str(call.pk),
        "direction": call.direction,
        "status": call.status,
        "client": f"***{digits(call.client)[-4:]}" if digits(call.client) else "",
        "operator": call.operator,
        "operator_name": call.operator_name,
        "created_at": _iso(call.created_at),
        "answered_at": _iso(call.answered_at),
        "ended_at": _iso(call.ended_at),
        "duration": call.duration,
        "note": call.note,
        "finished": call.finished,
        "recording": call.has_recording,
    }


def _web_calls(phone, limit):
    calls = WebCall.objects.filter(phone=phone).annotate(
        has_recording=Exists(WebCallRecording.objects.filter(call=OuterRef("pk")))
    )
    return [_web_call(call) for call in calls.order_by("-created_at")[:limit]]


def _amo_call_list(call, arguments):
    phone = _phone(call, arguments, "knot")
    route = AmoRoute.objects.select_related("installation__account", "phone").filter(phone=phone).first()
    routed = route if route and phone.call_dest == "amo" else None
    return {
        "subscription": _subscription(phone),
        "calls_date_end": _iso(phone.calls_date_end),
        "call_dest": phone.call_dest,
        "route": _amo_route(route) if route else None,
        "widget_online": _amo_online(routed) if routed else None,
        "calls": _web_calls(phone, AMO_CALLS_LIMIT) if routed else [],
    }


def _softphone_call_list(call, arguments):
    phone = _phone(call, arguments, "knot")
    amo_route = AmoRoute.objects.select_related("installation__account", "phone").filter(phone=phone).first()
    twenty_route = TwentyCallRoute.objects.select_related("account").filter(phone=phone).first()
    online = []
    if phone.call_dest in Phone.SOFTPHONE_DESTS:
        candidates = [f"user:{phone.owner_id}"]
        if amo_route and phone.call_dest == "amo":
            candidates += softphone.online_operators(f"amo:{amo_route.installation_id}:") or []
        if twenty_route and phone.call_dest == "twenty":
            from separator.twenty.phone import workspace_accounts

            candidates += [f"twenty:{pk}" for pk in workspace_accounts(twenty_route.account).values_list("pk", flat=True)]
        online = [key for key in candidates if softphone.is_online(key)]
    return {
        "subscription": _subscription(phone),
        "calls_date_end": _iso(phone.calls_date_end),
        "call_dest": phone.call_dest,
        "web_recording": phone.web_recording,
        "amo_route": _amo_route(amo_route) if amo_route else None,
        "twenty_route": {
            "workspace": twenty_route.account.workspace_name,
            "instance_url": twenty_route.account.instance_url,
            "account_active": twenty_route.account.active,
        } if twenty_route else None,
        "online": online,
        "calls": _web_calls(phone, SOFTPHONE_CALLS_LIMIT),
    }


# amoCRM -------------------------------------------------------------------------------------------


def _amo_part(call):
    """Run one amoCRM API request and return amoCRM's response as is; a failure never breaks the other parts."""
    try:
        return call()
    except amo_client.AmoError as exc:
        return {"error": "amo_api_error", "status": exc.status, "details": exc.body}
    except Exception as exc:
        return {"error": "amo_api_error", "message": str(exc)}


def _domain(value):
    domain = value.strip().lower()
    for prefix in ("https://", "http://"):
        domain = domain.removeprefix(prefix)
    return domain.split("/", 1)[0]


def _amo_installation_status(installation):
    item = {"app": installation.app.name, "service": installation.app.service, "active": installation.active}
    if not installation.active or not installation.access_token:
        disconnected = {"error": "inactive", "message": "The app is disconnected from this amoCRM account."}
        return {**item, "account": disconnected, "widget": disconnected, "sources": disconnected}

    def get(path):
        return lambda: amo_client.request(installation, "GET", path)

    code = installation.app.widget_code
    item["account"] = _amo_part(get("/api/v4/account"))
    item["widget"] = (
        _amo_part(get(f"/api/v4/widgets/{code}")) if code
        else {"error": "no_widget", "message": "The app has no widget code."}
    )
    item["sources"] = _amo_part(get("/api/v4/sources"))
    return item


def _amo_check(call, arguments):
    domain = _domain(arguments["account"])
    installations = call.owned(AmoInstallation.objects.select_related("account", "app"))
    installations = list(installations.filter(account__domain=domain).order_by("app__name"))
    if not installations:
        raise Refused("installation_not_found", "The client has no app installed in this amoCRM account.")
    return {"account": domain, "installations": [_amo_installation_status(item) for item in installations]}


# Bitrix24 -----------------------------------------------------------------------------------------


class _Portal:
    """Read requests to one portal. After a request without an answer the others are not sent: each would wait for its
    own timeout."""

    def __init__(self):
        self.unreachable = None

    def get(self, app_instance, method, params):
        """Bitrix24 REST response as is, without its timing; a failure never breaks the other parts."""
        if self.unreachable:
            return self.unreachable
        try:
            response = call_method(app_instance, method, params, timeout=BITRIX_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            self.unreachable = {"error": "portal_unreachable", "message": str(exc)}
            return self.unreachable
        except Exception as exc:
            return {"error": "bitrix_api_error", "message": str(exc)}
        if not isinstance(response, dict):  # call_method had nobody to sign the request
            return {
                "error": "no_active_users",
                "message": "No active administrator of the portal has given the app access: an administrator has to open "
                           "the app in Bitrix24.",
            }
        return {key: value for key, value in response.items() if key != "time"}


def _bitrix_channel(portal, knot, working):
    """One channel of the client linked to an open line of the portal, with the state of its connector there."""
    line = knot.line
    app_instance = get_line_app_instance(line)
    if not line.connector_id:
        status = {"error": "no_connector", "message": "The channel's line has no connector in our database."}
    elif not app_instance:
        status = {"error": "no_app", "message": "No app with the connector of this channel is installed on the portal."}
    elif app_instance.pk not in working:
        status = {"error": "app_unavailable", "message": "The app does not answer, see its app_info in apps."}
    else:
        status = portal.get(
            app_instance, "imconnector.status", {"CONNECTOR": line.connector.code, "LINE": line.line_id},
        )
    return {
        "service": knot.service,
        "channel": knot.label,
        "line_id": line.line_id,
        "line": line.name,
        "app": app_instance.app.name if app_instance else None,
        "connector": status,
    }


def _bitrix_check(call, arguments):
    domain = _domain(arguments["portal"])
    # The same address may be stored twice: a portal deleted and created again has another member_id.
    portals = list(call.owned(Bitrix.objects.filter(domain__iexact=domain)).order_by("pk"))
    if not portals:
        raise Refused("portal_not_found", "The client has no Bitrix24 portal with this address.")
    portal = _Portal()
    installations = list(
        AppInstance.objects.filter(portal__in=portals).select_related("app", "portal").order_by("app__name", "pk")
    )
    apps = []
    working = []
    for item in installations:
        info = portal.get(item, "app.info", {})
        apps.append({"app": item.app.name if item.app else None, "app_info": info})
        if "error" not in info:
            working.append(item)
    with_lines = next((item for item in working if item.app and item.app.connectors.exists()), None)
    open_lines = portal.get(with_lines, "imopenlines.config.list.get", {"PARAMS": {
        "select": ["ID", "LINE_NAME", "ACTIVE"], "order": {"ID": "ASC"}, "limit": BITRIX_LINES_LIMIT, "offset": 0,
    }}) if with_lines else {"error": "no_app", "message": "No working app with open lines is installed on the portal."}
    knots = list(
        Knot.objects.owned(owner=call.owner).filter(line__portal__in=portals)
        .select_related("waba_phone", "waweb_session", "olx_user", "telegram_bot", "line__connector", "line__portal")
        .order_by("pk")[:BITRIX_CHANNELS_LIMIT + 1]
    )
    working_ids = {item.pk for item in working}
    return {
        "portal": portal_url(portals[0]),
        "apps": apps,
        "open_lines": open_lines,
        "channels": [_bitrix_channel(portal, knot, working_ids) for knot in knots[:BITRIX_CHANNELS_LIMIT]],
        "truncated": len(knots) > BITRIX_CHANNELS_LIMIT,
    }


# Message templates --------------------------------------------------------------------------------


def _editable_components(value):
    # Meta gives temporary signed links to the samples. An edit without a sample keeps the current one.
    if isinstance(value, list):
        return [_editable_components(item) for item in value]
    if isinstance(value, dict):
        return {key: _editable_components(item) for key, item in value.items() if key != "header_handle"}
    return value


def _template(template):
    return {
        "template_id": template.pk,
        "meta_components": _editable_components(template.components),
        "waba_id": template.waba.waba_id,
        "name": template.name,
        "lang": template.lang,
        "category": template.category,
        "status": template.status,
        "components": [
            {
                "type": part["type"],
                "format": part["format"],
                "text": part["text"],
                "params": [{"name": name, "example": example} for name, example in part["named"]]
                or [{"name": str(number), "example": example} for number, example in enumerate(part["positional"], 1)],
                "buttons": [
                    {key: button[key] for key in ("type", "text", "url", "dynamic")} for button in part["buttons"]
                ],
            }
            for part in template.parts
        ],
        "variables": [name for name, _form_key in broadcast_csv.csv_columns(template)],
    }


def _template_list(call, arguments):
    templates = call.owned(Template.objects.select_related("waba"), owner="waba__owner")
    if "waba_id" in arguments:
        templates = templates.filter(waba=_waba(call, arguments))
    if "name" in arguments:
        templates = templates.filter(name__icontains=arguments["name"].strip())
    rows = list(templates.order_by("name", "lang", "pk")[:TEMPLATES_LIMIT + 1])
    return {
        "templates": [_template(template) for template in rows[:TEMPLATES_LIMIT]],
        "truncated": len(rows) > TEMPLATES_LIMIT,
    }


def _owned_template(call, arguments):
    template = call.owned(Template.objects.select_related("waba__app"), owner="waba__owner").filter(
        pk=arguments["template_id"]
    ).first()
    if not template:
        raise Refused("template_not_found", "The client has no template with this id.")
    return template


def _change_template(waba, change, *args):
    if not waba.app_id:
        raise Refused("app_not_connected", "App is not connected to this WABA account.")
    try:
        return change(*args)
    except template_management.SampleError as exc:
        raise Refused("media_error", str(exc)) from exc
    except template_management.MetaTemplateError as exc:
        raise Refused("meta_api_error", str(exc), details=exc.details) from exc


def _submit_template(call, arguments, waba, template=None):
    fields = {key: arguments[key] for key in ("name", "language", "category", "components") if key in arguments}
    if template and "category" in fields and template.status == "APPROVED" and fields["category"] != template.category:
        raise Refused("invalid_arguments", "The category of an approved template cannot change.")
    if template:
        fields.setdefault("category", template.category)
    form = template_management.TemplateForm(fields, template=template)
    if not form.is_valid():
        raise Refused("invalid_arguments", "Invalid template.", fields=form.errors.get_json_data())
    saved = _change_template(waba, template_management.submit_template, waba, form)
    audit(call, "template_edit" if template else "template_create", saved, arguments, CHANGE if template else ADDITION)
    return _template(saved)


def _template_create(call, arguments):
    return _submit_template(call, arguments, _waba(call, arguments, "app"))


def _template_edit(call, arguments):
    template = _owned_template(call, arguments)
    return _submit_template(call, arguments, template.waba, template)


def _template_delete(call, arguments):
    template = _owned_template(call, arguments)
    waba = template.waba
    _change_template(waba, template_management.delete_template, template)
    audit(call, "template_delete", waba, arguments)
    return {"deleted": True, "waba_id": waba.waba_id, "template_id": arguments["template_id"]}


def _template_sync(call, arguments):
    waba = _waba(call, arguments, "app")
    if not waba.app:
        raise Refused("app_not_connected", "App is not connected to this WABA account.")
    # Here and not in Celery, so that the agent gets the outcome.
    count = _meta_part(waba_utils.save_approved_templates, waba.pk)
    if isinstance(count, dict):
        raise Refused(count["error"], "Meta did not give the templates, nothing was changed.", details=count["details"])
    audit(call, "template_sync", waba, arguments)
    return {"waba_id": waba.waba_id, "templates_in_meta": count, "templates_saved": waba.templates.count()}


# Declarations -------------------------------------------------------------------------------------


# The order of a description is in tools.py, Tool.

PARTS_NOTE = (
    " External responses are as received, without interpretation. A part that failed holds {error, message} or "
    "{error, [status,] details}; the other parts are still returned.\n"
)
ROUTING_ROLES_NOTE = (
    "- routing_roles: Meta GET /{phone_number_id}/routing_roles (Conversation Routing), our only interpreted "
    "part. enabled=false: the number has no routing (Meta error 100), every subscribed app receives all messages "
    "and calls. enabled=true: roles (unordered) are the roles our business holds on this number; is_standby=true "
    "means we get standby copies of threads we do not own and must not reply to them. Roles: customer_service "
    "(ordinary inbound messages), ctwa (replies to Click to WhatsApp ads), marketing (replies to marketing "
    "templates), utility (replies to utility templates), calls (call webhooks and call permission replies), "
    "escalation (may take any thread). Empty roles: no message and no call reaches us; the client must select our "
    "app in Meta Business Suite > WhatsApp accounts > the number > Conversation routing. Roles belong to the "
    "business that owns the app, so our main and fallback apps get the same answer.\n"
)
META_FIELDS_NOTE = (
    "Meta field values:\n"
    "- health_status.can_send_message: overall result over health_status.entities (PHONE_NUMBER, WABA, BUSINESS, "
    "APP, each with its own can_send_message): AVAILABLE; LIMITED (reason in additional_info); BLOCKED (reason in "
    "errors[].error_description, fix in errors[].possible_solution). can_receive_call_sip: same values for "
    "receiving calls over SIP.\n"
    "- whatsapp_business_manager_messaging_limit: daily limit of unique recipients outside the 24h customer "
    "service window, shared by all numbers of the business portfolio (TIER_250 ... UNLIMITED).\n"
    "- name_status (display name): APPROVED, AVAILABLE_WITHOUT_REVIEW, PENDING_REVIEW (in review), DECLINED, "
    "EXPIRED, NONE (no request).\n"
    "- business_verification_status: verified; pending_submission (verification NOT submitted, the client must "
    "submit it in Meta Business Suite Security Center); pending (submitted, in review); rejected; not_verified.\n"
    "- account_review_status: APPROVED, PENDING, REJECTED.\n"
    "- ownership_type: SELF_OWNED, CLIENT_OWNED (the client owns the WABA, we work as a partner), AGENCY_OWNED.\n"
    "- owner_business_info: business portfolio that owns the WABA.\n"
)
CLOUD_NOTE = "It makes sense only for numbers with type=cloud in client_read waba_phones.\n"

PHONE_CHECK_DESCRIPTION = (
    "Check the live state of a WhatsApp Cloud API number in Meta.\n"
    "Use this when the number does not send or receive messages. A problem of the whole account: waba_check; of calls "
    "over SIP: sip_check.\n"
    "Returns parts." + PARTS_NOTE +
    "- subscription: our paid period (date_end, expired; date_end=null means no limit).\n"
    "- phone: Meta GET /{phone_number_id}.\n"
    + ROUTING_ROLES_NOTE +
    "- waba_id: WABA id linked to the number in our database.\n"
    "- waba: Meta GET /{waba_id}.\n"
    "- our_app: our Meta app ids for this WABA; expected_subscribed_app_id is the app that must receive "
    "the WABA webhooks (null when no app is connected).\n"
    "- subscribed_apps: Meta GET /{waba_id}/subscribed_apps.\n"
    + META_FIELDS_NOTE +
    "Errors: invalid_arguments, phone_not_found. Part errors: no_waba, app_not_connected, meta_api_error (details = "
    "Meta error)."
)
WABA_CHECK_DESCRIPTION = (
    "Check the live state of a WhatsApp Business account in Meta.\n"
    "Use this for what concerns the whole account: review, business verification, webhooks. One number: phone_check, "
    "which holds the state of its account too.\n"
    "Returns parts." + PARTS_NOTE +
    "- waba: Meta GET /{waba_id}.\n"
    "- our_app: our Meta app ids for this WABA; expected_subscribed_app_id is the app that must receive "
    "the WABA webhooks (null when no app is connected).\n"
    "- subscribed_apps: Meta GET /{waba_id}/subscribed_apps.\n"
    + META_FIELDS_NOTE +
    "Errors: invalid_arguments, waba_not_found. Part errors: app_not_connected, meta_api_error (details = Meta error)."
)
SIP_CHECK_DESCRIPTION = (
    "Check the SIP registration of a WhatsApp Cloud API number.\n"
    "Use this when calls of the number do not reach a PBX, a SIP extension or Bitrix24 telephony. Calls in the browser: "
    "softphone_call_list; messages: phone_check. " + CLOUD_NOTE +
    "Returns parts." + PARTS_NOTE +
    "- subscription: our paid period (date_end, expired).\n"
    "- call_dest: where calls of the number go in our settings: b24, ext, pbx, amo or twenty (browser softphone "
    "of that CRM; SIP is not used, see softphone_call_list), disabled.\n"
    "- meta: Meta GET /{phone_number_id}/settings (calling status, SIP servers, call hours; no credentials).\n"
    + ROUTING_ROLES_NOTE +
    "- proxy: our SIP server GET https://{server}/status.php?user={extension}@{server} for the number's extension.\n"
    "- bitrix: Bitrix24 REST voximplant.sip.status for the number's SIP line in the telephony of the portal its "
    "calls go to (client_read bitrix_call_routes; not the portal of its open line).\n"
    "- bitrix_connector: Bitrix24 REST voximplant.sip.connector.status, the SIP connector of that "
    "Bitrix24 portal: PAID (the connector is paid), PAID_DATE_END (end of the paid period, only when PAID=true), "
    "FREE_MINUTES (free test minutes left). PAID=false and FREE_MINUTES=0: the SIP connector is not paid and its "
    "free minutes are used up, so calls over SIP lines in Bitrix24 (outbound ones included) do not work; the "
    "client must pay for the SIP connector in Bitrix24 Telephony.\n"
    "Errors: invalid_arguments, phone_not_found. Part errors: meta: no_waba, app_not_connected, meta_api_error "
    "(details = Meta error); proxy: no_extension (no extension linked in our database), proxy_api_error (no response: message; "
    "non-2xx or non-JSON response: status and details as received); bitrix: no_bitrix_route (calls of the number "
    "do not go to a Bitrix24 portal), not_registered (no Bitrix24 SIP line id in our database), bitrix_api_error; "
    "bitrix_connector: no_bitrix_route, bitrix_api_error."
)
CALL_PERMISSION_CHECK_DESCRIPTION = (
    "Check whether a WhatsApp number may call a WhatsApp user.\n"
    "Use this when a call from the client's number (phone) to a user (user_phone) is refused, or before the first one. "
    + CLOUD_NOTE +
    "Returns parts." + PARTS_NOTE +
    "- subscription: our paid period (date_end, expired).\n"
    "- calling: our number settings: calling, callback_permission_status, call_dest.\n"
    "- permission: Meta GET /{phone_number_id}/call_permissions?user_wa_id={user_phone}.\n"
    "Errors: invalid_arguments, phone_not_found. Part errors: no_waba, app_not_connected, meta_api_error (details = "
    "Meta error)."
)
AMO_CHECK_DESCRIPTION = (
    "Check the live state of our apps in an amoCRM account.\n"
    "Use this to see whether the apps have access to the account and whether the widget and the lead sources are in "
    "place. Calls do not ring in amoCRM: amo_call_list. Only apps the client installed are checked, each with its own "
    "token.\n"
    "Returns installations, one per installed app: app, service, active and parts." + PARTS_NOTE +
    "- account: amoCRM GET /api/v4/account; an error with status 401/403 means the token no longer works "
    "(the app must be reinstalled).\n"
    "- widget: amoCRM GET /api/v4/widgets/{widget_code}: whether the widget is installed and its settings.\n"
    "- sources: amoCRM GET /api/v4/sources: lead sources that exist in amoCRM (compare with client_read "
    "amo_sources).\n"
    "Errors: invalid_arguments, installation_not_found (no app of this client in this account). Part errors: inactive "
    "(app disconnected), no_widget (the app has no widget), amo_api_error (status and details = amoCRM error, or "
    "message)."
)
BITRIX_CHECK_DESCRIPTION = (
    "Check the live state of our apps and the client's channels in a Bitrix24 portal.\n"
    "Use this when messages do not pass between a channel and its open line, or to see whether our apps have access to "
    "the portal. Only portals of client_read bitrix_portals. The paid period of a channel is not here: date_end in "
    "client_read.\n"
    "Returns parts." + PARTS_NOTE +
    "- apps: one item per our app installed on the portal; app_info: Bitrix24 REST app.info. An answer means that the "
    "app has access. result.INSTALLED=false: the installation is not finished, and the portal sends the app no events, "
    "so operators' messages do not reach the channel; an administrator has to open the app or install it again. "
    "LICENSE: the Bitrix24 plan.\n"
    f"- open_lines: Bitrix24 REST imopenlines.config.list.get, the first {BITRIX_LINES_LIMIT} open lines that exist on "
    "the portal: ID, LINE_NAME, ACTIVE (N: the line is switched off).\n"
    f"- channels: the client's channels linked to lines of this portal, at most {BITRIX_CHANNELS_LIMIT} (truncated=true: "
    "there are more): service (waba, waweb, olx, telegram), channel (number or name), line_id and line (its name in our "
    "database), app. A line_id missing in a complete open_lines: the line was deleted in Bitrix24 or is hidden from the "
    "administrator whose access we use. "
    "connector: Bitrix24 REST imconnector.status, our connector on this line: STATUS=true: the line accepts the "
    "channel's messages; CONFIGURED=false: the connector is not connected or is switched off on the line; ERROR=true: "
    "Bitrix24 marked the connector as not working. With STATUS=false the client connects the line again on the channel's "
    "page.\n"
    "Errors: invalid_arguments, portal_not_found. Part errors: portal_unreachable (no answer from the portal; the "
    "requests after it are not sent), no_active_users (no administrator's access is left: an administrator has to open "
    "the app in Bitrix24), bitrix_api_error (message = the refusal of Bitrix24: an expired plan, a deleted app, a wrong "
    "connector); open_lines: no_app; connector: no_connector, no_app, app_unavailable (see app_info of its app)."
)

WEB_CALL_FIELDS_NOTE = (
    "direction inbound/outbound; status ringing, answering, answered, completed, missed, rejected, failed; client "
    "(masked caller); operator (who answered or placed it: user:<id> our cabinet, amo:<installation>:<amoCRM user>, "
    "twenty:<connection>) and operator_name; duration seconds; note (result text, e.g. a Meta refusal); finished "
    "(the call log was handed to the CRMs of the number); recording (a recording is kept, 2 days).\n"
)
SOFTPHONE_CALL_LIST_DESCRIPTION = (
    "List the latest browser softphone calls of a WhatsApp Cloud API number, and who can answer now.\n"
    "Use this for calls of a number with call_dest amo or twenty: they ring on the owner's page /waba/phone/ and in the "
    "amoCRM widget or the Twenty app. Calls do not ring in amoCRM: amo_call_list; calls over SIP: sip_check.\n"
    "Returns:\n"
    "- subscription: messaging paid period (date_end, expired); calls_date_end: paid period of calls.\n"
    "- call_dest: the softphone works only with amo (amoCRM widget) or twenty (Twenty app); a number goes to one "
    "CRM at a time.\n"
    "- web_recording: answered calls are recorded.\n"
    "- amo_route: amoCRM account and call settings (null: not connected to amoCRM); used while call_dest is amo.\n"
    "- twenty_route: Twenty workspace whose members answer the calls (null: not connected to Twenty); used while "
    "call_dest is twenty.\n"
    "- online: operators with a softphone open right now (user:<id>, amo:<installation>:<user>, twenty:<connection>). "
    "Empty: an incoming call has nobody to ring.\n"
    f"- calls: latest {SOFTPHONE_CALLS_LIMIT} calls, newest first: " + WEB_CALL_FIELDS_NOTE +
    "Errors: invalid_arguments, phone_not_found."
)
AMO_CALL_LIST_DESCRIPTION = (
    "List the latest WhatsApp calls of a number in the amoCRM widget, and who has the widget open.\n"
    "Use this when calls do not ring in amoCRM. Any other question about calls in the browser: softphone_call_list.\n"
    "Returns:\n"
    "- subscription: messaging paid period (date_end, expired); calls_date_end: paid period of calls.\n"
    "- call_dest: amo means the calls ring in the amoCRM widget of route's account and on the owner's softphone "
    "page; other values mean amoCRM gets no calls.\n"
    "- route: amoCRM account and call settings of the number (routing all/responsible, responsible_timeout seconds, "
    "recording, unknown_number nothing/contact/unsorted); null when the number is not connected to amoCRM.\n"
    "- widget_online: amoCRM user ids with the widget open right now. Empty: amoCRM users have nobody to ring "
    "(the owner's softphone page and other CRMs still may). null: no route, call_dest is not amo, or presence "
    "unknown.\n"
    f"- calls: latest {AMO_CALLS_LIMIT} softphone calls of the number, newest first (empty without a route): "
    + WEB_CALL_FIELDS_NOTE +
    "Errors: invalid_arguments, phone_not_found."
)

TEMPLATE_LIST_DESCRIPTION = (
    "List the client's WhatsApp message templates with their text, variables and buttons.\n"
    "Use this to choose a template or to see its text or status. These are the templates saved in our database: the "
    "approved ones, those created with template_create or on the site, and those whose status changed later. One is "
    "missing or has an old text: template_sync.\n"
    f"Returns templates, at most {TEMPLATES_LIMIT}, by name (truncated=true: narrow with name or waba_id): template_id, "
    "waba_id, name, lang, category, status and:\n"
    "- components: type HEADER, BODY, FOOTER, BUTTONS, CAROUSEL...; format of a header (TEXT, IMAGE, VIDEO, DOCUMENT, "
    "LOCATION); text with {{parameters}}; params: name (the number of a positional parameter) and example; buttons: "
    "type, text, url, dynamic (the url takes a parameter).\n"
    "- variables: the names broadcast_preview and broadcast_launch take the values of the parameters by: header_ and "
    "button_ stand before those of the header and of a button (its number from 1).\n"
    "- meta_components: the same in the format of Meta, for template_edit; without the sample files of media headers.\n"
    "Errors: invalid_arguments, waba_not_found."
)
TEMPLATE_SYNC_DESCRIPTION = (
    "Reload the message templates of a WhatsApp Business account from Meta.\n"
    "Use this when a template is missing in template_list or its text or status is old. It does what the button on the "
    "number's page does: in our database approved templates are added, known ones are updated, those deleted in Meta are "
    "removed. Nothing changes in Meta.\n"
    "Returns templates_in_meta (all statuses) and templates_saved.\n"
    "Errors: invalid_arguments, waba_not_found, app_not_connected, meta_api_error (details = Meta error)."
)
_TEMPLATE_ERRORS = (
    "media_error (the sample file of a media header), app_not_connected, meta_api_error (message; details = Meta error)"
)
TEMPLATE_CREATE_DESCRIPTION = (
    "Create a WhatsApp message template in one language and send it to Meta for review.\n"
    "Use this for a new template or for another language of one. To change a template: template_edit. Call it once: Meta "
    "refuses a second template with the same name and language.\n"
    "Before calling, show the user the name, language, category and the whole text with buttons, and get an explicit "
    "yes.\n"
    "Returns the template, as in template_list. status PENDING: in review, usually minutes, up to 24 hours; template_list "
    "shows the new status. Only an APPROVED template can be sent.\n"
    f"Errors: invalid_arguments (fields), waba_not_found, {_TEMPLATE_ERRORS}."
)
TEMPLATE_EDIT_DESCRIPTION = (
    "Change a WhatsApp message template in Meta and send it for review again.\n"
    "Use this for an APPROVED, REJECTED or PAUSED template; an approved one at most once a day and 10 times in 30 days. "
    "The name and language never change, the category only while the template is not approved: otherwise "
    "template_create.\n"
    "components replace all the old ones: take meta_components from template_list, change what is needed and pass the whole "
    "list; what is left out is deleted. A media header without a sample keeps the current one.\n"
    "Before calling, show the user the new text and get an explicit yes.\n"
    "Returns the template, as in template_list.\n"
    f"Errors: invalid_arguments (fields), template_not_found, {_TEMPLATE_ERRORS}."
)
TEMPLATE_DELETE_DESCRIPTION = (
    "Delete one language of a WhatsApp message template, in Meta and in our database.\n"
    "Use this only for the language of this template_id. It cannot be restored, and after an approved template its name "
    "cannot be used again for 30 days.\n"
    "Before calling, name the template and its language to the user and get an explicit yes.\n"
    "Returns deleted, waba_id and template_id.\n"
    "Errors: invalid_arguments, template_not_found (also: already deleted), app_not_connected, meta_api_error (message; "
    "details = Meta error)."
)


def _number(description):
    """A phone number: whatever its format, it holds digits."""
    return string(description, max_length=40, pattern="[0-9]")


PHONE = {"phone": _number("Client's WhatsApp Cloud API number in international format")}
WABA_ID = {"waba_id": string("WhatsApp Business account id")}

TEMPLATE_ID = {"template_id": string("template_id from template_list", max_length=255)}
TEMPLATE_CONTENT = {
    "category": {"type": "string", "enum": [key for key, _label in template_management.CATEGORIES]},
    "components": {"type": "array", "minItems": 1, "items": {"type": "object", "required": ["type"],
                   "properties": {"type": {"type": "string"}}},
                   "description": (
                       "All components in the format of Meta's Message Templates API: HEADER (text up to 60 characters, one "
                       "variable, no emoji or formatting), BODY (required, up to 1024, not starting or ending with a "
                       "variable, for N variables at least 2N+1 other words), FOOTER (up to 60, no variables or emoji), "
                       "BUTTONS (up to 10, of them 2 URL and 1 PHONE_NUMBER or VOICE_CALL, quick replies side by side, "
                       "different texts up to 40). Variables are of one type in a template, {{1}} or {{first_name}}, and an edit keeps "
                       "the type; they need examples: example.body_text [[...]] or "
                       "example.body_text_named_params [{param_name, example}], for a header header_text or "
                       "header_text_named_params. A header of the format IMAGE (JPEG, PNG), VIDEO (MP4) or DOCUMENT (PDF) "
                       "needs a sample file: example.header_handle [a public https link to the file], up to 5, 16 and 25 MB."
                   )},
}

CHANNEL_TOOLS = {
    "phone_check": Tool(
        run=_phone_check, permission="waba.view_phone", title="WhatsApp number: check",
        description=PHONE_CHECK_DESCRIPTION,
        properties=PHONE, required=("phone",), annotations=READS_OUTSIDE,
    ),
    "waba_check": Tool(
        run=_waba_check, permission="waba.view_waba", title="WhatsApp account: check",
        description=WABA_CHECK_DESCRIPTION,
        properties=WABA_ID, required=("waba_id",), annotations=READS_OUTSIDE,
    ),
    "sip_check": Tool(
        run=_sip_check, permission="waba.view_phone", title="SIP registration: check",
        description=SIP_CHECK_DESCRIPTION,
        properties=PHONE, required=("phone",), annotations=READS_OUTSIDE,
    ),
    "call_permission_check": Tool(
        run=_call_permission_check, permission="waba.view_phone", title="Call permission: check",
        description=CALL_PERMISSION_CHECK_DESCRIPTION,
        properties={**PHONE, "user_phone": _number("WhatsApp user the client wants to call, in international format")},
        required=("phone", "user_phone"), annotations=READS_OUTSIDE,
    ),
    "amo_check": Tool(
        run=_amo_check, permission="amo.view_installation", title="amoCRM account: check",
        description=AMO_CHECK_DESCRIPTION,
        properties={"account": string("amoCRM account domain, e.g. example.amocrm.ru", max_length=255)},
        required=("account",), annotations=READS_OUTSIDE,
    ),
    "bitrix_check": Tool(
        run=_bitrix_check, permission="bitrix.view_appinstance", title="Bitrix24 portal: check",
        description=BITRIX_CHECK_DESCRIPTION,
        properties={"portal": string("Bitrix24 portal address, e.g. example.bitrix24.kz", max_length=255)},
        required=("portal",), annotations=READS_OUTSIDE,
    ),
    "softphone_call_list": Tool(
        run=_softphone_call_list, permission="waba.view_webcall", title="Softphone calls: list",
        description=SOFTPHONE_CALL_LIST_DESCRIPTION,
        properties=PHONE, required=("phone",),
    ),
    "amo_call_list": Tool(
        run=_amo_call_list, permission="waba.view_webcall", title="amoCRM calls: list",
        description=AMO_CALL_LIST_DESCRIPTION,
        properties=PHONE, required=("phone",),
    ),
    "template_list": Tool(
        run=_template_list, permission="waba.view_template", title="Templates: list",
        description=TEMPLATE_LIST_DESCRIPTION,
        properties={**WABA_ID, "name": string("Part of the template name", max_length=255)},
    ),
    "template_sync": Tool(
        run=_template_sync, permission="waba.change_template", title="Templates: reload from Meta",
        description=TEMPLATE_SYNC_DESCRIPTION,
        properties=WABA_ID, required=("waba_id",),
        annotations=writes(destructive=False, idempotent=True, outside=True),
    ),
    "template_create": Tool(
        run=_template_create, permission="waba.add_template", title="Templates: create",
        description=TEMPLATE_CREATE_DESCRIPTION,
        properties={**WABA_ID, **TEMPLATE_CONTENT, "name": string("Lowercase Latin letters, digits and underscores", max_length=255),
                    "language": string("WhatsApp language code, e.g. ru or en_US", max_length=10)},
        required=("waba_id", "name", "language", "category", "components"),
        annotations=writes(destructive=False, idempotent=False, outside=True),
    ),
    "template_edit": Tool(
        run=_template_edit, permission="waba.change_template", title="Templates: edit",
        description=TEMPLATE_EDIT_DESCRIPTION,
        properties={**TEMPLATE_ID, **TEMPLATE_CONTENT}, required=("template_id", "components"),
        annotations=writes(destructive=True, idempotent=False, outside=True),
    ),
    "template_delete": Tool(
        run=_template_delete, permission="waba.delete_template", title="Templates: delete",
        description=TEMPLATE_DELETE_DESCRIPTION,
        properties=TEMPLATE_ID, required=("template_id",),
        annotations=writes(destructive=True, idempotent=True, outside=True),
    ),
}
