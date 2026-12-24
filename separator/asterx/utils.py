import logging
import threading

import requests
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync

from separator.bitrix import crest
from separator.bitrix.models import Credential, User as BitrixUser

logger = logging.getLogger(__name__)

# Limits concurrent async_to_sync calls to avoid OS thread exhaustion.
# Each call spawns a thread; without a cap, a load spike can exhaust the limit.
_SEND_SEMAPHORE = threading.Semaphore(50)


class SendCallInfoError(RuntimeError):
    """Raised when send_call_info cannot proceed (e.g. concurrency limit reached)."""


def send_call_info(id, payload):
    """Send a WebSocket event to trigger a PBX callback call.

    Retries should be applied at the call site (e.g. Celery autoretry_for=SendCallInfoError).
    """
    acquired = _SEND_SEMAPHORE.acquire(timeout=0)
    if not acquired:
        raise SendCallInfoError(
            f"send_call_info: concurrency limit reached, retrying later (server_id={id})"
        )
    try:
        channel_layer = get_channel_layer()
        async_to_sync(channel_layer.group_send)(
            f"server_{id}",
            {"type": "send_event", "message": payload}
        )
    finally:
        _SEND_SEMAPHORE.release()


def portal_access_token(app_instance, refresh=False):
    """Access token for the PBX connector: of an active portal admin whose token works.

    Candidates are the active admins of the portal with a credential for the instance, by pk.
    Each token is checked with REST `profile`: Bitrix24 refreshes the token of a dismissed
    user, and only REST rejects it. `call_method` refreshes an expired token and deactivates
    the user on `authorization_error`; a user who is no longer an admin loses the flag.
    With `refresh`, the token is refreshed first, so the connector gets a full lifetime.
    When Bitrix24 cannot be reached or the portal is blocked, the check is skipped: the
    token of the current candidate is returned. Returns None without a working admin token.
    """
    if not app_instance or not app_instance.portal_id:
        return None
    candidates = BitrixUser.objects.filter(
        bitrix_id=app_instance.portal_id,
        admin=True,
        active=True,
        credentials__app_instance=app_instance,
    ).distinct().order_by("pk")
    for b24_user in candidates:
        credential = Credential.objects.filter(user=b24_user, app_instance=app_instance).first()
        if refresh and not crest.refresh_token(credential):
            logger.warning("AsterX: token refresh failed for b24 user %s, instance %s", b24_user.pk, app_instance.pk)
            continue
        try:
            profile = crest.call_method(app_instance, "profile", admin=True, b24_user_id=b24_user.pk)
        except (crest.BitrixAccessDeniedError, crest.BitrixOperationTimeLimitError,
                requests.exceptions.RequestException):
            logger.warning("AsterX: token of b24 user %s not checked, instance %s",
                           b24_user.pk, app_instance.pk, exc_info=True)
            credential.refresh_from_db(fields=["access_token"])
            return credential.access_token
        except Exception:
            logger.warning("AsterX: token of b24 user %s rejected, instance %s",
                           b24_user.pk, app_instance.pk, exc_info=True)
            continue
        if not (profile.get("result") or {}).get("ADMIN"):
            BitrixUser.objects.filter(pk=b24_user.pk).update(admin=False)
            continue
        credential.refresh_from_db(fields=["access_token"])
        return credential.access_token
    return None
