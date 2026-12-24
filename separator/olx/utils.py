import json
import logging
import secrets
from urllib.parse import urlencode

import redis
from django_celery_beat.models import PeriodicTask
from django.conf import settings
from django.utils import timezone


logger = logging.getLogger("django")
redis_client = redis.StrictRedis.from_url(settings.REDIS_URL)


def activate_task(olx_user):
    if not olx_user.knot.crm_connected:
        logger.info(f"OLX task for user {olx_user.olx_id} was not activated: CRM is not connected.")
        return

    olx_user.add_shedule_task()
    task_name = f"Pull threads {olx_user.olx_id}"

    try:
        existing_task = PeriodicTask.objects.get(name=task_name)
        if not existing_task.enabled:
            existing_task.enabled = True
            existing_task.last_run_at = timezone.now()
            existing_task.save(update_fields=["enabled", "last_run_at"])
    except PeriodicTask.DoesNotExist:
        logger.warning(f"Task '{task_name}' does not exist and cannot be activated.")


def deactivate_task(olx_id):
    task_name = f"Pull threads {olx_id}"

    try:
        existing_task = PeriodicTask.objects.get(name=task_name)
        existing_task.enabled = False
        existing_task.save(update_fields=["enabled"])
    except PeriodicTask.DoesNotExist:
        logger.warning(f"Task '{task_name}' does not exist and cannot be deactivated.")


OAUTH_STATE_TTL = 60 * 60
OAUTH_STATE_KEY = "olx_oauth_state:{}"


def authorization_link(olx_app, user):
    """OLX authorize URL with a one-time state bound to the app and the user who started the connection."""
    state = secrets.token_urlsafe(32)
    redis_client.setex(OAUTH_STATE_KEY.format(state), OAUTH_STATE_TTL, json.dumps({"app": str(olx_app.pk), "user": user.pk}))
    query = urlencode({"client_id": olx_app.client_id, "response_type": "code", "scope": "read write v2", "state": state})
    return f"https://www.{olx_app.client_domain}/oauth/authorize/?{query}"


def pop_authorization_state(state):
    """App and user the state was issued for; the state can be used once."""
    key = OAUTH_STATE_KEY.format(state)
    with redis_client.pipeline() as pipe:
        value, _deleted = pipe.get(key).delete(key).execute()
    return json.loads(value) if value else None
