import os

import config.redis_errors  # noqa: F401

from celery import Celery
from celery.signals import celeryd_init

# set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")

app = Celery("separator")

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django app configs.
app.autodiscover_tasks()

# Workers wait out a Redis master switchover (HAProxy closes new connections while it has no healthy backend)
# for about 24 s. With the default policy (~0.6 s) `.delay()` and `Task.retry()` fail, and Celery drops the
# running message (Reject, requeue=False). Web processes keep the default: nginx falls back to webhook-buffer
# after 3 s, and a publish that succeeded later would duplicate the buffered webhook.
WORKER_PUBLISH_RETRY_POLICY = {"max_retries": 10, "interval_start": 0, "interval_step": 1, "interval_max": 3}


@celeryd_init.connect
def set_worker_publish_retry_policy(conf=None, **kwargs):
    conf.task_publish_retry_policy = WORKER_PUBLISH_RETRY_POLICY
