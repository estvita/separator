"""Files passed to CRMs by link: one URL, /media/temp/?<token>, served by any node.

Two kinds of token:
- proxy token (`proxy_url`): a signed payload naming a file in the channel (`kind` = waba | telegram); the file
  is fetched from the channel at request time, so it does not depend on the node where the link was made;
- local file token (`separator.bitrix.utils.save_temp_file`): a signed path under MEDIA_ROOT/temp.
"""

import logging
import os
import time
from urllib.parse import unquote

import requests
from django.conf import settings
from django.core import signing
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, StreamingHttpResponse

logger = logging.getLogger("django")

SALT = "media-proxy"
ATTEMPTS = 3


def ttl():
    return getattr(settings, "BITRIX_TEMP_FILE_TTL", 1800)


def proxy_url(host, kind, filename, **payload):
    """Link to a channel file, fetched when the CRM opens it; None without a host."""
    token = signing.dumps({"kind": kind, "filename": filename or "file", **payload}, salt=SALT)
    base_url = getattr(settings, "BITRIX_TEMP_FILE_BASE_URL", "").strip().rstrip("/")
    if base_url:
        return f"{base_url}/media/temp/?{token}"
    if not host:
        return None
    host = host.replace("http://", "").replace("https://", "").strip("/")
    return f"https://{host}/media/temp/?{token}"


def _openers():
    from separator.telegram.services import open_media as telegram_media
    from separator.waba.utils import open_media as waba_media

    return {"waba": waba_media, "telegram": telegram_media}


def serve(request):
    token = unquote(request.META.get("QUERY_STRING", ""))
    try:
        payload = signing.loads(token, max_age=ttl(), salt=SALT)
    except signing.SignatureExpired:
        return HttpResponseForbidden("Link expired")
    except signing.BadSignature:
        return _serve_local(token)
    return _serve_proxy(payload)


def _serve_local(token):
    try:
        relative_path = signing.TimestampSigner().unsign(token, max_age=ttl())
    except signing.SignatureExpired:
        return HttpResponseForbidden("Link expired")
    except signing.BadSignature:
        return HttpResponseForbidden("Invalid signature")
    file_path = os.path.join(settings.MEDIA_ROOT, "temp", relative_path)
    if not os.path.exists(file_path):
        raise Http404("File does not exist")
    return FileResponse(open(file_path, "rb"), filename=os.path.basename(file_path))


def _serve_proxy(payload):
    opener = _openers().get(payload.get("kind"))
    if not opener:
        raise Http404("Invalid media link")
    filename = payload.get("filename") or "file"

    upstream = None
    last_error = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            upstream = opener(payload)
            break
        except requests.RequestException as exc:
            last_error = exc
            if attempt < ATTEMPTS:
                time.sleep(attempt)
    if upstream is None:
        logger.error("Media proxy failed: %s error=%s", payload, last_error)
        return HttpResponse("Media proxy failed", status=502)

    def stream():
        try:
            for chunk in upstream.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    content_type = upstream.headers.get("Content-Type") or "application/octet-stream"
    response = StreamingHttpResponse(stream(), content_type=content_type)
    if upstream.headers.get("Content-Length"):
        response["Content-Length"] = upstream.headers["Content-Length"]
    response["Content-Disposition"] = upstream.headers.get(
        "Content-Disposition", f'attachment; filename="{filename}"',
    )
    return response
