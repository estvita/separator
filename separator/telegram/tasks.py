"""Telegram -> CRM: webhook updates of connected bots and their business accounts."""

import logging
import mimetypes
from datetime import datetime, timedelta, timezone as dt_timezone

import redis
from celery import shared_task
from django.conf import settings
from django.utils import timezone
from django.utils.translation import gettext as _

from separator.bitrix.retry import RETRY_KWARGS
from separator.knot import crm as knot_crm

from . import rich
from .client import MAX_DOWNLOAD_SIZE, BotApi, TelegramError
from .models import Bot, BusinessConnection, Chat, ManagerBot, user_name
from .services import media_url

logger = logging.getLogger("django")
redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)

UPDATE_TTL = 24 * 60 * 60
EXPIRED_NOTICE_TTL = 60 * 60
# Telegram allows replies on behalf of a business account within 24 hours of the client's last message.
REPLY_WINDOW = timedelta(hours=24)


@shared_task(queue="telegram", **RETRY_KWARGS)
def process_update(secret, update):
    manager = ManagerBot.objects.filter(secret_token=secret, is_active=True).first() if secret else None
    if manager:
        from .manager import process_update as process_manager_update

        return process_manager_update(manager, update)

    bot = Bot.objects.filter(secret_token=secret).select_related("knot").first()
    if not bot or not bot.is_active:
        logger.info("Telegram update for an unknown or disconnected bot")
        return "bot not found"

    key = f"tg:upd:{bot.bot_id}:{update.get('update_id')}"
    if not redis_client.set(key, 1, nx=True, ex=UPDATE_TTL):
        return "duplicate"
    try:
        return handle_update(bot, update)
    except Exception:
        redis_client.delete(key)
        raise


def handle_update(bot, update):
    if "message" in update:
        return handle_message(bot, update["message"])
    if "edited_message" in update:
        return handle_message(bot, update["edited_message"], edited=True)
    if "business_connection" in update:
        return handle_business_connection(bot, update["business_connection"])
    if "business_message" in update:
        return handle_message(bot, update["business_message"], business=True)
    if "edited_business_message" in update:
        return handle_message(bot, update["edited_business_message"], business=True, edited=True)
    if "deleted_business_messages" in update:
        return handle_deleted(bot, update["deleted_business_messages"])
    return "skipped"


# ---- chats --------------------------------------------------------------------
def chat_for(bot, connection, tg_chat_id):
    return Chat.objects.get_or_create(bot=bot, business_connection=connection, tg_chat_id=tg_chat_id)[0]


def crm_name(tg_chat, connection=None):
    name = user_name(tg_chat) or str(tg_chat.get("id"))
    return f"{name} via {connection.name}" if connection else name


def send_to_crm(crm, chat, text, **kwargs):
    return crm.send_message(None, text, chat_id=chat.tg_chat_id, user_id=chat.tg_chat_id, **kwargs)


def notify_expired(crm, chat):
    if redis_client.set(f"tg:expired:{chat.pk}", 1, nx=True, ex=EXPIRED_NOTICE_TTL):
        crm.send_error(None, _("Telegram subscription has expired: messages are not delivered."),
                       chat_id=chat.tg_chat_id, user_id=chat.tg_chat_id)


# ---- business connections -----------------------------------------------------
def store_connection(bot, data):
    """Upsert a BusinessConnection object; returns (connection, previous state or None)."""
    connection = BusinessConnection.objects.filter(connection_id=data["id"]).first()
    previous = (connection.is_enabled, connection.can("can_reply")) if connection else None
    if not connection:
        connection = BusinessConnection(connection_id=data["id"], bot=bot)
    user = data.get("user") or {}
    connection.bot = bot
    connection.tg_user_id = user.get("id")
    connection.user_chat_id = data.get("user_chat_id")
    connection.user = user
    connection.rights = data.get("rights") or {}
    connection.is_enabled = bool(data.get("is_enabled"))
    if data.get("date"):
        connection.date = datetime.fromtimestamp(data["date"], tz=dt_timezone.utc)
    connection.save()
    return connection, previous


def connection_for(bot, connection_id):
    connection = BusinessConnection.objects.filter(connection_id=connection_id, bot=bot).first()
    if connection:
        return connection
    data = BotApi(bot.token).call("getBusinessConnection", {"business_connection_id": connection_id})
    return store_connection(bot, data)[0]


def handle_business_connection(bot, data):
    connection, previous = store_connection(bot, data)
    state = (connection.is_enabled, connection.can("can_reply"))
    if previous == state:
        return "connection updated"

    knot = bot.knot
    crm = knot_crm.target(knot)
    if not crm or knot.is_expired():
        return "connection stored"

    if not connection.is_enabled:
        notice = _("Telegram Business account %(name)s disconnected the bot @%(bot)s.")
    elif not connection.can("can_reply"):
        notice = _("Telegram Business account %(name)s connected the bot @%(bot)s without the right to reply.")
    else:
        notice = _("Telegram Business account %(name)s connected the bot @%(bot)s.")
    owner_chat = chat_for(bot, None, connection.user_chat_id)
    send_to_crm(crm, owner_chat, notice % {"name": connection.name, "bot": bot.username},
                pushName=connection.name, manager_id=0)
    return "connection notified"


def handle_deleted(bot, data):
    connection = BusinessConnection.objects.filter(connection_id=data.get("business_connection_id"), bot=bot).first()
    tg_chat = data.get("chat") or {}
    chat = Chat.objects.filter(business_connection=connection, tg_chat_id=tg_chat.get("id")).first()
    knot = bot.knot
    crm = knot_crm.target(knot)
    if not connection or not chat or not crm or knot.is_expired():
        return "skipped"
    message_ids = data.get("message_ids") or []
    if knot_crm.messages_deleted(crm, chat.tg_chat_id, [f"tg:{chat.pk}:{item}" for item in message_ids]):
        return "deleted in CRM"
    count = len(message_ids)
    send_to_crm(crm, chat, f"[I]{_('Messages deleted in Telegram')}: {count}[/I]",
                pushName=crm_name(tg_chat, connection), manager_id=0)
    return "deleted notified"


# ---- messages -----------------------------------------------------------------
# Message fields with one file: field -> default extension. animation comes before document, which Telegram also
# sets for an animation; live_photo comes after photo, which Telegram also sets for a live photo.
MEDIA_FIELDS = (("photo", ".jpg"), ("live_photo", ".mp4"), ("animation", ".mp4"), ("document", ""),
                ("video", ".mp4"), ("audio", ".mp3"), ("voice", ".ogg"), ("video_note", ".mp4"), ("sticker", ".webp"))


def media_file(kind, media, message_id, default_ext, number=None):
    """(file_id, file_size, file name) of a Telegram file object."""
    if kind in ("photo", "live_photo") and (isinstance(media, list) or not media.get("file_id")):
        # A photo is an array of PhotoSize; a paid live photo without its video still has the static photo.
        sizes = media if isinstance(media, list) else media.get("photo") or []
        media, kind, default_ext = (sizes[-1] if sizes else {}), "photo", ".jpg"
    name = media.get("file_name")
    if not name:
        ext = mimetypes.guess_extension(media.get("mime_type") or "") or default_ext
        if kind == "photo":
            ext = ".jpg"
        elif kind == "sticker":
            ext = ".tgs" if media.get("is_animated") else ".webm" if media.get("is_video") else ".webp"
        suffix = f"_{number}" if number else ""
        name = f"{kind}_{message_id}{suffix}{ext}"
    return media.get("file_id"), media.get("file_size"), name


def attachments(message):
    """[(file_id, file_size, file name)] of every file of the message: its media, paid media, rich message blocks."""
    message_id = message.get("message_id")
    found = []
    for kind, default_ext in MEDIA_FIELDS:
        if message.get(kind):
            found.append((kind, message[kind], default_ext))
            break
    poll_media = (message.get("poll") or {}).get("media") or {}
    for kind, default_ext in MEDIA_FIELDS:
        if poll_media.get(kind):
            found.append((kind, poll_media[kind], default_ext))
            break
    for item in (message.get("paid_media") or {}).get("paid_media") or []:
        kind = item.get("type")
        if kind in ("photo", "video", "live_photo") and item.get(kind):
            found.append((kind, item[kind], ".jpg" if kind == "photo" else ".mp4"))
    found.extend(rich.media_blocks((message.get("rich_message") or {}).get("blocks")))
    files = []
    for number, (kind, media, default_ext) in enumerate(found, start=1):
        file = media_file(kind, media, message_id, default_ext, number if len(found) > 1 else None)
        if file[0]:
            files.append(file)
    return files


def with_links(text, entities):
    """Text with the URL of every text_link entity after its text: "text (url)".

    Entity offsets and lengths count UTF-16 code units (https://core.telegram.org/bots/api#messageentity).
    """
    links = sorted((e for e in entities or [] if e.get("type") == "text_link" and e.get("url")),
                   key=lambda e: e["offset"] + e["length"], reverse=True)
    if not text or not links:
        return text or ""
    units = text.encode("utf-16-le")
    for entity in links:
        start, end = entity["offset"] * 2, (entity["offset"] + entity["length"]) * 2
        if entity["url"] in units[start:end].decode("utf-16-le", errors="ignore"):
            continue
        units = units[:end] + f" ({entity['url']})".encode("utf-16-le") + units[end:]
    return units.decode("utf-16-le")


def message_text(message):
    if message.get("text"):
        text = with_links(message["text"], message.get("entities"))
    else:
        text = with_links(message.get("caption"), message.get("caption_entities"))
    if message.get("rich_message"):
        text = rich.message_text(message["rich_message"])
    elif message.get("location") and not message.get("venue"):
        location = message["location"]
        text = f"https://maps.google.com/?q={location['latitude']},{location['longitude']}"
    elif message.get("venue"):
        venue = message["venue"]
        location = venue.get("location") or {}
        text = (f"{venue.get('title', '')}, {venue.get('address', '')} "
                f"https://maps.google.com/?q={location.get('latitude')},{location.get('longitude')}")
    elif message.get("contact"):
        contact = message["contact"]
        name = " ".join(part for part in (contact.get("first_name"), contact.get("last_name")) if part)
        text = f"{_('Contact')}: {name} {contact.get('phone_number', '')}".strip()
    elif message.get("poll"):
        poll = message["poll"]
        options = [f"• {option.get('text', '')}" for option in poll.get("options") or []]
        lines = [f"{_('Poll')}: {poll.get('question', '')}", poll.get("description"), *options]
        text = "\n".join(line for line in lines if line)
    elif message.get("dice"):
        text = message["dice"].get("emoji", "")
    elif message.get("checklist"):
        checklist = message["checklist"]
        tasks = [f"{'☑' if task.get('completion_date') else '☐'} {task.get('text', '')}"
                 for task in checklist.get("tasks") or []]
        text = "\n".join([f"{_('Checklist')}: {checklist.get('title', '')}", *tasks])
    elif message.get("game"):
        text = f"{_('Game')}: {message['game'].get('title', '')}"
    elif message.get("invoice"):
        invoice = message["invoice"]
        text = f"{_('Invoice')}: {invoice.get('title', '')} {invoice.get('description', '')}".strip()
    elif message.get("giveaway"):
        text = f"{_('Giveaway')} {message['giveaway'].get('prize_description', '')}".strip()
    elif message.get("story"):
        story = message["story"]
        username = (story.get("chat") or {}).get("username")
        link = f" https://t.me/{username}/s/{story.get('id')}" if username else ""
        text = f"[I]{_('Story')}[/I]{link}"
    elif message.get("widget"):
        text = text or f"[I]{_('Widget')}[/I]"
    elif message.get("gift") or message.get("unique_gift"):
        gift = message.get("gift") or message.get("unique_gift")
        text = "\n".join(part for part in (f"[I]{_('Gift')}[/I]", gift.get("text")) if part)
    elif message.get("paid_media"):
        paid = message["paid_media"]
        previews = [item for item in paid.get("paid_media") or [] if item.get("type") == "preview"]
        if previews:
            notice = f"[I]{_('Paid media')}: {paid.get('star_count')} ⭐[/I]"
            text = "[BR]".join(part for part in (text, notice) if part)
    return text


def crm_files(crm, api, bot, message):
    """(attachments for the CRM, notice text about files that cannot be received)."""
    files, notices = [], []
    for file_id, file_size, name in attachments(message):
        if file_size and file_size > MAX_DOWNLOAD_SIZE:
            notices.append(f"[I]{_('File is larger than 20 MB and cannot be received')}: {name}[/I]")
            continue
        try:
            # The CRM fetches the file through our link later: check now that Telegram gives it out.
            api.call("getFile", {"file_id": file_id})
        except TelegramError as e:
            logger.warning("Telegram file %s cannot be received: %s", name, e)
            notices.append(f"[I]{_('File cannot be received')}: {name}[/I]")
            continue
        url = media_url(crm, bot, file_id, name)
        if url:
            files.append({"url": url, "name": name})
    return files, "[BR]".join(notices)


def profile_picture(crm, api, bot, user_id):
    try:
        photos = api.call("getUserProfilePhotos", {"user_id": user_id, "limit": 1})
    except TelegramError:
        return None
    sizes = (photos.get("photos") or [[]])[0]
    if not sizes:
        return None
    return media_url(crm, bot, sizes[-1]["file_id"], f"avatar_{user_id}.jpg")


def handle_message(bot, message, business=False, edited=False):
    tg_chat = message.get("chat") or {}
    if tg_chat.get("type") != "private":
        return "not a private chat"

    connection = None
    if business:
        connection = connection_for(bot, message.get("business_connection_id"))

    sender = message.get("from") or {}
    outgoing = bool(connection and sender.get("id") == connection.tg_user_id)
    via_bot = message.get("sender_business_bot") or {}
    if outgoing and via_bot.get("id") == bot.bot_id:
        return "own message"
    if edited and (message.get("location") or {}).get("live_period"):
        # Telegram edits the message of a live location on every move: the CRM got the first point already.
        return "live location update"
    text = message_text(message)
    if not business and text.startswith("/start bizChat"):
        return "business deep link"

    knot = bot.knot
    crm = knot_crm.target(knot)
    if not crm:
        return "line not connected"

    chat = chat_for(bot, connection, tg_chat["id"])
    if knot.is_expired():
        notify_expired(crm, chat)
        return "subscription expired"

    api = BotApi(bot.token)
    files, notice = crm_files(crm, api, bot, message)
    text = "[BR]".join(part for part in (text, notice) if part)
    if edited:
        text = f"[I]{_('Edited')}:[/I] {text}"

    extra = {"pushName": crm_name(tg_chat, connection), "attachments": files or None}
    message_id = f"tg:{chat.pk}:{message['message_id']}"
    if outgoing:
        source = via_bot.get("username")
        prefix = _("From Telegram") + (f" @{source}" if source else "")
        text = f"[B]{prefix}[/B][BR]{text}"
        extra["manager_id"] = 0
    else:
        extra["message_id"] = f"{message_id}:{message.get('edit_date')}" if edited else message_id
        if not chat.last_incoming_at:
            extra["profilepic_url"] = profile_picture(crm, api, bot, tg_chat["id"])

    if not text and not files:
        text = f"[I]{_('Unsupported message type')}[/I]"
    send_to_crm(crm, chat, text, **extra)

    if not outgoing and not edited:
        chat.last_incoming_at = datetime.fromtimestamp(message.get("date") or timezone.now().timestamp(),
                                                       tz=dt_timezone.utc)
        chat.last_incoming_message_id = message["message_id"]
        chat.save(update_fields=["last_incoming_at", "last_incoming_message_id"])
    return "sent to crm"
