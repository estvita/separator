"""Sign-in, sign-up, linking Telegram and phone verification with a code sent from a messenger (Telegram or WhatsApp).

1. /accounts/messenger/ makes a nonce, keeps it in the session and shows the code login_<nonce> (start).
2. The user sends login_<nonce> from a messenger to a channel of the site profile (users.SiteProfile):
   - Telegram: the manager bot (telegram_manager_bot), see separator.telegram.login. A new account shares its contact
     there: only the sender's own contact is accepted.
   - WhatsApp: the technical WABA number (whatsapp_phone), see separator.waba.login. WhatsApp itself vouches for the
     sender's number, so no contact step is needed.
   The channel keeps the sender's account on the nonce and answers it with a 6-digit code (confirm).
3. The user enters the 6-digit code on the page (submit), which finishes the flow (finish): signs the user in, signs a
   new user up (no email, no password, the phone from the messenger), links Telegram or verifies the profile phone.
The 6-digit code reaches only the messenger account that sent login_<nonce>: whoever shows their login_<nonce> to
someone else and gets it sent from that person's messenger does not get the code, and neither does a forged webhook.
Accounts are never matched by an unverified phone: a phone that another user has stops the sign-up, and WhatsApp signs
in only the account whose phone is verified (users.User.phone_verified).
"""

import json
import re
import secrets
from urllib.parse import quote

import qrcode
import redis
from allauth.account import app_settings as allauth_settings
from allauth.account.adapter import get_adapter
from allauth.account.internal.flows.login import record_authentication
from allauth.account.utils import perform_login
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import translation
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from phonenumber_field.phonenumber import PhoneNumber
from qrcode.image.svg import SvgPathImage

from separator.telegram.models import Account

from .models import SiteProfile

redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)

LOGIN_TTL = 10 * 60
MAX_ATTEMPTS = 5
START_LIMIT = 30  # new codes a minute from one IP: every code is a key in Redis
CODE_PREFIX = "login_"
CODE_RE = re.compile(r"^login_([A-Za-z0-9_-]{16,64})$")
SESSION_KEY = "messenger_login"
CHANNELS = ("telegram", "whatsapp")
CHANNEL_LABELS = {"telegram": "Telegram", "whatsapp": "WhatsApp"}


def _key(nonce):
    return f"login:code:{nonce}"


def _attempts_key(nonce):
    return f"login:attempts:{nonce}"


def load(nonce):
    raw = redis_client.get(_key(nonce)) if nonce else None
    return json.loads(raw) if raw else None


def _save(nonce, data):
    redis_client.setex(_key(nonce), LOGIN_TTL, json.dumps(data))


def parse_code(text):
    """Nonce of a code login_<nonce> sent as a message, or None."""
    match = CODE_RE.match((text or "").strip())
    return match.group(1) if match else None


# ---- channels of the site --------------------------------------------------------


def channels(request):
    """{"telegram": ManagerBot or None, "whatsapp": waba.Phone or None} of the site of the request."""
    profile = SiteProfile.for_request(request)
    manager = profile.telegram_manager_bot if profile else None
    phone = profile.whatsapp_phone if profile else None
    return {
        "telegram": manager if manager and manager.is_active and manager.username else None,
        "whatsapp": phone if phone and phone.phone and phone.waba_id else None,
    }


def telegram_link(manager, code):
    return f"https://t.me/{manager.username}?start={code}"


def telegram_web_link(manager, code):
    """Telegram Web opened on the bot with /start <code>: tgaddr takes a tg:// link (https://web.telegram.org/k/)."""
    return "https://web.telegram.org/k/#?tgaddr=" + quote(f"tg://resolve?domain={manager.username}&start={code}", safe="")


def whatsapp_link(phone, code):
    return f"https://wa.me/{''.join(filter(str.isdigit, phone.phone))}?text={code}"


def whatsapp_web_link(phone, code):
    return f"https://web.whatsapp.com/send?phone={''.join(filter(str.isdigit, phone.phone))}&text={code}"


def qr_svg(url):
    """Inline SVG QR code of the link, scaled by CSS: a phone camera opens the messenger with the code."""
    image = qrcode.make(url, image_factory=SvgPathImage, border=2)
    svg = image.to_string(encoding="unicode")
    return mark_safe(re.sub(r'^<svg width="[^"]*" height="[^"]*"', '<svg class="w-100 h-auto" role="img"', svg))


# ---- messenger side ---------------------------------------------------------------


def confirm(nonce, data, channel, phone=None, name="", telegram=None):
    """The messenger account that sent login_<nonce>: the 6-digit code to answer it with.

    A repeat by the same account (a webhook delivered again, a task retried, the code sent twice) gets the same code;
    another account gets None: the nonce belongs to the account that sent it first."""
    sender = _sender(channel, phone, telegram)
    if data["state"] == "code":
        return data["otp"] if _sender(data["channel"], data["phone"], data["telegram"]) == sender else None
    data.update(state="code", channel=channel, phone=phone, name=name or "", telegram=telegram,
                otp=f"{secrets.randbelow(10 ** 6):06d}")
    _save(nonce, data)
    return data["otp"]


def _sender(channel, phone, telegram):
    return (channel, telegram["id"] if channel == "telegram" else phone)


def code_message(data, otp):
    """The messenger's answer with the 6-digit code, in the active language."""
    return _("Code for %(site)s: %(code)s. Enter it on the site. Do not share it with anyone.") % {
        "site": data["domain"], "code": otp}


# ---- site ----------------------------------------------------------------------


def current(request):
    """(nonce, data) of the code this session waits for, or (None, None)."""
    nonce = request.session.get(SESSION_KEY)
    data = load(nonce)
    if not data:
        request.session.pop(SESSION_KEY, None)
        return None, None
    return nonce, data


def may_start(request):
    """Whether the IP of the request may get another new code (START_LIMIT a minute).

    allauth rate limits skip GET requests, and the code page makes codes on GET."""
    key = f"login:starts:{get_adapter().get_client_ip(request)}"
    starts = redis_client.incr(key)
    redis_client.expire(key, 60)
    return starts <= START_LIMIT


def start(request, user=None, next_url="", purpose="login", session=True):
    """(nonce, data) of the code login_<nonce> for the site of the request: sign-in, or for the signed-in user linking
    Telegram or verifying the phone (purpose).

    A code of this session for the same purpose is kept: the code the user already sent stays the one that counts.
    session=False (the amoCRM widget frame, which has no cookies) makes a new code and leaves the session alone: the
    caller keeps the nonce itself."""
    profile = SiteProfile.for_request(request)
    site_id = profile.site_id if profile else None
    user_id = user.pk if user else None
    if session:
        nonce, data = current(request)
        if data and data["site_id"] == site_id and data["user_id"] == user_id and data["purpose"] == purpose:
            return nonce, data
    nonce = secrets.token_urlsafe(16)
    data = {
        "state": "pending",
        "site_id": site_id,
        "domain": profile.site.domain if profile else request.get_host().split(":")[0],
        "user_id": user_id,
        "purpose": purpose,
        "next": next_url or "",
        "language": translation.get_language() or settings.LANGUAGE_CODE,
    }
    _save(nonce, data)
    if session:
        request.session[SESSION_KEY] = nonce
    return nonce, data


def restart(request, nonce, data, session=True):
    """(nonce, data) of a new code for the same flow (sign-in, linking or verification), the old one dropped.

    A code answered by one messenger belongs to that chat (confirm): when the user turns to another messenger, the
    page gives a new code instead of one that messenger would refuse."""
    _discard(nonce)
    fresh = {key: data[key] for key in ("site_id", "domain", "user_id", "purpose", "next", "language")}
    fresh["state"] = "pending"
    nonce = secrets.token_urlsafe(16)
    _save(nonce, fresh)
    if session:
        request.session[SESSION_KEY] = nonce
    return nonce, fresh


def page(available, nonce, data, chosen=None):
    """Context of the code page: the code login_<nonce>, the ways to send it (the chosen messenger only, when it is
    one of them), the other messengers (channel, label) and the messenger that answered with the 6-digit code."""
    code = f"{CODE_PREFIX}{nonce}"
    purpose = data["purpose"]
    ways = []
    if available["whatsapp"] and purpose != "link":
        phone = available["whatsapp"]
        url = whatsapp_link(phone, code)
        ways.append({"channel": "whatsapp", "name": phone.phone,
                     "contact_url": f"https://wa.me/{''.join(filter(str.isdigit, phone.phone))}",
                     "url": url, "web_url": whatsapp_web_link(phone, code), "qr": qr_svg(url)})
    if available["telegram"]:
        manager = available["telegram"]
        url = telegram_link(manager, code)
        ways.append({"channel": "telegram", "name": f"@{manager.username}",
                     "contact_url": f"https://t.me/{manager.username}",
                     "url": url, "web_url": telegram_web_link(manager, code), "qr": qr_svg(url)})
    others = []
    if any(way["channel"] == chosen for way in ways):
        others = [{"channel": way["channel"], "label": CHANNEL_LABELS[way["channel"]]}
                  for way in ways if way["channel"] != chosen]
        ways = [way for way in ways if way["channel"] == chosen]
    return {
        "code": code,
        "purpose": purpose,
        "ways": ways,
        "others": others,
        # Where the 6-digit code went, once a messenger answered.
        "sent_to": CHANNEL_LABELS[data["channel"]] if data["state"] == "code" else None,
    }


def submit(request, nonce, data, otp):
    """The 6-digit code entered on the page: (redirect URL, None) when it finishes the flow, or (None, error)."""
    error = check(nonce, data, otp)
    if not load(nonce):
        request.session.pop(SESSION_KEY, None)
    if error:
        return None, error
    return finish(request, data), None


def check(nonce, data, otp):
    """The 6-digit code entered on the page: None when it is right (the nonce is used up then), or the error.

    MAX_ATTEMPTS wrong codes drop the nonce: the user starts again with a new login_<nonce>."""
    if data["state"] != "code":
        return _("First send the code above from the messenger: it answers with the code to enter here.")
    # Only ASCII digits: compare_digest refuses other characters.
    if not secrets.compare_digest(re.sub(r"[^0-9]", "", otp or ""), data["otp"]):
        key = _attempts_key(nonce)
        attempts = redis_client.incr(key)
        redis_client.expire(key, LOGIN_TTL)
        if attempts < MAX_ATTEMPTS:
            return _("Wrong code.")
        _discard(nonce)
        return _("Too many wrong codes: start again.")
    # One request finishes a nonce: a double submit must not sign a user up twice.
    if not redis_client.delete(_key(nonce)):
        return _("The code has expired: start again.")
    redis_client.delete(_attempts_key(nonce))
    return None


def _discard(nonce):
    redis_client.delete(_key(nonce), _attempts_key(nonce))


def finish(request, data):
    if data["purpose"] == "verify":
        return _verify(request, data)
    if data["purpose"] == "link":
        return _link(request, data)
    user, signup, error = login_account(request, data)
    if error:
        messages.error(request, error)
        return reverse("account_login")
    return _login(request, user, data, signup=signup)


def login_account(request, data):
    """The account a sign-in code proves: (user, signup, None), or (None, False, error).

    Telegram finds the account by its Telegram id; WhatsApp by the phone, which WhatsApp itself verifies. A messenger
    account of no user signs up: no email, no password, the phone from the messenger."""
    if data["channel"] == "telegram":
        telegram = data["telegram"]
        account = Account.objects.select_related("user").filter(telegram_id=telegram["id"]).first()
        if account:
            _store_profile(account, telegram, data["name"])
            return _active(account.user)
        return _signup(request, data)

    phone = _phone(data.get("phone"))
    if not phone:
        return None, False, _("WhatsApp did not give a valid phone number.")
    users = list(get_user_model().objects.filter(phone_number=phone, phone_verified=True, is_active=True)[:2])
    if len(users) > 1:
        return None, False, _("Several accounts have this phone number. Sign in with your email.")
    if users:
        return _active(users[0])
    return _signup(request, data)


def _active(user):
    if not user.is_active:
        return None, False, _("This account is inactive.")
    return user, False, None


def _signup(request, data):
    channel = data["channel"]
    phone = _phone(data.get("phone"))
    if not phone:
        return None, False, _("%(channel)s did not give a valid phone number.") % {
            "channel": CHANNEL_LABELS[channel]}
    User = get_user_model()
    if User.objects.filter(phone_number=phone).exists():
        if channel == "telegram":
            return None, False, _(
                "An account with this phone number already exists. Sign in with your email and link Telegram "
                "on your profile page."
            )
        return None, False, _(
            "An account with this phone number already exists, but the number is not verified. Sign in with "
            "your email and verify the phone number on your profile page."
        )
    if not get_adapter().is_open_for_signup(request):
        return None, False, _("Sign up is closed.")

    profile = SiteProfile.for_request(request)
    telegram = data.get("telegram")
    name = data.get("name") or ""
    with transaction.atomic():
        user = User(email=None, phone_number=phone, phone_verified=True, name=name[:255] or None,
                    site=profile.site if profile else None)
        user.set_unusable_password()
        user.save()
        if telegram:
            _store_profile(Account(user=user, telegram_id=telegram["id"]), telegram, name)
    return user, True, None


def _login(request, user, data, signup=False):
    if data["channel"] == "telegram":
        uid = str(data["telegram"]["id"])
    else:
        uid = str(_phone(data.get("phone")))
    record_authentication(request, user, method=data["channel"], uid=uid)
    # Allauth stages still run (MFA); email verification does not apply: the messenger confirmed the account.
    response = perform_login(request, user, email_verification=allauth_settings.EmailVerificationMethod.NONE,
                             redirect_url=data.get("next") or None, signup=signup)
    return response.get("Location") or reverse("account_login")


def _link(request, data):
    if not request.user.is_authenticated or request.user.pk != data["user_id"]:
        messages.error(request, _("Sign in again to link Telegram."))
        return reverse("account_login")
    profile_url = reverse("users:update")
    telegram = data.get("telegram")
    if data["channel"] != "telegram" or not telegram:
        messages.error(request, _("Send the code to the Telegram bot to link Telegram."))
        return profile_url
    if Account.objects.filter(telegram_id=telegram["id"]).exclude(user=request.user).exists():
        messages.error(request, _("This Telegram account is linked to another user."))
        return profile_url
    account = Account.objects.filter(user=request.user).first() or Account(user=request.user)
    account.telegram_id = telegram["id"]
    _store_profile(account, telegram, data["name"])
    messages.success(request, _("Telegram is linked: you can sign in with it."))
    return profile_url


def _verify(request, data):
    if not request.user.is_authenticated or request.user.pk != data["user_id"]:
        messages.error(request, _("Sign in again to verify your phone number."))
        return reverse("account_login")
    user = request.user
    profile_url = reverse("users:update")
    channel = CHANNEL_LABELS[data["channel"]]
    phone = _phone(data.get("phone"))
    if not phone:
        messages.error(request, _("%(channel)s did not give a valid phone number.") % {"channel": channel})
        return profile_url
    User = get_user_model()
    if User.objects.filter(phone_number=phone, phone_verified=True).exclude(pk=user.pk).exists():
        messages.error(request, _("This phone number is verified in another account."))
        return profile_url
    replaced = user.phone_number != phone
    user.phone_number = phone
    user.phone_verified = True
    user.save(update_fields=["phone_number", "phone_verified"])
    if replaced:
        messages.success(request, _("The phone number is replaced with the one from %(channel)s and verified.") % {
            "channel": channel})
    else:
        messages.success(request, _("The phone number is verified."))
    telegram = data.get("telegram")
    # Linking Telegram for sign-in comes along when the user has none and the account is free.
    if telegram and not Account.objects.filter(Q(user=user) | Q(telegram_id=telegram["id"])).exists():
        _store_profile(Account(user=user, telegram_id=telegram["id"]), telegram, data["name"])
    return profile_url


def _store_profile(account, telegram, name):
    account.username = telegram.get("username") or ""
    account.name = (name or "")[:255]
    account.save()


def _phone(raw):
    """Messengers send the phone without '+' as a rule."""
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        phone = PhoneNumber.from_string(raw if raw.startswith("+") else f"+{raw}")
    except Exception:
        return None
    return phone if phone.is_valid() else None
