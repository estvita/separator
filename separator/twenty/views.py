import hashlib
import hmac
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from separator.knot import channels as knot_channels
from separator.knot import crm as knot_crm
from separator.knot.models import Knot

from .models import TwentyAccount
from .media import validate_attachment_url


def _external_id(result, fallback):
    if hasattr(result, "json"):
        result = result.json()
    if isinstance(result, dict):
        if result.get("error"):
            raise ValueError(str(result["error"]))
        data = result.get("data") or result
        if isinstance(data, dict):
            value = data.get("uuid") or data.get("id")
            if value:
                return str(value)
            messages = data.get("messages") or []
            if messages and isinstance(messages[0], dict) and messages[0].get("id"):
                return str(messages[0]["id"])
            key = data.get("key")
            if isinstance(key, dict) and key.get("id"):
                return str(key["id"])
        message_ids = result.get("message_ids") or []
        if message_ids:
            return str(message_ids[0])
    return f"separator:{fallback}"


def _account(request, active_only=True):
    """The Twenty connection that owns the request's bearer token, or None."""
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return None
    token = authorization[7:].strip()
    digest = hashlib.sha256(token.encode()).hexdigest()
    accounts = TwentyAccount.objects.filter(token_digest=digest)
    if active_only:
        accounts = accounts.filter(active=True)
    account = accounts.first()
    if account and not hmac.compare_digest(account.connection_token or "", token):
        return None
    return account


def _account_knot(request):
    """(account, knot, None) for a request about one knot of the token's connection, or (.., .., error response)."""
    account = _account(request)
    if not account:
        return None, None, Response({"error": "Invalid bearer token"}, status=401)
    data = request.data
    if not isinstance(data, dict):
        return account, None, Response({"error": "Invalid JSON body"}, status=400)
    try:
        knot_id = int(data.get("knot"))
    except (TypeError, ValueError):
        return account, None, Response({"error": "Invalid knot"}, status=400)
    knot = Knot.objects.filter(pk=knot_id, twenty_account=account).first()
    if not knot:
        return account, None, Response({"error": "Knot is not linked to this Twenty account"}, status=403)
    return account, knot, None


class TwentyStatusView(APIView):
    """Health of a connection for Twenty's connection check: whether Separator still knows it and its channels."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        account = _account(request, active_only=False)
        if not account:
            return Response({"error": "Invalid bearer token"}, status=401)
        knots = list(Knot.objects.filter(twenty_account=account).order_by("pk"))
        return Response({
            "active": account.active,
            "knots": len(knots),
            "expired": [knot.label for knot in knots if knot.is_expired()],
        })


class TwentyReadView(APIView):
    """A member read a conversation in Twenty: the client gets a read receipt where the channel supports it."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        _, knot, error = _account_knot(request)
        if error:
            return error
        thread = request.data.get("thread")
        message_id = request.data.get("message_id")
        if not isinstance(thread, str) or not thread:
            return Response({"error": "Invalid thread"}, status=400)
        if message_id is not None and not isinstance(message_id, str):
            return Response({"error": "Invalid message id"}, status=400)
        if knot.is_expired():
            return Response({"read": False})
        return Response({"read": knot_channels.mark_read(knot, thread, message_id)})


class TwentyTemplatesView(APIView):
    """Approved message templates of a knot, for the Twenty template action."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        _, knot, error = _account_knot(request)
        if error:
            return error
        return Response({"templates": knot_channels.templates(knot)})


class TwentySendView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        account, knot, error = _account_knot(request)
        if error:
            return error
        data = request.data
        thread = data.get("thread")
        text = data.get("text")
        template = data.get("template")
        if template is not None:
            if not isinstance(template, dict) or not isinstance(template.get("name"), str):
                return Response({"error": "Invalid template"}, status=400)
            params = template.get("params") or {}
            if not isinstance(params, dict):
                return Response({"error": "Invalid template params"}, status=400)
            text = knot_channels.template_code(knot, template["name"], template.get("lang"), params)
            if not text:
                return Response({"error": "The channel has no such approved template"}, status=422)
        if isinstance(text, str) and knot_channels.foreign_template(knot, text):
            return Response({"error": "Template belongs to another channel"}, status=403)
        idempotency_key = data.get("idempotency_key")
        files = data.get("files", [])
        if not isinstance(thread, str) or not thread or not isinstance(text, str):
            return Response({"error": "Invalid thread or text"}, status=400)
        if not isinstance(idempotency_key, str) or not 0 < len(idempotency_key) <= 128:
            return Response({"error": "Invalid idempotency key"}, status=400)
        if not isinstance(files, list) or len(files) > 10:
            return Response({"error": "Invalid files"}, status=400)
        if knot.is_expired():
            knot_crm.target(knot).send_error(thread, "Subscription has expired")
            return Response({"error": "Subscription has expired"}, status=403)
        parsed_ingest = urlsplit(account.ingest_url)
        origin = f"{parsed_ingest.scheme}://{parsed_ingest.netloc}"
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get("link"), str):
                return Response({"error": "Invalid file"}, status=400)
            try:
                validate_attachment_url(item["link"], origin)
            except ValueError:
                return Response({"error": "File URL must use the Twenty origin"}, status=400)

        key = "twenty-send:" + hashlib.sha256(f"{account.pk}:{idempotency_key}".encode()).hexdigest()
        existing = cache.get(key)
        if isinstance(existing, dict):
            return Response(existing, status=422 if existing.get("error") else 200)
        if not cache.add(key, "pending", timeout=86400):
            return Response({"error": "Message is already being sent"}, status=409)

        msg = {
            "client": thread,
            "chat_id": thread,
            "text": text,
            "raw_text": text,
            "shortcode_text": text,
            "files": [
                {"link": item["link"], "source_link": item["link"], "allowed_origin": origin,
                 "name": item.get("name") or "file", "mime": item.get("mime")}
                for item in files
            ],
            "crm_user_id": None,
        }
        task = SimpleNamespace(request=SimpleNamespace(retries=0), max_retries=0)
        try:
            result = knot_channels.send_from_crm(task, knot, knot_crm.target(knot), msg)
            external_id = _external_id(result, idempotency_key)
        except ValueError as exc:
            error = {"error": str(exc)}
            cache.set(key, error, timeout=86400)
            return Response(error, status=422)
        except Exception:
            cache.delete(key)
            raise

        response = {"external_id": external_id, "sent_at": datetime.now(timezone.utc).isoformat()}
        cache.set(key, response, timeout=86400)
        return Response(response)


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def accounts_page(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action in {"link", "unlink", "calls"}:
            try:
                knot_id = int(request.POST.get("knot_id"))
                # Disconnecting messages concerns the channel's own connection, not the one chosen in the list.
                account_id = None if action == "unlink" else int(request.POST.get("account_id"))
            except (TypeError, ValueError):
                messages.error(request, "Invalid account or channel")
                return redirect("twenty-accounts")
            knot = get_object_or_404(Knot.objects.owned(owner=request.user), pk=knot_id)
            if action == "unlink":
                if knot.twenty_account_id and knot.twenty_account.owner_id == request.user.pk:
                    knot.twenty_account = None
                    knot.save(update_fields=["twenty_account"])
                    messages.success(request, "Channel disconnected from Twenty")
                return redirect("twenty-accounts")
            account = get_object_or_404(TwentyAccount, pk=account_id, owner=request.user)
            if action == "link":
                if not account.active:
                    messages.error(request, _("Twenty connection is inactive"))
                elif knot.line_id or knot.amo_source_id or (knot.twenty_account_id and knot.twenty_account_id != account.pk):
                    messages.error(request, "This channel is already connected to another CRM")
                else:
                    knot.twenty_account = account
                    knot.full_clean()
                    knot.save(update_fields=["twenty_account"])
                    messages.success(request, "Channel connected to Twenty")
            elif action == "calls":
                if not account.active:
                    messages.error(request, _("Twenty connection is inactive"))
                elif not knot.waba_phone_id or knot.waba_phone.type != "cloud":
                    messages.error(request, "Invalid account or channel")
                else:
                    from .phone import connect_phone

                    try:
                        connect_phone(knot.waba_phone, account)
                    except Exception as error:
                        messages.error(request, str(error))
                    else:
                        messages.success(request, _("Calls connected to Twenty"))
        return redirect("twenty-accounts")

    accounts = list(TwentyAccount.objects.filter(owner=request.user).order_by("pk"))
    active_accounts = [account for account in accounts if account.active]
    knots = list(
        Knot.objects.owned(owner=request.user)
        .select_related("twenty_account", "waba_phone__twenty_call_route")
        .order_by("pk")
    )
    for knot in knots:
        route = getattr(knot.waba_phone, "twenty_call_route", None) if knot.waba_phone_id else None
        knot.twenty_calls_account_id = (
            route.account_id if route and knot.waba_phone.call_dest == "twenty" else None
        )
    return render(request, "twenty/accounts.html", {
        "accounts": accounts,
        "active_accounts": active_accounts,
        "knots": knots,
    })
