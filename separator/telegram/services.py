"""Connecting and disconnecting Telegram bots; files of their chats for CRM links."""

from django.apps import apps
from django.db import transaction
from django.http import Http404
from django.urls import reverse

from separator.knot import media as knot_media

from .client import BOT_UPDATES, MANAGER_UPDATES, BotApi, TelegramError
from .models import Bot


class BotOwnedError(Exception):
    pass


def webhook_url(host):
    return f"https://{host}{reverse('api:telegram-list')}"


def set_webhook(bot, host=None):
    url = webhook_url(host) if host else bot.webhook_url
    BotApi(bot.token).call("setWebhook", {
        "url": url,
        "secret_token": bot.secret_token,
        "allowed_updates": BOT_UPDATES,
        "drop_pending_updates": True,
    })
    bot.webhook_url = url
    bot.is_active = True
    bot.save(update_fields=["webhook_url", "is_active"])


def apply_profile(bot, me):
    """Fields of a getMe answer; can_connect_to_business is Secretary Mode in @BotFather."""
    bot.username = me.get("username") or ""
    bot.first_name = me.get("first_name") or ""
    bot.can_connect_to_business = bool(me.get("can_connect_to_business"))


def refresh_profile(bot):
    apply_profile(bot, BotApi(bot.token).call("getMe"))
    bot.save(update_fields=["username", "first_name", "can_connect_to_business"])


def connect_bot(owner, token, host, managed=False):
    """Check the token, store the bot and point its webhook here; a new bot gets a trial."""
    token = (token or "").strip()
    me = BotApi(token).call("getMe")
    with transaction.atomic():
        bot = Bot.objects.select_for_update().filter(bot_id=me["id"]).first()
        created = bot is None
        if created:
            bot = Bot(bot_id=me["id"], owner=owner)
        elif bot.owner_id and bot.owner_id != owner.id:
            raise BotOwnedError(f"@{me.get('username')} is connected by another user")
        bot.owner = owner
        bot.token = token
        apply_profile(bot, me)
        bot.is_managed = bot.is_managed or managed
        bot.save()
    set_webhook(bot, host)
    if created and apps.is_installed("separator.home") and not bot.knot.date_end:
        from separator.home.utils import get_trial

        bot.knot.date_end = get_trial(owner, "telegram")
        bot.knot.save(update_fields=["date_end"])
    return bot


def refresh_token(bot, token):
    """New token of a managed bot: store it and re-register the webhook."""
    bot.token = token
    bot.save(update_fields=["token"])
    if bot.webhook_url:
        set_webhook(bot)


def manager_profile(manager, token):
    """Check the manager bot's token with getMe and take its id and username."""
    me = BotApi(token).call("getMe")
    manager.token = token
    manager.bot_id = me["id"]
    manager.username = me.get("username") or ""


def set_manager_webhook(manager, host):
    """Point the manager bot's webhook here; one webhook serves all sites linked to the bot."""
    url = webhook_url(host)
    BotApi(manager.token).call("setWebhook", {
        "url": url,
        "secret_token": manager.secret_token,
        "allowed_updates": MANAGER_UPDATES,
    })
    manager.webhook_url = url
    manager.save(update_fields=["webhook_url"])


def disconnect_bot(bot):
    BotApi(bot.token).call("deleteWebhook", {"drop_pending_updates": False})
    bot.is_active = False
    bot.save(update_fields=["is_active"])


def media_url(crm, bot, file_id, filename):
    """Link for the CRM to a file of the bot's chat; fetched from Telegram when the CRM opens it."""
    return knot_media.proxy_url(crm.public_host(), "telegram", filename, bot_id=bot.pk, file_id=file_id)


def open_media(payload):
    """Streaming response with the file of a proxy link (separator.knot.media)."""
    bot = Bot.objects.filter(pk=payload.get("bot_id")).first()
    if not bot or not payload.get("file_id"):
        raise Http404("File does not exist")
    try:
        return BotApi(bot.token).open_file(payload["file_id"])
    except TelegramError as exc:
        raise Http404("File cannot be received from Telegram") from exc
