"""Signatures amoCRM sends to the integration: widget disposable tokens (JWT HS256) and the disconnect hook."""

import base64
import hashlib
import hmac
import json
import time

from .models import App

LEEWAY = 30


class InvalidToken(Exception):
    pass


def _b64decode(part):
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def verify_disposable_token(token):
    """X-Auth-Token from widget $authorizedAjax -> (App, claims). Signed HS256 with the integration secret."""
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_b64decode(header_b64))
        claims = json.loads(_b64decode(payload_b64))
        signature = _b64decode(signature_b64)
    except (AttributeError, ValueError):
        raise InvalidToken("malformed token")
    if header.get("alg") != "HS256":
        raise InvalidToken("unsupported alg")

    app = App.objects.filter(client_id=claims.get("client_uuid")).first()
    if not app:
        raise InvalidToken("unknown integration")
    expected = hmac.new(
        app.client_secret.encode(), f"{header_b64}.{payload_b64}".encode(), hashlib.sha256
    ).digest()
    if not hmac.compare_digest(signature, expected):
        raise InvalidToken("bad signature")

    now = time.time()
    if int(claims.get("exp", 0)) + LEEWAY < now or int(claims.get("nbf", 0)) - LEEWAY > now:
        raise InvalidToken("expired")
    if not claims.get("account_id") or not claims.get("user_id"):
        raise InvalidToken("missing account or user")
    return app, claims


def disconnect_signature(app, account_id):
    return hmac.new(app.client_secret.encode(), f"{app.client_id}|{int(account_id)}".encode(), hashlib.sha256).hexdigest()


def verify_disconnect(client_uuid, account_id, signature):
    """Disconnect hook params -> App, or None when the signature does not match."""
    app = App.objects.filter(client_id=client_uuid).first()
    if not app or not account_id or not signature:
        return None
    try:
        expected = disconnect_signature(app, account_id)
    except ValueError:
        return None
    return app if hmac.compare_digest(expected, signature) else None
