import re
import os
import ast
import json
import hmac
import uuid
import redis
import logging
import hashlib
import ipaddress
import requests
import mimetypes
import socket
from urllib.parse import urljoin, urlparse, urlencode
from datetime import datetime

from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django.conf import settings
from django.http import Http404
from celery import shared_task

from separator.knot import crm as knot_crm
from separator.knot import media as knot_media
from separator.waba import login as waba_login

from separator.waba.retry import RETRY_KWARGS, TRANSIENT_ERRORS

from .models import (
    App,
    Phone,
    Waba,
    Template,
    Event,
    Error,
    Ctwa,
    MEDIA_FORMATS,
    TemplateBroadcastRecipient,
    TemplateBroadcast,
)

API_URL = settings.FACEBOOK_API_URL

logger = logging.getLogger("django")
# Add timeouts to prevent hanging if Redis is unavailable
redis_client = redis.StrictRedis.from_url(settings.REDIS_URL, socket_timeout=2, socket_connect_timeout=2)
TEMPLATE_MEDIA_MAX_BYTES = 25 * 1024 * 1024


class WabaNonRetryableError(Exception):
    pass


class MediaTooLargeError(ValueError):
    pass


def read_limited_media(chunks):
    content = bytearray()
    for chunk in chunks:
        if len(content) + len(chunk) > TEMPLATE_MEDIA_MAX_BYTES:
            raise MediaTooLargeError("Media file exceeds 25MB limit")
        content.extend(chunk)
    return bytes(content)


def validate_media_url(url, public_only=False):
    """public_only: https and public addresses only. The certificate then also stops a name that changes its address
    after this check: an internal service has none for it."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Media URL must be http/https")
    if public_only and parsed.scheme != "https":
        raise ValueError("Media URL must be https")

    hostname = parsed.hostname.rstrip(".").lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise ValueError("Localhost media URLs are not allowed")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    for address in socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[4][0].split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_unspecified:
            raise ValueError("Localhost media URLs are not allowed")
        if public_only and (not ip.is_global or ip.is_multicast):
            raise ValueError("Media URL must have a public address")


def request_media_url(url, *, method="GET", timeout=20, public_only=False):
    for _attempt in range(6):
        validate_media_url(url, public_only)
        response = requests.request(
            method, url, timeout=timeout, stream=True, allow_redirects=False,
        )
        if not response.is_redirect:
            return response
        location = response.headers.get("Location")
        response.close()
        url = urljoin(url, location)
    raise ValueError("Too many media redirects")


def extract_error_data(data):
    if not isinstance(data, dict):
        return {}

    if isinstance(data.get("error"), dict):
        return data["error"]

    errors = data.get("errors") or []
    if errors and isinstance(errors[0], dict):
        return errors[0]

    message = data.get("message")
    candidates = []
    if isinstance(message, dict):
        candidates.append(message)
    elif isinstance(message, str):
        candidates.append(message)
        if ": " in message:
            candidates.append(message.split(": ", 1)[1])

    for candidate in candidates:
        if isinstance(candidate, dict):
            if isinstance(candidate.get("error"), dict):
                return candidate["error"]
            return candidate

        for parser in (ast.literal_eval, json.loads):
            try:
                parsed = parser(candidate)
            except Exception:
                continue
            if isinstance(parsed, dict):
                if isinstance(parsed.get("error"), dict):
                    return parsed["error"]
                return parsed

    return {}


def save_error_data(error_data):
    code = error_data.get("code")
    if code is None:
        return None

    fb_message = error_data.get("message") or error_data.get("title") or ""
    fb_details = (error_data.get("error_data") or {}).get("details", "")
    error_obj, _ = Error.objects.get_or_create(
        code=code,
        subcode=error_data.get("error_subcode"),
        defaults={
            "type": error_data.get("type"),
            "message": fb_message,
            "details": fb_details,
        },
    )

    update_fields = []
    if error_data.get("type") and error_obj.type != error_data.get("type"):
        error_obj.type = error_data.get("type")
        update_fields.append("type")
    if fb_message and not error_obj.message:
        error_obj.message = fb_message
        update_fields.append("message")
    if fb_details and not error_obj.details:
        error_obj.details = fb_details
        update_fields.append("details")
    if update_fields:
        error_obj.save(update_fields=update_fields)

    return error_obj


def is_retry_enabled_for_error(data):
    error_data = extract_error_data(data)
    if not error_data:
        return True

    try:
        error_obj = save_error_data(error_data)
    except Exception:
        return True

    return True if error_obj is None else error_obj.retry


def build_embedded_signup_link(request, user, partner_app=None):
    app, request_id, domain, extras = create_embedded_signup_request(request, user, partner_app=partner_app)
    params = {
        'client_id': app.client_id,
        'config_id': app.config_id,
        'response_type': 'code',
        'override_default_response_type': 'true',
        'redirect_uri': f'https://{domain}/waba/callback/',
        'state': request_id,
        'extras': json.dumps(extras)
    }
    return f'https://www.facebook.com/v{app.api_version}.0/dialog/oauth?{urlencode(params)}'


def build_hosted_embedded_signup_link(app):
    params = {
        "app_id": app.client_id,
        "config_id": app.config_id,
    }
    if app.business_app_onboarding:
        params["extras"] = json.dumps({
            "version": app.es_version,
            "sessionInfoVersion": app.session_info_version,
            "featureType": "whatsapp_business_app_onboarding",
        })
    return f"https://business.facebook.com/messaging/whatsapp/onboard/?{urlencode(params)}"


def build_popup_embedded_signup_config(request, user, partner_app=None):
    app, request_id, _domain, extras = create_embedded_signup_request(request, user, partner_app=partner_app)
    return {
        "request_id": request_id,
        "app_id": app.client_id,
        "config_id": app.config_id,
        "api_version": f"v{app.api_version}.0",
        "extras": extras,
    }


def create_embedded_signup_request(request, user, partner_app=None):
    user_id = user.id
    request_id = str(uuid.uuid4())

    if not user_id or not request_id:
        raise ValueError("Invalid signup request")

    domain = request.get_host().split(':')[0]
    app = partner_app.app if partner_app else App.objects.filter(sites__domain__iexact=domain).first()
    if not app:
        raise App.DoesNotExist

    request_data = {'user': user_id, "app": app.client_id, "host": domain}
    if partner_app:
        request_data["partner_app_id"] = str(partner_app.id)
    redis_client.json().set(request_id, "$", request_data)
    redis_client.expire(request_id, 7200)
    extras = {
        "version": app.es_version,
        "sessionInfoVersion": app.session_info_version,
    }
    if app.business_app_onboarding:
        extras["featureType"] = "whatsapp_business_app_onboarding"

    return app, request_id, domain, extras


def serialize_templates_for_frontend(templates, stringify_ids=False):
    """Templates for the send forms; the ids of components and buttons are their indexes, as the form fields name them."""
    data = []
    for template in templates:
        components = [
            {
                "id": part["index"],
                "type": part["type"],
                "format": part["format"],
                "index": part["index"],
                "text": part["text"],
                "named_params": [{"name": name} for name, _example in part["named"]],
                "positional_params": [{"position": position} for position in range(1, len(part["positional"]) + 1)],
                "buttons": [
                    {
                        "id": button["index"],
                        "type": button["type"],
                        "index": button["index"],
                        "named_params": [],
                        "positional_params": [{"position": 1}] if button["dynamic"] else [],
                    }
                    for button in part["buttons"]
                ],
            }
            for part in template.parts
        ]
        data.append({
            "id": str(template.id) if stringify_ids else template.id,
            "label": f"{template.name} ({template.lang})",
            "widget_label": f"{template.name} ({template.category.lower()}, {template.lang})",
            "lang": template.lang,
            "components": components,
        })
    return data


def get_api_credentials(app: App=None, waba: Waba=None):
    if waba:
        app = waba.app
        if app and app.fallback_app_id:
            fallback_app = app.fallback_app
            return fallback_app, fallback_app.access_token
        return app, waba.access_token
    return app, app.access_token


def call_api(app: App=None, waba: Waba=None, endpoint: str=None, method="get", payload=None, file_url=None, files=None, data=None):
    app, access_token = get_api_credentials(app=app, waba=waba)
    headers = {"Authorization": f"Bearer {access_token}"}
    base_url = f"{API_URL}/v{app.api_version}.0"
    timeout = (10, 60)

    resp = None
    try:
        if file_url:
            return requests.get(file_url, headers=headers, timeout=timeout)
        if method == "get":
            resp = requests.get(f"{base_url}/{endpoint}", params=payload, headers=headers, timeout=timeout)
        elif method == "post":
            if files:
                resp = requests.post(f"{base_url}/{endpoint}", data=data, files=files, headers=headers, timeout=timeout)
            else:
                resp = requests.post(f"{base_url}/{endpoint}", json=payload, headers=headers, timeout=timeout)
        elif method == "delete":
            resp = requests.delete(f"{base_url}/{endpoint}", params=payload, headers=headers, timeout=timeout)
        
        try:
            resp.raise_for_status()
        except requests.exceptions.HTTPError as e:
            try:
                error_details = resp.json()
            except Exception:
                error_details = {"error": resp.text}
            raise Exception(error_details) from e
            
        return resp.json() if resp.content else {}
    except Exception:
        raise


WABA_STATUS_FIELDS = (
    "name,timezone_id,message_template_namespace,account_review_status,"
    "business_verification_status,country,ownership_type,primary_business_location,"
    "marketing_messages_onboarding_status,owner_business_info,health_status"
)
PHONE_STATUS_FIELDS = (
    "display_phone_number,verified_name,status,quality_rating,country_code,"
    "country_dial_code,code_verification_status,account_mode,host_platform,"
    "is_official_business_account,official_business_account,"
    "health_status,whatsapp_business_manager_messaging_limit,name_status"
)


class WabaAppNotConnected(Exception):
    """The WABA has no Meta app, so Graph API cannot be called for it."""


def _status_waba(waba):
    if not waba or not waba.app:
        raise WabaAppNotConnected
    return waba


def get_waba_status(waba):
    return call_api(waba=_status_waba(waba), endpoint=waba.waba_id, payload={"fields": WABA_STATUS_FIELDS})


def get_waba_subscribed_apps(waba):
    return call_api(waba=_status_waba(waba), endpoint=f"{waba.waba_id}/subscribed_apps")


def get_phone_status(phone):
    return call_api(waba=_status_waba(phone.waba), endpoint=phone.phone_id, payload={"fields": PHONE_STATUS_FIELDS})


ROUTING_NOT_ENABLED = "conversation routing is not enabled"


def get_phone_routing_roles(phone):
    """Our business's Conversation Routing roles on the number: {enabled, roles, is_standby}.

    Meta answers error 100 "Conversation routing is not enabled for this phone number." when the number has no
    routing: every subscribed app then receives all messages and calls, so it becomes {"enabled": False}.
    """
    waba = _status_waba(phone.waba)
    try:
        data = call_api(waba=waba, endpoint=f"{phone.phone_id}/routing_roles")
    except Exception as exc:
        details = exc.args[0] if exc.args and isinstance(exc.args[0], dict) else {}
        error = details.get("error")
        if (isinstance(error, dict) and error.get("code") == 100
                and ROUTING_NOT_ENABLED in str(error.get("message", "")).lower()):
            return {"enabled": False}
        raise
    return {"enabled": True, **data}


def get_phone_call_settings(phone):
    """Meta calling settings without include_sip_credentials, so the SIP password is never returned."""
    return call_api(waba=_status_waba(phone.waba), endpoint=f"{phone.phone_id}/settings")


def get_call_permissions(phone, user_wa_id):
    return call_api(
        waba=_status_waba(phone.waba),
        endpoint=f"{phone.phone_id}/call_permissions",
        payload={"user_wa_id": user_wa_id},
    )


def _multipart_stream(boundary, fields, file_name, filename, mime_type, chunks):
    boundary_bytes = boundary.encode("utf-8")
    for name, value in fields.items():
        yield b"--" + boundary_bytes + b"\r\n"
        yield f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
        yield str(value).encode("utf-8")
        yield b"\r\n"

    safe_filename = str(filename or "file").replace('"', "")
    yield b"--" + boundary_bytes + b"\r\n"
    yield (
        f'Content-Disposition: form-data; name="{file_name}"; filename="{safe_filename}"\r\n'
        f"Content-Type: {mime_type or 'application/octet-stream'}\r\n\r\n"
    ).encode("utf-8")
    for chunk in chunks:
        if chunk:
            yield chunk
    yield b"\r\n--" + boundary_bytes + b"--\r\n"


def upload_media_url_for_phone(phone, file_url, filename, source_url=None, mime_type=None, allowed_origin=None):
    waba = phone.waba if phone else None
    if not phone or not waba:
        return {"error": True, "message": "not phone or not waba"}

    if phone.knot.date_end and timezone.now() > phone.knot.date_end:
        return {"error": True, "message": "phone tariff expired"}

    if not phone.phone_id:
        return {"error": True, "message": "not phone phone_id"}

    try:
        app, access_token = get_api_credentials(waba=waba)
        headers = {"Authorization": f"Bearer {access_token}"}
        base_url = f"{API_URL}/v{app.api_version}.0"
        endpoint = f"{base_url}/{phone.phone_id}/media"
        boundary = f"----separator-{uuid.uuid4().hex}"

        from separator.twenty.media import get_attachment

        upstream_request = (get_attachment(file_url, allowed_origin, stream=True, timeout=(10, 60))
                            if allowed_origin else requests.get(file_url, stream=True, timeout=(10, 60)))
        with upstream_request as upstream:
            upstream.raise_for_status()
            upload_mime_type = mime_type or upstream.headers.get("Content-Type") or "application/octet-stream"
            body = _multipart_stream(
                boundary,
                {"messaging_product": "whatsapp"},
                "file",
                filename,
                upload_mime_type,
                upstream.iter_content(chunk_size=64 * 1024),
            )
            response = requests.post(
                endpoint,
                data=body,
                headers={
                    **headers,
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                },
                timeout=(10, 300),
            )

        try:
            response.raise_for_status()
        except requests.exceptions.HTTPError as e:
            try:
                error_details = response.json()
            except Exception:
                error_details = {"error": response.text}
            raise Exception(error_details) from e

        return response.json() if response.content else {}
    except Exception as e:
        return {"error": True, "message": str(e)}


def get_hosted_business_token(app: App, owner_business_id: str):
    if not app or not app.access_token or not app.client_secret:
        raise Exception("Hosted app must have system access_token and client_secret")
    if not owner_business_id:
        raise Exception("owner_business_id is required")

    appsecret_proof = hmac.new(
        app.client_secret.encode("utf-8"),
        app.access_token.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    base_url = f"{API_URL}/v{app.api_version}.0"
    resp = requests.post(
        f"{base_url}/{owner_business_id}/system_user_access_tokens",
        data={
            "appsecret_proof": appsecret_proof,
            "fetch_only": "true",
        },
        headers={
            "Authorization": f"Bearer {app.access_token}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )

    try:
        resp.raise_for_status()
    except requests.exceptions.HTTPError as e:
        try:
            error_details = resp.json()
        except Exception:
            error_details = resp.text
        raise Exception(f"Hosted token API Error {resp.status_code}: {error_details}") from e

    data = resp.json() if resp.content else {}
    access_token = data.get("access_token")
    if not access_token:
        raise Exception(f"Hosted token response has no access_token: {data}")
    return access_token


def upload_media_for_phone(phone, file_content, mime_type, filename, source_url=None, check_tariff=True):
    """check_tariff=False: the caller has already applied its own rules (free broadcasts within the limit)."""
    waba = phone.waba if phone else None
    if not phone or not waba:
        return {"error": True, "message": "not phone or not waba"}

    if check_tariff and phone.knot.is_expired():
        return {"error": True, "message": "phone tariff expired"}

    if not phone.phone_id:
        return {"error": True, "message": "not phone phone_id"}

    try:
        files = {
            'file': (filename, file_content, mime_type)
        }
        data = {
            'messaging_product': 'whatsapp'
        }
        return call_api(waba=waba, endpoint=f"{phone.phone_id}/media", method="post", files=files, data=data)
    except Exception as e:
        return {"error": True, "message": str(e)}


def _template_message_endpoint(phone, message, template=None):
    endpoint = f"{phone.phone_id}/messages"
    if message.get("type") != "template":
        return endpoint

    template_obj = template
    if not template_obj:
        template_data = message.get("template") or {}
        template_name = template_data.get("name")
        template_lang = (template_data.get("language") or {}).get("code")
        template_obj = Template.objects.filter(
            waba=phone.waba,
            name=template_name,
            lang=template_lang,
        ).first()

    if template_obj and (template_obj.category or "").upper() == "MARKETING":
        return f"{phone.phone_id}/marketing_messages"
    return endpoint


def _cache_outbound_text(phone, message, response):
    if message.get("type") != "text":
        return
    text = message.get("text", {}).get("body", "")
    if not text or not response or "messages" not in response or not response["messages"]:
        return
    if not Template.objects.filter(waba_id=phone.waba_id, default=True).exists():
        return
    msg_id = response["messages"][0]["id"]
    try:
        redis_client.set(f"wamid:{msg_id}", text, ex=600)
    except Exception:
        pass


def send_message_from_phone(phone, message, template=None):
    waba = phone.waba if phone else None
    if not phone or not waba:
        return {"error": True, "message": "not phone or not waba"}
    if phone.knot.is_expired():
        signature = phone.knot.hitchhiker_text()
        if not signature or message.get("type") != "text":
            return {"error": True, "message": f"phone {phone} tariff expired"}
        # A copy: the caller may send the same message again. No preview: a link in the signature would outshine the text.
        body = f"{message['text']['body']}\n\n{signature}"
        message = {**message, "text": {**message["text"], "body": body, "preview_url": False}}
    if not phone.phone_id:
        return {"error": True, "message": f"not {phone} phone_id"}
    try:
        endpoint = _template_message_endpoint(phone, message, template=template)
        response = call_api(waba=waba, endpoint=endpoint, method="post", payload=message)
        _cache_outbound_text(phone, message, response)
        return response
    except requests.RequestException:
        raise
    except Exception as e:
        return {"error": True, "message": str(e)}


def upload_file_handle(waba, content, mime_type, file_name):
    """The handle of a file uploaded with the Resumable Upload API, as the samples of templates take it
    (developers.facebook.com/docs/graph-api/guides/upload)."""
    app, access_token = get_api_credentials(waba=waba)
    session = call_api(waba=waba, endpoint=f"{app.client_id}/uploads", method="post", payload={
        "file_name": file_name, "file_length": len(content), "file_type": mime_type,
    })
    response = requests.post(
        f"{API_URL}/v{app.api_version}.0/{session['id']}", data=content, timeout=(10, 60),
        headers={"Authorization": f"OAuth {access_token}", "file_offset": "0"},
    )
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as e:
        try:
            details = response.json()
        except ValueError:
            details = {"error": response.text}
        raise Exception(details) from e
    return response.json()["h"]


def build_media_proxy_url(host, phone, media_id, filename):
    if not phone or not media_id:
        return None
    return knot_media.proxy_url(host, "waba", filename, media_id=media_id, phone_id=phone.id)


def open_media(payload):
    """Streaming response with the media file of a proxy link (separator.knot.media)."""
    phone = Phone.objects.select_related("waba", "waba__app").filter(id=payload.get("phone_id")).first()
    media_id = payload.get("media_id")
    if not phone or not phone.waba_id or not media_id:
        raise Http404("Media does not exist")
    # The media URL only opens with the token it was requested with (the fallback app's, if set).
    _app, access_token = get_api_credentials(waba=phone.waba)
    media_info = call_api(waba=phone.waba, endpoint=media_id)
    media_url = media_info.get("url") if isinstance(media_info, dict) else None
    if not media_url:
        raise Http404("Media URL does not exist")
    upstream = requests.get(media_url, headers={"Authorization": f"Bearer {access_token}"}, timeout=(10, 60),
                            stream=True)
    try:
        upstream.raise_for_status()
    except requests.RequestException:
        upstream.close()
        raise
    return upstream


def get_file(media_url, filename, crm, waba, media_id=None, phone=None):
    if phone and phone.file_proxy and media_id:
        proxy_url = build_media_proxy_url(crm.public_host(), phone, media_id, filename)
        if proxy_url:
            return proxy_url

    try:
        if not media_url and media_id:
            # Webhooks may come without "url" (Meta rolls it out gradually): resolve it by media ID.
            media_info = call_api(waba=waba, endpoint=media_id)
            media_url = media_info.get("url") if isinstance(media_info, dict) else None
        if not media_url:
            return None
        download_file = call_api(file_url=media_url, waba=waba)
    except Exception:
        return None

    return crm.file_url(download_file.content, filename)


def _resolve_media_extension(mime_type, original_filename=None):
    """
    Resolve a file extension for media files.
    Priority:
    1) extension from original filename (if present)
    2) known MIME mapping
    3) Python mimetypes
    4) fallback to subtype part from MIME
    """
    if original_filename:
        ext = os.path.splitext(original_filename)[1].lstrip(".").lower()
        if ext:
            return ext

    mime = (mime_type or "").split(";")[0].strip().lower()
    mime_to_ext = {
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
        "application/msword": "doc",
        "application/vnd.ms-excel": "xls",
        "application/vnd.ms-powerpoint": "ppt",
        "application/pdf": "pdf",
        "image/jpeg": "jpg",
    }
    if mime in mime_to_ext:
        return mime_to_ext[mime]

    guessed = mimetypes.guess_extension(mime, strict=False)
    if guessed:
        return guessed.lstrip(".").lower()

    if "/" in mime:
        return mime.split("/", 1)[1]
    return "bin"


def _file_left_out(caption, message_type, filename):
    """CRM text of a message whose file the hitchhiker tariff does not pass on."""
    notice = f"⚠ WhatsApp {message_type}: {filename} (file not delivered: tariff expired)"
    return f"{caption}\n{notice}" if caption else notice


def format_contacts(contacts):
    def _clean(value):
        if value in [None, ""]:
            return None
        return str(value).strip()

    def _join(values, sep=", "):
        return sep.join([item for item in (_clean(v) for v in values) if item])

    def _append(lines, label, value):
        value = _clean(value)
        if value:
            lines.append(f"{label}: {value}")

    def _unique_preserve_order(values):
        seen = set()
        unique_values = []
        for value in values:
            key = _clean(value)
            if not key or key in seen:
                continue
            seen.add(key)
            unique_values.append(key)
        return unique_values

    contact_lines = []
    for i, contact in enumerate(contacts or [], start=1):
        lines = []
        name = contact.get("name") or {}
        formatted_name = _clean(name.get("formatted_name"))
        lines.append(f"{i}. {formatted_name or _('Без имени')}")
        _append(lines, "Birthday", contact.get("birthday"))

        org = contact.get("org") or {}
        _append(lines, "Company", org.get("company"))
        _append(lines, "Department", org.get("department"))
        _append(lines, "Title", org.get("title"))

        for phone_index, phone in enumerate(contact.get("phones") or [], start=1):
            phone_value = _clean(phone.get("phone"))
            wa_id = _clean(phone.get("wa_id"))
            phone_text = phone_value
            if wa_id and phone_text:
                phone_text = f"{phone_text} (WA)"
            if phone_text:
                lines.append(f"Phone {phone_index}: {phone_text}")

        email_values = _unique_preserve_order(
            [email.get("email") for email in (contact.get("emails") or [])]
        )
        for email_index, email_value in enumerate(email_values, start=1):
            lines.append(f"Email {email_index}: {email_value}")

        for url_index, url in enumerate(contact.get("urls") or [], start=1):
            url_value = _clean(url.get("url"))
            url_parts = [url_value]
            url_text = _join(url_parts)
            if url_text:
                lines.append(f"URL {url_index}: {url_text}")

        for address_index, address in enumerate(contact.get("addresses") or [], start=1):
            address_text = _join(
                [
                    address.get("street"),
                    address.get("city"),
                    address.get("state"),
                    address.get("country"),
                    address.get("zip"),
                ]
            )
            if address_text:
                lines.append(f"Address {address_index}: {address_text}")

        contact_lines.append("\n".join(lines))

    return "\n\n".join(contact_lines)


def _format_flow_field(value):
    if isinstance(value, list):
        return ", ".join(_format_flow_field(item) for item in value if item not in [None, ""])

    text = str(value or "").strip()
    text = re.sub(r"^\d+_", "", text)
    text = text.replace("_", " ")
    return re.sub(r"\s+", " ", text).strip()


def _format_nfm_reply(interactive):
    reply = interactive.get("nfm_reply", {})
    response_json = reply.get("response_json")
    if not response_json:
        return reply.get("body") or reply.get("name")

    try:
        data = json.loads(response_json)
    except Exception:
        return response_json

    def _screen_sort_key(item):
        key = str(item[0])
        match = re.search(r"screen_(\d+)", key)
        return (int(match.group(1)) if match else 10**9, key)

    lines = []
    for key, value in sorted(data.items(), key=_screen_sort_key):
        if key == "flow_token":
            continue

        formatted_key = _format_flow_field(key) or key
        formatted_value = _format_flow_field(value)
        if formatted_value:
            lines.append(f"{formatted_key}: {formatted_value}")

    if lines:
        return "\n".join(lines)

    return reply.get("body") or reply.get("name") or response_json


def _build_nfm_reply_attachment(crm, interactive, message_timestamp):
    reply = interactive.get("nfm_reply", {})
    response_json = reply.get("response_json")
    if not response_json or not crm:
        return None

    filename = f"{message_timestamp or int(datetime.now().timestamp())}.json"
    file_url = crm.file_url(response_json.encode("utf-8"), filename)
    if not file_url:
        return None

    return [{"url": file_url, "name": filename}]


TEMPLATE_FIELDS = "id,name,language,category,status,components"


def save_template(waba, data):
    """Create or update a template from Meta's template object; default and availableInB24 stay as they are."""
    template, _created = Template.objects.update_or_create(
        id=str(data["id"]),
        defaults={
            "waba": waba,
            "name": data.get("name") or "",
            "lang": data.get("language") or "",
            "category": data.get("category") or "MARKETING",
            "status": data.get("status") or "",
            "components": data.get("components") or [],
        },
    )
    return template


def fetch_template(waba, template_id):
    return save_template(waba, call_api(waba=waba, endpoint=str(template_id), payload={"fields": TEMPLATE_FIELDS}))


def message_template_status_update(entry):
    waba_id = entry.get('id')
    value = entry.get('changes', [])[0].get('value', {})
    event = value.get('event')
    template_id = value.get('message_template_id')
    templates = Template.objects.filter(id=template_id, waba__waba_id=waba_id)
    if event in ("APPROVED", "REINSTATED"):
        waba = Waba.objects.filter(waba_id=waba_id).first()
        if waba:
            fetch_template(waba, template_id)
    elif event in ("PENDING_DELETION", "DELETED"):
        templates.delete()
    elif event:
        # PAUSED, DISABLED, REJECTED...: the template stays with its settings, only APPROVED ones are offered for sending.
        templates.update(status=event)
    else:
        raise Exception(entry)
    return True


def message_template_components_update(entry):
    waba = Waba.objects.filter(waba_id=entry.get('id')).first()
    template_id = entry.get('changes', [])[0].get('value', {}).get('message_template_id')
    if waba and template_id:
        fetch_template(waba, template_id)
    return True


def template_category_update(entry):
    waba_id = entry.get('id')
    changes = entry.get('changes', [])[0]
    value = changes.get('value', {})
    template_id = value.get('message_template_id')
    new_category = value.get('new_category')

    if template_id and new_category:
        Template.objects.filter(id=template_id, waba__waba_id=waba_id).update(category=new_category)
    return True


def error_message(data):
    error = extract_error_data(data)
    fb_message = error.get("message") or error.get("title") or ""
    fb_details = (error.get("error_data") or {}).get("details", "")

    try:
        error_obj = save_error_data(error)

        if error_obj and error_obj.original:
            return str(data)
        
        out_message = "Error:\n" \
                    f"{error_obj.message if error_obj else fb_message}\n" \
                    f"{error_obj.details if error_obj else fb_details}"
        return out_message
    except Exception:
        return f"Error: {fb_message} {fb_details}"



def _extract_text_placeholders(text):
    if not text:
        return []

    placeholders = []
    seen = set()
    for match in re.finditer(r"{{\s*([^{}]+?)\s*}}", str(text)):
        name = match.group(1).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        placeholders.append(name)
    return placeholders


def _media_param_type(fmt):
    if fmt == "IMAGE":
        return "image"
    if fmt == "VIDEO":
        return "video"
    if fmt == "DOCUMENT":
        return "document"
    if fmt == "GIF":
        return "video"
    return None


def _bitrix_param_example(value, default="123"):
    value = str(value).strip() if value is not None else ""
    if not value:
        value = default
    value = re.sub(r"[\r\n\t]+", " ", value)
    value = value.replace("|", "/")
    return value


def _bitrix_param_name(name, default="param"):
    clean_name = str(name).strip() if name is not None else ""
    if not clean_name:
        clean_name = default
    clean_name = re.sub(r"[\r\n\t]+", " ", clean_name)
    clean_name = clean_name.replace("|", "_").replace(":", "_")
    return clean_name


def _bitrix_file_link_example(fmt):
    if fmt == "IMAGE":
        return "https://example.com/image.jpg"
    if fmt == "VIDEO" or fmt == "GIF":
        return "https://example.com/video.mp4"
    return "https://example.com/file.pdf"


def _extract_button_dynamic_param(button_url, button_example):
    url = str(button_url or "")
    example = str(button_example or "")
    if not url or not example:
        return button_example

    placeholder = "{{1}}"
    if placeholder not in url:
        return button_example

    prefix, suffix = url.split(placeholder, 1)
    if example.startswith(prefix) and (not suffix or example.endswith(suffix)):
        end = len(example) - len(suffix) if suffix else len(example)
        return example[len(prefix):end]
    return button_example


def build_bitrix_template_code(template):
    """Shortcode with example values for sending the template from Bitrix24: template+<id>+<params>."""
    segments = []
    for part in template.parts:
        if part["type"] in ("HEADER", "BODY"):
            segments += [f"{_bitrix_param_name(name)}:{_bitrix_param_example(example)}" for name, example in part["named"]]
            segments += [_bitrix_param_example(example) for example in part["positional"]]
        if part["type"] == "HEADER" and part["format"] in MEDIA_FORMATS:
            segments.append(f"file_link:{_bitrix_file_link_example(part['format'])}")
        button = _dynamic_button(part)
        if button:
            value = _extract_button_dynamic_param(button["url"], button["example"])
            segments.append(f"button_param:{_bitrix_param_example(value)}")
    code = f"template+{template.id}"
    return f"{code}+{'|'.join(segments)}" if segments else code


def _dynamic_button(part):
    """The first URL button of a BUTTONS part that takes a parameter: shortcodes fill only this one."""
    if part["type"] != "BUTTONS":
        return None
    return next((button for button in part["buttons"] if button["dynamic"]), None)


def _required_value(post_data, key):
    value = post_data.get(key)
    if not value:
        raise ValueError(_("Fill in all template parameters."))
    return value


def upload_header_media(template, post_data, files_data, phone, check_tariff=True, public_only=False):
    """Uploads the media of the template's media header from the send form to Meta: its header component, or None
    when the template has no media header or the form gives no media. public_only: see validate_media_url()."""
    part = next((part for part in template.parts if part["type"] == "HEADER" and part["format"] in MEDIA_FORMATS), None)
    if not part:
        return None
    media_key = f"media__{part['index']}"
    file_obj = files_data.get(media_key)
    file_url = (post_data.get(media_key) or "").strip()
    media_content = None
    media_type = None
    media_name = None

    if file_obj:
        media_content = read_limited_media(file_obj.chunks(chunk_size=256 * 1024))
        media_type = file_obj.content_type or "application/octet-stream"
        media_name = file_obj.name
    elif file_url:
        validate_media_url(file_url, public_only)
        try:
            with request_media_url(file_url, timeout=20, public_only=public_only) as resp:
                resp.raise_for_status()
                media_content = read_limited_media(resp.iter_content(chunk_size=256 * 1024))
                media_type = resp.headers.get("Content-Type") or "application/octet-stream"
        except Exception as exc:
            raise Exception(f"Media download failed: {exc}") from exc
        media_name = os.path.basename(urlparse(file_url).path or "") or "media"

    if not media_content:
        return None
    upload = upload_media_for_phone(
        phone,
        media_content,
        media_type,
        media_name,
        source_url=file_url,
        check_tariff=check_tariff,
    )
    if upload.get("error"):
        raise Exception(upload.get("message") or "Media upload failed")
    media_id = upload.get("id")
    if not media_id:
        raise Exception("Media upload failed: missing id")
    param_type = _media_param_type(part["format"])
    return {"type": "header", "parameters": [{"type": param_type, param_type: {"id": media_id}}]}


def build_template_components_payload(template, post_data, files_data, phone, check_tariff=True, header_media=None):
    """Meta components of a template message from the send form (field names use component and button indexes).
    header_media: a media header component uploaded once for many messages; given, no media is uploaded."""
    components_payload = []
    for part in template.parts:
        index, comp_type, comp_format = part["index"], part["type"], part["format"]

        if comp_type == "BODY" or (comp_type == "HEADER" and comp_format == "TEXT"):
            params = [
                {"type": "text", "parameter_name": name, "text": _required_value(post_data, f"param__{index}__named__{name}")}
                for name, _example in part["named"]
            ] + [
                {"type": "text", "text": _required_value(post_data, f"param__{index}__pos__{position}")}
                for position in range(1, len(part["positional"]) + 1)
            ]
            if params:
                components_payload.append({"type": comp_type.lower(), "parameters": params})

        if comp_type == "HEADER" and comp_format in MEDIA_FORMATS:
            if header_media is None:
                header_media = upload_header_media(template, post_data, files_data, phone, check_tariff=check_tariff)
            if header_media:
                components_payload.append(header_media)

        if comp_type == "HEADER" and comp_format == "LOCATION":
            lat = post_data.get(f"location__{index}__latitude")
            lng = post_data.get(f"location__{index}__longitude")
            if lat and lng:
                components_payload.append({
                    "type": "header",
                    "parameters": [
                        {
                            "type": "location",
                            "location": {
                                "latitude": lat,
                                "longitude": lng,
                                "name": post_data.get(f"location__{index}__name") or "",
                                "address": post_data.get(f"location__{index}__address") or "",
                            },
                        }
                    ],
                })

        for button in part["buttons"]:
            if button["dynamic"]:
                components_payload.append({
                    "type": "button",
                    "sub_type": "url",
                    "index": str(button["index"]),
                    "parameters": [
                        {"type": "text", "text": _required_value(post_data, f"param__btn__{button['index']}__pos__1")}
                    ],
                })

    return components_payload


def build_broadcast_text(template, post_data):
    """Text of a broadcast for its history: the template with the form values in place of its parameters."""
    lines = []
    for part in template.parts:
        index, ctype, cformat = part["index"], part["type"], part["format"]
        text = part["text"] or ""

        if ctype in ("HEADER", "BODY", "FOOTER") and text:
            for name, _example in part["named"]:
                value = post_data.get(f"param__{index}__named__{name}")
                if value:
                    text = text.replace("{{" + name + "}}", value)
            for position in range(1, len(part["positional"]) + 1):
                value = post_data.get(f"param__{index}__pos__{position}")
                if value:
                    text = text.replace("{{" + str(position) + "}}", value)
            lines.append(text)

        if ctype == "HEADER" and cformat in MEDIA_FORMATS:
            lines.append("[HEADER MEDIA]")

        if ctype == "HEADER" and cformat == "LOCATION":
            fields = ("name", "address", "latitude", "longitude")
            values = [post_data.get(f"location__{index}__{field}") for field in fields]
            values = [value for value in values if value]
            if values:
                lines.append("LOCATION: " + ", ".join(values))

        for button in part["buttons"]:
            label = button["text"] or button["type"] or "BUTTON"
            if button["url"]:
                url = button["url"]
                value = post_data.get(f"param__btn__{button['index']}__pos__1")
                if button["dynamic"] and value:
                    url = url.replace("{{1}}", value)
                label = f"{label} {url}"
            lines.append(f"BUTTON: {label}")

    return "\n".join(line for line in lines if line)


def _sanitize_template_param_text(text):
    if text is None:
        return "---"
    cleaned = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = re.sub(r" +", " ", cleaned)
    return cleaned.strip()


def _build_fallback_body_parameters(template, text):
    body = next((part for part in template.parts if part["type"] == "BODY"), None)
    if body:
        for placeholder in _extract_text_placeholders(body["text"]):
            if not placeholder.isdigit():
                return [{"type": "text", "parameter_name": placeholder, "text": text}]
    return [{"type": "text", "text": text}]


def queue_default_template_fallback(phone, recipient_fields, text, error_data, host=None):
    if not phone or not phone.waba_id or not text:
        return False
    if phone.knot.is_expired():
        # The hitchhiker tariff sends no templates.
        return False
    error_obj = save_error_data(error_data or {})
    if not error_obj or not error_obj.fallback:
        return False
    if not Template.objects.filter(waba_id=phone.waba_id, default=True).exists():
        return False

    from separator.waba.tasks import send_default_template
    send_default_template.delay(
        phone.id,
        recipient_fields,
        text,
        error_data.get("code"),
        host,
    )
    return True


def _media_filename(media_id, extension, original_filename=None):
    return original_filename or f"{media_id}.{extension}"


def send_to_crm(crm, *args, **kwargs):
    return crm.send_message(*args, sync=not getattr(settings, "WABA_SEND_BITRIX_MESSAGES_ASYNC", False), **kwargs)


def format_waba_error(send_result):
    if not isinstance(send_result, dict) or "error" not in send_result:
        return ""

    error_data = extract_error_data(send_result)
    if error_data:
        return error_message({"errors": [error_data]})
    return str(send_result.get("message", "Unknown error"))


def is_tariff_expired_error(send_result):
    return "tariff expired" in str((send_result or {}).get("message", "")).lower()


def send_waba_error(crm, client, error_result, phone=None):
    if (
        phone
        and phone.skip_errors
        and not is_tariff_expired_error(error_result)
        and extract_error_data(error_result)
    ):
        return
    crm.send_error(client, format_waba_error(error_result))


# biz_opaque_callback_data of site broadcast messages: Meta returns it in their status webhooks.
BROADCAST_CALLBACK_DATA = json.dumps({"broadcast": True})


def broadcast_quota(phones, site_id):
    """Free broadcast quota of the phones this month: {phone.id: (limit, used)}; limit 0 = unlimited.

    The number's own knot.broadcast_limit wins; empty means the default of the owner's site
    (SiteProfile.broadcast_limit). used counts recipients of free broadcasts (TemplateBroadcast.free) created since
    the first day of the current month, cancelled recipients excluded: messages already sent stay counted."""
    from separator.users.models import SiteProfile

    phones = list(phones)
    site_limit = 0
    if site_id and any(phone.knot.broadcast_limit is None for phone in phones):
        site_limit = SiteProfile.objects.filter(site_id=site_id).values_list("broadcast_limit", flat=True).first() or 0
    limits = {
        phone.id: site_limit if phone.knot.broadcast_limit is None else phone.knot.broadcast_limit
        for phone in phones
    }
    limited = [phone_id for phone_id, limit in limits.items() if limit]
    used = {}
    if limited:
        month_start = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        used = dict(
            TemplateBroadcastRecipient.objects.filter(
                broadcast__phone_id__in=limited, broadcast__free=True, broadcast__created_at__gte=month_start,
            )
            .exclude(status="cancelled")
            .order_by()
            .values("broadcast__phone_id")
            .annotate(count=models.Count("id"))
            .values_list("broadcast__phone_id", "count")
        )
    return {phone_id: (limit, used.get(phone_id, 0)) for phone_id, limit in limits.items()}


def _is_broadcast_status(item):
    try:
        callback_data = json.loads(item.get("biz_opaque_callback_data") or "")
    except (TypeError, ValueError):
        return False
    return isinstance(callback_data, dict) and callback_data.get("broadcast") is True


def is_ignored_status_webhook(data):
    """True when the webhook holds only message statuses from WABA_IGNORED_STATUSES, none of them a broadcast's."""
    ignored = set(settings.WABA_IGNORED_STATUSES) - {"failed"}
    changes = [change for entry in data.get("entry") or [] for change in entry.get("changes") or []]
    if not changes:
        return False
    for change in changes:
        value = change.get("value") or {}
        statuses = value.get("statuses")
        if change.get("field") != "messages" or not statuses or value.get("messages") or value.get("errors"):
            return False
        for item in statuses:
            if item.get("status") not in ignored or _is_broadcast_status(item):
                return False
    return True


@shared_task(
    queue='waba_messages',
    **RETRY_KWARGS,
)
def messages_processing(raw_body=None, signature=None, app_id=None, host=None):
    return event_processing(raw_body, signature, app_id, host)


@shared_task(
    queue='waba',
    **RETRY_KWARGS,
)
def read_status(waba_id=None, phone_id=None, message_id=None):
    if not waba_id or not phone_id or not message_id:
        return None

    waba = Waba.objects.filter(id=waba_id).first()
    if not waba:
        return None

    status_data = {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": message_id,
    }
    return call_api(
        waba=waba,
        endpoint=f"{phone_id}/messages",
        method="post",
        payload=status_data,
    )


def _queue_waba_read_status(waba, phone, message_id):
    if not waba or not getattr(waba, "id", None) or not phone or not getattr(phone, "phone_id", None) or not message_id:
        return
    if not phone.read_receipts:
        return
    try:
        read_status.delay(waba.id, phone.phone_id, message_id)
    except Exception as e:
        logger.warning(f"Failed to queue read status for message {message_id}: {e}")


@shared_task(
    queue='waba',
    **RETRY_KWARGS,
)
def event_processing(raw_body=None, signature=None, app_id=None, host=None):
    if not raw_body:
        raise Exception("No data provided")

    if settings.WABA_VERIFY_SIGNATURE:
        if not signature:
            raise Exception("Missing X-Hub-Signature-256")

        if app_id:
            apps = App.objects.filter(client_id=app_id)
        elif host:
            domains = [host]
            if ':' in host:
                domains.append(host.split(':')[0])
            apps = App.objects.filter(sites__domain__in=domains)
        else:
            apps = []

        verified = False
        payload = raw_body.encode('utf-8')
        signature = signature[7:] if signature.startswith("sha256=") else signature
        for app in apps:
            if not app.client_secret:
                continue
            try:
                secret = app.client_secret.encode('utf-8')
                expected = hmac.new(secret, payload, hashlib.sha256).hexdigest()
                if hmac.compare_digest(signature, expected):
                    verified = True
                    break
            except Exception as e:
                logger.error(f"Error verifying signature for app {app.id}: {e}")

        if not verified:
            logger.warning(f"Signature verification failed. Signature: {signature}")
            raise Exception(f"Invalid signature: {signature}")

    try:
        data = json.loads(raw_body)
    except json.JSONDecodeError:
        logger.error("Failed to decode JSON from raw_body")
        raise Exception("Invalid JSON")

    send_result = None
    first_error = None
    for entry in data.get("entry") or []:
        for index, change in enumerate(entry.get("changes") or []):
            try:
                result = _process_waba_change(
                    data, entry, change, app_id, host, log_event=index == 0
                )
                if result is not None:
                    send_result = result
            except Exception as error:
                if first_error is None:
                    first_error = error
    if first_error is not None:
        raise first_error
    return send_result


def _process_waba_change(data, entry, change, app_id, host, log_event=False):
    value = change.get("value") or {}
    single_entry = {**entry, "changes": [change]}
    waba_id = (value.get("waba_info") or {}).get("waba_id") or entry.get("id")
    waba = Waba.objects.filter(waba_id=waba_id).first()
    if log_event:
        try:
            if waba:
                if waba.app and waba.app.events:
                    Event.objects.create(waba=waba, content=json.dumps(data, ensure_ascii=False))
            elif settings.SAVE_UNBOUND_WABA_EVENTS:
                Event.objects.create(content=json.dumps(data, ensure_ascii=False))
        except Exception:
            pass

    field = change.get('field')
    is_standby = field == 'standby'
    if is_standby:
        standby = value.get('standby') or {}
        if standby.get('messages'):
            value = {**value, 'contacts': standby.get('contacts', []), 'messages': standby['messages']}
            field = 'messages'
        elif standby.get('message_echoes'):
            value = {
                **value,
                'message_echoes': [
                    {**echo.get('message', {}), 'id': echo.get('id'), 'timestamp': echo.get('timestamp')}
                    for echo in standby['message_echoes']
                ],
            }
            field = 'smb_message_echoes'
        else:
            return None
    event = value.get('event')
    ctwa_enabled = False
    phone = None
    crm = None
    send_result = None

    if field == 'account_update':
        if event == "PARTNER_ADDED":
            waba_info = value.get("waba_info") or {}
            hosted_app_id = app_id
            hosted_waba_id = waba_info.get("waba_id")
            owner_business_id = waba_info.get("owner_business_id")

            app = App.objects.filter(client_id=hosted_app_id, auth_flow=App.AuthFlow.HOSTED).first()
            if not app:
                raise Exception(f"Hosted app not found or disabled: {hosted_app_id}")
            if not hosted_waba_id or not owner_business_id:
                raise Exception(f"Hosted payload is missing waba_id or owner_business_id: {data}")

            from separator.waba.tasks import hosted_partner_added
            hosted_partner_added.delay(app.id, hosted_waba_id, owner_business_id)
            return {
                "status": "scheduled",
                "event": event,
                "app_id": hosted_app_id,
                "waba_id": hosted_waba_id,
            }

        if event == "PARTNER_APP_UNINSTALLED":
            try:
                if waba:
                    if waba.owner_id and "separator.home" in settings.INSTALLED_APPS:
                        numbers = list(
                            waba.phones.exclude(phone__isnull=True)
                            .exclude(phone="")
                            .order_by("phone", "id")
                            .values_list("phone", flat=True)
                        )
                        numbers_text = ", ".join(dict.fromkeys(numbers)) or "no linked numbers"
                        import separator.home.tasks as home_tasks
                        lead_title = home_tasks.build_lead_title(
                            waba.owner.site if waba.owner_id else None,
                            "partner_app_uninstalled",
                            "WABA {waba_id} uninstalled with numbers {numbers}",
                            id=waba.waba_id,
                            waba_id=waba.waba_id,
                            numbers=numbers_text,
                        )
                        home_tasks.prepare_lead.delay(waba.owner_id, lead_title)

                    if settings.WABA_AUTO_DELETE_ENTITIES:
                        waba.delete()
            except Exception as e:
                raise e
        elif event == "PHONE_NUMBER_REMOVED":
            if settings.WABA_AUTO_DELETE_ENTITIES:
                try:
                    phone_number = value.get("phone_number")
                    phone = Phone.objects.filter(phone=f"+{phone_number}", waba=waba).first()
                    if phone:
                        phone.delete()
                        return(f"Phone {phone_number} deleted")
                    else:
                        raise Exception(f"phone_number not found {phone_number}")
                except Exception:
                    raise Exception(data)
        elif event == "PHONE_NUMBER_ADDED":
            if not waba:
                raise
            phone_number = value.get("phone_number")
            if not phone_number:
                raise

            from separator.waba.tasks import add_phone_number_to_waba
            add_phone_number_to_waba.delay(waba.waba_id, phone_number)
            return {
                "status": "scheduled",
                "event": event,
                "waba_id": waba.waba_id,
                "phone_number": phone_number,
            }
        else:
            raise Exception(data)

    if field == 'message_template_status_update':
        return message_template_status_update(single_entry)

    if field == 'message_template_components_update':
        return message_template_components_update(single_entry)

    if field == 'template_category_update':
        return template_category_update(single_entry)

    if field == 'calls':
        from .softphone import process_calls

        return process_calls(waba, value)

    broadcast_recipient_wamids = set()
    if field == 'messages':
        for item in value.get("statuses", []):
            fb_status = item.get("status")
            wamid = item.get("id")
            if not wamid or not fb_status:
                continue
            # Only messages of paid broadcasts carry the marker; free ones are not tracked.
            if not _is_broadcast_status(item):
                continue
            try:
                broadcast_recipient = TemplateBroadcastRecipient.objects.filter(wamid=wamid).first()
                if not broadcast_recipient:
                    continue
                broadcast_recipient_wamids.add(wamid)
                previous_status = broadcast_recipient.status
                if previous_status != fb_status:
                    update_fields = {"status": fb_status}
                    if fb_status == "failed":
                        update_fields["error_json"] = item
                    TemplateBroadcastRecipient.objects.filter(id=broadcast_recipient.id).update(**update_fields)
                    if fb_status == "delivered" and previous_status != "delivered":
                        TemplateBroadcast.objects.filter(id=broadcast_recipient.broadcast_id).update(
                            delivered_count=models.F("delivered_count") + 1
                        )
            except Exception:
                pass
    
    metadata = value.get("metadata") or (
        value.get("recipient", {}) if field == "messaging_handovers" else {}
    )
    if metadata:    
        phone_number = metadata.get('display_phone_number')
        phone_number_id = metadata.get('phone_number_id')
        try:
            phone = (
                Phone.objects.select_related("knot__line", "knot__line__connector", "knot__line__portal", "waba", "waba__app")
                .filter(phone_id=phone_number_id, waba=waba)
                .first()
            )
            if not phone:
                raise Exception(f"phone_number not found {phone_number}")
            crm = knot_crm.target(phone.knot, host=host)
            if crm and crm.has_feature("separator_ctwa_tracker"):
                ctwa_enabled = True
        except Exception:
            raise
        
    if waba and waba.app and field in ("messages", "smb_message_echoes"):
        skip_types = {item.strip() for item in (waba.app.skip_type or "").split(",") if item.strip()}
        message_key = "messages" if field == "messages" else "message_echoes"
        if skip_types and message_key in value:
            value[message_key] = [
                message for message in value[message_key]
                if message.get("type") not in skip_types
            ]

    if field == 'phone_number_name_update':
        display_phone_number = value.get('display_phone_number')
        if display_phone_number and waba:
            
            phone = Phone.objects.filter(phone=f"+{display_phone_number}", waba=waba).first()
            
            if phone:
                pin = phone.pin
                payload = {
                    'messaging_product': 'whatsapp',
                    'pin': pin
                }
                try:
                    return call_api(waba=waba, endpoint=f"{phone.phone_id}/register", method="post", payload=payload)
                except Exception:
                    raise

    elif field == 'account_settings_update':
        value_type = value.get("type")
        if value_type == "phone_number_settings":
            phone_number_settings = value.get(value_type, {})
            phone_id = phone_number_settings.get('phone_number_id')
            calling = phone_number_settings.get('calling', {})
            if not calling:
                raise Exception(data)
            status = calling.get('status', '').lower()
            phone = Phone.objects.filter(phone_id=phone_id).first()
            if not phone:
                raise Exception(f"Phone with id {phone_id} not found")
            try:
                if status and phone.calling != status:
                    phone.calling = status
                    phone.save()
            except Exception:
                pass
        else:
            raise

    elif field == "user_preferences":
        if not crm:
            return "WABA phone is not connected to Bitrix line"

        for index, preference in enumerate(value.get("user_preferences") or []):
            user_identy = preference.get("wa_id") or preference.get("user_id")
            if not user_identy:
                logger.warning(
                    "Cannot route user preference without user ID: waba=%s, phone=%s",
                    waba_id, phone.phone_id,
                )
                continue

            if phone.knot.is_blocked():
                send_waba_error(
                    crm,
                    user_identy,
                    {"error": True, "message": "tariff expired"},
                    phone=phone,
                )
                send_result = "subscription ended"
                continue

            category = preference.get("category") or "preference"
            action = preference.get("value") or "changed"
            detail = preference.get("detail") or f"{category}: {action}"
            send_result = send_to_crm(
                crm,
                user_identy,
                f"WhatsApp: {detail}",
                message_id=f"user_preferences:{phone.phone_id}:{user_identy}:{preference.get('timestamp')}:{category}:{action}:{index}",
                manager_id=0,
            )
        return send_result

    elif field == "messaging_handovers":
        if not crm:
            return "WABA phone is not connected to Bitrix line"

        sender = value.get("sender") or {}
        user_identy = sender.get("phone_number")
        if not user_identy:
            logger.warning(
                "Cannot route messaging_handovers without sender phone_number: waba=%s, phone=%s, type=%s",
                waba_id, phone.phone_id, value.get("type"),
            )
            return None

        if phone.knot.is_blocked():
            send_waba_error(
                crm,
                user_identy,
                {"error": True, "message": "tariff expired"},
                phone=phone,
            )
            return "subscription ended"

        handover_type = value.get("type")
        handover = value.get(handover_type) or {}

        previous_role = handover.get("previous_owner_role")
        new_role = handover.get("new_owner_role")
        transition = " → ".join(role for role in (previous_role, new_role) if role)
        lines = [f"[b]{handover_type}[/b]"]
        if transition:
            lines.append(transition)

        metadata_text = handover.get("metadata")
        if metadata_text:
            lines.append(str(metadata_text))

        conversation_context = handover.get("conversation_context") or {}
        summary_text = (conversation_context.get("summary") or {}).get("text")
        if summary_text:
            lines.append(str(summary_text))

        return send_to_crm(
            crm,
            user_identy,
            "[br]".join(lines),
            message_id=f"handover:{phone.phone_id}:{user_identy}:{value.get('timestamp')}:{handover_type}",
            manager_id=0,
        )
    
    elif field == 'messages':
        if phone and not is_standby and value.get("messages"):
            # Sign-in codes on the technical number of a site do not go to the CRM, whatever its tariff.
            value = {**value, "messages": waba_login.intercept(phone, value)}
            if not value["messages"]:
                return "login code"
        if not crm:
            return "WABA phone is not connected to Bitrix line"

        if phone.knot.is_blocked():
            if is_standby:
                contacts = value.get('contacts') or []
                contact = contacts[0] if contacts else {}
                user_identy = contact.get('wa_id') or contact.get('user_id')
                if user_identy:
                    send_waba_error(
                        crm,
                        user_identy,
                        {'error': 'tariff expired', 'message': 'tariff expired'},
                        phone=phone,
                    )
            return "subscription ended"

        # Unpaid but not blocked: the hitchhiker tariff, files are left out.
        text_only = phone.knot.is_expired()
        messages = value.get("messages", [])
        contacts = value.get("contacts") or []
        conversation_context = value.get("conversation_context") or {}
        summary_text = (conversation_context.get("summary") or {}).get("text")
        if summary_text and messages:
            first_message = messages[0]
            first_contact = contacts[0] if contacts else {}
            summary_recipient = (
                first_contact.get("wa_id") or first_contact.get("user_id")
                or first_message.get("from") or first_message.get("from_user_id")
            )
            if summary_recipient:
                send_result = send_to_crm(
                    crm,
                    summary_recipient,
                    str(summary_text),
                    message_id=f"{first_message['id']}:context",
                    manager_id=0,
                )
        for message in messages:
            if phone.skip_errors and (message.get("errors") or message.get("type") == "unsupported"):
                continue
            filename = None
            file_url = None
            text = None
            attach = None
            caption = None
            user_name = None
            source_url = None
            ctwa_id = None
            source_id = None
            referral = None
            message_manager_id = 0 if message.get("errors") or message.get("type") == "unsupported" else None
            sender_id = message.get("from") or message.get("from_user_id")
            contact = next(
                (
                    item for item in contacts
                    if sender_id in (item.get("wa_id"), item.get("user_id"))
                ),
                contacts[0] if len(contacts) == 1 else {},
            )
            user_identy = sender_id
            if contact:
                wa_id = contact.get("wa_id")
                if wa_id and not str(wa_id).startswith("+"):
                    wa_id = f"+{wa_id}"
                user_identy = wa_id or contact.get("user_id") or sender_id
                user_name = contact.get("profile", {}).get("name")
                if user_name:
                    user_name = re.sub(r'[^\w\s\-\']', '', user_name).strip()
            referral = message.get("referral")
            if isinstance(referral, dict):

                # https://developers.facebook.com/docs/marketing-api/conversions-api/business-messaging/#ads-that-click-to-whatsapp
                source_type = referral.get("source_type")
                source_id = referral.get("source_id")
                source_url = referral.get("source_url")
                ctwa_clid = referral.get("ctwa_clid")

                if ctwa_clid and waba:
                    ctwa, created = Ctwa.objects.get_or_create(
                        clid=ctwa_clid,
                        defaults={
                            "waba": waba,
                            "waba_phone": phone,
                            "phone": user_identy,
                            "source_type": source_type,
                            "source_id": source_id,
                            "source_url": source_url
                        }
                    )
                    if ctwa_enabled:
                        ctwa_id = str(ctwa.id)

            message_type = message.get("type")
            message_id = message["id"]
            message_timestamp = message.get("timestamp")

            if message_type == "text":
                text = message["text"]["body"]

            elif message_type == "button":
                text = message["button"]["text"]

            elif message_type in ["image", "video", "audio", "document", "sticker"]:
                media_data = message[message_type]
                media_id = media_data["id"]
                media_url = media_data.get("url")
                original_filename = media_data.get("filename")
                extension = _resolve_media_extension(media_data.get("mime_type"), original_filename)
                filename = _media_filename(media_id, extension, original_filename)

                caption = media_data.get("caption") or ""
                caption = caption.strip() if caption else None
                
                if not text_only:
                    file_url = get_file(media_url, filename, crm, phone.waba, media_id=media_id, phone=phone)

            elif message_type == "location":
                location = message.get("location", {})
                latitude = location.get("latitude")
                longitude = location.get("longitude")
                name = location.get("name")
                address = location.get("address")
                location_url = location.get("url")
                lines = []
                if name:
                    lines.append(f"Name: {name}")
                if address:
                    lines.append(f"Address: {address}")
                if location_url:
                    lines.append(f"URL: {location_url}")
                if latitude is not None and longitude is not None:
                    maps_url = f"https://www.google.com/maps/place//@{latitude},{longitude},1000m/"
                    lines.append(f"Map: {maps_url}")
                text = "\n".join(lines)

            elif message_type == "system":
                system_data = message.get("system", {})
                text = system_data.get("body")
                if not user_identy:
                    system_wa_id = system_data.get("wa_id") or message.get("from")
                    if system_wa_id and not str(system_wa_id).startswith("+"):
                        system_wa_id = f"+{system_wa_id}"
                    user_identy = system_wa_id

            elif message_type == "order":
                order = message.get("order", {})
                catalog_id = order.get("catalog_id")
                order_text = order.get("text")
                product_items = order.get("product_items") or []
                lines = []
                if order_text:
                    lines.append(order_text)
                if catalog_id:
                    lines.append(f"Catalog ID: {catalog_id}")
                for item in product_items:
                    product_id = item.get("product_retailer_id")
                    quantity = item.get("quantity")
                    price = item.get("item_price")
                    currency = item.get("currency")
                    item_line = f"Product ID: {product_id}"
                    details = []
                    if quantity is not None:
                        details.append(f"qty={quantity}")
                    if price is not None:
                        if currency:
                            details.append(f"price={price} {currency}")
                        else:
                            details.append(f"price={price}")
                    if details:
                        item_line = f"{item_line} ({', '.join(details)})"
                    lines.append(item_line)
                text = "\n".join(lines) if lines else None

            elif message_type == "contacts":
                contacts = message.get("contacts", [])
                text = format_contacts(contacts)

            elif message_type == "interactive":
                if message.get("errors"):
                    error_text = error_message(message)
                    text = f"[color=#ff0000]{error_text}[/color]"
                else:
                    interactive = message.get("interactive", {})
                    interactive_type = interactive.get("type")
                    if interactive_type == "call_permission_reply":
                        reply = interactive.get("call_permission_reply", {})
                        responce = reply.get("response", "expiration_timestamp")
                        expiration = ""
                        expiration = reply.get("expiration_timestamp", "")
                        if expiration:
                            dt = datetime.fromtimestamp(expiration)
                            expiration = dt.strftime('%Y-%m-%d %H:%M:%S')
                        text = f"WhatsApp Call for {user_identy} permission changed: {responce} {expiration}"
                        message_manager_id = 0
                    elif interactive_type == "nfm_reply":
                        text = _format_nfm_reply(interactive)
                        if not text_only:
                            attach = _build_nfm_reply_attachment(crm, interactive, message_timestamp)
                    elif interactive_type == "button_reply":
                        reply = interactive.get("button_reply", {})
                        title = reply.get("title")
                        reply_id = reply.get("id")
                        lines = []
                        if title:
                            lines.append(title)
                        if reply_id:
                            lines.append(f"ID: {reply_id}")
                        text = "\n".join(lines) if lines else None
                    elif interactive_type == "list_reply":
                        reply = interactive.get("list_reply", {})
                        title = reply.get("title")
                        description = reply.get("description")
                        reply_id = reply.get("id")
                        lines = []
                        if title:
                            lines.append(title)
                        if description:
                            lines.append(description)
                        if reply_id:
                            lines.append(f"ID: {reply_id}")
                        text = "\n".join(lines) if lines else None
                    else:
                        text = f"WhatsApp interactive: {json.dumps(interactive, ensure_ascii=False)}"

            elif message_type == "edit":
                edit_data = message.get("edit", {})
                edited_message = edit_data.get("message", {})
                edited_type = edited_message.get("type")
                if edited_type == "text":
                    edited_text = (edited_message.get("text") or {}).get("body")
                    text = f"📝: {edited_text}" if edited_text else "Edited:"
                elif edited_type == "image":
                    media_data = edited_message.get("image", {})
                    media_id = media_data["id"]
                    media_url = media_data.get("url")
                    original_filename = media_data.get("filename")
                    extension = _resolve_media_extension(media_data.get("mime_type"), original_filename)
                    filename = _media_filename(media_id, extension, original_filename)
                    caption = media_data.get("caption") or ""
                    caption = f"📝: {caption.strip()}" if caption.strip() else "📝"
                    if not text_only:
                        file_url = get_file(media_url, filename, crm, phone.waba, media_id=media_id, phone=phone)
                else:
                    text = f"WhatsApp edit: {json.dumps(edit_data, ensure_ascii=False)}"

            elif message_type == "reaction":
                 reaction = message.get("reaction")
                 text = (reaction or {}).get("emoji") or "WhatsApp reaction removed"

            elif message_type == "unsupported":
                error_text = error_message(message)
                text = f"[color=#ff0000]{error_text}[/color]"

            elif message_type == "revoke":
                original_id = (message.get("revoke") or {}).get("original_message_id")
                text = f"WhatsApp message revoked: {original_id or message['id']}"

            else:
                text = f"WhatsApp {message_type}: {json.dumps(message.get(message_type) or message, ensure_ascii=False)}"

            if filename and text_only:
                text = _file_left_out(caption, message_type, filename)
            elif message_type in ["image", "video", "audio", "document", "sticker"] and not file_url:
                text = caption or f"WhatsApp {message_type}: {filename}"
            elif message_type == "edit" and filename and not file_url:
                text = caption or f"WhatsApp edit: {filename}"
            if not text and not file_url and not attach:
                text = f"WhatsApp {message_type}: {json.dumps(message, ensure_ascii=False)}"

            if file_url and user_identy:
                attach = [
                    {
                        "url": file_url,
                        "name": filename
                    }
                ]
                if caption and getattr(settings, "WABA_SEND_MEDIA_CAPTION_SEPARATELY", False):
                    send_to_crm(
                        crm,
                        user_identy,
                        caption,
                        pushName=user_name,
                        message_id=f"{message_id}:caption",
                        chat_url=source_url,
                    )
                    caption = None
                send_result = send_to_crm(
                    crm,
                    user_identy,
                    caption,
                    pushName=user_name,
                    message_id=message_id,
                    attachments=attach,
                    chat_url=source_url,
                )
                if not is_standby:
                    _queue_waba_read_status(waba, phone, message_id)
                if message_type == "audio" and media_data.get("voice") is True and (media_url or media_id):
                    try:
                        app = phone.waba.app if phone.waba_id and phone.waba else None
                        if app and app.openai_api_key and phone.tokens > 0:
                            from separator.waba.tasks import transcribe_voice_message
                            transcribe_voice_message.delay(
                                phone.id,
                                user_identy,
                                media_url,
                                filename,
                                media_id=media_id,
                                message_id=message_id,
                                push_name=user_name,
                            )
                    except Exception as e:
                        logger.warning(f"Failed to queue voice transcription for message {message_id}: {e}")

            elif text and user_identy:
                if not ctwa_enabled:
                    ctwa_id = None
                    source_id = None
                send_result = send_to_crm(
                    crm,
                    user_identy,
                    text,
                    pushName=user_name,
                    message_id=message_id,
                    attachments=attach,
                    chat_url=source_url,
                    ctwa_id=ctwa_id,
                    source_id=source_id,
                    referral=referral,
                    manager_id=message_manager_id,
                )
                if message_type not in ["unsupported", "system"] and not message.get("errors"):
                    if not is_standby:
                        _queue_waba_read_status(waba, phone, message_id)
            elif not user_identy:
                logger.warning(
                    "Cannot route message without sender: waba=%s, phone=%s, message=%s",
                    waba_id, phone.phone_id, message_id,
                )

        statuses = value.get("statuses", [])
        if statuses:
            for item in statuses:
                fb_status = item.get("status")
                wamid = item.get("id")
                out_message = None

                if wamid in broadcast_recipient_wamids:
                    continue
                # Free broadcasts go without the marker; their failures are not news for the CRM chats.
                if text_only and fb_status in {"read", "failed"} and TemplateBroadcastRecipient.objects.filter(
                    broadcast__phone=phone, broadcast__free=True, wamid=wamid,
                ).exists():
                    continue

                if fb_status == "read" and crm and item.get("recipient_id"):
                    try:
                        knot_crm.message_read(crm, item["recipient_id"], wamid)
                    except Exception as e:
                        logger.warning(f"Failed to report read status of {wamid}: {e}")

                fallback_triggered = False
                if fb_status == "failed":
                    try:
                        saved_text = redis_client.get(f"wamid:{wamid}")
                        if isinstance(saved_text, bytes):
                            saved_text = saved_text.decode("utf-8")
                        recipient_fields = (
                            {"to": item["recipient_id"]} if item.get("recipient_id")
                            else {"recipient": item.get("recipient_user_id")}
                        )
                        fallback_triggered = queue_default_template_fallback(
                            phone,
                            recipient_fields,
                            saved_text,
                            extract_error_data(item),
                            host,
                        )
                    except Exception:
                        pass
                        
                    if not fallback_triggered:
                        try:
                            out_message = error_message(item)
                            user_identy = item.get("recipient_id") or item.get("recipient_user_id")
                            if user_identy and crm and not phone.skip_errors:
                                crm.send_message(
                                    user_identy,
                                    f"[color=#ff0000]{out_message}[/color]",
                                    manager_id=0,
                                )
                        except Exception:
                            pass

                biz_opaque_callback_data = item.get("biz_opaque_callback_data")
                if biz_opaque_callback_data:
                    try:
                        callback_data = json.loads(biz_opaque_callback_data)
                        sms_message_id = callback_data.get('sms_message_id')
                        
                        # if fb_status == "failed" and bitrix_user_id and not fallback_triggered:
                        #     if not out_message:
                        #         out_message = error_message(item)
                        #     payload = {"USER_ID": bitrix_user_id, "MESSAGE": out_message}
                        #     bitrix_tasks.call_api.delay(appinstance.id, "im.notify.system.add", payload)
                        
                        if sms_message_id and fb_status in ["failed"] and not fallback_triggered and crm:
                            crm.update_sms_status(sms_message_id, fb_status)
                    except Exception:
                        pass

    elif field == 'smb_message_echoes':
        if not crm:
            return "WABA phone is not connected to Bitrix line"

        text_only = bool(phone.knot.hitchhiker_text())
        message_echoes = value.get("message_echoes") or []
        for message in message_echoes:
            if phone.skip_errors and (message.get("errors") or message.get("type") == "unsupported"):
                continue
            text = None
            attach = None
            user_identy = message.get("to") or message.get("to_user_id") or message.get("recipient")
            if not user_identy:
                contacts = value.get("contacts") or []
                contact = contacts[0] if len(contacts) == 1 else {}
                user_identy = contact.get("wa_id") or contact.get("user_id")
            message_type = message.get("type")
            if message_type == "text":
                text = message.get("text", {}).get("body")

            elif message_type == "button":
                text = message.get("button", {}).get("text")

            elif message_type == "contacts":
                contacts = message.get("contacts", [])
                text = format_contacts(contacts)

            elif message_type in ["image", "video", "audio", "document", "sticker"]:
                media_data = message.get(message_type)
                media_id = media_data["id"]
                media_url = media_data.get("url")
                if not media_url and not text_only:
                    try:
                        media_info = call_api(waba=phone.waba, endpoint=media_id)
                        media_url = media_info.get("url")
                    except Exception:
                        pass

                original_filename = media_data.get("filename")
                extension = _resolve_media_extension(media_data.get("mime_type"), original_filename)
                filename = _media_filename(media_id, extension, original_filename)
                
                text = media_data.get("caption") or ""
                text = text.strip() if text else None

                try:
                    file_url = None if text_only else get_file(
                        media_url, filename, crm, phone.waba, media_id=media_id, phone=phone
                    )
                except TRANSIENT_ERRORS:
                    raise
                except Exception as e:
                    file_url = None
                    msg = f"file not downloaded: {e}"
                    if text:
                        text = f"{text} ({msg})"
                    else:
                        text = f"{filename} ({msg})"

                if file_url:
                    attach = [
                        {
                            "url": file_url,
                            "name": filename,
                        }
                    ]
                elif text_only:
                    text = _file_left_out(text, message_type, filename)
                else:
                    text = text or f"WhatsApp {message_type}: {filename}"
            
            elif message_type == "reaction":
                 reaction = message.get("reaction")
                 text = (reaction or {}).get("emoji") or "WhatsApp reaction removed"

            elif message_type == "edit":
                edit_data = message.get("edit", {})
                edited_message = edit_data.get("message", {})
                edited_type = edited_message.get("type")
                if edited_type == "text":
                    edited_text = (edited_message.get("text") or {}).get("body")
                    text = f"📝: {edited_text}" if edited_text else "Edited:"
                else:
                    text = f"WhatsApp edit: {json.dumps(edit_data, ensure_ascii=False)}"

            elif message_type == "revoke":
                original_id = (message.get("revoke") or {}).get("original_message_id")
                text = f"WhatsApp message revoked: {original_id or message.get('id')}"

            elif message_type == "unsupported":
                error_text = error_message(message)
                text = f"[color=#ff0000]{error_text}[/color]"

            else:
                text = f"WhatsApp {message_type}: {json.dumps(message.get(message_type) or message, ensure_ascii=False)}"

            if not text and not attach:
                text = f"WhatsApp {message_type}: {json.dumps(message, ensure_ascii=False)}"

            if (text or attach) and user_identy:
                if is_standby and text:
                    callback_data = message.get("biz_opaque_callback_data")
                    try:
                        callback_data = json.loads(callback_data) if isinstance(callback_data, str) else callback_data
                    except (TypeError, ValueError):
                        callback_data = None
                    originator = callback_data.get("originator") if isinstance(callback_data, dict) else None
                    if isinstance(originator, str):
                        originator = re.sub(r'[^A-Za-z0-9_-]', '', originator)[:50]
                        if originator:
                            text = f"[b]{originator}:[/b] [br]{text}"
                send_result = send_to_crm(
                    crm,
                    user_identy,
                    text,
                    attachments=attach,
                    message_id=message.get("id"),
                    manager_id=0,
                )
            elif not user_identy:
                logger.warning(
                    "Cannot route message echo without recipient: waba=%s, phone=%s, message=%s",
                    waba_id, phone.phone_id, message.get("id"),
                )
    else:
        raise Exception("this event is not handled")

    return send_result


@shared_task(queue='waba', **RETRY_KWARGS)
def save_approved_templates(id):
    """Load the WABA's templates from Meta, every page: save the approved ones and refresh the local ones whatever
    their status; drop the local ones Meta no longer has. Nothing is changed unless every page was read."""
    waba = Waba.objects.get(id=id)
    payload = {"fields": TEMPLATE_FIELDS, "limit": 100}
    items = []
    while True:
        page = call_api(waba=waba, endpoint=f"{waba.waba_id}/message_templates", payload=payload)
        items += page.get("data") or []
        paging = page.get("paging") or {}
        after = (paging.get("cursors") or {}).get("after")
        if not paging.get("next") or not after:
            break
        payload = {**payload, "after": after}

    returned_ids = {str(item["id"]) for item in items}
    with transaction.atomic():
        local_ids = set(waba.templates.values_list("id", flat=True))
        for item in items:
            if item.get("status") == "APPROVED" or str(item["id"]) in local_ids:
                save_template(waba, item)
        waba.templates.exclude(id__in=returned_ids).delete()
    return len(returned_ids)
