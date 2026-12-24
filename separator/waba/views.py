import json
import redis
import logging
import ast
import secrets
from datetime import datetime, timedelta
from django.shortcuts import render, redirect, get_object_or_404

from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.db import transaction
from django.db.models import Q, OuterRef, Subquery, CharField
from django.core.paginator import Paginator
from django.urls import reverse
from django.conf import settings

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponseBadRequest
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.db.models.functions import Cast
from django_celery_beat.models import ClockedSchedule, PeriodicTask
from rest_framework.authtoken.models import Token

from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl
from separator.decorators import login_message_required, user_message


from .forms import InteractiveForm, PartnerAppForm
from .models import (
    MEDIA_FORMATS, App, Interactive, PartnerApp, Waba, Phone, Template, TemplateBroadcast, TemplateBroadcastRecipient,
    CtwaEvents,
)
from separator.users.models import SiteProfile
from separator.users.tasks import assign_site
from separator.knot import crm as knot_crm
from separator.knot import lines as knot_lines
from separator.knot import search as knot_search
from separator.knot.models import Knot
import separator.waba.utils as waba_utils
from separator.waba import broadcast_csv, softphone
import separator.waba.tasks as waba_tasks

from separator.voip.tasks import create_extension_task

logger = logging.getLogger(__name__)
redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)
WABA_OPEN_TOKEN_TTL = 300


def _meta_value(value):
    if value is None or value == "":
        return "—"
    return str(value)


def meta_rows(data, prefix=""):
    """Flatten a Meta Graph API response into (parameter, value) rows for a table."""
    rows = []
    for key, value in data.items():
        if key == "paging":
            continue
        name = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            rows += meta_rows(value, name) if value else [(name, "—")]
        elif isinstance(value, list) and any(isinstance(item, (dict, list)) for item in value):
            for index, item in enumerate(value):
                item_name = f"{name}[{index}]"
                if isinstance(item, dict):
                    rows += meta_rows(item, item_name)
                else:
                    rows.append((item_name, _meta_value(item)))
        elif isinstance(value, list):
            rows.append((name, ", ".join(str(item) for item in value) or "—"))
        else:
            rows.append((name, _meta_value(value)))
    return rows


def health_status_items(status_data):
    """One summary item per health_status entity that is LIMITED or BLOCKED for messaging or SIP calls."""
    fields = (("can_send_message", _("Messaging")), ("can_receive_call_sip", _("SIP calls")))
    items = []
    for entity in (status_data.get("health_status") or {}).get("entities") or []:
        problems = [
            (label, entity[field])
            for field, label in fields
            if entity.get(field) and entity[field] != "AVAILABLE"
        ]
        if not problems:
            continue
        lines = [
            " ".join(part for part in (error.get("error_description"), error.get("possible_solution")) if part)
            for error in entity.get("errors") or []
        ]
        lines += [str(info) for info in entity.get("additional_info") or []]
        items.append({
            "level": "danger" if any(status == "BLOCKED" for _label, status in problems) else "warning",
            "title": "{}: {}".format(
                entity.get("entity_type") or "",
                ", ".join(f"{label} {status}" for label, status in problems),
            ),
            "text": "\n".join(line for line in lines if line),
        })
    return items


def build_phone_status_summary(status_data, phone=None):
    summary = {
        "items": health_status_items(status_data),
        "can_register": False,
        "needs_verification": False,
        "needs_oba_application": False,
        "messaging_limit": status_data.get("whatsapp_business_manager_messaging_limit"),
        "ok": False,
    }
    name_status = status_data.get("name_status")
    if name_status and name_status not in {"APPROVED", "AVAILABLE_WITHOUT_REVIEW"}:
        summary["items"].append({
            "level": "warning",
            "title": _("Display name is not approved"),
            "text": _("Display name status: %(status)s") % {"status": name_status},
        })
    status = status_data.get("status")
    code_status = status_data.get("code_verification_status")
    is_official_business_account = status_data.get("is_official_business_account")

    if status and status != "CONNECTED":
        summary["items"].append({
            "level": "warning",
            "title": _("Phone is not registered"),
            "text": _("Current status: %(status)s") % {"status": status},
        })
        summary["can_register"] = True

    if status != "CONNECTED" and code_status and code_status != "VERIFIED" and getattr(phone, "type", None) != "app":
        summary["needs_verification"] = True
        summary["items"].append({
            "level": "warning",
            "title": _("Phone number is not verified"),
            "text": _("Verification status: %(status)s") % {"status": code_status},
        })

    show_oba_form = bool(getattr(getattr(getattr(phone, "waba", None), "app", None), "showObaForm", False))
    if is_official_business_account is False and show_oba_form and getattr(phone, "type", None) != "app":
        summary["needs_oba_application"] = True
        summary["items"].append({
            "level": "warning",
            "title": _("Official Business Account is not enabled"),
            "text": _("You can submit an application for Official Business Account status."),
        })

    if "routing_roles" in status_data:
        summary["items"] += build_routing_items(status_data["routing_roles"], phone)
    summary["ok"] = not any(item["level"] in {"danger", "warning"} for item in summary["items"])
    return summary


ROUTING_MESSAGE_ROLES = (
    ("ctwa", gettext_lazy("Click to WhatsApp ad replies")),
    ("marketing", gettext_lazy("Marketing message replies")),
    ("utility", gettext_lazy("Utility message replies")),
)


def build_routing_items(routing, phone):
    """Alerts for our Conversation Routing roles on the number: get_phone_routing_roles() or {"error": text}."""
    routing_path = _("In Meta Business Suite open WhatsApp accounts → this number → Conversation routing and select "
                     "our app for %(target)s.")
    if "error" in routing:
        return [{
            "level": "warning",
            "title": _("Conversation routing was not checked"),
            "text": str(routing["error"]),
        }]
    if not routing.get("enabled"):
        return [{
            "level": "info",
            "title": _("Conversation routing is not enabled"),
            "text": _("All messages and calls of this number reach us."),
        }]
    roles = set(routing.get("roles") or [])
    items = []
    if not roles:
        items.append({
            "level": "danger",
            "title": _("Messages and calls of this number do not reach us"),
            "text": routing_path % {"target": _("customer messages and for calls with customers")},
        })
    else:
        if "customer_service" not in roles:
            items.append({
                "level": "warning",
                "title": _("Customer messages go to another app"),
                "text": routing_path % {"target": '"Customer sends a message"'},
            })
        if getattr(phone, "calling", None) == "enabled" and "calls" not in roles:
            items.append({
                "level": "warning",
                "title": _("Calls go to another app"),
                "text": routing_path % {"target": '"Calls with customers"'},
            })
        missing = [str(label) for role, label in ROUTING_MESSAGE_ROLES if role not in roles]
        if missing:
            items.append({
                "level": "info",
                "title": _("These messages go to another app"),
                "text": "\n".join(missing),
            })
    if routing.get("is_standby"):
        items.append({
            "level": "info",
            "title": _("Standby"),
            "text": _("We receive copies of conversations handled by another app; replies to them are sent from "
                      "that app."),
        })
    return items


def phone_verification_session_key(phone):
    return f"waba_phone_verification_requested:{phone.id}"


def phone_verification_language(request):
    language = (getattr(request, "LANGUAGE_CODE", None) or settings.LANGUAGE_CODE or "en_US").replace("-", "_")
    if "_" not in language:
        language = {
            "en": "en_US",
            "ru": "ru_RU",
            "kk": "kk_KZ",
        }.get(language, "en_US")
    return language


def format_meta_user_error(error):
    text = str(error)
    marker = ": "
    if marker in text:
        try:
            data = ast.literal_eval(text.split(marker, 1)[1])
            meta_error = data.get("error", {})
            title = meta_error.get("error_user_title")
            message = meta_error.get("error_user_msg")
            if title and message:
                return f"{title}. {message}"
            return title or message or text
        except Exception:
            pass
    return text


def disconnect_bitrix(phone):
    """Calls of the number no longer go to Bitrix24: its SIP line leaves the portal's telephony."""
    route = softphone.crm_route("b24")
    if route:
        route.disconnect(phone)


def get_current_sip_server(request):
    domain = request.get_host().split(':')[0]
    app = App.objects.filter(sites__domain__iexact=domain).first()
    if not app or not app.sip_server:
        raise Exception(_("Server not connected"))
    return app.sip_server


def ensure_phone_extension(phone):
    if not phone.sip_extensions:
        ext = create_extension_task(phone.id)
        phone.sip_extensions = ext
        phone.save(update_fields=["sip_extensions"])

    if not phone.sip_extensions:
        raise Exception(_("SIP extension creation failed."))

    return phone.sip_extensions


CRM_ACCOUNT_ERRORS = {
    "b24": gettext_lazy("Select the Bitrix24 portal"),
    "amo": gettext_lazy("Select the amoCRM account"),
    "twenty": gettext_lazy("Select the Twenty workspace"),
}


def _crm_routes(user, phone):
    """Number page: the accounts of each CRM the calls of a number may go to."""
    routes = []
    for kind in Phone.CRM_DESTS:
        route = softphone.crm_route(kind)
        if route:
            routes.append({"kind": kind, "accounts": route.accounts(user, phone), "current": route.current(phone)})
    return routes


def _crm_account(request, phone, call_dest):
    """(route, account) chosen for the CRM of call_dest; account None keeps the number's current one.
    (None, None) on a bad choice."""
    route = softphone.crm_route(call_dest)
    if not route:
        return None, None
    value = request.POST.get(f"crm_account_{call_dest}") or ""
    if value and value == route.current(phone):
        return route, None
    account = route.account(request.user, value)
    return (route, account) if account else (None, None)


@login_required
def phone_details(request, phone_id):
    phone = Phone.objects.select_related(
        "owner",
        "knot__line__portal",
        "knot__line__connector",
        "waba__app__sip_server",
    ).filter(phone_id=phone_id).first()
    if not phone:
        raise Http404
    if not request.user.is_superuser and phone.owner_id != request.user.id:
        has_admin_access = bool(
            phone.owner_id and phone.availabletoB24admins and knot_lines.is_crm_admin(request.user, phone.knot)
        )

        if not has_admin_access:
            messages.error(request, _("This number is linked to another user."))
            return redirect("waba")
    phone_status_data = None
    phone_status_rows = []
    phone_status_error = ""
    phone_status_summary = None
    call_settings_data = None
    call_settings_rows = []
    call_settings_error = ""
    verification_session_key = phone_verification_session_key(phone)
    verification_code_requested = request.session.pop(verification_session_key, False)
    ctwa_query = request.GET.get("ctwa_q", "").strip()
    ctwa_status = request.GET.get("ctwa_status", "").strip()
    templates_qs = Template.objects.filter(waba=phone.waba)
    templates = list(templates_qs)
    for template in templates:
        template.bitrix_code = waba_utils.build_bitrix_template_code(template)


    latest_event_subquery = CtwaEvents.objects.filter(
        ctwa_id=OuterRef("pk")
    ).order_by("-date", "-id")
    ctwa_qs = phone.ctwas.annotate(
        id_text=Cast("id", output_field=CharField()),
        phone_text=Cast("phone", output_field=CharField()),
        source_id_text=Cast("source_id", output_field=CharField()),
        last_event=Subquery(latest_event_subquery.values("event")[:1]),
    ).order_by("-id")
    ctwa_status_options = [
        status
        for status in phone.ctwas.annotate(
            last_event=Subquery(latest_event_subquery.values("event")[:1]),
        ).order_by("last_event").values_list("last_event", flat=True).distinct()
        if status
    ]
    ctwa_has_empty_status = phone.ctwas.annotate(
        last_event=Subquery(latest_event_subquery.values("event")[:1]),
    ).filter(last_event__isnull=True).exists()
    if ctwa_query:
        ctwa_qs = ctwa_qs.filter(
            Q(id_text__icontains=ctwa_query)
            | Q(phone_text__icontains=ctwa_query)
            | Q(source_id_text__icontains=ctwa_query)
        )
    if ctwa_status == "__empty__":
        ctwa_qs = ctwa_qs.filter(last_event__isnull=True)
    elif ctwa_status:
        ctwa_qs = ctwa_qs.filter(last_event=ctwa_status)
    ctwa_page_obj = Paginator(ctwa_qs, 50).get_page(request.GET.get("ctwa_page"))
    active_tab = request.POST.get("tab") or request.GET.get("tab") or "crm"
    if active_tab not in {"crm", "templates", "ctwa", "calls", "status"}:
        active_tab = "crm"
    portals, instances, _lines = knot_lines.available(request, "waba")
    instances = list(instances)
    waba_lines = list(knot_lines.portal_lines(portals))
    for line in waba_lines:
        line.status_label = knot_lines.status_label(line)

    def redirect_to_phone_tab(tab_name):
        return redirect(f"{reverse('phone-details', kwargs={'phone_id': phone.phone_id})}?tab={tab_name}")

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'link_line':
            line_id = request.POST.get('line_id')
            allowed = {str(line.id) for line in waba_lines}
            allowed.update(f"create__{instance.id}" for instance in instances)
            if line_id not in allowed:
                messages.error(request, _("Select a line"))
            else:
                try:
                    knot_lines.relink(phone, line_id, request=request, portals=portals)
                    messages.success(request, _("Line connected"))
                except Exception as e:
                    messages.error(request, str(e))
            return redirect_to_phone_tab("crm")
        if action == 'unlink_line':
            if knot_lines.unlink(phone, request=request):
                messages.success(request, _("Line disconnected"))
            return redirect_to_phone_tab("crm")
        if action == 'send_message':
            template = request.POST.get('template')
            recipient_phones_raw = request.POST.get('recipient_phone')
            recipients = [p.strip() for p in recipient_phones_raw.strip().splitlines() if p.strip()]
            try:
                waba_tasks.send_message.delay(template, recipients, phone.id)
                messages.success(request, _('The mailing has been added to the queue.'))
                return redirect('waba')
            except Exception as e:
                messages.error(request, str(e))
                return redirect_to_phone_tab("templates")
        elif action == 'update_templates':
            delete_ids = set(request.POST.getlist('delete_templates'))
            if delete_ids:
                to_delete_ids = list(templates_qs.filter(id__in=delete_ids).values_list("id", flat=True))
                for template_id in to_delete_ids:
                    waba_tasks.delete_template.delay(template_id, request.user.id)
                if to_delete_ids:
                    messages.success(request, _("Template deletion queued: %(count)s") % {'count': len(to_delete_ids)})

            allowed_ids = set(request.POST.getlist('available_templates'))
            if delete_ids:
                allowed_ids -= delete_ids
            templates_qs.update(availableInB24=False)
            if allowed_ids:
                templates_qs.filter(id__in=allowed_ids).update(availableInB24=True)

            # Handle default template selection (only one per WABA)
            default_id = request.POST.get('default_template')
            templates_qs.update(default=False)
            if default_id and default_id not in delete_ids:
                templates_qs.filter(id=default_id).update(default=True)

            messages.success(request, _('Template availability updated.'))
            return redirect_to_phone_tab("templates")
        elif action == "sync_templates":
            if not phone.waba_id:
                messages.error(request, _("WABA account is not connected to this phone."))
            else:
                waba_utils.save_approved_templates.delay(phone.waba_id)
                messages.success(request, _("Template sync has been queued."))
            return redirect_to_phone_tab("templates")
        elif action == 'update_calling':
            call_dest = request.POST.get('call_dest')
            allowed_call_dest = {choice[0] for choice in Phone.CALL_DEST}
            if not request.user.is_superuser and SiteProfile.objects.filter(
                site__domain__iexact=request.get_host().split(':')[0],
                hide_pbx=True,
            ).exists():
                allowed_call_dest.discard("pbx")
            if call_dest not in allowed_call_dest:
                messages.error(request, _("Invalid call destination"))
                return redirect_to_phone_tab("calls")
            crm = account = None
            if call_dest in Phone.CRM_DESTS:
                crm, account = _crm_account(request, phone, call_dest)
                if not crm:
                    messages.error(request, CRM_ACCOUNT_ERRORS[call_dest])
                    return redirect_to_phone_tab("calls")

            try:
                previous_calling = {
                    "calling": phone.calling,
                    "call_dest": phone.call_dest,
                    "additional_codecs": phone.additional_codecs,
                    "sip_status": phone.sip_status,
                    "sip_hostname": phone.sip_hostname,
                    "sip_port": phone.sip_port,
                    "srtp_key_exchange_protocol": phone.srtp_key_exchange_protocol,
                }
                update_fields = {"calling", "call_dest", "additional_codecs"}
                phone.call_dest = call_dest
                phone.additional_codecs = request.POST.get("additional_codecs") == "on"

                if call_dest == "disabled":
                    phone.calling = "disabled"
                    phone.save(update_fields=list(update_fields))
                    waba_tasks.call_management.delay(phone.id)
                    disconnect_bitrix(phone)

                elif call_dest in Phone.SOFTPHONE_DESTS:
                    # Browser WebRTC accepts only DTLS-SRTP; SIP is not used.
                    phone.calling = "enabled"
                    phone.sip_status = "disabled"
                    phone.srtp_key_exchange_protocol = "DTLS"
                    phone.web_recording = request.POST.get("web_recording") == "on"
                    update_fields.update({"sip_status", "srtp_key_exchange_protocol", "web_recording"})
                    phone.save(update_fields=list(update_fields))
                    try:
                        waba_tasks.call_management(phone.id)
                    except Exception:
                        for field, value in previous_calling.items():
                            setattr(phone, field, value)
                        phone.save(update_fields=list(previous_calling.keys()))
                        raise
                    if account:
                        crm.connect(phone, account)
                    softphone.disconnect_other_crms(phone, call_dest)

                else:
                    phone.calling = "enabled"
                    phone.sip_status = "enabled"
                    # Our SIP server and SIP trunks take SDES; the softphone destinations leave DTLS behind.
                    phone.srtp_key_exchange_protocol = "SDES"
                    update_fields.update({"sip_status", "sip_hostname", "sip_port", "srtp_key_exchange_protocol"})

                    if call_dest == "pbx":
                        sip_hostname = request.POST.get('sip_hostname', '').strip()
                        sip_port = request.POST.get('sip_port')
                        if not sip_hostname or not sip_port:
                            messages.error(request, _("SIP Hostname and SIP Port are required"))
                            return redirect_to_phone_tab("calls")
                        phone.sip_hostname = sip_hostname
                        phone.sip_port = sip_port
                    else:
                        sip_server = phone.waba.app.sip_server if phone.waba and phone.waba.app else None
                        if not sip_server:
                            raise Exception(_("Server not connected"))
                        phone.sip_hostname = sip_server.domain
                        phone.sip_port = sip_server.sip_port

                    phone.save(update_fields=list(update_fields))
                    try:
                        waba_tasks.call_management(phone.id)
                    except Exception:
                        for field, value in previous_calling.items():
                            setattr(phone, field, value)
                        phone.save(update_fields=list(previous_calling.keys()))
                        raise

                    if call_dest == "pbx":
                        disconnect_bitrix(phone)
                    elif call_dest == "ext":
                        ensure_phone_extension(phone)
                        disconnect_bitrix(phone)
                    elif call_dest == "b24":
                        try:
                            ensure_phone_extension(phone)
                            crm.connect(phone, account)
                        except Exception:
                            # Meta already sends calls to our SIP server: put the number and Meta back.
                            for field, value in previous_calling.items():
                                setattr(phone, field, value)
                            phone.save(update_fields=list(previous_calling.keys()))
                            try:
                                waba_tasks.call_management(phone.id)
                            except Exception:
                                logger.exception("Phone %s: calling settings not restored in Meta", phone.pk)
                            raise
                        softphone.disconnect_other_crms(phone, call_dest)

                if call_dest == "disabled":
                    messages.info(request, _("Voice calls feature is disabled"))
                else:
                    messages.success(request, _("Call destination %(dest)s enabled") % {'dest': call_dest})
            except Exception as e:
                if call_dest == "b24":
                    user_message(request, "waba_calling_error", "error")
                messages.error(request, str(e))
            return redirect_to_phone_tab("calls")
        elif action == "update_bitrix":
            sms_service = request.POST.get("sms_service") == "on"
            skip_errors = request.POST.get("skip_errors") == "on"
            chat_from_sms = request.POST.get("ChatFromSms") == "on"
            read_receipts = request.POST.get("read_receipts") == "on"
            transcribe_model = request.POST.get("transcribe_model") or phone.transcribe_model
            valid_transcribe_models = {choice[0] for choice in Phone.TRANSCRIBE_MODEL_CHOICES}
            if transcribe_model not in valid_transcribe_models:
                transcribe_model = phone.transcribe_model
            available_in_b24 = request.POST.get("availableInB24") == "on"
            available_to_b24_admins = request.POST.get("availabletoB24admins") == "on"
            sms_service_changed = phone.sms_service != sms_service
            skip_errors_changed = phone.skip_errors != skip_errors
            chat_from_sms_changed = phone.ChatFromSms != chat_from_sms
            read_receipts_changed = phone.read_receipts != read_receipts
            transcribe_model_changed = phone.transcribe_model != transcribe_model
            available_in_b24_changed = phone.availableInB24 != available_in_b24
            available_to_b24_admins_changed = phone.availabletoB24admins != available_to_b24_admins

            if (
                sms_service_changed
                or skip_errors_changed
                or chat_from_sms_changed
                or read_receipts_changed
                or transcribe_model_changed
                or available_in_b24_changed
                or available_to_b24_admins_changed
            ):
                phone.sms_service = sms_service
                phone.skip_errors = skip_errors
                phone.ChatFromSms = chat_from_sms
                phone.read_receipts = read_receipts
                phone.transcribe_model = transcribe_model
                phone.availableInB24 = available_in_b24
                phone.availabletoB24admins = available_to_b24_admins
                update_fields = []
                if sms_service_changed:
                    update_fields.append("sms_service")
                if skip_errors_changed:
                    update_fields.append("skip_errors")
                if chat_from_sms_changed:
                    update_fields.append("ChatFromSms")
                if read_receipts_changed:
                    update_fields.append("read_receipts")
                if transcribe_model_changed:
                    update_fields.append("transcribe_model")
                if available_in_b24_changed:
                    update_fields.append("availableInB24")
                if available_to_b24_admins_changed:
                    update_fields.append("availabletoB24admins")
                phone.save(update_fields=update_fields)

                if sms_service_changed:
                    crm = knot_crm.target(phone.knot)
                    if not crm:
                        messages.warning(
                            request,
                            _("Bitrix portal is not connected for this phone, SMS provider sync was skipped."),
                        )
                    else:
                        transaction.on_commit(crm.register_sms_sender)

                messages.success(request, _("Bitrix settings updated."))
            else:
                messages.info(request, _("No Bitrix settings were changed."))
            return redirect_to_phone_tab("crm")
        elif action == "check_phone_status":
            if not phone.waba or not phone.waba.app:
                phone_status_error = _("App is not connected to this phone WABA account.")
            else:
                try:
                    phone_status_data = waba_utils.get_phone_status(phone)
                except Exception as e:
                    phone_status_data = {}
                    phone_status_error = str(e)
                try:
                    phone_status_data["routing_roles"] = waba_utils.get_phone_routing_roles(phone)
                except Exception as e:
                    phone_status_data["routing_roles"] = {"error": str(e)}
                phone_status_rows = meta_rows(phone_status_data)
                phone_status_summary = build_phone_status_summary(phone_status_data, phone=phone)
                if phone_status_error:
                    phone_status_summary["ok"] = False
                elif not phone_status_summary["needs_verification"]:
                    request.session.pop(verification_session_key, None)
                    verification_code_requested = False
        elif action == "check_call_settings":
            if not phone.waba or not phone.waba.app:
                call_settings_error = _("App is not connected to this phone WABA account.")
            else:
                try:
                    call_settings_data = waba_utils.get_phone_call_settings(phone)
                    call_settings_rows = meta_rows(call_settings_data)
                except Exception as e:
                    call_settings_error = str(e)
        elif action == "request_verification_code":
            if not phone.waba or not phone.waba.app:
                messages.error(request, _("App is not connected to this phone WABA account."))
            else:
                code_method = request.POST.get("code_method")
                if code_method not in {"SMS", "VOICE"}:
                    messages.error(request, _("Invalid verification method."))
                    return redirect_to_phone_tab("status")
                try:
                    waba_utils.call_api(
                        waba=phone.waba,
                        endpoint=f"{phone.phone_id}/request_code",
                        method="post",
                        payload={
                            "code_method": code_method,
                            "language": phone_verification_language(request),
                        },
                    )
                    request.session[verification_session_key] = True
                    messages.success(request, _("Verification code has been requested."))
                except Exception as e:
                    messages.error(request, format_meta_user_error(e))
            return redirect_to_phone_tab("status")
        elif action == "verify_phone_code":
            if not phone.waba or not phone.waba.app:
                messages.error(request, _("App is not connected to this phone WABA account."))
            else:
                code = (request.POST.get("verification_code") or "").strip()
                if not code:
                    messages.error(request, _("Enter verification code."))
                    request.session[verification_session_key] = True
                    return redirect_to_phone_tab("status")
                try:
                    verification_result = waba_utils.call_api(
                        waba=phone.waba,
                        endpoint=f"{phone.phone_id}/verify_code",
                        method="post",
                        payload={"code": code},
                    )
                except Exception as e:
                    request.session[verification_session_key] = True
                    messages.error(request, str(e))
                else:
                    request.session.pop(verification_session_key, None)
                    try:
                        registration_result = waba_tasks.register_phone(phone.id)
                    except Exception as e:
                        messages.success(request, str(verification_result))
                        messages.error(request, str(e))
                    else:
                        messages.success(request, str(verification_result))
                        messages.success(request, str(registration_result))
            return redirect_to_phone_tab("status")
        elif action == "register_phone":
            if not phone.waba or not phone.waba.app:
                messages.error(request, _("App is not connected to this phone WABA account."))
            else:
                try:
                    result = waba_tasks.register_phone(phone.id)
                    messages.success(request, str(result))
                except Exception as e:
                    messages.error(request, str(e))
            return redirect_to_phone_tab("status")
        elif action == "submit_oba_application":
            if not phone.waba or not phone.waba.app:
                messages.error(request, _("App is not connected to this phone WABA account."))
            elif not phone.waba.app.showObaForm:
                messages.error(request, _("Official Business Account application is not available."))
            elif phone.type == "app":
                messages.error(request, _("Official Business Account application is not available for WhatsApp Business App numbers."))
            else:
                business_website_url = (request.POST.get("business_website_url") or "").strip()
                primary_country_of_operation = (request.POST.get("primary_country_of_operation") or "").strip()
                if not business_website_url or not primary_country_of_operation:
                    messages.error(request, _("Business website URL and primary country of operation are required."))
                    return redirect_to_phone_tab("status")

                payload = {
                    "business_website_url": business_website_url,
                    "primary_country_of_operation": primary_country_of_operation,
                }
                for field in (
                    "primary_language",
                    "parent_business_or_brand",
                    "additional_supporting_information",
                ):
                    value = (request.POST.get(field) or "").strip()
                    if value:
                        payload[field] = value

                supporting_links = [
                    link.strip()
                    for link in (request.POST.get("supporting_links") or "").replace(",", "\n").splitlines()
                    if link.strip()
                ]
                if supporting_links:
                    if len(supporting_links) < 5 or len(supporting_links) > 10:
                        messages.error(request, _("Supporting links must contain from 5 to 10 URLs."))
                        return redirect_to_phone_tab("status")
                    payload["supporting_links"] = supporting_links

                try:
                    response = waba_utils.call_api(
                        waba=phone.waba,
                        endpoint=f"{phone.phone_id}/official_business_account",
                        method="post",
                        payload=payload,
                    )
                    message = response.get("message") or _("Official Business Account application has been submitted.")
                    messages.success(request, message)
                except Exception as e:
                    messages.error(request, format_meta_user_error(e))
            return redirect_to_phone_tab("status")
    
    if not request.user.is_superuser and phone.knot.date_end and timezone.now() > phone.knot.date_end:
        messages.error(request, _('The tariff has expired ') + str(phone.knot.date_end))
        return redirect("waba")
    return render(request, 'waba/phone.html', {
        'crm_routes': _crm_routes(request.user, phone),
        'phone': phone,
        'templates': templates,
        'phone_status_data': phone_status_data,
        'phone_status_rows': phone_status_rows,
        'phone_status_error': phone_status_error,
        'phone_status_summary': phone_status_summary,
        'call_settings_data': call_settings_data,
        'call_settings_rows': call_settings_rows,
        'call_settings_error': call_settings_error,
        'verification_code_requested': verification_code_requested,
        'ctwa_page_obj': ctwa_page_obj,
        'ctwa_q': ctwa_query,
        'ctwa_status': ctwa_status,
        'ctwa_status_options': ctwa_status_options,
        'ctwa_has_empty_status': ctwa_has_empty_status,
        'transcribe_model_choices': Phone.TRANSCRIBE_MODEL_CHOICES,
        'waba_lines': waba_lines,
        'instances': instances,
        'active_tab': active_tab,
    })


# A double click sends the broadcast form twice within this many seconds.
DOUBLE_SUBMIT_SECONDS = 10


def _same_broadcast_just_created(owner, phone, template, text, scheduled_at, recipients):
    """The user created a broadcast with the same template, text, time and recipients seconds ago."""
    candidates = TemplateBroadcast.objects.filter(
        owner=owner, phone=phone, template=template, text=text, scheduled_at=scheduled_at,
        recipients_count=len(recipients),
        created_at__gte=timezone.now() - timedelta(seconds=DOUBLE_SUBMIT_SECONDS),
    ).exclude(status="cancelled")
    wanted = set(recipients)
    return any(set(item.recipients.values_list("recipient_phone", flat=True)) == wanted for item in candidates)


def _broadcast_limit_error(limit, used, count):
    """Error text when a free broadcast of count messages does not fit into the limit, else None."""
    if not limit or used + count <= limit:
        return None
    return _(
        "Free broadcast limit for this month: %(left)s of %(limit)s messages left. Renew the CRM tariff to send more."
    ) % {"left": max(limit - used, 0), "limit": limit}


def _broadcast_note(phone, quota):
    if not phone.knot.is_expired():
        if phone.knot.date_end:
            return _("no limit: CRM tariff paid until %(date)s") % {
                "date": timezone.localtime(phone.knot.date_end).strftime("%Y-%m-%d")
            }
        return _("no limit")
    limit, used = quota
    if not limit:
        return _("free: unlimited")
    return _("free: %(left)s of %(limit)s messages left this month") % {"left": max(limit - used, 0), "limit": limit}


@login_required
def broadcast_page(request):
    phones = list(Phone.objects.filter(owner=request.user).select_related("waba", "knot").order_by("phone", "id"))
    templates_by_waba = {}
    for template in Template.objects.filter(waba_id__in={phone.waba_id for phone in phones if phone.waba_id}):
        templates_by_waba.setdefault(template.waba_id, []).append(template)
    templates_by_phone = {phone.id: templates_by_waba.get(phone.waba_id, []) for phone in phones}
    templates_data_by_phone = {}
    for phone_id, templates in templates_by_phone.items():
        data = waba_utils.serialize_templates_for_frontend(templates)
        for template, item in zip(templates, data):
            item["csv_columns"] = [column for column, _form_key in broadcast_csv.csv_columns(template)]
        templates_data_by_phone[phone_id] = data

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'send_message':
            phone_id = request.POST.get('phone_id')
            template_id = request.POST.get('template')
            recipients_file = request.FILES.get('recipients_csv')
            try:
                phone = next((item for item in phones if str(item.id) == str(phone_id)), None)
                if not phone:
                    messages.error(request, _("Phone not found"))
                    return redirect('broadcast-page')
                template_obj = next(
                    (item for item in templates_by_phone[phone.id] if str(item.id) == str(template_id)), None
                )
                if not template_obj:
                    messages.error(request, _("Template not found"))
                    return redirect('broadcast-page')

                # A file gives the recipients and the text variables of each; the phone list field is then ignored.
                csv_rows, skipped = None, []
                if recipients_file:
                    try:
                        parsed = broadcast_csv.parse_recipients_csv(recipients_file, template_obj)
                    except ValueError as exc:
                        messages.error(request, str(exc))
                        return redirect('broadcast-page')
                    csv_rows, skipped = parsed.rows, parsed.skipped
                    recipients = [number for number, _values in csv_rows]
                else:
                    recipient_phones_raw = request.POST.get('recipient_phone') or ""
                    # Duplicates are dropped: one message per recipient, and they do not use up the free limit.
                    recipients = list(dict.fromkeys(p.strip() for p in recipient_phones_raw.splitlines() if p.strip()))
                    if not recipients:
                        messages.error(request, _("Please provide at least one recipient phone number."))
                        return redirect('broadcast-page')

                # Paid knot: no limit. Unpaid knot: free within the limit; checked before media goes to Meta.
                if phone.knot.is_expired():
                    limit, used = waba_utils.broadcast_quota([phone], request.user.site_id)[phone.id]
                    error = _broadcast_limit_error(limit, used, len(recipients))
                    if error:
                        messages.error(request, error)
                        return redirect('broadcast-page')

                for part in template_obj.parts:
                    if part["type"] == "HEADER" and part["format"] in MEDIA_FORMATS:
                        media_key = f"media__{part['index']}"
                        if request.POST.get(media_key):
                            raise ValueError("Upload a media file instead of a URL")
                        media_file = request.FILES.get(media_key)
                        if not media_file or not media_file.size:
                            raise ValueError("Upload a media file for this template")

                recipient_components = {}
                if csv_rows is None:
                    components_payload = waba_utils.build_template_components_payload(
                        template_obj, request.POST, request.FILES, phone, check_tariff=False
                    )
                else:
                    # The media goes to Meta once; every recipient gets its id with their own text variables.
                    components_payload = None
                    header_media = waba_utils.upload_header_media(
                        template_obj, request.POST, request.FILES, phone, check_tariff=False
                    )
                    form_data = request.POST.dict()
                    for number, values in csv_rows:
                        recipient_components[number] = waba_utils.build_template_components_payload(
                            template_obj, {**form_data, **values}, {}, phone,
                            check_tariff=False, header_media=header_media,
                        )

                schedule_raw = (request.POST.get("schedule_at") or "").strip()
                schedule_date = (request.POST.get("schedule_date") or "").strip()
                schedule_time = (request.POST.get("schedule_time") or "").strip()
                scheduled_at = None
                if schedule_raw:
                    try:
                        scheduled_at = datetime.fromisoformat(schedule_raw)
                        if timezone.is_naive(scheduled_at):
                            scheduled_at = timezone.make_aware(scheduled_at, timezone.get_current_timezone())
                    except Exception:
                        messages.error(request, _("Invalid schedule time"))
                        return redirect('broadcast-page')
                elif schedule_date:
                    try:
                        time_part = schedule_time or "00:00"
                        scheduled_at = datetime.fromisoformat(f"{schedule_date}T{time_part}")
                        if timezone.is_naive(scheduled_at):
                            scheduled_at = timezone.make_aware(scheduled_at, timezone.get_current_timezone())
                    except Exception:
                        messages.error(request, _("Invalid schedule time"))
                        return redirect('broadcast-page')

                broadcast_name = timezone.now().strftime("%Y-%m-%d %H:%M:%S")
                broadcast_text = waba_utils.build_broadcast_text(template_obj, request.POST)
                with transaction.atomic():
                    # The knot row lock serializes broadcasts of one number: together they cannot exceed the limit.
                    knot = Knot.objects.select_for_update().get(pk=phone.knot.pk)
                    free = knot.is_expired()
                    if free:
                        phone.knot = knot
                        limit, used = waba_utils.broadcast_quota([phone], request.user.site_id)[phone.id]
                        error = _broadcast_limit_error(limit, used, len(recipients))
                        if error:
                            messages.error(request, error)
                            return redirect('broadcast-page')
                    # The knot lock also makes a repeated submit wait for the first one and then see it.
                    if _same_broadcast_just_created(request.user, phone, template_obj, broadcast_text,
                                                    scheduled_at, recipients):
                        messages.warning(request, _(
                            "The same broadcast was created a few seconds ago; the repeated form was ignored."
                        ))
                        return redirect('broadcast-page')
                    broadcast = TemplateBroadcast.objects.create(
                        template=template_obj,
                        phone=phone,
                        owner=request.user,
                        name=broadcast_name,
                        text=broadcast_text,
                        recipients_count=len(recipients),
                        status="pending",
                        scheduled_at=scheduled_at,
                        free=free,
                    )
                    TemplateBroadcastRecipient.objects.bulk_create([
                        TemplateBroadcastRecipient(
                            broadcast=broadcast,
                            recipient_phone=recipient,
                            status="pending",
                            components=recipient_components.get(recipient),
                        )
                        for recipient in recipients
                    ])
                    if scheduled_at and scheduled_at > timezone.now():
                        clocked_schedule = ClockedSchedule.objects.create(
                            clocked_time=scheduled_at,
                        )
                        periodic_task = PeriodicTask.objects.create(
                            name=f"waba-broadcast-{broadcast.id}",
                            task=waba_tasks.send_message.name,
                            clocked=clocked_schedule,
                            one_off=True,
                            args=json.dumps([template_obj.id, recipients, phone.id]),
                            kwargs=json.dumps({
                                "components": components_payload,
                                "broadcast_id": broadcast.id,
                            }),
                        )
                        broadcast.scheduled_task_id = str(periodic_task.id)
                        broadcast.save(update_fields=["scheduled_task_id"])
                        messages.success(request, _('The mailing has been scheduled.'))
                    else:
                        transaction.on_commit(lambda: waba_tasks.send_message.delay(
                            template_obj.id,
                            recipients,
                            phone.id,
                            components=components_payload,
                            broadcast_id=broadcast.id,
                        ))
                        messages.success(request, _('The mailing has been added to the queue.'))
                if skipped:
                    messages.warning(request, broadcast_csv.skipped_report(skipped))
                return redirect('broadcast-page')
            except Exception as e:
                messages.error(request, str(e))
                return redirect('broadcast-page')

    free_phones = [phone for phone in phones if phone.knot.is_expired()]
    quota = waba_utils.broadcast_quota(free_phones, request.user.site_id)
    for phone in phones:
        phone.broadcast_note = _broadcast_note(phone, quota.get(phone.id))

    broadcasts_qs = TemplateBroadcast.objects.filter(owner=request.user).order_by("-created_at")
    b_from = request.GET.get("broadcast_from")
    b_to = request.GET.get("broadcast_to")
    if b_from:
        broadcasts_qs = broadcasts_qs.filter(created_at__date__gte=b_from)
    if b_to:
        broadcasts_qs = broadcasts_qs.filter(created_at__date__lte=b_to)
    from django.core.paginator import Paginator
    paginator = Paginator(broadcasts_qs, 20)
    b_page = request.GET.get("broadcast_page")
    broadcasts_page = paginator.get_page(b_page)

    return render(request, 'waba/broadcast.html', {
        'phones': phones,
        'templates_data_by_phone': templates_data_by_phone,
        'broadcasts': broadcasts_page,
        'broadcast_from': b_from or "",
        'broadcast_to': b_to or "",
    })


@login_required
def broadcast_details(request, broadcast_id):
    broadcast = get_object_or_404(
        TemplateBroadcast, id=broadcast_id, owner=request.user
    )
    phone = broadcast.phone

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "cancel_broadcast":
            if broadcast.status == "pending":
                if broadcast.scheduled_task_id:
                    PeriodicTask.objects.filter(
                        id=broadcast.scheduled_task_id,
                    ).update(enabled=False)
                broadcast.status = "cancelled"
                broadcast.save(update_fields=["status"])
                TemplateBroadcastRecipient.objects.filter(
                    broadcast=broadcast,
                    status="pending",
                ).update(status="cancelled")
                messages.success(request, _('Broadcast has been cancelled.'))
            return redirect("broadcast-details", broadcast_id=broadcast.id)

    status_options = list(
        broadcast.recipients.order_by("status").values_list("status", flat=True).distinct()
    )
    qs = broadcast.recipients.all().order_by("id")
    status = request.GET.get("status")
    query = request.GET.get("q")
    if status:
        qs = qs.filter(status=status)
    if query:
        qs = qs.filter(
            Q(recipient_phone__icontains=query) | Q(wamid__icontains=query)
        )

    from django.core.paginator import Paginator
    paginator = Paginator(qs, 50)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    return render(request, "waba/broadcast_detail.html", {
        "phone": phone,
        "broadcast": broadcast,
        "page_obj": page_obj,
        "status_options": status_options,
        "status": status or "",
        "q": query or "",
    })


@login_required
def interactive_messages(request):
    portals, _instances, _lines = knot_lines.available(request, "waba")
    selected_portal_id = request.GET.get("filter_portal_id", "all")
    selected_portal = None
    if selected_portal_id and selected_portal_id != "all":
        selected_portal = portals.filter(id=selected_portal_id).first()
        if not selected_portal:
            selected_portal_id = "all"

    messages_qs = Interactive.objects.filter(Q(portal__in=portals) | Q(**{"global": True})).select_related("portal")
    if selected_portal:
        messages_qs = messages_qs.filter(Q(portal=selected_portal) | Q(**{"global": True}))
    messages_qs = messages_qs.order_by("name")
    for item in messages_qs:
        item.interactive_shortcode = build_interactive_shortcode(item)

    return render(request, "waba/interactive_list.html", {
        "interactive_messages": messages_qs,
        "portals": portals,
        "selected_portal_id": selected_portal_id,
    })


def build_interactive_shortcode(item):
    shortcode = f"interactive+{item.id}"
    variables = (item.payload or {}).get("variables") or []
    params = []
    for variable in variables:
        name = str(variable.get("name", "")).strip()
        if not name:
            continue
        example = str(variable.get("example", "")).strip() or "-"
        params.append(f"{name}:{example}")
    if params:
        shortcode = f"{shortcode}+{'|'.join(params)}"
    return shortcode


@login_required
def interactive_message_create(request):
    portals, _instances, _lines = knot_lines.available(request, "waba")
    form = InteractiveForm(request.POST or None, portals=portals)
    if request.method == "POST" and form.is_valid():
        item = form.save(commit=False)
        item.owner = request.user
        item.save()
        messages.success(request, _("Interactive message saved."))
        return redirect("waba-interactive")
    return render(request, "waba/interactive_form.html", {
        "form": form,
        "interactive_message": None,
        "interactive_shortcode": "",
    })


@login_required
def interactive_message_edit(request, message_id):
    portals, _instances, _lines = knot_lines.available(request, "waba")
    item = get_object_or_404(Interactive.objects.filter(portal__in=portals).filter(**{"global": False}), id=message_id)
    form = InteractiveForm(request.POST or None, instance=item, portals=portals)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, _("Interactive message saved."))
        return redirect("waba-interactive")
    return render(request, "waba/interactive_form.html", {
        "form": form,
        "interactive_message": item,
        "interactive_shortcode": build_interactive_shortcode(item),
    })


@login_required
def interactive_message_delete(request, message_id):
    portals, _instances, _lines = knot_lines.available(request, "waba")
    item = get_object_or_404(Interactive.objects.filter(portal__in=portals).filter(**{"global": False}), id=message_id)
    if request.method == "POST":
        item.delete()
        messages.success(request, _("Interactive message deleted."))
    return redirect("waba-interactive")


@login_required
def waba_account_details(request, waba_id):
    waba = Waba.objects.select_related("app").prefetch_related("phones").filter(waba_id=waba_id).first()
    if not waba:
        raise Http404
    if not request.user.is_superuser and waba.owner_id != request.user.id:
        messages.error(request, _("This waba is linked to another user"))
        return redirect("waba")

    if request.user.is_superuser:
        phones = waba.phones.all().order_by("phone", "id")
    else:
        phones = waba.phones.filter(owner=request.user).order_by("phone", "id")
    status_data = None
    status_rows = []
    status_summary = None
    status_error = ""

    if request.method == "POST" and request.POST.get("action") == "check_status":
        if not waba.app:
            status_error = _("App is not connected to this WABA account.")
        else:
            try:
                status_data = waba_utils.get_waba_status(waba)
                status_rows = meta_rows(status_data)
                items = health_status_items(status_data)
                status_summary = {"items": items, "ok": not items}
            except Exception as e:
                status_error = str(e)

    return render(request, "waba/account.html", {
        "waba": waba,
        "phones": phones,
        "status_data": status_data,
        "status_rows": status_rows,
        "status_summary": status_summary,
        "status_error": status_error,
    })


@login_message_required(code="waba")
def waba_view(request):
    portals, instances, _lines = knot_lines.available(request, "waba")
    if not instances.exists():
        user_message(request, "waba_install")

    phones = (
        Phone.objects.filter(Q(knot__line__portal__in=portals) | Q(owner=request.user))
        .select_related("sip_extensions", "knot", "knot__line")
        .order_by("phone", "id")
    )
    page_obj, q, free = knot_search.channel_page(request, phones, ("phone", "phone_id", "waba__waba_id"))

    domain = request.get_host().split(':')[0]
    waba_app = App.objects.filter(sites__domain__iexact=domain).first()
    waba_open_url = ""
    if waba_app and waba_app.auth_flow == App.AuthFlow.POPUP:
        token = secrets.token_urlsafe(32)
        redis_client.setex(f"waba_open_token:{token}", WABA_OPEN_TOKEN_TTL, request.user.id)
        waba_open_url = f"{reverse('waba-open')}?{urlencode({'token': token})}"
    return render(request, "waba/list.html", {
        "page_obj": page_obj,
        "q": q,
        "free": free,
        "waba_auth_flow": waba_app.auth_flow if waba_app else "",
        "waba_open_url": waba_open_url,
    })


def waba_open(request):
    token = request.GET.get("token")
    user_id = redis_client.get(f"waba_open_token:{token}") if token else None
    if not user_id:
        return redirect(f"{settings.LOGIN_URL}?next={reverse('waba')}")

    redis_client.delete(f"waba_open_token:{token}")
    user = get_user_model().objects.filter(id=int(user_id)).first()
    if not user:
        return redirect(f"{settings.LOGIN_URL}?next={reverse('waba')}")

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    assign_site(request, user)
    return redirect("waba")


def build_redirect_with_params(url, params):
    parsed = urlparse(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({key: value for key, value in params.items() if value is not None})
    return urlunparse(parsed._replace(query=urlencode(query)))


@login_required
def partner_apps(request):
    if not request.user.integrator:
        messages.error(request, _("Only integrators can manage partner applications."))
        return redirect("waba")

    token = Token.objects.get_or_create(user=request.user)[0]

    if request.method == "POST" and request.POST.get("action") == "reset_token":
        Token.objects.filter(user=request.user).delete()
        Token.objects.create(user=request.user)
        messages.success(request, _("API token has been reset."))
        return redirect("waba-partner")

    if request.method == "POST" and request.POST.get("action") == "create_partner_app":
        form = PartnerAppForm(request.POST)
        if form.is_valid():
            domain = request.get_host().split(':')[0]
            app = App.objects.filter(sites__domain__iexact=domain).first()
            if not app:
                messages.error(request, f"App not found for domain {domain}")
            else:
                partner_app = form.save(commit=False)
                partner_app.owner = request.user
                partner_app.app = app
                partner_app.save()
                messages.success(request, _("Partner application has been created."))
                return redirect("waba-partner")
    else:
        form = PartnerAppForm(initial={"active": True})

    apps = PartnerApp.objects.filter(owner=request.user).select_related("app").order_by("-created_at")
    return render(request, "waba/partner.html", {
        "form": form,
        "partner_apps": apps,
        "token": token.key,
    })


@login_required
def partner_app_edit(request, partner_app_id):
    if not request.user.integrator:
        messages.error(request, _("Only integrators can manage partner applications."))
        return redirect("waba")

    partner_app = get_object_or_404(PartnerApp, id=partner_app_id, owner=request.user)
    if request.method == "POST":
        if request.POST.get("action") == "delete":
            partner_app.delete()
            messages.success(request, _("Partner application has been deleted."))
            return redirect("waba-partner")
        else:
            form = PartnerAppForm(request.POST, instance=partner_app)
            if form.is_valid():
                form.save()
                messages.success(request, _("Partner application has been updated."))
                return redirect("waba-partner")
    else:
        form = PartnerAppForm(instance=partner_app)

    return render(request, "waba/partner_edit.html", {
        "form": form,
        "partner_app": partner_app,
    })


# https://developers.facebook.com/docs/facebook-login/guides/advanced/manual-flow/
def facebook_callback(request):
    if request.method == 'GET':
        error = request.GET.get('error')
        if error:
            params = request.GET.copy()
            params.pop('state', None)
            result = dict(params)
            json_result = json.dumps(result)
            messages.error(request, json_result)
            return redirect('waba')
        
        code = request.GET.get('code')
        request_id = request.GET.get('state')
        if not code:
            messages.error(request, "Authorization code is missing")
            return redirect('waba')
        if not request_id:
            messages.error(request, "Request ID is missing")
            return redirect('waba')
        existing = redis_client.json().get(request_id)
        if not existing:
            messages.error(request, "Request data is missing")
            return redirect('waba')
        app_id = existing.get('app')
        app = App.objects.filter(client_id=app_id).first()
        if not app:
            messages.error(request, "App not found")
            return redirect('waba')

        state_lock_key = f"{request_id}:used"
        if not redis_client.set(state_lock_key, "1", nx=True, ex=7200):
            messages.error(request, "Request has already been used")
            return redirect('waba')

        partner_app_id = existing.get("partner_app_id")
        redis_client.json().set(request_id, '$.code', code)
        if partner_app_id:
            partner_app = PartnerApp.objects.filter(id=partner_app_id, active=True).first()
            if not partner_app:
                messages.error(request, "Partner app not found")
                return redirect('waba')
            try:
                _current_data, _app, access_token, wabas = waba_tasks.exchange_embedded_signup_code(request_id, app_id)
            except Exception as e:
                return redirect(build_redirect_with_params(partner_app.redirect_url, {"error": str(e)}))
            if not wabas:
                return redirect(build_redirect_with_params(partner_app.redirect_url, {"error": "waba_not_found"}))

            waba_id = wabas[0]
            redis_client.json().set(request_id, '$.access_token', access_token)
            redis_client.json().set(request_id, '$.wabas', wabas)
            waba_tasks.add_partner_waba_phone.delay(request_id, app_id)
            return redirect(build_redirect_with_params(partner_app.redirect_url, {"waba_id": waba_id}))

        waba_tasks.add_waba_phone.delay(request_id, app_id)
        messages.success(request, _('The number has been successfully added. It will appear here in a few minutes.'))
        return redirect('waba')
    
    else:
        return HttpResponseBadRequest("Invalid request method")
