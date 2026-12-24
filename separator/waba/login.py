"""Sign-in codes sent by WhatsApp to the technical number of a site (users.SiteProfile.whatsapp_phone).

A text message login_<nonce> on such a number gives the nonce of separator.users.messenger_login the sender's number
(WhatsApp vouches for it) and is answered in WhatsApp with the 6-digit code instead of going to the CRM; every other
message, and a code sent to a number of no site, goes on as usual. A repeat (Meta delivers a webhook again, a task is
retried) gets the same 6-digit code. Linking Telegram is not done here: such a code gets the "expired" answer.
"""

import logging

from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext as _

from separator.users import messenger_login

logger = logging.getLogger("django")


def intercept(phone, value):
    """Messages of the webhook value left for the CRM after the sign-in codes are handled."""
    messages = value.get("messages") or []
    codes = []
    for message in messages:
        if message.get("type") == "text":
            nonce = messenger_login.parse_code((message.get("text") or {}).get("body"))
            if nonce:
                codes.append((message, nonce))
    if not codes:
        return messages
    site_ids = set(phone.site_profiles.values_list("site_id", flat=True))
    if not site_ids:
        return messages
    contacts = value.get("contacts") or []
    for message, nonce in codes:
        # A user with a WhatsApp username may hide the number: then only the BSUID (user_id) is known.
        sender = message.get("from") or message.get("from_user_id")
        contact = next((item for item in contacts if sender and sender in (item.get("wa_id"), item.get("user_id"))),
                       contacts[0] if len(contacts) == 1 else {})
        handle(phone, site_ids, nonce, wa_id=message.get("from") or contact.get("wa_id"),
               bsuid=message.get("from_user_id") or contact.get("user_id"),
               name=(contact.get("profile") or {}).get("name") or "")
    handled = {id(message) for message, _nonce in codes}
    return [message for message in messages if id(message) not in handled]


def handle(phone, site_ids, nonce, wa_id=None, bsuid=None, name=""):
    digits = "".join(filter(str.isdigit, str(wa_id or "")))
    recipient = digits or bsuid
    data = messenger_login.load(nonce)
    with translation.override((data or {}).get("language") or settings.LANGUAGE_CODE):
        expired = _("The code has expired: open the sign-in page on the site again.")
        if not data or data["state"] not in ("pending", "code") or data["site_id"] not in site_ids \
                or data["purpose"] == "link":
            _reply(phone, recipient, expired)
            return "login expired"
        if not digits:
            _reply(phone, recipient, _("WhatsApp did not share your phone number: sign in with Telegram or email."))
            return "phone hidden"
        otp = messenger_login.confirm(nonce, data, "whatsapp", phone=f"+{digits}", name=name)
        if not otp:
            _reply(phone, recipient, expired)
            return "login expired"
        _reply(phone, recipient, messenger_login.code_message(data, otp))
        return "code sent"


def _reply(phone, recipient, text):
    """A free reply: the user has just written, the customer service window is open."""
    from .outbound import _waba_recipient_fields
    from .utils import call_api

    if not recipient:
        logger.warning("WhatsApp sign-in reply has no recipient")
        return
    try:
        result = call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/messages", method="post", payload={
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            **_waba_recipient_fields(recipient),
            "type": "text",
            "text": {"body": text},
        })
        if isinstance(result, dict) and result.get("error"):
            logger.warning("WhatsApp sign-in reply failed: %s", result)
    except Exception:
        logger.exception("WhatsApp sign-in reply failed")
