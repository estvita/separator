import hashlib
import ipaddress
import json
import logging
import secrets
import socket
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from .models import TwentyAccount

CONNECT_TTL = 600
TWENTY_TIMEOUT = (5, 8)
logger = logging.getLogger(__name__)


def _external_url(request, path):
    host = request.get_host()
    hostname = host.split(":", 1)[0]
    scheme = "http" if hostname in {"localhost", "127.0.0.1"} else "https"
    return f"{scheme}://{host}{path}"


def _origin(url):
    parsed = urlsplit(url)
    host = parsed.hostname
    if parsed.username or parsed.password or not host or parsed.port not in (None, 80, 443):
        raise ValueError("Invalid Twenty URL")
    if parsed.scheme == "http" and settings.DEBUG and host in {"127.0.0.1", "localhost"}:
        return f"http://{parsed.netloc}"
    if parsed.scheme != "https":
        raise ValueError("Twenty URL must use HTTPS")
    addresses = {ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, None)}
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("Twenty URL must resolve to public addresses")
    return f"https://{parsed.netloc}"


def _request(method, url, **kwargs):
    _origin(url)
    response = requests.request(method, url, timeout=TWENTY_TIMEOUT, allow_redirects=False, **kwargs)
    response.raise_for_status()
    return response.json()


def _json_body(request):
    try:
        result = json.loads(request.body)
        return result if isinstance(result, dict) else {}
    except (UnicodeDecodeError, ValueError):
        return {}


@csrf_exempt
@require_POST
def start_connection(request):
    body = _json_body(request)
    callback_url = body.get("callback_url")
    ingest_url = body.get("ingest_url")
    app_token = body.get("app_token")
    reconnecting = body.get("reconnecting_account_id")
    try:
        # Twenty passes the connection being reconnected; its externalAccountId is our account id.
        reconnecting_account_id = int(reconnecting) if reconnecting not in (None, "") else None
        workspace_id = str(uuid.UUID(body.get("workspace_id", "")))
        portal_url = _origin(callback_url)
        if _origin(ingest_url) != portal_url:
            raise ValueError("Receiver and callback hosts differ")
        if not urlsplit(ingest_url).path.startswith("/webhooks/server/"):
            raise ValueError("Invalid receiver route")
        if not isinstance(app_token, str) or not 0 < len(app_token) <= 8192:
            raise ValueError("Invalid application token")
    except (TypeError, ValueError, OSError):
        return JsonResponse({"error": "Invalid connection details"}, status=400)
    # The application token is issued by this Twenty server for this workspace only: the app's own route
    # accepts it only there, which proves the workspace without a separate OAuth client. It is not stored.
    try:
        setup = _request("POST", f"{portal_url}/s/separator/setup",
                         headers={"Authorization": f"Bearer {app_token}"}, json={"verify": True})
        if (setup.get("workspaceId") != workspace_id
                or urlsplit(setup.get("routeUrl", "")).path != urlsplit(ingest_url).path):
            raise ValueError("Twenty workspace or receiver mismatch")
        workspace_name = setup.get("workspaceName")
        if not isinstance(workspace_name, str) or len(workspace_name.strip()) > 255:
            raise ValueError("Invalid Twenty workspace name")
        workspace_name = workspace_name.strip()
    except requests.HTTPError as error:
        logger.warning("Twenty connection check failed: HTTP %s", error.response.status_code)
        return JsonResponse({"error": "Twenty did not confirm the workspace"}, status=403)
    except (KeyError, ValueError, OSError, requests.RequestException) as error:
        logger.warning("Twenty connection check failed: %s", type(error).__name__)
        return JsonResponse({"error": "Twenty did not confirm the workspace"}, status=403)
    ticket = secrets.token_urlsafe(32)
    cache.set(f"twenty-connect:{ticket}", {
        "callback_url": callback_url,
        "ingest_url": ingest_url,
        "workspace_id": workspace_id,
        "workspace_name": workspace_name,
        "portal_url": portal_url,
        "reconnecting_account_id": reconnecting_account_id,
    }, timeout=CONNECT_TTL)
    url = _external_url(request, reverse("twenty-connect-authorize", args=[ticket]))
    return JsonResponse({"authorization_url": url})


def _connect_error(request, text):
    messages.error(request, text)
    return redirect("twenty-accounts")


@login_required
@require_http_methods(["GET", "POST"])
def authorize_connection(request, ticket):
    pending = cache.get(f"twenty-connect:{ticket}")
    if not pending:
        return _connect_error(request, _(
            "The Twenty connection request has expired or is invalid. Start the installation in Twenty again."
        ))
    if request.method == "GET":
        return render(request, "twenty/authorize.html", {"portal_url": pending["portal_url"]})
    # Each member of a workspace has their own connection, but all of them belong to one Separator account.
    other_owner = (TwentyAccount.objects.filter(workspace_id=pending["workspace_id"], active=True)
                   .exclude(owner=request.user).values_list("owner_id", flat=True).first())
    if other_owner:
        logger.warning("Twenty workspace %s is already connected by user %s", pending["workspace_id"], other_owner)
        return _connect_error(request, _(
            "This Twenty workspace is already connected to another Separator account. "
            "Sign in to that account or ask its owner to disconnect the workspace."
        ))
    if not cache.delete(f"twenty-connect:{ticket}"):
        return _connect_error(request, _(
            "The Twenty connection request has expired or is invalid. Start the installation in Twenty again."
        ))
    account_id = TwentyAccount.objects.filter(
        pk=pending.get("reconnecting_account_id") or 0, workspace_id=pending["workspace_id"], owner=request.user,
    ).values_list("pk", flat=True).first()
    grant_code = secrets.token_urlsafe(32)
    cache.set(f"twenty-grant:{grant_code}", {
        "account_id": account_id,
        "owner_id": request.user.pk,
        "workspace_id": pending["workspace_id"],
        "workspace_name": pending["workspace_name"],
        "ingest_url": pending["ingest_url"],
        "portal_url": pending["portal_url"],
    }, timeout=CONNECT_TTL)
    callback = urlsplit(pending["callback_url"])
    query = urlencode([*parse_qsl(callback.query), ("code", grant_code)])
    return redirect(urlunsplit((callback.scheme, callback.netloc, callback.path, query, callback.fragment)))


@csrf_exempt
@require_POST
def redeem_connection(request):
    body = _json_body(request)
    code = body.get("code")
    if not isinstance(code, str) or len(code) > 128:
        return JsonResponse({"error": "Invalid code"}, status=400)
    grant = cache.get(f"twenty-grant:{code}")
    if not grant or grant["workspace_id"] != body.get("workspace_id"):
        return JsonResponse({"error": "Invalid connection grant"}, status=403)
    if not cache.add(f"twenty-grant-used:{code}", True, timeout=CONNECT_TTL):
        return JsonResponse({"error": "Grant already used"}, status=403)
    # A new connection gets its own account; a reconnection keeps its account and channels with a new token.
    account = TwentyAccount.objects.filter(pk=grant["account_id"] or 0, owner_id=grant["owner_id"]).first()
    if not account:
        account = TwentyAccount(owner_id=grant["owner_id"], workspace_id=grant["workspace_id"])
    account.instance_url = grant["portal_url"]
    account.workspace_name = grant["workspace_name"]
    account.ingest_url = grant["ingest_url"]
    account.active = False
    access_token = account.issue_token()
    account.save()
    return JsonResponse({
        "account_id": account.pk,
        "handle": account.instance_url,
        "access_token": access_token,
    })


@csrf_exempt
@require_POST
def activate_connection(request):
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return JsonResponse({"error": "Missing bearer token"}, status=401)
    token = authorization[7:].strip()
    digest = hashlib.sha256(token.encode()).hexdigest()
    account = TwentyAccount.objects.filter(token_digest=digest).first()
    if not account or not secrets.compare_digest(account.connection_token or "", token):
        return JsonResponse({"error": "Invalid bearer token"}, status=401)
    member_name = _json_body(request).get("member_name")
    account.active = True
    update_fields = ["active"]
    if isinstance(member_name, str) and member_name.strip():
        account.member_name = member_name.strip()[:255]
        update_fields.append("member_name")
    account.save(update_fields=update_fields)
    return JsonResponse({"ok": True})


@csrf_exempt
@require_POST
def disconnect_connection(request):
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return JsonResponse({"error": "Missing bearer token"}, status=401)
    token = authorization[7:].strip()
    digest = hashlib.sha256(token.encode()).hexdigest()
    account = TwentyAccount.objects.filter(token_digest=digest).first()
    if not account or not secrets.compare_digest(account.connection_token or "", token):
        return JsonResponse({"error": "Invalid bearer token"}, status=401)
    account.active = False
    account.save(update_fields=["active"])
    return JsonResponse({"ok": True})
