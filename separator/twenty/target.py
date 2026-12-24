import os
import re
import uuid
from datetime import datetime, timezone

from django.conf import settings
from django.core import signing

from .tasks import push_messages


BITRIX_BBCODE = re.compile(r"\[/?[a-zA-Z*][a-zA-Z0-9*]*\]|\[[a-zA-Z0-9\s]+=[^\]]+\]")


class TwentyTarget:
    def __init__(self, knot, account, host=None):
        self.knot = knot
        self.account = account
        self.host = host

    @property
    def id(self):
        return self.account.pk

    @property
    def portal(self):
        return None

    @property
    def site_id(self):
        return self.account.owner.site_id

    @property
    def site_domain(self):
        site = self.account.owner.site
        return site.domain if site else None

    @property
    def file_as_url(self):
        # Twenty deletes the outgoing attachment as soon as the send call returns, so channels must fetch it now.
        return False

    def public_host(self):
        return self.host or self.site_domain

    def has_feature(self, code):
        return False

    def _channel_handle(self):
        if self.knot.service == "waba":
            handle = self.knot.waba_phone.phone
            if not handle:
                raise ValueError("WABA phone has no number")
            return handle
        if self.knot.service == "waweb":
            handle = self.knot.waweb_session.phone
            if not handle:
                raise ValueError("WhatsApp session has no number")
            return handle
        return f"separator:{self.knot.pk}"

    def send_message(self, client, text, *, sync=False, message_id=None, attachments=None, manager_id=None,
                     chat_id=None, user_id=None, pushName=None, subject=None, **kwargs):
        thread = str(chat_id or client or user_id or "")
        sender = str(client or user_id or chat_id or "")
        if not thread or not sender:
            raise ValueError("Twenty message requires a thread and sender")
        phones = self.knot.service in {"waba", "waweb"}
        if phones:
            sender = f"+{''.join(char for char in sender if char.isdigit())}"
        files = [
            {"url": item.get("url") or item.get("link"), "name": item.get("name") or "file"}
            for item in attachments or []
        ]
        files = [item for item in files if item["url"]]
        message = {
            "external_id": str(message_id or uuid.uuid4()),
            "thread": thread,
            "text": BITRIX_BBCODE.sub("", (text or "").replace("[br]", "\n")),
            "from": {"handle": sender, "name": pushName or sender},
            "outgoing": manager_id is not None,
            "attachments": files,
            # Fixed when the message is queued, so a retried push keeps the order of the conversation.
            "received_at": datetime.now(timezone.utc).isoformat(),
        }
        if subject:
            message["subject"] = subject
        return self._push({"messages": [message]}, sync=sync)

    def _push(self, content, sync=False):
        payload = {
            "knot": self.knot.pk,
            "handle": self._channel_handle(),
            "name": self.knot.label,
            "phones": self.knot.service in {"waba", "waweb"},
            "service": self.knot.service,
            "messages": [],
            **content,
        }
        if sync:
            return push_messages(self.account.pk, payload)
        return {"queued": True, "task_id": push_messages.delay(self.account.pk, payload).id}

    def _event(self, kind, chat_id, **fields):
        return {"type": kind, "thread": str(chat_id), "at": datetime.now(timezone.utc).isoformat(), **fields}

    def message_read(self, chat_id, message_id):
        return self._push({"events": [self._event("read", chat_id, external_id=str(message_id))]})

    def messages_deleted(self, chat_id, message_ids):
        ids = [str(item) for item in message_ids]
        if not ids:
            return None
        return self._push({"events": [self._event("deleted", chat_id, external_ids=ids)]})

    def send_error(self, client, error_text, **kwargs):
        kwargs.pop("manager_id", None)
        return self.send_message(client, f"⚠ {error_text}", manager_id=0, **kwargs)

    def send_file(self, client, file_url, filename, **kwargs):
        return self.send_message(client, "", attachments=[{"url": file_url, "name": filename}], **kwargs)

    def file_url(self, content, filename):
        host = self.public_host()
        if not host:
            return None
        filename = os.path.basename(str(filename or "")) or "file"
        relative_path = f"{uuid.uuid4().hex}/{filename}"
        file_path = os.path.join(settings.MEDIA_ROOT, "temp", relative_path)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "wb") as file:
            file.write(content)
        signed_path = signing.TimestampSigner().sign(relative_path)
        base_url = getattr(settings, "BITRIX_TEMP_FILE_BASE_URL", "").strip().rstrip("/")
        if not base_url:
            base_url = f"https://{host.removeprefix('https://').removeprefix('http://').strip('/')}"
        return f"{base_url}{settings.MEDIA_URL}temp/?{signed_path}"

    def chat_notice(self, chat_id, text):
        return self.send_message(chat_id, text, manager_id=0)

    def delivery_status(self, chat_id, message_id):
        return None

    def call(self, method, params=None, *, sync=True):
        return None

    def update_sms_status(self, message_id, status):
        return None

    def register_sms_sender(self):
        return None
