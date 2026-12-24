"""The manager bot side of signing in with a code (separator.users.messenger_login).

/start login_<nonce> in the bot, or the code sent as a plain message (when the t.me link does not open the app):
a known Telegram account (or a signed-in user linking Telegram) gets the 6-digit code at once; an unknown one, and any
phone verification, is first asked for its phone number with a request_contact button, and only the sender's own
contact is accepted (https://core.telegram.org/bots/api#keyboardbutton). The user enters the 6-digit code on the site.
A repeat (the code sent again, a retried task) gets the same 6-digit code.
"""

from django.conf import settings
from django.contrib import messages
from django.utils import translation
from django.utils.translation import gettext as _

from separator.users import messenger_login

from .models import Account, user_name

TELEGRAM_FIELDS = ("id", "first_name", "last_name", "username")


def _wait_key(manager, telegram_id):
    return f"tg:login:wait:{manager.pk}:{telegram_id}"


def _language(tg_user):
    code = (tg_user.get("language_code") or "").split("-")[0].lower()
    for language, _name in settings.LANGUAGES:
        if language.split("-")[0].lower() == code:
            return language
    return settings.LANGUAGE_CODE


def _serves(manager, data):
    """A nonce still waiting for its 6-digit code, of a site this manager bot serves."""
    return bool(data) and data["state"] in ("pending", "code") and \
        manager.site_profiles.filter(site_id=data["site_id"]).exists()


def on_start(manager, message, nonce):
    from .manager import send

    tg_user = message["from"]
    chat_id = message["chat"]["id"]
    with translation.override(_language(tg_user)):
        data = messenger_login.load(nonce)
        if not _serves(manager, data):
            return _expired(manager, chat_id)
        verify = data["purpose"] == "verify"
        known = bool(data["user_id"]) or Account.objects.filter(telegram_id=tg_user["id"]).exists()
        if data["state"] == "pending" and (verify or not known):
            messenger_login.redis_client.setex(_wait_key(manager, tg_user["id"]), messenger_login.LOGIN_TTL, nonce)
            text = (_("Share your phone number to verify it on the site.") if verify
                    else _("Share your phone number to sign up on the site."))
            send(manager, chat_id, text, reply_markup={
                "keyboard": [[{"text": _("Share phone number"), "request_contact": True}]],
                "resize_keyboard": True,
                "one_time_keyboard": True,
            })
            return "contact requested"
        return _send_code(manager, chat_id, nonce, data, tg_user)


def on_contact(manager, message):
    from .manager import send

    tg_user = message["from"]
    chat_id = message["chat"]["id"]
    contact = message["contact"]
    with translation.override(_language(tg_user)):
        # The key is not deleted: it expires with the nonce, and a repeat finds the same 6-digit code.
        nonce = messenger_login.redis_client.get(_wait_key(manager, tg_user["id"]))
        nonce = nonce.decode() if isinstance(nonce, bytes) else nonce
        data = messenger_login.load(nonce)
        if not _serves(manager, data):
            return _expired(manager, chat_id)
        if contact.get("user_id") != tg_user["id"]:
            send(manager, chat_id, _("Send your own phone number with the button below."))
            return "foreign contact"
        return _send_code(manager, chat_id, nonce, data, tg_user, phone=contact.get("phone_number"))


def _send_code(manager, chat_id, nonce, data, tg_user, phone=None):
    from .manager import send

    telegram = {k: tg_user.get(k) for k in TELEGRAM_FIELDS}
    otp = messenger_login.confirm(nonce, data, "telegram", phone=phone, name=user_name(tg_user), telegram=telegram)
    if not otp:
        return _expired(manager, chat_id)
    send(manager, chat_id, messenger_login.code_message(data, otp), reply_markup={"remove_keyboard": True})
    return "code sent"


def _expired(manager, chat_id):
    from .manager import send

    send(manager, chat_id, _("The sign-in link has expired: open the sign-in page on the site again."),
         reply_markup={"remove_keyboard": True})
    return "login expired"


def unlink(request):
    user = request.user
    if not user.email:
        messages.error(request, _("Add an email address before unlinking Telegram: otherwise you cannot sign in."))
        return
    Account.objects.filter(user=user).delete()
    messages.success(request, _("Telegram is unlinked."))
