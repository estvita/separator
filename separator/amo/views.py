import hashlib
import json
import logging
import re
import subprocess

from urllib.parse import urlencode

import requests
from allauth.account.models import EmailAddress
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.cache import cache
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from phonenumber_field.phonenumber import to_python

from separator.users import messenger_login
from separator.waba import softphone
from separator.waba.models import WebCall

from . import auth, calls, chats, client, tasks
from .models import Account, AccountUser, App, Installation, Route
from .numbers import (
    available_installations, chat_installations, connect_chat, connect_phone, default_source_choices, disconnect_chat,
    disconnect_phone, set_default_source,
)

logger = logging.getLogger("django")

AMO_ORIGIN = re.compile(r"^https://[a-z0-9-]+\.(amocrm\.ru|amocrm\.com|kommo\.com)$")
AMO_DOMAIN = re.compile(r"^[a-z0-9-]+\.(amocrm\.ru|amocrm\.com|kommo\.com)$")
# Authorization window of each CRM the installation from our site can go to.
OAUTH_URLS = {"amocrm": "https://www.amocrm.ru/oauth", "kommo": "https://www.kommo.com/oauth"}
CONNECT_SALT = "amo-connect"
CONNECT_MAX_AGE = 3600
# Widget iframe session (installation + amoCRM user), proven by the amoCRM disposable token. Sent only in POST
# bodies (never in URLs, so never in access logs) and re-signed on every page, so it lapses after idle minutes.
WIDGET_SALT = "amo-widget"
WIDGET_MAX_AGE = 900
# Link from the confirmation email: installation + amoCRM user + email.
CONFIRM_SALT = "amo-confirm"
CONFIRM_MAX_AGE = 86400
# Sign-in from the widget: the password is checked, the 2FA code is still due (installation + amoCRM user + user).
MFA_SALT = "amo-widget-mfa"
MFA_MAX_AGE = 300
# Sign-in from the widget with a messenger code: the nonce of the code (installation + amoCRM user + nonce). The frame
# has no session, so the nonce travels in this signed field; the code itself lives LOGIN_TTL in Redis.
MESSENGER_SALT = "amo-widget-messenger"
# Confirmation emails: per amoCRM user, per recipient address, per installation a day.
MAIL_INTERVAL = 60
MAIL_ADDRESS_INTERVAL = 600
MAIL_DAILY_LIMIT = 20


def _routes_prefetch():
    return Prefetch(
        "routes",
        queryset=Route.objects.filter(phone__call_dest="amo").select_related("phone").order_by("phone__phone"),
    )


def can_edit_route(user, route):
    """Call settings of a number belong to the number's owner."""
    return user.is_active and (user.is_superuser or route.phone.owner_id == user.pk)


@login_required
def installations(request):
    """The user's amoCRM accounts, like /portals for Bitrix24."""
    items = (
        Installation.objects.for_user(request.user)
        .select_related("account", "app")
        .prefetch_related(_routes_prefetch())
        .order_by("account__domain")
    )
    return render(request, "amo/installations.html", {"installations": items, "apps": site_apps(request)})


def site_apps(request):
    """amoCRM apps offered on the current site: the apps of this site and the apps without a site."""
    domain = request.get_host().split(":")[0]
    return App.objects.filter(Q(site__domain__iexact=domain) | Q(site__isnull=True)).order_by("name")


@login_required
@require_POST
def channel_chat(request, knot_id):
    """amoCRM tab of a channel page: send the channel's messages to an amoCRM account or stop it."""
    from django.utils.http import url_has_allowed_host_and_scheme
    from separator.knot.models import Knot

    knot = get_object_or_404(Knot.objects.select_related("amo_source__installation__account"), pk=knot_id)
    back = request.POST.get("next") or "/"
    if not url_has_allowed_host_and_scheme(back, {request.get_host()}):
        back = "/"
    if not request.user.is_superuser and knot.owner_id != request.user.pk:
        messages.error(request, _("This channel belongs to another user."))
        return redirect(back)
    installation_id = request.POST.get("installation") or ""
    try:
        if installation_id:
            installation = get_object_or_404(chat_installations(request.user, knot.service), pk=installation_id)
            connect_chat(knot, installation)
            messages.success(request, _("Messages go to %(domain)s") % {"domain": installation.account.domain})
        elif disconnect_chat(knot):
            messages.success(request, _("Messages are disconnected from amoCRM"))
    except ValueError as error:
        messages.error(request, str(error))
    return redirect(back)


@login_required
def account_detail(request, installation_id):
    """An amoCRM account: connection details and call settings of each WhatsApp number routed to it."""
    installation = get_object_or_404(
        Installation.objects.for_user(request.user).select_related("account", "app").prefetch_related(
            _routes_prefetch()
        ),
        pk=installation_id,
    )
    if request.method == "POST" and "default_source" in request.POST:
        source = default_source_choices(installation, request.user).filter(
            pk=request.POST.get("default_source") or None
        ).first()
        if source:
            set_default_source(source)
            messages.success(request, _("%(number)s is the default number for messages from amoCRM") % {
                "number": source.name})
        else:
            messages.error(request, _("Only the number owner can make it the default one."))
        return redirect("amo:account", installation_id=installation.pk)
    if request.method == "POST":
        route = get_object_or_404(Route.objects.select_related("phone"), pk=request.POST.get("route"),
                                  installation=installation)
        if can_edit_route(request.user, route):
            route.save_call_settings(request.POST)
            messages.success(request, _("Settings of %(phone)s saved") % {"phone": route.phone.phone})
        else:
            messages.error(request, _("Only the number owner can change these settings."))
        return redirect("amo:account", installation_id=installation.pk)

    routes = [(route, can_edit_route(request.user, route)) for route in installation.routes.all()]
    return render(request, "amo/account_detail.html", {
        "installation": installation, "routes": routes,
        "chat_sources": default_source_choices(installation, request.user),
        "default_source": installation.sources.filter(is_default=True).first(),
    })


@login_required
def connect(request):
    """Install from our site: the authorization window of the chosen CRM (amoCRM or Kommo) for the chosen app, with
    the user signed into `state`. The callback tells the CRM by the account domain, so nothing is stored here."""
    app = get_object_or_404(site_apps(request), pk=request.GET.get("app") or None)
    oauth_url = OAUTH_URLS.get(request.GET.get("platform") or "amocrm")
    if not oauth_url:
        raise Http404
    state = signing.dumps(request.user.pk, salt=CONNECT_SALT)
    return redirect(oauth_url + "?" + urlencode({
        "client_id": app.client_id, "state": state, "mode": "popup",
    }))


def _state_user(state):
    if not state:
        return None
    try:
        user_id = signing.loads(state, salt=CONNECT_SALT, max_age=CONNECT_MAX_AGE)
    except signing.BadSignature:
        return None
    return get_user_model().objects.filter(pk=user_id).first()


def assign_owner(installation, user):
    """Bind an installation and its account to a user unless someone else already owns them."""
    if installation.owner_id and installation.owner_id != user.pk and not user.is_superuser:
        return False
    Installation.objects.filter(pk=installation.pk).update(owner=user)
    Account.objects.filter(pk=installation.account_id, owner__isnull=True).update(owner=user)
    return True


def _installed_lead(request, app, user):
    """Lead "App installed" in our Bitrix24, as for Bitrix24 apps: without a phone it waits for the profile form."""
    from separator.bitrix.auth import prepare_app_open

    prepare_app_open(request, app, user, installed_app=app.name)


@require_GET
def oauth(request, code):
    """Redirect URI of an App: ?code=&referer=[&state=] after the account admin grants access."""
    app = get_object_or_404(App, code=code)
    if request.GET.get("error"):
        return HttpResponse("Access was not granted", status=400)
    auth_code = request.GET.get("code")
    domain = (request.GET.get("referer") or "").lower()
    if not auth_code or not AMO_DOMAIN.match(domain):
        return HttpResponse("Invalid authorization request", status=400)

    tokens = client.exchange_code(app, domain, auth_code)
    info = client.get_account(domain, tokens["access_token"])
    account, _created = Account.objects.update_or_create(
        account_id=info["id"],
        defaults={"subdomain": info.get("subdomain") or domain.split(".")[0], "domain": domain,
                  "amojo_id": info.get("amojo_id") or ""},
    )
    installation, _created = Installation.objects.get_or_create(app=app, account=account)
    client._store_tokens(installation, tokens)
    if app.widget_code:
        try:
            client.configure_widget(installation, app.widget_code)
        except client.AmoError as error:
            logger.warning("amo: widget %s not configured in %s: %s", app.widget_code, domain, error)
    if app.has_chats:
        # amoCRM detaches the chat channel on uninstall: attach it again on every install.
        try:
            chats.connect(installation)
        except client.AmoError as error:
            logger.warning("amo: chat channel not connected to %s: %s", domain, error)

    # Owner: only the user signed into `state` (install started from our site). The browser session is not trusted:
    # anyone can send a logged-in user here with their own authorization code. Installs from amoMarket get no owner;
    # the widget links them later by email.
    owner = _state_user(request.GET.get("state"))
    if owner and not installation.owner_id:
        assign_owner(installation, owner)
    if owner and info.get("current_user_id"):
        # The token belongs to the amoCRM user who granted access (current_user_id of GET /api/v4/account), and
        # that user is logged in here as `owner`: link them so the widget opens without the email step.
        AccountUser.objects.get_or_create(
            account=account, amo_user_id=int(info["current_user_id"]), defaults={"user": owner}
        )
    if owner:
        _installed_lead(request, app, owner)
        messages.success(request, _("amoCRM account %(domain)s connected") % {"domain": domain})
        return redirect("amo:installations")
    return HttpResponse(f"{app.name} connected to {domain}")


@csrf_exempt
@require_http_methods(["GET", "POST"])
def hook(request):
    """Integration webhook URL: GET is the disconnect hook, POST the Chats API hook of the channel."""
    return chat_hook(request) if request.method == "POST" else disconnect(request)


def disconnect(request):
    """Disconnect hook: GET account_id, client_uuid, signature (HMAC-SHA256 of 'client_uuid|account_id')."""
    account_id = request.GET.get("account_id")
    app = auth.verify_disconnect(request.GET.get("client_uuid"), account_id, request.GET.get("signature"))
    if not app:
        return HttpResponse(status=403)
    installations = Installation.objects.filter(app=app, account__account_id=int(account_id))
    removed = list(installations.values_list("pk", flat=True))
    installations.update(active=False, access_token=None, refresh_token=None, expires_at=None)
    calls.close_widgets(removed)
    return HttpResponse("ok")


def _cors(request, response):
    origin = request.headers.get("Origin", "")
    if AMO_ORIGIN.match(origin):
        response["Access-Control-Allow-Origin"] = origin
        response["Access-Control-Allow-Headers"] = "X-Auth-Token, Content-Type"
        response["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        response["Vary"] = "Origin"
    return response


def _widget_installation(request):
    """Installation and amoCRM user of the widget request authenticated with the disposable token."""
    app, claims = auth.verify_disposable_token(request.headers.get("X-Auth-Token", ""))
    installation = Installation.objects.filter(
        app=app, account__account_id=int(claims["account_id"]), active=True
    ).first()
    return installation, int(claims["user_id"])


def chat_hook(request):
    """Chats API v2 hook: a manager message from amoCRM, sent to the channel's webhook URL as is. The body names
    the amojo account; the installation is the one whose channel secret matches X-Signature (HMAC-SHA1 of the
    body). amoCRM waits at most 5 seconds and never retries, so the message is queued and 200 returned at once."""
    body = request.body
    try:
        data = json.loads(body)
    except ValueError:
        return HttpResponse(status=400)
    signature = request.headers.get("X-Signature", "")
    installations = Installation.objects.select_related("app").filter(
        account__amojo_id=str(data.get("account_id") or ""), active=True
    ).exclude(scope_id="")
    installation = next((
        item for item in installations
        if chats.verify_webhook(item.app, body, signature) or chats.verify_webhook(item.app, body.strip(), signature)
    ), None)
    if not installation:
        return HttpResponse(status=403)
    if data.get("message"):
        tasks.process_chat_hook.delay(installation.scope_id, data)
    return HttpResponse("ok")


@csrf_exempt
def widget_ticket(request):
    """Widget -> one-time ticket for the WebSocket (browsers cannot send headers on WebSocket)."""
    if request.method == "OPTIONS":
        return _cors(request, HttpResponse())
    if request.method != "POST":
        return _cors(request, HttpResponse(status=405))
    try:
        installation, user_id = _widget_installation(request)
    except auth.InvalidToken as error:
        return _cors(request, JsonResponse({"error": str(error)}, status=401))
    if not installation:
        return _cors(request, JsonResponse({"error": "integration is not installed"}, status=404))
    host = installation.app.site.domain if installation.app.site_id else request.get_host()
    ticket = softphone.make_ws_ticket(calls.operator_key(installation.pk, user_id))
    return _cors(request, JsonResponse({"ws_url": f"wss://{host}/ws/waba/phone/?ticket={ticket}"}))


@csrf_exempt
def widget_session(request):
    """Widget -> URL of the connect page for its iframe; the signed token replaces cookies inside the frame."""
    if request.method == "OPTIONS":
        return _cors(request, HttpResponse())
    if request.method != "POST":
        return _cors(request, HttpResponse(status=405))
    try:
        installation, amo_user_id = _widget_installation(request)
    except auth.InvalidToken as error:
        return _cors(request, JsonResponse({"error": str(error)}, status=401))
    if not installation:
        return _cors(request, JsonResponse({"error": "integration is not installed"}, status=404))
    return _cors(request, JsonResponse({
        "url": f"{installation.app.base_url}/amo/widget/connect/",
        "token": _widget_token(installation, amo_user_id),
    }))


def _widget_token(installation, amo_user_id):
    return signing.dumps({"i": str(installation.pk), "u": amo_user_id}, salt=WIDGET_SALT)


def _widget_session(token):
    """(Installation, amoCRM user id) from a widget iframe token, or (None, None)."""
    try:
        data = signing.loads(token or "", salt=WIDGET_SALT, max_age=WIDGET_MAX_AGE)
    except signing.BadSignature:
        return None, None
    installation = Installation.objects.select_related("account", "app__site").filter(pk=data["i"]).first()
    return installation, data["u"]


def _amo_user_profile(installation, amo_user_id):
    """Name, email and phone of the amoCRM user (admin token of the installation); empty when unavailable.
    with=phone_number adds a top-level phone_number string, "" when the user has none."""
    try:
        data = client.request(installation, "GET", f"/api/v4/users/{amo_user_id}", params={"with": "phone_number"})
    except Exception as error:
        logger.info("amo: user %s profile unavailable: %s", amo_user_id, error)
        return "", "", ""
    return data.get("name") or "", data.get("email") or "", data.get("phone_number") or ""


def _parse_phone(raw):
    """E.164 string of a valid phone, else None. Region KZ as in the signup form."""
    phone = to_python(raw, region="KZ") if raw else None
    return phone.as_e164 if phone and phone.is_valid() else None


@csrf_exempt
@require_POST
def widget_connect(request):
    """Page inside the widget iframe: link the amoCRM user to separator.biz by email, without cookies. Every
    request is a POST carrying the signed token; each page gets a fresh token for its next request."""
    installation, amo_user_id = _widget_session(request.POST.get("token"))
    if not installation:
        return render(request, "amo/widget_connect.html", {"state": "expired"}, status=403)

    linked = AccountUser.objects.select_related("user").filter(
        account=installation.account, amo_user_id=amo_user_id
    ).first()
    context = {"token": _widget_token(installation, amo_user_id), "domain": installation.account.domain}
    if linked and request.POST.get("action") == "logout":
        # Unlink this amoCRM user from the separator.biz account: the frame asks to sign in again. The installation
        # keeps its owner, and other amoCRM users stay linked.
        linked.delete()
        linked = None
        request.POST = QueryDict()
    if linked:
        return _widget_account(request, installation, amo_user_id, linked, context)

    # The ways to sign in of the site, as on its login page: messengers, then email.
    channels = {channel: bool(value) for channel, value in messenger_login.channels(request).items()}
    context["channels"] = {**channels, "any": any(channels.values())}
    step = request.POST.get("step")
    if step in ("messenger", "otp"):
        return _widget_messenger(request, installation, amo_user_id, context)
    if step in ("email", "signup", "signup_email", "password", "code"):
        context.update(
            email=(request.POST.get("email") or "").strip().lower(),
            name=(request.POST.get("name") or "").strip()[:255],
            phone=(request.POST.get("phone") or "").strip()[:32],
        )
        if step == "email":
            context.update(state="login")
            return render(request, "amo/widget_connect.html", context)
        if step in ("signup", "signup_email"):
            # As the site sign-up page: the ways to sign up first, the email link form one click away.
            context.update(state="signup" if step == "signup" and context["channels"]["any"] else "form")
            return render(request, "amo/widget_connect.html", context)
        if step == "password":
            return _widget_password(request, installation, amo_user_id, context)
        return _widget_code(request, installation, amo_user_id, context)

    if "email" not in request.POST:
        # First open: the ways to sign in (straight to the password form when the site has no messenger); the email
        # sign-up is one click away.
        name, email, phone = _amo_user_profile(installation, amo_user_id)
        context.update(state="choose" if context["channels"]["any"] else "login", email=email, name=name, phone=phone)
        return render(request, "amo/widget_connect.html", context)

    email = (request.POST.get("email") or "").strip().lower()
    name = (request.POST.get("name") or "").strip()[:255]
    raw_phone = (request.POST.get("phone") or "").strip()[:32]
    context.update(state="form", email=email, name=name, phone=raw_phone)
    try:
        validate_email(email)
    except ValidationError:
        context.update(error=_("Enter a valid email address."))
        return render(request, "amo/widget_connect.html", context)
    phone = _parse_phone(raw_phone)
    if not phone:
        context.update(error=_("Enter a valid phone number."))
        return render(request, "amo/widget_connect.html", context)
    if not _mail_allowed(installation, amo_user_id, email, name, phone):
        context.update(error=_("Too many requests, try again later."))
        return render(request, "amo/widget_connect.html", context)
    context.update(state="sent", email=email, phone=phone)
    return render(request, "amo/widget_connect.html", context)


@csrf_exempt
@require_POST
def widget_linked(request):
    """Polled by the "check your email" page in the widget iframe: has the amoCRM user confirmed the email yet."""
    installation, amo_user_id = _widget_session(request.POST.get("token"))
    if not installation:
        return JsonResponse({"error": "invalid token"}, status=403)
    linked = AccountUser.objects.filter(account=installation.account, amo_user_id=amo_user_id).exists()
    return JsonResponse({"linked": linked})


def _widget_password(request, installation, amo_user_id, context):
    """Sign-in step 1: the allauth login form checks the password and its rate limits, as the site login does."""
    from allauth.account.forms import LoginForm

    form = LoginForm(request=request, data={"login": context["email"], "password": request.POST.get("password", "")})
    if not form.is_valid():
        context.update(state="login", error=" ".join(error for errors in form.errors.values() for error in errors))
        return render(request, "amo/widget_connect.html", context)
    return _widget_proven(request, installation, amo_user_id, form.user, context)


def _widget_proven(request, installation, amo_user_id, user, context):
    """The password or the messenger proved the user: the 2FA code is still due if the user has 2FA, as on the site."""
    from allauth.mfa.utils import is_mfa_enabled

    if is_mfa_enabled(user):
        mfa = signing.dumps({"i": str(installation.pk), "u": amo_user_id, "uid": user.pk}, salt=MFA_SALT)
        context.update(state="code", mfa=mfa)
        return render(request, "amo/widget_connect.html", context)
    return _widget_signed_in(request, installation, amo_user_id, user, context)


def _widget_messenger(request, installation, amo_user_id, context):
    """Sign-in (and sign-up) with a code sent from a messenger, as on the site (separator.users.messenger_login),
    without the session: the nonce of the code travels in a signed field bound to this frame."""
    available = messenger_login.channels(request)
    channel = request.POST.get("channel") or None
    if not any(available.values()) or (channel and not available.get(channel)):
        return HttpResponse(status=403)
    nonce, data = _frame_code(request.POST.get("login"), installation, amo_user_id)
    error = None
    if request.POST.get("step") == "otp":
        if not data:
            error = _("The code has expired: start again.")
        else:
            error = messenger_login.check(nonce, data, request.POST.get("otp"))
            if not error:
                user, _signup, error = messenger_login.login_account(request, data)
                if user:
                    return _widget_proven(request, installation, amo_user_id, user, context)
                # The code is used up: the reason (a phone of another account, closed sign-up) goes to the start.
                context.update(state="choose", error=error)
                return render(request, "amo/widget_connect.html", context)
            data = messenger_login.load(nonce)
    elif data and data["state"] == "code" and channel and channel != data["channel"]:
        # The code answered by one messenger belongs to that chat: another messenger gets a new code.
        if not messenger_login.may_start(request):
            context.update(state="choose", error=_("Too many sign-in attempts. Try again later."))
            return render(request, "amo/widget_connect.html", context)
        nonce, data = messenger_login.restart(request, nonce, data, session=False)
    if not data:
        if not messenger_login.may_start(request):
            context.update(state="choose", error=_("Too many sign-in attempts. Try again later."))
            return render(request, "amo/widget_connect.html", context)
        nonce, data = messenger_login.start(request, session=False)

    login = signing.dumps({"i": str(installation.pk), "u": amo_user_id, "n": nonce}, salt=MESSENGER_SALT)
    page = messenger_login.page(available, nonce, data, channel)
    for other in page["others"]:
        other["fields"] = {"token": context["token"], "step": "messenger", "channel": other["channel"],
                           "login": login}
    otp = {"token": context["token"], "step": "otp", "login": login}
    if channel:
        otp["channel"] = channel
    context.update(page, state="messenger", error=error, frame={"otp": otp})
    return render(request, "amo/widget_connect.html", context)


def _frame_code(signed, installation, amo_user_id):
    """(nonce, data) of the messenger code of this frame, or (None, None) when there is none or it has expired."""
    try:
        value = signing.loads(signed or "", salt=MESSENGER_SALT, max_age=messenger_login.LOGIN_TTL)
    except signing.BadSignature:
        return None, None
    if value["i"] != str(installation.pk) or value["u"] != amo_user_id:
        return None, None
    data = messenger_login.load(value["n"])
    if not data or data["purpose"] != "login" or data["user_id"]:
        return None, None
    return value["n"], data


def _widget_code(request, installation, amo_user_id, context):
    """Sign-in step 2 for a user with 2FA: a TOTP or recovery code, checked by the allauth form with its limits."""
    from allauth.mfa.base.forms import AuthenticateForm

    try:
        data = signing.loads(request.POST.get("mfa", ""), salt=MFA_SALT, max_age=MFA_MAX_AGE)
    except signing.BadSignature:
        data = None
    if not data or data["i"] != str(installation.pk) or data["u"] != amo_user_id:
        return render(request, "amo/widget_connect.html", {"state": "expired"}, status=403)
    user = get_user_model().objects.filter(pk=data["uid"], is_active=True).first()
    if not user:
        return render(request, "amo/widget_connect.html", {"state": "expired"}, status=403)
    form = AuthenticateForm(user=user, data={"code": request.POST.get("code", "")})
    if not form.is_valid():
        context.update(state="code", mfa=request.POST.get("mfa"), error=" ".join(form.errors.get("code", [])))
        return render(request, "amo/widget_connect.html", context)
    form.save()
    return _widget_signed_in(request, installation, amo_user_id, user, context)


def _widget_signed_in(request, installation, amo_user_id, user, context):
    """The password (and the code) proved the user: link the amoCRM user and open the widget settings at once."""
    with transaction.atomic():
        _owned, new_owner = _link_amo_user(installation, amo_user_id, user)
    if new_owner:
        _installed_lead(request, installation.app, user)
    linked = AccountUser.objects.select_related("user").get(account=installation.account, amo_user_id=amo_user_id)
    # The settings page reads its own fields from POST ("phone" is a number id there); the sign-in form carries the
    # amoCRM profile phone under that name. Open the settings as a plain first visit of the linked user.
    request.POST = QueryDict()
    return _widget_account(request, installation, amo_user_id, linked, context)


def _link_amo_user(installation, amo_user_id, user):
    """Link the amoCRM user to the separator.biz user and give them the installation unless someone else owns it.
    Returns (owned, new_owner): new_owner when the installation (from amoMarket) had no owner until now."""
    had_owner = bool(installation.owner_id)
    AccountUser.objects.update_or_create(account=installation.account, amo_user_id=amo_user_id, defaults={"user": user})
    owned = assign_owner(installation, user)
    return owned, owned and not had_owner


def _mail_allowed(installation, amo_user_id, email, name, phone):
    """Send the confirmation unless a limit says otherwise. False only for the daily limit of the installation;
    a repeat within the per-user or per-address interval is skipped silently (the earlier email is still valid)."""
    if not cache.add(f"amo:connect-mail:{installation.pk}:{amo_user_id}", 1, MAIL_INTERVAL):
        return True
    address = hashlib.sha256(email.encode()).hexdigest()
    if not cache.add(f"amo:connect-mail-to:{address}", 1, MAIL_ADDRESS_INTERVAL):
        return True
    daily = f"amo:connect-mail-day:{installation.pk}"
    cache.add(daily, 0, 86400)
    if cache.incr(daily) > MAIL_DAILY_LIMIT:
        return False
    _send_confirmation(installation, amo_user_id, email, name, phone)
    return True


def _widget_account(request, installation, amo_user_id, linked, context):
    """Linked amoCRM user: their WhatsApp numbers, routing each to one of their amoCRM accounts, and per-number
    call settings. Everything is checked against the linked separator.biz user."""
    from separator.waba.models import Phone

    user = linked.user
    if not user.is_active:
        return render(request, "amo/widget_connect.html", {"state": "expired"}, status=403)
    service = installation.app.service
    chat_accounts = chat_installations(user, service)
    if service == "olx":
        return _widget_olx(request, installation, amo_user_id, user, chat_accounts, context)
    # Messages: every number of the user; calls: only Cloud API numbers (Business App numbers cannot take calls).
    all_phones = (
        Phone.objects.filter(owner=user)
        .select_related("amo_route__installation__account", "knot__amo_source", "knot__line")
        .order_by("phone")
    )
    phones = all_phones.filter(type="cloud")
    accounts = available_installations(user) if installation.app.telephony else Installation.objects.none()
    data = request.POST
    view = data.get("view", "")
    tab = "calls" if installation.app.telephony and data.get("tab") == "calls" else "messages"
    phone_id = data.get("phone") or ""
    phone = all_phones.filter(pk=phone_id).first() if phone_id.isdigit() else None
    if phone_id and not phone:
        return HttpResponse(status=403)
    calls_request = view == "phone" or "installation" in data or data.get("action") == "settings"
    if phone and calls_request and phone.type != "cloud":
        return HttpResponse(status=403)

    action = request.POST.get("action")
    if action in ("connect", "settings") and not phone:
        return HttpResponse(status=403)
    if action == "default_source":
        source = default_source_choices(installation, user).filter(
            pk=request.POST.get("default_source") or None
        ).first()
        if not source:
            return HttpResponse(status=403)
        set_default_source(source)
        context["message"] = _("%(number)s is the default number for messages from amoCRM") % {
            "number": source.name}
    if action == "connect" and "chat_installation" in request.POST:
        denied = _apply_chat(phone.knot, request.POST.get("chat_installation") or "", chat_accounts, context,
                             phone.phone)
        if denied:
            return denied
    if action == "connect" and "installation" in request.POST:
        installation_id = request.POST.get("installation") or ""
        target = accounts.filter(pk=installation_id).first() if installation_id else None
        if installation_id and not target:
            return HttpResponse(status=403)
        try:
            if target:
                connect_phone(phone, target)
                context["message"] = _("Calls of %(phone)s go to %(domain)s") % {
                    "phone": phone.phone, "domain": target.account.domain}
            elif disconnect_phone(phone):
                context["message"] = _("%(phone)s is disconnected from amoCRM") % {"phone": phone.phone}
            else:
                context["message"] = _("%(phone)s was not connected to amoCRM") % {"phone": phone.phone}
        except Exception as error:
            logger.warning("amo: saving the route of %s from the widget failed: %s", phone.phone, error)
            context["error"] = _("Could not save %(phone)s: %(error)s") % {
                "phone": phone.phone, "error": str(error)[:300]}
        phone = all_phones.get(pk=phone.pk)
    elif action == "settings":
        route = Route.objects.filter(phone=phone).first() if phone else None
        if not route:
            return HttpResponse(status=403)
        route.save_call_settings(request.POST)
        context["message"] = _("Settings of %(phone)s saved") % {"phone": phone.phone}
        view = "phone"

    context.update(
        state="linked", service=service, email=str(user), view=view, tab=tab, phones=phones,
        all_phones=all_phones, accounts=accounts,
        chat_accounts=chat_accounts, telephony=installation.app.telephony, current=installation, phone=phone,
        chat_sources=default_source_choices(installation, user),
        default_source=installation.sources.filter(is_default=True).first(),
        route=Route.objects.filter(phone=phone).select_related("installation__account").first() if phone else None,
    )
    return render(request, "amo/widget_connect.html", context)


def _apply_chat(knot, installation_id, chat_accounts, context, label):
    """Messages of a channel -> chosen amoCRM account, or off. Returns a 403 response for a foreign account."""
    target = chat_accounts.filter(pk=installation_id).first() if installation_id else None
    if installation_id and not target:
        return HttpResponse(status=403)
    try:
        if target:
            connect_chat(knot, target)
            context["message"] = _("Messages of %(channel)s go to %(domain)s") % {
                "channel": label, "domain": target.account.domain}
        elif disconnect_chat(knot):
            context["message"] = _("Messages of %(channel)s are disconnected from amoCRM") % {"channel": label}
    except Exception as error:
        logger.warning("amo: saving messages of %s from the widget failed: %s", label, error)
        context["error"] = _("Could not save %(channel)s: %(error)s") % {"channel": label, "error": str(error)[:300]}
    return None


def _widget_olx(request, installation, amo_user_id, user, chat_accounts, context):
    """OLX app: the user's OLX accounts and where their messages go."""
    from separator.knot.models import Knot

    accounts = (
        Knot.objects.owned(owner=user)
        .of_service("olx")
        .select_related("olx_user", "amo_source", "line")
        .order_by("olx_user__name", "olx_user__olx_id")
    )
    if request.POST.get("action") == "chat":
        account_id = request.POST.get("account") or ""
        account = accounts.filter(pk=account_id).first() if account_id.isdigit() else None
        if not account:
            return HttpResponse(status=403)
        denied = _apply_chat(account, request.POST.get("chat_installation") or "", chat_accounts, context,
                             account.label)
        if denied:
            return denied
    context.update(
        state="linked", service="olx", email=str(user), olx_accounts=accounts, chat_accounts=chat_accounts,
        current=installation,
    )
    return render(request, "amo/widget_connect.html", context)


def _send_confirmation(installation, amo_user_id, email, name, phone):
    from separator.users.adapters import AccountAdapter

    token = signing.dumps(
        {"i": str(installation.pk), "u": amo_user_id, "e": email, "n": name, "p": phone}, salt=CONFIRM_SALT
    )
    AccountAdapter().send_mail("amo/email/connect", email, {
        "link": f"{installation.app.base_url}/amo/confirm/?{urlencode({'token': token})}",
        "domain": installation.account.domain,
    })


def _login(request, user):
    from separator.users.tasks import assign_site

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    assign_site(request, user)


@require_http_methods(["GET", "POST"])
def confirm(request):
    """Link from the email. GET only shows what is being linked (mail scanners open links on their own); the
    button POSTs: the address is proven, so create or reuse the account, link and log in."""
    token = request.POST.get("token", "") if request.method == "POST" else request.GET.get("token", "")
    try:
        data = signing.loads(token, salt=CONFIRM_SALT, max_age=CONFIRM_MAX_AGE)
    except signing.BadSignature:
        messages.error(request, _("The link has expired. Request a new one from amoCRM."))
        return redirect("amo:installations")
    installation = get_object_or_404(Installation.objects.select_related("account", "app"), pk=data["i"])
    if request.method == "GET":
        return render(request, "amo/confirm.html", {
            "token": token, "email": data["e"], "domain": installation.account.domain,
        })
    User = get_user_model()

    with transaction.atomic():
        user = User.objects.filter(email__iexact=data["e"]).first()
        if not user:
            user = User.objects.create_user(email=data["e"], password=None, name=data.get("n") or None)
        if not user.is_active:
            messages.error(request, _("This account is inactive."))
            return redirect("amo:installations")
        has_primary = EmailAddress.objects.filter(user=user, primary=True).exists()
        address, _created = EmailAddress.objects.get_or_create(
            user=user, email__iexact=data["e"], defaults={"email": data["e"], "primary": not has_primary}
        )
        if not address.verified:
            address.verified = True
            address.save(update_fields=["verified"])
        phone = _parse_phone(data.get("p"))
        if phone and not user.phone_number and not User.objects.filter(phone_number=phone).exists():
            # Same rule as the signup form: one user per number; an existing phone is never overwritten.
            user.phone_number = phone
            user.save(update_fields=["phone_number"])
        owned, new_owner = _link_amo_user(installation, data["u"], user)

    _login(request, user)
    if new_owner:
        # Installed from amoMarket: the owner becomes known only now.
        _installed_lead(request, installation.app, user)
    if owned:
        messages.success(request, _("amoCRM account %(domain)s connected") % {"domain": installation.account.domain})
    else:
        messages.error(request, _("This amoCRM account is already linked to another user."))
    return redirect("amo:installations")


@csrf_exempt
@require_POST
def amo_login(request):
    """"Open the cabinet" from the widget: a form POST with the frame token logs in the separator.biz user linked
    to this amoCRM user. The token proves the amoCRM user, so no CSRF cookie (the form comes from amoCRM)."""
    installation, amo_user_id = _widget_session(request.POST.get("token"))
    if not installation:
        messages.error(request, _("The link has expired. Open it again from amoCRM."))
        return redirect("amo:installations")
    linked = AccountUser.objects.select_related("user").filter(
        account=installation.account, amo_user_id=amo_user_id
    ).first()
    if not linked or not linked.user.is_active:
        raise Http404
    if request.user != linked.user:
        _login(request, linked.user)
    # Only fixed targets: the field comes from a cross-site form.
    if request.POST.get("to") == "waba":
        return redirect("waba")
    return redirect("amo:installations")


@csrf_exempt
def recording_upload(request, call_id):
    """The widget uploads the browser recording of a call it answered or placed."""
    from separator.waba.softphone_views import MAX_RECORDING, remux_webm

    if request.method == "OPTIONS":
        return _cors(request, HttpResponse())
    if request.method != "POST":
        return _cors(request, HttpResponse(status=405))
    try:
        installation, user_id = _widget_installation(request)
    except auth.InvalidToken as error:
        return _cors(request, JsonResponse({"error": str(error)}, status=401))
    upload = request.FILES.get("file")
    call = (
        WebCall.objects.select_related("phone").filter(pk=call_id, operator=calls.operator_key(installation.pk, user_id))
        .first() if installation else None
    )
    if not call or not upload:
        return _cors(request, JsonResponse({"error": "call or file not found"}, status=404))
    if not call.phone.web_recording:
        return _cors(request, JsonResponse({"error": "recording is disabled"}, status=403))
    if upload.size > MAX_RECORDING:
        return _cors(request, JsonResponse({"error": "file is too large"}, status=413))
    try:
        softphone.save_recording(call, remux_webm(upload))
    except subprocess.SubprocessError as error:
        logger.warning("amo: recording conversion failed for %s: %s", call.pk, error)
        return _cors(request, JsonResponse({"error": "conversion failed"}, status=422))
    # The widget uploads right after hangup, often before Meta's terminate webhook: a call still in progress is
    # finished by the webhook, with its final status and duration.
    if WebCall.objects.filter(pk=call.pk, ended_at__isnull=False).exists():
        from separator.waba.tasks import finish_web_call

        finish_web_call.delay(str(call.pk))
    return _cors(request, JsonResponse({"status": "ok"}))
