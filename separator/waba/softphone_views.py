"""The softphone page /waba/phone/ and its API (separator.waba.softphone).

The page opens either for a signed-in separator user (operator user:<id>) or from a link with a ticket that another
module made for its operator (e.g. a Twenty workspace member). Inside a CRM frame the browser may refuse our cookies,
so the page keeps a signed session token in its own JavaScript and sends it in the X-Phone-Session header.
"""

import logging
import os
import subprocess
import tempfile

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.contrib.staticfiles import finders
from django.core import signing
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils.csp import CSP
from django.utils import translation
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from . import softphone, tasks
from .models import WebCall

logger = logging.getLogger("django")

MAX_RECORDING = 100 * 1024 * 1024


def _texts():
    return {
        "connected": _("Online"),
        "connecting": _("Connecting…"),
        "offline": _("Offline: reconnecting"),
        "incoming": _("Incoming WhatsApp call"),
        "outgoing": _("Outgoing WhatsApp call"),
        "answer": _("Answer"),
        "decline": _("Decline"),
        "hangup": _("Hang up"),
        "calling": _("Calling…"),
        "ringing": _("Ringing…"),
        "talking": _("Talking"),
        "taken": _("Another operator answered the call"),
        "ended": _("Call ended"),
        "rejected": _("The client declined the call"),
        "failed": _("Could not connect the call"),
        "mic": _("Allow the microphone to make and answer calls"),
        "micOff": _("Microphone off"),
        "session": _("The link has expired. Open the softphone again."),
        "line": _("Line"),
        "errors": {
            "permission": _("The client has not allowed calls from your business in WhatsApp."),
            "limit": _("WhatsApp call limit exceeded"),
            "busy": _("Finish the current call first"),
            "line": _("Choose the number to call from"),
            "number": _("Enter a phone number"),
            "expired": _("The calls subscription of this number has expired"),
            "meta": _("WhatsApp refused the call"),
        },
    }


def _frame_policy(origins):
    policy = dict(settings.SECURE_CSP)
    ancestors = list(policy.get("frame-ancestors", [CSP.SELF]))
    policy["frame-ancestors"] = ancestors + [origin for origin in origins if origin not in ancestors]
    return policy


THEMES = ("light", "dark")
ASSETS = ("css/softphone.css", "js/softphone.js")


def _asset_version():
    """Changes with the page's CSS and JS: the CDN and browsers cache static files for hours."""
    times = []
    for path in ASSETS:
        found = finders.find(path)
        if found:
            times.append(os.path.getmtime(found))
    return str(int(max(times))) if times else ""


def _language(value):
    """The page language for a CRM's locale (en, ru-RU, fr-FR...): ours with the same language, else English, the
    base language. None without a locale: the request language stays."""
    value = (value or "").strip().lower().replace("_", "-")
    if not value:
        return None
    codes = [code for code, _name in settings.LANGUAGES]
    for code in codes:
        if code.lower() == value or code.lower().split("-")[0] == value.split("-")[0]:
            return code
    return next((code for code in codes if code.lower().startswith("en")), settings.LANGUAGE_CODE)


@never_cache
@require_GET
def phone_page(request):
    language = _language(request.GET.get("lang"))
    if language:
        with translation.override(language):
            return _phone_page(request)
    return _phone_page(request)


def _phone_page(request):
    ticket = request.GET.get("t")
    if ticket:
        try:
            key = softphone.read_ticket(ticket)
        except (signing.BadSignature, KeyError, TypeError):
            return render(request, "waba/softphone_denied.html", {"expired": True}, status=403)
    elif request.user.is_authenticated:
        key = f"user:{request.user.pk}"
    else:
        return redirect_to_login(request.get_full_path())
    operator = softphone.resolve(key)
    if not operator:
        return render(request, "waba/softphone_denied.html", {"expired": False}, status=403)
    response = render(request, "waba/softphone.html", {
        "session": softphone.make_session(operator.key),
        "operator": operator,
        "embedded": request.GET.get("embedded") == "1",
        "theme": request.GET.get("theme") if request.GET.get("theme") in THEMES else "",
        "crm": operator.key.partition(":")[0],
        "site_host": request.get_host(),
        "asset_version": _asset_version(),
        "dial": "".join(ch for ch in request.GET.get("dial", "") if ch.isdigit())[:20],
        "has_lines": bool(operator.phone_ids),
        "texts": _texts(),
    })
    # Frames from the operator's CRM only; FrameAncestorsMiddleware keeps a policy that is already set.
    response._csp_config = _frame_policy(operator.frame_origins)
    return response


def _operator(request):
    try:
        key = softphone.read_session(request.headers.get("X-Phone-Session", ""))
    except (signing.BadSignature, KeyError, TypeError):
        return None
    return softphone.resolve(key)


@csrf_exempt
@never_cache
@require_POST
def phone_session(request):
    """The page asks where to connect: a WebSocket ticket and the operator's numbers."""
    operator = _operator(request)
    if not operator:
        return JsonResponse({"error": "session expired"}, status=401)
    ticket = softphone.make_ws_ticket(operator.key)
    return JsonResponse({
        # A path: the page connects over its own scheme (behind the proxy the request here may look like http).
        "ws_url": f"/ws/waba/phone/?ticket={ticket}",
        "lines": softphone.lines(operator),
        "operator": operator.name,
    })


def remux_webm(upload):
    """Browser recording -> webm with duration and seek cues; the audio is not re-encoded."""
    with tempfile.TemporaryDirectory() as tmp:
        source = os.path.join(tmp, "call.webm")
        target = os.path.join(tmp, "out.webm")
        with open(source, "wb") as fh:
            for chunk in upload.chunks():
                fh.write(chunk)
        subprocess.run(
            # Only a local matroska/webm file: an uploaded playlist or other format must not make ffmpeg read
            # other files or URLs.
            ["ffmpeg", "-nostdin", "-y", "-protocol_whitelist", "file", "-f", "matroska", "-i", source, "-vn",
             "-c:a", "copy", "-f", "webm", target],
            check=True, capture_output=True, timeout=300,
        )
        with open(target, "rb") as fh:
            return fh.read()


@csrf_exempt
@require_POST
def recording_upload(request, call_id):
    """The softphone that held the call uploads its recording."""
    operator = _operator(request)
    if not operator:
        return JsonResponse({"error": "session expired"}, status=401)
    record = WebCall.objects.select_related("phone").filter(pk=call_id, operator=operator.key).first()
    upload = request.FILES.get("file")
    if not record or not upload:
        return JsonResponse({"error": "call or file not found"}, status=404)
    if not record.phone.web_recording:
        return JsonResponse({"error": "recording is disabled"}, status=403)
    if upload.size > MAX_RECORDING:
        return JsonResponse({"error": "file is too large"}, status=413)
    try:
        data = remux_webm(upload)
    except subprocess.SubprocessError as error:
        logger.warning("softphone: recording conversion failed for %s: %s", record.pk, error)
        return JsonResponse({"error": "conversion failed"}, status=422)
    softphone.save_recording(record, data)
    # The softphone uploads right after hangup, often before Meta's terminate webhook: a call still in progress
    # is finished by the webhook, with its final status and duration.
    if WebCall.objects.filter(pk=record.pk, ended_at__isnull=False).exists():
        tasks.finish_web_call.delay(str(record.pk))
    return JsonResponse({"status": "ok"})


@never_cache
@require_GET
def recording_download(request):
    """Subscribers (CRMs) fetch a recording by the signed link of softphone.recording_url."""
    try:
        call_id = softphone.read_recording_token(request.GET.get("t", ""))
    except (signing.BadSignature, KeyError, TypeError):
        return HttpResponse("Link expired or invalid", status=403)
    record = WebCall.objects.filter(pk=call_id).select_related("recording").first()
    recording = getattr(record, "recording", None) if record else None
    if not recording:
        return HttpResponse("Recording not found", status=404)
    response = HttpResponse(bytes(recording.data), content_type="audio/webm")
    response["Content-Disposition"] = f'attachment; filename="{record.pk}.webm"'
    return response

