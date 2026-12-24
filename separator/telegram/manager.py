"""Manager bot: users create their bots without copying a token (Managed Bots).

https://core.telegram.org/bots/features#managed-bots
A manager bot is a ManagerBot row; a site uses the one chosen in its site profile, one bot may serve several sites.
1. The account page opens t.me/<manager>?start=<nonce>; the nonce identifies the account user and the site host.
2. The manager answers with a request_managed_bot button; the user creates a bot in Telegram.
3. The managed_bot update gives the new bot; its token comes from getManagedBotToken.
The same bot signs users in on the site: /start login_<nonce> and contacts go to separator.telegram.login.
"""

import json
import logging
import secrets

import redis
from django.conf import settings
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.translation import gettext as _

from separator.users import messenger_login

from . import login
from .client import BotApi
from .models import Bot
from .services import connect_bot, refresh_token

logger = logging.getLogger("django")
redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)

LINK_TTL = 15 * 60
OWNER_TTL = 60 * 60


def start_link(manager, user, host):
    """t.me link that starts bot creation for the account user."""
    nonce = secrets.token_urlsafe(16)
    redis_client.setex(f"tg:link:{nonce}", LINK_TTL, json.dumps({"user_id": user.id, "host": host}))
    return f"https://t.me/{manager.username}?start={nonce}"


def send(manager, chat_id, text, **params):
    return BotApi(manager.token).call("sendMessage", {"chat_id": chat_id, "text": text, **params})


def owner_key(manager, creator_id):
    return f"tg:owner:{manager.pk}:{creator_id}"


def process_update(manager, update):
    if "managed_bot" in update:
        return managed_bot(manager, update["managed_bot"])
    message = update.get("message") or {}
    if (message.get("chat") or {}).get("type") != "private":
        return "skipped"
    if "contact" in message:
        return login.on_contact(manager, message)
    text = (message.get("text") or "").strip()
    is_start = text.startswith("/start")
    # The sign-in code comes with /start from the t.me link, or as a message when the link does not open the app.
    payload = text.partition(" ")[2].strip() if is_start else text
    if payload.startswith(messenger_login.CODE_PREFIX):
        # A malformed code is never looked up: it gets the "expired" answer.
        return login.on_start(manager, message, messenger_login.parse_code(payload))
    if is_start:
        return start(manager, message, payload)
    return "skipped"


def start(manager, message, nonce):
    chat_id = message["chat"]["id"]
    link = redis_client.get(f"tg:link:{nonce}") if nonce else None
    if not link:
        send(manager, chat_id, _("Open the «Create bot» link from your account page."))
        return "no link"
    redis_client.delete(f"tg:link:{nonce}")
    redis_client.setex(owner_key(manager, message["from"]["id"]), OWNER_TTL, link)
    send(manager, chat_id, _("Press the button below to create a bot for your CRM."), reply_markup={
        "keyboard": [[{"text": _("Create bot"), "request_managed_bot": {"request_id": 1}}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    })
    return "button sent"


def managed_bot(manager, data):
    creator_id = data["user"]["id"]
    bot_id = data["bot"]["id"]
    token = BotApi(manager.token).call("getManagedBotToken", {"user_id": bot_id})

    bot = Bot.objects.filter(bot_id=bot_id).first()
    if bot:
        refresh_token(bot, token)
        return "token refreshed"

    key = owner_key(manager, creator_id)
    link = redis_client.get(key)
    if not link:
        send(manager, creator_id,
             _("The account is unknown: open the «Create bot» link from your account page again."))
        return "owner unknown"
    link = json.loads(link)
    owner = get_user_model().objects.get(pk=link["user_id"])
    bot = connect_bot(owner, token, link["host"], managed=True)
    redis_client.delete(key)
    url = f"https://{link['host']}{reverse('telegram-bot', args=[bot.bot_id])}"
    send(manager, creator_id,
         _("Bot @%(bot)s is connected. Link it to a CRM line: %(url)s") % {"bot": bot.username, "url": url},
         reply_markup={"remove_keyboard": True})
    return "bot connected"
