"""CRM -> Telegram: operator messages from the open line."""

import html
import logging
import re

import requests
from separator.twenty.media import get_attachment
from django.db.models import F
from django.utils import timezone
from django.utils.translation import gettext as _

from .client import BotApi, TelegramError
from .models import Chat
from .tasks import REPLY_WINDOW

logger = logging.getLogger("django")

TEXT_LIMIT = 4096
PHOTO_MAX_SIZE = 10 * 1024 * 1024
PHOTO_MIME_TYPES = {"image/jpeg", "image/png", "image/webp"}
VIDEO_MIME_TYPES = {"video/mp4"}
AUDIO_MIME_TYPES = {"audio/mpeg", "audio/mp3", "audio/mp4", "audio/x-m4a"}


def bb_to_html(raw):
    """Bitrix BB codes -> Telegram HTML (https://core.telegram.org/bots/api#html-style)."""
    text = html.escape(raw or "", quote=False)
    text = re.sub(r"\[br\]", "\n", text, flags=re.I)
    for tag in ("b", "i", "u", "s"):
        text = re.sub(rf"\[{tag}\](.*?)\[/{tag}\]", rf"<{tag}>\1</{tag}>", text, flags=re.I | re.S)
    text = re.sub(
        r"\[url=([^\]]+)\](.*?)\[/url\]",
        lambda m: f'<a href="{m[1].replace(chr(34), "%22")}">{m[2]}</a>',
        text,
        flags=re.I | re.S,
    )
    text = re.sub(r"\[/?[a-zA-Z*][a-zA-Z0-9*]*(=[^\]]*)?\]", "", text)
    return text.strip()


def split_text(text, limit=TEXT_LIMIT):
    return [text[i:i + limit] for i in range(0, len(text), limit)]


def file_method(file, size):
    mime = (file.get("mime") or "").lower()
    if mime in PHOTO_MIME_TYPES and size <= PHOTO_MAX_SIZE:
        return "sendPhoto", "photo"
    if mime in VIDEO_MIME_TYPES:
        return "sendVideo", "video"
    if mime in AUDIO_MIME_TYPES:
        return "sendAudio", "audio"
    return "sendDocument", "document"


def blocked_reason(chat):
    bot = chat.bot
    if not bot.is_active:
        return _("Telegram bot @%(bot)s is disconnected.") % {"bot": bot.username}
    if bot.knot.is_expired():
        return _("Telegram subscription has expired: the message was not sent.")
    connection = chat.business_connection
    if not connection:
        return None
    if not connection.is_enabled:
        return _("Telegram Business account %(name)s disconnected the bot.") % {"name": connection.name}
    if not connection.can("can_reply"):
        return _("The bot has no right to reply on behalf of %(name)s.") % {"name": connection.name}
    if not chat.last_incoming_at or timezone.now() - chat.last_incoming_at > REPLY_WINDOW:
        return _("More than 24 hours have passed since the client's last message: "
                 "Telegram does not allow the bot to reply in this chat.")
    return None


def crm_chat(knot, client):
    """The Telegram chat behind a CRM chat id (the client's Telegram id). A client who wrote to the bot and to
    Business accounts has one CRM chat: the reply goes where the client wrote last."""
    try:
        tg_chat_id = int(client)
    except (TypeError, ValueError):
        return None
    return (
        Chat.objects.select_related("bot__knot", "business_connection")
        .filter(tg_chat_id=tg_chat_id, bot__knot=knot)
        .order_by(F("last_incoming_at").desc(nulls_last=True), "-pk")
        .first()
    )


def mark_read(knot, client):
    """Mark the client's last message read in the Business chat; True when Telegram took it."""
    chat = crm_chat(knot, client)
    connection = chat.business_connection if chat else None
    if not connection or not connection.can("can_read_messages") or not chat.last_incoming_message_id:
        return False
    try:
        BotApi(chat.bot.token).call("readBusinessMessage", {
            "business_connection_id": connection.connection_id,
            "chat_id": chat.tg_chat_id,
            "message_id": chat.last_incoming_message_id,
        })
    except TelegramError as e:
        logger.info("Telegram readBusinessMessage failed: %s", e)
        return False
    return True


def send_from_crm(task, knot, crm, msg):
    """msg: client, chat_id, text, raw_text, shortcode_text, files, crm_user_id."""
    client = msg["client"]
    chat = crm_chat(knot, client)

    def fail(error):
        crm.send_error(None, error, chat_id=client, user_id=chat.tg_chat_id if chat else None)
        return {"error": error}

    if not chat:
        return fail(_("Telegram chat not found."))
    reason = blocked_reason(chat)
    if reason:
        return fail(reason)

    connection = chat.business_connection
    base = {"chat_id": chat.tg_chat_id}
    if connection:
        base["business_connection_id"] = connection.connection_id
    api = BotApi(chat.bot.token)
    sent = []
    try:
        text_html = bb_to_html(msg.get("raw_text"))
        if text_html and len(text_html) <= TEXT_LIMIT:
            sent.append(api.call("sendMessage", {**base, "text": text_html, "parse_mode": "HTML"}))
        elif text_html:
            for part in split_text((msg.get("text") or "").strip()):
                sent.append(api.call("sendMessage", {**base, "text": part}))
        for file in msg.get("files") or []:
            response = (get_attachment(file["link"], file["allowed_origin"], timeout=(10, 120))
                        if file.get("allowed_origin") else requests.get(file["link"], timeout=(10, 120)))
            response.raise_for_status()
            content = response.content
            method, field = file_method(file, len(content))
            sent.append(api.call(method, base, files={
                field: (file.get("name") or "file", content, file.get("mime") or "application/octet-stream"),
            }))
    except TelegramError as e:
        logger.info("Telegram send to chat %s failed: %s", chat.pk, e)
        return fail(f"Telegram: {e.description}")
    except requests.RequestException as e:
        if not sent:
            raise
        # Part of the message is already delivered: a retry would send it twice.
        logger.warning("Telegram send to chat %s interrupted: %s", chat.pk, e)
        return fail(_("The message was sent partially: %(error)s") % {"error": e})

    if connection and connection.can("can_read_messages") and chat.last_incoming_message_id:
        try:
            api.call("readBusinessMessage", {
                "business_connection_id": connection.connection_id,
                "chat_id": chat.tg_chat_id,
                "message_id": chat.last_incoming_message_id,
            })
        except TelegramError as e:
            logger.info("Telegram readBusinessMessage failed: %s", e)
    return {"ok": True, "message_ids": [item.get("message_id") for item in sent if isinstance(item, dict)]}
