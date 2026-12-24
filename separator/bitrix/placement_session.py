"""Signed session of an opened Bitrix24 placement (docs/placements.md).

Opening a placement checks the Bitrix24 token (get_app, get_owner) and resolves its context once. The page then
posts `placement_token` with every action instead of AUTH_ID: load() checks the signature locally, so an action
makes no calls to Bitrix24 and its context cannot be changed by the page. Sends to Meta or Bitrix24 go to Celery:
the action answers with a job status URL (views.placement_job), the task records the outcome with
separator.knot.jobs.done(), and static/js/placement.js polls the URL.
"""

from django.core import signing
from django.utils.translation import gettext as _

from separator.users.models import User

from . import frames
from .models import AppInstance

FIELD = "placement_token"
MAX_AGE = 3600  # the lifetime of the Bitrix24 access token checked at opening
_SALT = "separator.bitrix.placement_session"


class PlacementExpired(Exception):
    def __init__(self):
        super().__init__(_("Bitrix24 session expired. Reopen the widget."))


def is_action(request):
    """Bitrix24 opens a placement without these fields; a page opened before the token posts only action."""
    return FIELD in request.POST or "action" in request.POST


def issue(request, kind, app_instance, user=None, **ctx):
    """Token of the placement `kind` opened in this request; ctx holds what its actions need, as JSON values."""
    return signing.dumps({
        "kind": kind,
        "app_instance": str(app_instance.pk),
        "user": user.pk if user else None,
        "frames": frames.allowed_origins(request),
        "ctx": ctx,
    }, salt=_SALT, compress=True)


def load(request, kind):
    """(app_instance, user, ctx) of the token in POST; PlacementExpired when it is missing, forged, expired or
    issued for another placement."""
    try:
        data = signing.loads(request.POST.get(FIELD, ""), salt=_SALT, max_age=MAX_AGE)
    except signing.BadSignature:
        raise PlacementExpired from None
    if data["kind"] != kind:
        raise PlacementExpired
    app_instance = AppInstance.objects.select_related("app", "portal").filter(pk=data["app_instance"]).first()
    user = User.objects.filter(pk=data["user"], is_active=True).first() if data["user"] else None
    if app_instance is None or (data["user"] and user is None):
        raise PlacementExpired
    frames.allow_origins(request, data["frames"])
    return app_instance, user, data["ctx"]

