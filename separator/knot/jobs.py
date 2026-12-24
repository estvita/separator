"""Outcome of a channel send started from a CRM widget: the channel task records it with done(), the widget page
polls state() (separator/bitrix/placement_session.py, bitrix.views.placement_job)."""

import uuid

from django.core.cache import cache

TTL = 600


def new():
    return uuid.uuid4().hex


def done(key, error=None):
    cache.set(_cache_key(key), {"state": "error", "error": error} if error else {"state": "ok"}, TTL)


def state(key):
    return cache.get(_cache_key(key)) or {"state": "pending"}


def _cache_key(key):
    return f"knot:job:{key}"
