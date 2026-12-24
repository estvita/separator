import logging

import requests
from celery import shared_task

from .models import TwentyAccount

logger = logging.getLogger(__name__)

# Twenty answers these while it is overloaded, restarting or unreachable behind a proxy: the push is retried.
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504}


class TwentyPushError(Exception):
    """Twenty did not accept the push for a reason that may pass."""


@shared_task(
    autoretry_for=(requests.RequestException, TwentyPushError),
    retry_backoff=5,
    retry_backoff_max=600,
    retry_jitter=True,
    max_retries=8,
)
def push_messages(account_id, payload):
    # Twenty ingests by external_id, so a retried push does not duplicate messages.
    account = TwentyAccount.objects.filter(pk=account_id, active=True).first()
    if not account:
        logger.info("Twenty push skipped: account %s is missing or inactive", account_id)
        return None
    response = requests.post(
        account.ingest_url,
        headers={"Authorization": f"Bearer {account.connection_token}"},
        json={"workspace_id": str(account.workspace_id), **payload},
        timeout=(5, 25),
        allow_redirects=False,
    )
    if response.status_code in RETRY_STATUSES:
        raise TwentyPushError(f"Twenty push failed: HTTP {response.status_code}")
    if not 200 <= response.status_code < 300:
        # Any other refusal is permanent (unknown workspace, bad request): retrying would not change it.
        logger.warning("Twenty push rejected for account %s: HTTP %s %s",
                       account_id, response.status_code, response.text[:300])
    return response.status_code
