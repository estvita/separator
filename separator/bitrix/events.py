"""Saved Bitrix24 events (`App.save_events`), kept without the tokens Bitrix24 sends with them."""

import json
import re

from .models import Events

REDACTED = "***"
# Bitrix24 sends tokens as auth[access_token] etc. in events and as AUTH_ID / REFRESH_ID in app
# and placement requests; a nested "auth" dict carries access_token etc.
_TOKEN_NAMES = r"access_token|refresh_token|application_token|auth_id|refresh_id"
_TOKEN_KEY = re.compile(rf"(?:^|\[)(?:{_TOKEN_NAMES})\]?$", re.IGNORECASE)
_TOKEN_IN_TEXT = re.compile(
    rf"""((?:auth\[)?(?:{_TOKEN_NAMES})\]?["']?\s*[:=]\s*\[?\s*["']?)[^"'&,\s\]}}]+""",
    re.IGNORECASE,
)


def redact_auth(data):
    """Copy of the event data with every token value replaced by ***."""
    if isinstance(data, dict):
        # dict.items: a QueryDict gives its lists of values, as json.dumps writes them.
        return {
            key: REDACTED if isinstance(key, str) and _TOKEN_KEY.search(key) else redact_auth(value)
            for key, value in dict.items(data)
        }
    if isinstance(data, (list, tuple)):
        return [redact_auth(value) for value in data]
    return data


def redacted_event_content(content):
    """Stored event content for the admin, tokens masked (also in events saved before redaction)."""
    if not content:
        return ""
    try:
        data = json.loads(content)
    except ValueError:
        return _TOKEN_IN_TEXT.sub(rf"\g<1>{REDACTED}", content)
    return json.dumps(redact_auth(data), ensure_ascii=False, indent=2, default=str)


def save_event(app, portal, data):
    return Events.objects.create(
        app=app,
        portal=portal,
        content=json.dumps(redact_auth(data), ensure_ascii=False, default=str),
    )
