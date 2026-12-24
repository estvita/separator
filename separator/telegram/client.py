"""Minimal Telegram Bot API client: https://core.telegram.org/bots/api"""

import json

import requests
from django.conf import settings

TIMEOUT = (10, 60)
# https://core.telegram.org/bots/api#getfile
MAX_DOWNLOAD_SIZE = 20 * 1024 * 1024

BOT_UPDATES = [
    "message",
    "edited_message",
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
]
MANAGER_UPDATES = ["message", "managed_bot"]


class TelegramError(Exception):
    """Telegram refused the request (ok=false); not worth retrying."""

    def __init__(self, method, status, description, error_code=None):
        self.method = method
        self.status = status
        self.description = description or ""
        self.error_code = error_code
        super().__init__(f"Telegram {method}: {error_code or status} {self.description}")


class TelegramUnavailable(requests.RequestException):
    """Rate limit or Telegram server error; retried by Celery as a transient error."""


class BotApi:
    def __init__(self, token):
        self.token = token

    @property
    def base_url(self):
        return settings.TELEGRAM_API_URL.rstrip("/")

    def call(self, method, params=None, files=None, timeout=TIMEOUT):
        url = f"{self.base_url}/bot{self.token}/{method}"
        if files:
            data = {
                key: json.dumps(value) if isinstance(value, (dict, list)) else value
                for key, value in (params or {}).items()
                if value is not None
            }
            response = requests.post(url, data=data, files=files, timeout=timeout)
        else:
            response = requests.post(url, json=params or {}, timeout=timeout)
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if payload.get("ok"):
            return payload.get("result")
        if response.status_code == 429 or response.status_code >= 500:
            raise TelegramUnavailable(f"Telegram {method}: {response.status_code} {payload.get('description', '')}")
        raise TelegramError(method, response.status_code, payload.get("description"), payload.get("error_code"))

    def open_file(self, file_id):
        """Streaming response with a file up to 20 MB; the caller closes it."""
        info = self.call("getFile", {"file_id": file_id})
        response = requests.get(f"{self.base_url}/file/bot{self.token}/{info['file_path']}", timeout=(10, 120),
                                stream=True)
        if response.status_code == 200:
            return response
        response.close()
        if response.status_code == 429 or response.status_code >= 500:
            raise TelegramUnavailable(f"Telegram file download: {response.status_code}")
        raise TelegramError("download", response.status_code, "")
