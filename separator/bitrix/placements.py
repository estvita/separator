import json
import os
import re
import uuid
import requests

from django.conf import settings
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from separator.waba.models import MEDIA_FORMATS, Interactive, Phone, Template
from separator.users.models import Message
import separator.waba.utils as waba_utils
import separator.waba.tasks as waba_tasks
import separator.bitrix.tasks as bitrix_tasks

from . import placement_session
from .crest import call_method
from .utils import line_for
from separator.knot import crm as knot_crm
from separator.knot import jobs as knot_jobs
from separator.knot import lines as knot_lines
from separator.knot.models import Knot
from separator.waba.outbound import parse_interactive_code
from separator.waba.utils import build_media_proxy_url, format_waba_error
from .models import AppInstance, Bitrix, CallRoute, Line, Connector


WIDGET_FILE_TYPES = {
    ".jpg": ("image", "image/jpeg", 5 * 1024 * 1024),
    ".jpeg": ("image", "image/jpeg", 5 * 1024 * 1024),
    ".png": ("image", "image/png", 5 * 1024 * 1024),
    ".webp": ("image", "image/webp", 5 * 1024 * 1024),
    ".mp4": ("video", "video/mp4", 16 * 1024 * 1024),
    ".3gp": ("video", "video/3gpp", 16 * 1024 * 1024),
    ".txt": ("document", "text/plain", 25 * 1024 * 1024),
    ".pdf": ("document", "application/pdf", 25 * 1024 * 1024),
    ".doc": ("document", "application/msword", 25 * 1024 * 1024),
    ".docx": ("document", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", 25 * 1024 * 1024),
    ".xls": ("document", "application/vnd.ms-excel", 25 * 1024 * 1024),
    ".xlsx": ("document", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", 25 * 1024 * 1024),
    ".ppt": ("document", "application/vnd.ms-powerpoint", 25 * 1024 * 1024),
    ".pptx": ("document", "application/vnd.openxmlformats-officedocument.presentationml.presentation", 25 * 1024 * 1024),
}

def _connector_channel(service):
    """(text for a chosen channel that is not found, POST field of its id) of the connector's service, or None."""
    return {
        "waba": (_("phone not found"), "phone_id"),
        "olx": (_("olx user not found"), "olx_id"),
        "waweb": (_("session not found"), "session_id"),
        "telegram": (_("bot not found"), "telegram_bot_id"),
    }.get(service)


def settings_connector(request, user):
    """Connector settings (SETTING_CONNECTOR) opened by Bitrix24: the line goes into the placement token, and choosing
    a channel is settings_connector_action."""
    data = request.POST
    placement_data = {}
    if data.get("PLACEMENT_OPTIONS"):
        try:
            placement_data = json.loads(data["PLACEMENT_OPTIONS"])
        except (TypeError, ValueError):
            placement_data = {}
    line_id = placement_data.get("LINE")

    app_instance = AppInstance.objects.select_related("app", "portal").filter(id=request.GET.get("inst")).first()
    if not app_instance:
        return HttpResponse("app not found")
    portal = Bitrix.objects.filter(domain=request.GET.get("DOMAIN")).first()
    if not portal:
        return HttpResponse("bitrix not found")
    connector = Connector.objects.filter(code=placement_data.get("CONNECTOR")).first()
    if not connector:
        return HttpResponse("connector not found")
    if not line_id:
        return HttpResponse(_("line not found"), status=404)
    line = line_for(portal, line_id, connector)
    channel = _connector_channel(connector.service)
    if not channel:
        return HttpResponse(f"Set Line Settings: https://{app_instance.app.site}/portals/")

    current_knot = Knot.objects.filter(line=line).first() if connector.service == "waba" else None
    knots = sorted(
        knot_lines.candidates(user, connector.service, portal),
        key=lambda knot: (str(knot.label), knot.channel.pk),
    )
    items = [
        {
            "id": knot.channel.pk,
            "label": knot.label,
            "selected": knot.line_id == line.id,
            "has_binding": bool(knot.line_id),
        }
        for knot in knots
        if not (current_knot and knot.pk == current_knot.pk)
    ]
    return render(
        request,
        "bitrix/placements/setting_connector.html",
        {
            "items": items,
            "item_id_field": channel[1],
            "placement_token": placement_session.issue(request, "connector", app_instance, user, line=line.pk),
            "connector_service": connector.service,
            "line_has_binding": bool(current_knot),
            "add_number_url": WabaPlacementModule._portal_app_url(app_instance, data.get("AUTH_ID")),
            "user": user,
        },
    )


def settings_connector_action(request):
    """Channel chosen in the connector settings: attach it to the line of the placement token."""
    try:
        _app_instance, user, ctx = placement_session.load(request, "connector")
    except placement_session.PlacementExpired as exc:
        return HttpResponse(str(exc), status=403)
    line = Line.objects.select_related("connector", "portal").filter(pk=ctx["line"]).first()
    if not line:
        return HttpResponse(_("line not found"), status=404)
    service = line.connector.service
    not_found_text, id_field = _connector_channel(service)
    selected_id = str(request.POST.get(id_field) or "")
    selected = next(
        (
            knot.channel for knot in knot_lines.candidates(user, service, line.portal)
            if str(knot.channel.pk) == selected_id
        ),
        None,
    )
    if not selected:
        return HttpResponse(not_found_text, status=404)
    if service == "waba":
        try:
            knot_lines.relink(selected, line.id, request=request)
        except Exception as exc:
            return HttpResponse(str(exc), status=400)
    else:
        knot_lines.connect(request, line.id, selected, service)
    return HttpResponse(_("Connected"))


def templates(request, appinstance):
    """Chat placement (IM_TEXTAREA) opened by Bitrix24: one imopenlines.dialog.get finds the line, its WABA number and
    the client's chat; templates_action gets them from the placement token."""
    template_name = "bitrix/placements/templates.html"

    def fail(message):
        return render(request, template_name, {"widget_error": message})

    if not appinstance:
        return fail(_("Portal application not found."))
    if request.POST.get("PLACEMENT") != "IM_TEXTAREA":
        return fail(_("Invalid placement."))

    try:
        options = json.loads(request.POST.get("PLACEMENT_OPTIONS") or "{}")
    except (TypeError, ValueError):
        options = {}
    dialog_id = options.get("dialogId") if isinstance(options, dict) else None
    if not isinstance(dialog_id, str) or not re.fullmatch(r"chat[1-9]\d*", dialog_id):
        return fail(_("Chat not found."))

    endpoint = f"{appinstance.portal.protocol}://{appinstance.portal.domain}/rest/imopenlines.dialog.get"
    try:
        response = requests.post(
            endpoint,
            json={"auth": request.POST.get("AUTH_ID"), "DIALOG_ID": dialog_id},
            timeout=(10, 30),
        )
        response.raise_for_status()
        response = response.json()
    except (requests.RequestException, ValueError):
        return fail(_("Failed to retrieve chat data."))
    if not isinstance(response, dict) or response.get("error"):
        return fail(_("Failed to retrieve chat data."))
    dialog = response.get("result")
    if not isinstance(dialog, dict) or dialog.get("entity_type") != "LINES":
        return fail(_("This is not an open channel chat."))
    if dialog.get("dialog_id") != dialog_id:
        return fail(_("Chat not found."))

    entity_parts = str(dialog.get("entity_id") or "").split("|", 3)
    if len(entity_parts) != 4 or not all(entity_parts):
        return fail(_("Failed to identify the chat line."))
    connector_code, line_id = entity_parts[:2]
    line = (
        Line.objects.filter(
            line_id=line_id,
            portal=appinstance.portal,
            connector__code=connector_code,
            connector__service="waba",
        )
        .order_by("id")
        .first()
    )
    phone = Phone.objects.filter(knot__line=line).order_by("id").first() if line else None
    if not phone or not phone.waba_id:
        return fail(_("The chat is not linked to an available WABA number."))

    system_messages = {}
    if appinstance.app and appinstance.app.site_id:
        for code, message in (
            Message.objects.filter(
                sites__id=appinstance.app.site_id,
                code__startswith="system_#wa_",
            )
            .order_by("id")
            .values_list("code", "message")
        ):
            command = code.removeprefix("system_")
            if message and re.fullmatch(r"#wa_[a-zA-Z0-9_]+", command):
                system_messages.setdefault(command, message)

    widget = WabaPlacementModule(appinstance)
    return render(request, template_name, {
        "placement_token": placement_session.issue(
            request, "templates", appinstance, line=line.pk, phone=phone.pk, chat_id=entity_parts[2],
        ),
        "dialog_id": dialog_id,
        "portal_app_url": widget._portal_app_url(appinstance, request.POST.get("AUTH_ID"), portal_only=True),
        "system_messages_data": [
            {"id": command, "label": message}
            for command, message in system_messages.items()
        ],
        "templates_data": waba_utils.serialize_templates_for_frontend(
            widget._templates_for_sender(phone), stringify_ids=True
        ),
        "interactives_data": widget._serialize_interactives(widget._interactives_for_portal(appinstance)),
    })


def templates_action(request):
    """Send from the chat placement: a text, file, template or interactive message to the chat's client, through
    Celery. The line, its WABA number and the chat come from the placement token."""
    action = request.POST.get("action")

    def fail(message):
        return JsonResponse({"ok": False, "error": message})

    try:
        appinstance, _user, ctx = placement_session.load(request, "templates")
    except placement_session.PlacementExpired as exc:
        return fail(str(exc))
    phone = (
        Phone.objects.select_related("waba", "knot__line__connector")
        .filter(pk=ctx["phone"], knot__line_id=ctx["line"])
        .first()
    )
    if not phone or not phone.waba_id:
        return fail(_("The chat is not linked to an available WABA number."))
    line = phone.knot.line
    chat_id = ctx["chat_id"]

    if action not in {"send_text", "send_template", "send_interactive"}:
        return fail(_("Unknown action."))
    files = request.FILES.getlist("file")
    if len(files) > 1:
        return fail(_("Attach one file."))
    uploaded_file = files[0] if files else None

    if action == "send_text":
        echo_body = (request.POST.get("text") or "").strip()
        if (not echo_body and not uploaded_file) or len(echo_body) > 4096:
            return fail(_("Enter a message of up to 4096 characters."))
        if uploaded_file and len(echo_body) > 1024:
            return fail(_("File caption must be up to 1024 characters."))
    else:
        echo_body = (request.POST.get("code") or "").strip()
        parts = echo_body.split("+", 2)
        kind = action.removeprefix("send_")
        if len(parts) < 2 or parts[0] != kind or not parts[1] or len(echo_body) > 8192:
            return fail(_("Invalid message code."))
        if action == "send_template":
            template = Template.objects.filter(
                id=parts[1], waba_id=phone.waba_id,
                status="APPROVED", availableInB24=True,
            ).first()
            allowed = template is not None
        else:
            try:
                interactive_id = uuid.UUID(parts[1])
            except ValueError:
                return fail(_("Invalid message code."))
            allowed = WabaPlacementModule._interactives_for_portal(appinstance).filter(
                id=interactive_id
            ).exists()
        if not allowed:
            return fail(_("Invalid message code."))

    if re.fullmatch(r"\+?[1-9]\d{7,14}", chat_id):
        recipient = chat_id.lstrip("+")
        recipient_field = {"recipient_type": "individual", "to": recipient}
    elif re.fullmatch(r"[A-Z]{2}\.(?:ENT\.)?\d+", chat_id):
        recipient = chat_id
        recipient_field = {"recipient_type": "individual", "recipient": recipient}
    else:
        return fail(_("Failed to identify the recipient."))

    uploaded_media = None
    if uploaded_file:
        filename = os.path.basename(uploaded_file.name.replace("\\", "/"))
        file_type = WIDGET_FILE_TYPES.get(os.path.splitext(filename)[1].lower())
        if not file_type:
            return fail(_("Unsupported file type."))
        media_type, mime_type, max_size = file_type
        if not uploaded_file.size or uploaded_file.size > max_size:
            return fail(_("File size exceeds the limit for this type."))
        if action == "send_template":
            header_format = template.header_format
            if header_format in MEDIA_FORMATS and header_format != media_type.upper():
                return fail(_("File type does not match the template header."))
        upload_result = waba_utils.upload_media_for_phone(
            phone, uploaded_file.read(), mime_type, filename,
        )
        media_id = upload_result.get("id") if isinstance(upload_result, dict) else None
        if not media_id:
            error_text = format_waba_error(upload_result) or _("Media upload failed.")
            try:
                bitrix_tasks.send_messages.delay(
                    appinstance.id, recipient, f"[color=#ff0000]{error_text}[/color]",
                    line.connector.code, line.line_id, chat_id=chat_id, manager_id=0,
                )
            except Exception:
                pass
            return fail(error_text)
        file_url = build_media_proxy_url(knot_crm.target(phone.knot).public_host(), phone, media_id, filename)
        if not file_url:
            return fail(_("Failed to prepare file attachment for Bitrix24."))
        uploaded_media = {"id": media_id, "type": media_type, "filename": filename, "url": file_url}

    if action == "send_text" and uploaded_media:
        media = {"id": uploaded_media["id"]}
        if echo_body:
            media["caption"] = echo_body
        if uploaded_media["type"] == "document":
            media["filename"] = uploaded_media["filename"]
        message = {
            "messaging_product": "whatsapp",
            **recipient_field,
            "type": uploaded_media["type"],
            uploaded_media["type"]: media,
        }
        echo_body = echo_body or re.sub(r"[\[\]\r\n]", "", uploaded_media["filename"])
    elif action == "send_text":
        message = {
            "messaging_product": "whatsapp",
            **recipient_field,
            "type": "text",
            "text": {"body": echo_body},
        }

    attribution = ""
    bitrix_user_id = str(request.POST.get("bitrix_user_id") or "").strip()
    if re.fullmatch(r"[1-9][0-9]*", bitrix_user_id):
        user_name = re.sub(
            r"[\[\]]", "", " ".join(str(request.POST.get("bitrix_user_name") or "").split())
        )
        profile_url = (
            f"{appinstance.portal.protocol}://{appinstance.portal.domain}"
            f"/company/personal/user/{bitrix_user_id}/"
        )
        attribution = f"[url={profile_url}]{user_name or bitrix_user_id}[/url]:\n\n"
    crm_echo = {
        "client": recipient,
        "text": attribution + echo_body,
        "chat_id": chat_id,
        "manager_id": 0,
    }
    if uploaded_media:
        if action == "send_text":
            crm_echo["attachments"] = [{"url": uploaded_media["url"], "name": uploaded_media["filename"]}]
        else:
            uploaded_media["echo_text"] = attribution + re.sub(r"[\[\]\r\n]", "", uploaded_media["filename"])
    try:
        if action == "send_text":
            waba_tasks.send_phone_message.delay(phone.id, message, crm_echo=crm_echo)
        else:
            waba_tasks.prepare_code_message.delay(phone.id, echo_body, recipient_field, crm_echo, uploaded_media)
    except Exception as exc:
        return fail(str(exc))
    return JsonResponse({"ok": True})


class WabaPlacementModule:
    BLOCKS = [
        {"id": "templates", "label": _("Templates")},
        {"id": "interactives", "label": _("Interactive message")},
        {"id": "block_users", "label": _("Block users")},
        {"id": "call_permission", "label": _("Calls")},
    ]
    BLOCK_ACTION_METHODS = {
        "block_status": "GET",
        "block_add": "POST",
        "block_remove": "DELETE",
    }
    CALL_ACTIONS = {"call_permission_status", "call_start"}

    def __init__(self, appinstance):
        self.appinstance = appinstance

    def render(self, request):
        """Opened by Bitrix24: the CRM entity goes into the placement token, and the page reads the client's numbers
        through BX24 itself."""
        if not self.appinstance:
            return HttpResponse(_("appinstance not found"))
        return self._render_widget(request, request.POST, self.appinstance, self._get_sender_phones(self.appinstance))

    @classmethod
    def action(cls, request):
        try:
            appinstance, _user, ctx = placement_session.load(request, "waba")
        except placement_session.PlacementExpired as exc:
            return cls._action_response({"ok": False, "error": str(exc)})
        widget = cls(appinstance)
        data = request.POST
        return widget._dispatch_action(request, data, ctx, widget._get_sender_phones(appinstance), data.get("action"))

    @staticmethod
    def _parse_placement_options(raw_value):
        if not raw_value:
            return {}
        try:
            return json.loads(raw_value)
        except (TypeError, ValueError):
            return {}

    @staticmethod
    def _resolve_entity_context(placement, placement_options):
        entity_id = (
            placement_options.get("ID")
            or placement_options.get("ENTITY_ID")
            or placement_options.get("entityId")
        )
        try:
            entity_id = int(entity_id)
        except (TypeError, ValueError):
            entity_id = None

        placement = placement or ""
        entity_type_code = None
        dynamic_match = re.match(r"CRM_DYNAMIC_(\d+)_", placement)
        if dynamic_match:
            entity_type_code = f"dynamic_{dynamic_match.group(1)}"
        elif "_LEAD_" in placement:
            entity_type_code = "lead"
        elif "_DEAL_" in placement:
            entity_type_code = "deal"
        elif "_CONTACT_" in placement:
            entity_type_code = "contact"
        elif "_COMPANY_" in placement:
            entity_type_code = "company"
        elif "_QUOTE_" in placement:
            entity_type_code = "quote"
        elif "_SMART_INVOICE_" in placement:
            entity_type_code = "smart_invoice"

        return entity_id, entity_type_code

    @staticmethod
    def _normalize_phone(value):
        return re.sub(r"\D", "", str(value or ""))

    @staticmethod
    def _normalize_block_user_phone(value):
        digits = re.sub(r"\D", "", str(value or ""))
        return f"+{digits}" if digits else ""

    @staticmethod
    def _get_sender_phones(appinstance):
        """Numbers of the portal: on its open line, or with calls going to its telephony (CallRoute)."""
        return Phone.objects.filter(
            Q(knot__line__portal=appinstance.portal, knot__line__connector__service="waba")
            | Q(bitrix_call_route__app_instance__portal=appinstance.portal, call_dest="b24"),
            waba__isnull=False,
            availableInB24=True,
        ).select_related("knot__line", "knot__line__connector", "waba", "waba__app").order_by("phone")

    @staticmethod
    def _sends_messages(sender_phone, appinstance):
        """Templates and interactive messages go only from a number on an open line of this portal: the client's
        reply comes back to that line."""
        knot = getattr(sender_phone, "knot", None)
        line = knot.line if knot and knot.line_id else None
        return bool(
            line and line.portal_id == appinstance.portal_id and line.connector and line.connector.service == "waba"
        )

    def _get_sender_phone(self, sender_phones, sender_phone_id):
        if not sender_phone_id:
            return None
        try:
            return sender_phones.filter(id=sender_phone_id).first()
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _templates_for_sender(sender_phone):
        if not sender_phone or not sender_phone.waba_id:
            return Template.objects.none()
        return Template.objects.filter(
            waba=sender_phone.waba,
            status="APPROVED",
            availableInB24=True,
        ).order_by("name", "lang")

    @staticmethod
    def _interactives_for_portal(appinstance):
        if not appinstance or not appinstance.portal_id:
            return Interactive.objects.none()
        return Interactive.objects.filter(Q(portal=appinstance.portal) | Q(**{"global": True})).order_by("name")

    @staticmethod
    def _serialize_interactives(interactives):
        items = []
        for item in interactives:
            payload = item.payload or {}
            header = payload.get("header") or {}
            variables = []
            for variable in payload.get("variables") or []:
                name = str(variable.get("name", "")).strip()
                if not name:
                    continue
                variables.append({
                    "name": name,
                    "example": str(variable.get("example", "")).strip(),
                })
            items.append({
                "id": str(item.id),
                "label": item.name,
                "type": item.get_type_display(),
                "variables": variables,
                "has_media_header": (
                    item.type in {"button", "cta_url"}
                    and isinstance(header, dict)
                    and str(header.get("type") or "").lower()
                    in {"image", "video", "document"}
                ),
            })
        return items

    def _block_users_api(self, sender_phone, method, user_phone=None):
        if not sender_phone:
            return {"error": _("sender phone not found")}, 400
        if not sender_phone.waba or not sender_phone.waba.app:
            return {"error": _("waba not found")}, 400
        if sender_phone.knot.date_end and sender_phone.knot.date_end <= timezone.now():
            return {"error": _("phone tariff expired")}, 400
        if not sender_phone.phone_id:
            return {"error": _("phone_number_id not found")}, 400

        base_url = settings.FACEBOOK_API_URL.rstrip("/")
        url = f"{base_url}/v{sender_phone.waba.app.api_version}.0/{sender_phone.phone_id}/block_users"
        headers = {"Authorization": f"Bearer {sender_phone.waba.access_token}"}
        payload = None

        if method in {"POST", "DELETE"}:
            normalized_phone = self._normalize_block_user_phone(user_phone)
            if not normalized_phone:
                return {"error": _("recipient phone is required")}, 400
            payload = {
                "messaging_product": "whatsapp",
                "block_users": [{"user": normalized_phone}],
            }

        try:
            response = requests.request(method, url, headers=headers, json=payload, timeout=30)
        except requests.RequestException as exc:
            return {"error": str(exc)}, 502
        try:
            result = response.json() if response.content else {}
        except ValueError:
            result = {"raw": response.text}
        return result, response.status_code

    def _call_permission_api(self, sender_phone, user_phone=None):
        if not sender_phone:
            return {"error": _("sender phone not found")}, 400
        if not sender_phone.waba or not sender_phone.waba.app:
            return {"error": _("waba not found")}, 400
        if sender_phone.knot.date_end and sender_phone.knot.date_end <= timezone.now():
            return {"error": _("phone tariff expired")}, 400
        if not sender_phone.phone_id:
            return {"error": _("phone_number_id not found")}, 400

        normalized_phone = self._normalize_block_user_phone(user_phone)
        if not normalized_phone:
            return {"error": _("recipient phone is required")}, 400

        base_url = settings.FACEBOOK_API_URL.rstrip("/")
        url = f"{base_url}/v{sender_phone.waba.app.api_version}.0/{sender_phone.phone_id}/call_permissions"
        headers = {"Authorization": f"Bearer {sender_phone.waba.access_token}"}
        params = {"user_wa_id": normalized_phone}

        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
        except requests.RequestException as exc:
            return {"error": str(exc)}, 502
        try:
            result = response.json() if response.content else {}
        except ValueError:
            result = {"raw": response.text}
        return result, response.status_code

    def _ensure_voximplant_reg_id(self, appinstance, sender_phone):
        """REG_ID of the number's SIP line in this portal's telephony, or None."""
        if not sender_phone or not appinstance:
            return None
        route = CallRoute.objects.filter(phone=sender_phone, app_instance__portal_id=appinstance.portal_id).first()
        if not route:
            return None
        if route.voximplant_reg_id:
            return route.voximplant_reg_id
        if not route.voximplant_id:
            return None

        result = call_method(appinstance, "voximplant.sip.get", {
            "FILTER": {
                "ID": route.voximplant_id,
            }
        })
        items = result.get("result") or []
        if not items:
            return None

        reg_id = items[0].get("REG_ID")
        if not reg_id:
            return None

        route.voximplant_reg_id = int(reg_id)
        route.save(update_fields=["voximplant_reg_id"])
        return route.voximplant_reg_id

    @staticmethod
    def _bitrix_telephony_not_connected_error(sender_phone):
        phone = (getattr(sender_phone, "phone", "") or "").strip()
        if not phone:
            phone = _("selected sender number")
        return {
            "error": _("{phone} is not connected to Bitrix telephony").format(phone=phone),
        }

    @staticmethod
    def _can_start_call(permission_result):
        actions = permission_result.get("actions") if isinstance(permission_result, dict) else []
        if not isinstance(actions, list):
            return False
        start_call_action = next(
            (item for item in actions if item and item.get("action_name") == "start_call"),
            None,
        )
        return bool(start_call_action and start_call_action.get("can_perform_action"))

    def _start_voximplant_callback(self, appinstance, sender_phone, user_phone=None):
        if not sender_phone:
            return {"error": _("sender phone not found")}, 400
        if not appinstance:
            return {"error": _("appinstance not found")}, 400

        permission_result, permission_status_code = self._call_permission_api(sender_phone, user_phone)
        if not (200 <= permission_status_code < 300):
            return permission_result, permission_status_code
        if isinstance(permission_result, dict) and permission_result.get("error"):
            return permission_result, 400
        if not self._can_start_call(permission_result):
            if isinstance(permission_result, dict):
                permission_result = dict(permission_result)
                permission_result["error"] = _("user did not allow calls")
            else:
                permission_result = {"error": _("user did not allow calls")}
            return permission_result, 400

        reg_id = self._ensure_voximplant_reg_id(appinstance, sender_phone)
        if not reg_id:
            return self._bitrix_telephony_not_connected_error(sender_phone), 400

        normalized_phone = self._normalize_phone(user_phone)
        if not normalized_phone:
            return {"error": _("recipient phone is required")}, 400

        payload = {
            "FROM_LINE": f"reg{reg_id}",
            "TO_NUMBER": normalized_phone,
        }
        try:
            result = call_method(appinstance, "voximplant.callback.start", payload)
            return result, 200
        except Exception as exc:
            return {"error": str(exc)}, 400

    @staticmethod
    def _is_block_users_success(result, status_code, method):
        if not (200 <= status_code < 300):
            return False
        if not isinstance(result, dict):
            return True
        if result.get("errors"):
            return False
        failed_users = ((result.get("block_users") or {}).get("failed_users")) or []
        if failed_users:
            return False
        if method == "POST":
            return bool(((result.get("block_users") or {}).get("added_users")) or [])
        if method == "DELETE":
            return bool(((result.get("block_users") or {}).get("removed_users")) or [])
        return True

    @staticmethod
    def _action_response(payload):
        return JsonResponse(payload, status=200)

    def _send_template_action(self, request, data, ctx, sender_phones):
        sender_phone = self._get_sender_phone(sender_phones, data.get("sender_phone_id"))
        if not sender_phone:
            return self._action_response({"ok": False, "error": _("sender phone not found")})
        if not self._sends_messages(sender_phone, self.appinstance):
            return self._action_response({"ok": False, "error": _("The number is not connected to an open line of this portal")})

        recipient_phone = self._normalize_phone(data.get("phone", ""))
        if not recipient_phone:
            return self._action_response({"ok": False, "error": _("recipient phone is required")})

        template = self._templates_for_sender(sender_phone).filter(id=data.get("template_id")).first()
        if not template:
            return self._action_response({"ok": False, "error": _("template not found")})

        try:
            components_payload = waba_utils.build_template_components_payload(
                template, data, request.FILES, sender_phone
            )
        except Exception as exc:
            return self._action_response({"ok": False, "error": str(exc)})

        message = {
            "messaging_product": "whatsapp",
            "to": recipient_phone,
            "type": "template",
            "template": {
                "name": template.name,
                "language": {"code": template.lang},
            },
        }
        bitrix_user_id = data.get("bitrix_user_id")
        if bitrix_user_id:
            message["biz_opaque_callback_data"] = {"bitrix_user_id": str(bitrix_user_id)}
        if components_payload:
            message["template"]["components"] = components_payload

        param_lines = self._template_param_lines(template, data)
        comment = [
            _("WABA template sent"),
            f"{_('Sender')}: {sender_phone.phone}",
            f"{_('Recipient')}: +{recipient_phone}",
            f"{_('Template')}: {template.name} ({template.lang})",
        ]
        echo_text = " ".join([f"template+{template.id}", *param_lines])
        return self._queue_send(ctx, sender_phone, recipient_phone, message, comment, param_lines, echo_text)

    def _send_interactive_action(self, data, ctx, sender_phones):
        sender_phone = self._get_sender_phone(sender_phones, data.get("sender_phone_id"))
        if not sender_phone:
            return self._action_response({"ok": False, "error": _("sender phone not found")})
        if not self._sends_messages(sender_phone, self.appinstance):
            return self._action_response({"ok": False, "error": _("The number is not connected to an open line of this portal")})

        recipient_phone = self._normalize_phone(data.get("phone", ""))
        if not recipient_phone:
            return self._action_response({"ok": False, "error": _("recipient phone is required")})

        interactive = self._interactives_for_portal(self.appinstance).filter(id=data.get("interactive_id")).first()
        if not interactive:
            return self._action_response({"ok": False, "error": _("interactive message not found")})

        shortcode = f"interactive+{interactive.id}"
        param_lines = self._interactive_param_lines(interactive, data)
        if param_lines:
            shortcode = f"{shortcode}+{'|'.join(param_lines)}"

        try:
            message = {
                "messaging_product": "whatsapp",
                "to": recipient_phone,
            }
            bitrix_user_id = data.get("bitrix_user_id")
            if bitrix_user_id:
                message["biz_opaque_callback_data"] = {"bitrix_user_id": str(bitrix_user_id)}
            message.update(parse_interactive_code(shortcode, phone=sender_phone))
        except Exception as exc:
            return self._action_response({"ok": False, "error": str(exc)})

        comment = [
            _("WABA interactive message sent"),
            f"{_('Sender')}: {sender_phone.phone}",
            f"{_('Recipient')}: +{recipient_phone}",
            f"{_('Interactive message')}: {interactive.name}",
        ]
        return self._queue_send(ctx, sender_phone, recipient_phone, message, comment, param_lines, shortcode)

    def _queue_send(self, ctx, sender_phone, recipient_phone, message, comment, param_lines, echo_text):
        """Send through Celery: the task adds the timeline comment with the message id and echoes the message to the
        number's open line when ChatFromSms is on; the page polls the job URL."""
        if param_lines:
            comment = [*comment, "параметры:", *param_lines]
        timeline = None
        if ctx["entity_id"] and ctx["entity_type"]:
            timeline = {"entity_id": ctx["entity_id"], "entity_type": ctx["entity_type"], "lines": comment}
        crm_echo = None
        if sender_phone.ChatFromSms and sender_phone.knot.line_id:
            crm_echo = {"client": recipient_phone, "text": echo_text, "manager_id": 0}
        job = knot_jobs.new()
        try:
            waba_tasks.send_phone_message.delay(
                sender_phone.id, message, crm_echo=crm_echo, job_key=job, timeline=timeline,
            )
        except Exception as exc:
            return self._action_response({"ok": False, "error": str(exc)})
        return self._action_response({"ok": True, "job": reverse("placement_job", args=[job])})

    @staticmethod
    def _short_param_value(value, limit=500):
        text = str(value or "").strip()
        if len(text) <= limit:
            return text
        return f"{text[:limit]}..."

    def _template_param_lines(self, template, data):
        lines = []
        for part in template.parts:
            index, label = part["index"], part["type"] or "COMPONENT"
            for name, _example in part["named"]:
                value = self._short_param_value(data.get(f"param__{index}__named__{name}"))
                if value:
                    lines.append(f"{label} {name}: {value}")
            for position in range(1, len(part["positional"]) + 1):
                value = self._short_param_value(data.get(f"param__{index}__pos__{position}"))
                if value:
                    lines.append(f"{label} param {position}: {value}")

            if part["type"] == "HEADER" and part["format"] in MEDIA_FORMATS:
                value = self._short_param_value(data.get(f"media__{index}"))
                if value:
                    lines.append(f"{label} media: {value}")

            if part["type"] == "HEADER" and part["format"] == "LOCATION":
                for field in ("latitude", "longitude", "name", "address"):
                    value = self._short_param_value(data.get(f"location__{index}__{field}"))
                    if value:
                        lines.append(f"{label} {field}: {value}")

            for button in part["buttons"]:
                if button["dynamic"]:
                    value = self._short_param_value(data.get(f"param__btn__{button['index']}__pos__1"))
                    if value:
                        lines.append(f"Button {button['index'] + 1} {button['type']} param 1: {value}")
        return lines

    def _interactive_param_lines(self, interactive, data):
        lines = []
        for variable in (interactive.payload or {}).get("variables") or []:
            name = str(variable.get("name", "")).strip()
            if not name:
                continue
            value = self._short_param_value(data.get(f"interactive_param__{name}"))
            if value:
                lines.append(f"{name}:{value}")
        return lines

    def _block_users_action(self, data, sender_phones, action):
        sender_phone = self._get_sender_phone(sender_phones, data.get("sender_phone_id"))
        method = self.BLOCK_ACTION_METHODS[action]
        result, status_code = self._block_users_api(sender_phone, method, data.get("phone"))
        return self._action_response({
            "ok": self._is_block_users_success(result, status_code, method),
            "result": result,
        })

    def _call_action(self, data, sender_phones, action):
        sender_phone = self._get_sender_phone(sender_phones, data.get("sender_phone_id"))
        if action == "call_permission_status":
            result, status_code = self._call_permission_api(sender_phone, data.get("phone"))
        else:
            result, status_code = self._start_voximplant_callback(self.appinstance, sender_phone, data.get("phone"))
        return self._action_response({
            "ok": 200 <= status_code < 300 and not (isinstance(result, dict) and result.get("error")),
            "result": result,
        })

    def _dispatch_action(self, request, data, ctx, sender_phones, action):
        if action == "send":
            return self._send_template_action(request, data, ctx, sender_phones)
        if action == "send_interactive":
            return self._send_interactive_action(data, ctx, sender_phones)
        if action in self.BLOCK_ACTION_METHODS:
            return self._block_users_action(data, sender_phones, action)
        if action in self.CALL_ACTIONS:
            return self._call_action(data, sender_phones, action)
        return self._action_response({"ok": False, "error": _("unknown action")})

    @staticmethod
    def _portal_app_url(appinstance, auth_id=None, portal_only=False):
        """Page of the application on the portal; its ID is looked up once per installation."""
        portal = appinstance.portal
        if not appinstance.portal_app_id:
            portal_app_id = None
            if auth_id and portal:
                try:
                    endpoint = f"{portal.protocol}://{portal.domain}/rest/app.info"
                    response = requests.post(endpoint, json={"auth": auth_id}, timeout=10)
                    if response.status_code == 200:
                        portal_app_id = (response.json().get("result") or {}).get("ID")
                except Exception:
                    portal_app_id = None
            if not portal_app_id:
                try:
                    portal_app_id = (call_method(appinstance, "app.info", {}).get("result") or {}).get("ID")
                except Exception:
                    portal_app_id = None
            try:
                appinstance.portal_app_id = int(portal_app_id)
            except (TypeError, ValueError):
                pass
            else:
                AppInstance.objects.filter(pk=appinstance.pk).update(portal_app_id=appinstance.portal_app_id)

        if appinstance.portal_app_id and portal:
            return f"{portal.protocol}://{portal.domain}/marketplace/app/{appinstance.portal_app_id}/"
        if portal_only:
            return ""
        return (appinstance.app.page_url if appinstance.app else "") or "/"

    def _render_widget(self, request, data, appinstance, sender_phones):
        placement_options = self._parse_placement_options(data.get("PLACEMENT_OPTIONS"))
        entity_id, entity_type_code = self._resolve_entity_context(data.get("PLACEMENT"), placement_options)
        app_url = self._portal_app_url(appinstance, data.get("AUTH_ID"))

        senders = list(sender_phones)
        if not senders:
            return render(request, "bitrix/placements/waba.html", {"no_sender_app_url": app_url})

        templates_by_waba = {}
        templates_data_by_phone = {}
        for sender in senders:
            if not sender.waba_id or not self._sends_messages(sender, appinstance):
                templates_data_by_phone[str(sender.id)] = []
                continue
            if sender.waba_id not in templates_by_waba:
                templates = self._templates_for_sender(sender)
                templates_by_waba[sender.waba_id] = waba_utils.serialize_templates_for_frontend(
                    templates,
                    stringify_ids=True,
                )
            templates_data_by_phone[str(sender.id)] = templates_by_waba[sender.waba_id]
        interactives_data = self._serialize_interactives(self._interactives_for_portal(appinstance))

        context = {
            "placement_token": placement_session.issue(
                request, "waba", appinstance, entity_id=entity_id, entity_type=entity_type_code,
            ),
            "blocks": self.BLOCKS,
            "sender_phones": [{"id": str(item.id), "label": item.phone or str(item.id)} for item in senders],
            "templates_data_by_phone": templates_data_by_phone,
            "interactives_data": interactives_data,
            "interactive_app_url": app_url,
            "initial_sender_phone_id": str(senders[0].id),
            "entity_id": entity_id or "",
            "entity_type_code": entity_type_code or "",
        }
        return render(request, "bitrix/placements/waba.html", context)
