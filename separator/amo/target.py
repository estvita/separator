"""Channel -> amoCRM side of a knot: the BitrixTarget interface over the amoCRM Chats API."""

import logging
import mimetypes
import re

import requests

from . import chats
from .models import WriteFirstChat

logger = logging.getLogger("django")

BBCODE = re.compile(r"\[/?[a-zA-Z*][a-zA-Z0-9*]*\]|\[[a-zA-Z0-9\s]+=[^\]]+\]")
PICTURE = {"image/jpeg", "image/png", "image/gif", "image/webp"}
VIDEO = {"video/mp4", "video/3gpp", "video/quicktime"}
VOICE = {"audio/ogg", "audio/opus"}


def plain(text):
    """Channels format CRM text with Bitrix BBCode; amoCRM shows plain text."""
    return BBCODE.sub("", text or "").replace("[br]", "\n")


def message_type(name):
    mime = mimetypes.guess_type(name or "")[0] or ""
    if mime in PICTURE:
        return "picture"
    if mime in VIDEO:
        return "video"
    if mime in VOICE:
        return "voice"
    if mime.startswith("audio/"):
        return "audio"
    return "file"


def file_size(url):
    try:
        resp = requests.head(url, allow_redirects=True, timeout=(5, 10))
        return int(resp.headers.get("Content-Length") or 0) or 1
    except (requests.RequestException, ValueError):
        return 1


class AmoChatTarget:
    """Messages of a channel in amoCRM. Bitrix-only features (SMS provider, CTWA tracker, REST calls,
    VoIP registration) do not exist in amoCRM and do nothing here."""

    def __init__(self, knot, source, host=None):
        self.knot = knot
        self.source = source
        self.installation = source.installation
        if host:
            self.installation.host = host

    # --- identity ---------------------------------------------------------------------------------------
    @property
    def id(self):
        return self.installation.pk

    @property
    def portal(self):
        return None

    @property
    def site_id(self):
        return self.installation.app.host_site.id

    @property
    def site_domain(self):
        return self.installation.app.host_site.domain

    @property
    def file_as_url(self):
        return True

    def public_host(self):
        return getattr(self.installation, "host", None) or self.site_domain

    def has_feature(self, code):
        return False

    # --- messages ---------------------------------------------------------------------------------------
    def _client_party(self, client, name=None, user_id=None):
        client = str(client or "")
        party = {"id": str(user_id or client), "name": name or client or "Client"}
        digits = client.lstrip("+")
        if digits.isdigit():
            party["profile"] = {"phone": f"+{digits}"}
        return party

    def _bot_party(self):
        app = self.installation.app
        party = {"id": f"{app.code}-bot", "name": app.name}
        if app.chat_bot_id:
            # Chats API: an outgoing message of the integration bot names it by the bot ID from the channel registration.
            party["ref_id"] = app.chat_bot_id
        else:
            logger.warning("amo: app %s has no chat_bot_id, amoCRM rejects its bot messages", app.code)
        return party

    def _payloads(self, client, text, attachments, message_id, pushName, user_id, chat_id, outgoing):
        conversation_id = str(chat_id or client)
        base = {
            "conversation_id": conversation_id,
            "source": {"external_id": self.source.external_id},
            "silent": outgoing,
        }
        ref = WriteFirstChat.objects.filter(source=self.source, conversation_id=conversation_id).first()
        if ref:
            # Reply to a chat the manager opened with "Write first": link it to amoCRM's conversation.
            base["conversation_ref_id"] = ref.amo_conversation_id
        client_party = self._client_party(client, pushName, user_id)
        if outgoing:
            base.update(sender=self._bot_party(), receiver=client_party)
        else:
            base["sender"] = client_party
        items = []
        text = plain(text)
        if text or not attachments:
            items.append({"type": "text", "text": text or " "})
        for file in attachments or []:
            url, name = file.get("url") or file.get("link"), file.get("name") or "file"
            kind = message_type(name)
            items.append({"type": kind, "text": "", "media": url, "file_name": name, "file_size": file_size(url)})
        payloads = []
        for index, item in enumerate(items):
            msgid = f"{message_id}:{index}" if message_id and index else message_id
            payloads.append({**chats.now_payload(msgid and str(msgid)), **base, "message": item})
        return payloads

    def send_message(self, client, text, *, sync=False, message_id=None, attachments=None, manager_id=None,
                     pushName=None, user_id=None, chat_id=None, **_ignored):
        """Client message into amoCRM; with manager_id (echo or system text) an outgoing message of the bot,
        imported silently, so amoCRM does not send it back to the client."""
        from . import tasks

        payloads = self._payloads(
            client, text, attachments, message_id, pushName, user_id, chat_id, outgoing=manager_id is not None
        )
        if not sync:
            task = tasks.send_chat_messages.delay(str(self.installation.pk), payloads)
            return {"queued": True, "task_id": task.id}
        return tasks.send_chat_messages(str(self.installation.pk), payloads)

    def send_error(self, client, error_text, **kwargs):
        kwargs.pop("manager_id", None)
        return self.send_message(client, f"⚠ {plain(str(error_text))}", manager_id=0, **kwargs)

    def send_file(self, client, file_url, filename, **kwargs):
        return self.send_message(client, "", attachments=[{"url": file_url, "name": filename}], **kwargs)

    def chat_notice(self, chat_id, text):
        return self.send_message(chat_id, plain(text), manager_id=0)

    def file_url(self, content, filename):
        from separator.bitrix.utils import save_temp_file

        return save_temp_file(content, filename, self.installation)

    def delivery_status(self, chat_id, message_id):
        return chats.delivery_status(self.installation, message_id)

    # --- Bitrix-only features ---------------------------------------------------------------------------
    def call(self, method, params=None, *, sync=True):
        logger.info("amo: Bitrix REST call %s is not available for amoCRM", method)
        return None

    def update_sms_status(self, message_id, status):
        return None

    def register_sms_sender(self):
        return None
