"""amoCRM Chats API (amojo): signed requests of the app's chat channel.

Every request is signed with the channel secret: Content-MD5 is the lowercase hex MD5 of the body and
X-Signature the lowercase hex HMAC-SHA1 of "METHOD\\nMD5\\nContent-Type\\nDate\\npath".
Webhooks from amoCRM carry X-Signature = hex HMAC-SHA1 of the raw body.
"""

import hashlib
import hmac
import json
import time
import uuid
from email.utils import formatdate

import requests

from .client import AmoError, TIMEOUT

CONTENT_TYPE = "application/json"


def amojo_host(domain):
    """amojo host of the account: amocrm.ru accounts use amojo.amocrm.ru, amocrm.com/kommo.com use amojo.kommo.com."""
    return "https://amojo.amocrm.ru" if domain.endswith(".amocrm.ru") else "https://amojo.kommo.com"


def sign(secret, method, path, body, date):
    md5 = hashlib.md5(body).hexdigest()
    to_sign = "\n".join([method.upper(), md5, CONTENT_TYPE, date, path])
    signature = hmac.new(secret.encode(), to_sign.encode(), hashlib.sha1).hexdigest()
    return md5, signature


def request(app, domain, method, path, payload=None):
    body = json.dumps(payload or {}, ensure_ascii=False).encode()
    date = formatdate(usegmt=False).replace("-0000", "+0000")
    md5, signature = sign(app.chat_secret, method, path, body, date)
    resp = requests.request(
        method,
        f"{amojo_host(domain)}{path}",
        data=body,
        headers={"Content-Type": CONTENT_TYPE, "Date": date, "Content-MD5": md5, "X-Signature": signature},
        timeout=TIMEOUT,
    )
    if resp.status_code >= 400:
        raise AmoError(resp.status_code, resp.text[:1000])
    return resp.json() if resp.content else {}


def verify_webhook(app, body, signature):
    if not app.chat_secret or not signature:
        return False
    expected = hmac.new(app.chat_secret.encode(), body, hashlib.sha1).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def connect(installation):
    """Attach the app's channel to the account; returns and stores scope_id."""
    app = installation.app
    data = request(app, installation.account.domain, "POST", f"/v2/origin/custom/{app.chat_channel_id}/connect", {
        "account_id": installation.account.amojo_id,
        "title": app.name,
        "hook_api_version": "v2",
    })
    installation.scope_id = data["scope_id"]
    installation.save(update_fields=["scope_id"])
    return installation.scope_id


def ensure_scope(installation):
    return installation.scope_id or connect(installation)


def new_message(installation, payload):
    """POST /v2/origin/custom/{scope_id}: import a message (incoming from a client or outgoing from the bot)."""
    scope_id = ensure_scope(installation)
    return request(installation.app, installation.account.domain, "POST", f"/v2/origin/custom/{scope_id}", {
        "event_type": "new_message",
        "payload": payload,
    })


def delivery_status(installation, amo_msgid, status=1, error_code=None, error=None):
    """Status of a message that came from amoCRM: 1 delivered, 2 read, -1 error."""
    scope_id = ensure_scope(installation)
    body = {"msgid": amo_msgid, "delivery_status": status}
    if error_code:
        body.update(error_code=error_code, error=error or "")
    return request(
        installation.app, installation.account.domain, "POST",
        f"/v2/origin/custom/{scope_id}/{amo_msgid}/delivery_status", body,
    )


def now_payload(msgid=None):
    msec = int(time.time() * 1000)
    return {"timestamp": msec // 1000, "msec_timestamp": msec, "msgid": msgid or uuid.uuid4().hex}
