"""Template broadcasts: the monthly limit, the start and the cancellation, the same for the broadcast page of the site
and for AI agents (separator.home)."""

import json
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django_celery_beat.models import ClockedSchedule, PeriodicTask

from separator.knot.models import Knot

from . import tasks, utils
from .models import TemplateBroadcast, TemplateBroadcastRecipient


# A double click sends the broadcast form twice within this time.
DOUBLE_SUBMIT = timedelta(seconds=10)


class LimitExceeded(ValueError):
    """The free broadcast does not fit into what is left of the number's monthly limit."""

    def __init__(self, left, limit):
        self.left, self.limit = left, limit
        super().__init__(_(
            "Free broadcast limit for this month: %(left)s of %(limit)s messages left. Renew the CRM tariff to send more."
        ) % {"left": left, "limit": limit})


def messages_left(phones, site_id):
    """How many broadcast messages each number may still send this month: {phone.id: count, or None without a limit}."""
    phones = list(phones)
    left = {phone.id: None for phone in phones}
    quota = utils.broadcast_quota([phone for phone in phones if phone.knot.is_expired()], site_id)
    return left | {phone_id: max(limit - used, 0) for phone_id, (limit, used) in quota.items() if limit}


def check_limit(phone, site_id, count):
    """A paid knot has no limit, an unpaid one sends for free within the limit."""
    if not phone.knot.is_expired():
        return
    limit, used = utils.broadcast_quota([phone], site_id)[phone.id]
    if limit and used + count > limit:
        raise LimitExceeded(max(limit - used, 0), limit)


def recipient_rows(recipients, components=None):
    """Unsaved recipients; components: {recipient: Meta components} of a broadcast with own values for each of them."""
    components = components or {}
    return [TemplateBroadcastRecipient(recipient_phone=item, components=components.get(item)) for item in recipients]


def find_repeated(owner, phone, template, text, scheduled_at, rows, within):
    """The broadcast with the same template, text, time, recipients and their values created within this time."""
    candidates = TemplateBroadcast.objects.filter(
        owner=owner, phone=phone, template=template, text=text, scheduled_at=scheduled_at,
        recipients_count=len(rows), created_at__gte=timezone.now() - within,
    ).exclude(status="cancelled")
    wanted = {row.recipient_phone: row.param_texts for row in rows}
    return next(
        (item for item in candidates if {row.recipient_phone: row.param_texts for row in item.recipients.all()} == wanted),
        None,
    )


@transaction.atomic
def start(owner, phone, template, rows, *, text, components=None, scheduled_at=None, within=DOUBLE_SUBMIT):
    """Create the broadcast and send it now or at scheduled_at: (broadcast, True). The same broadcast created within
    `within` is returned instead: (broadcast, False). rows: recipient_rows(); components: those the rows share.
    Raises LimitExceeded."""
    # The knot row lock serializes broadcasts of one number: together they cannot exceed the limit, and a repeated
    # one waits for the first and then sees it.
    phone.knot = Knot.objects.select_for_update().get(pk=phone.knot.pk)
    repeated = find_repeated(owner, phone, template, text, scheduled_at, rows, within)
    if repeated:
        return repeated, False
    check_limit(phone, owner.site_id, len(rows))
    broadcast = TemplateBroadcast.objects.create(
        template=template,
        phone=phone,
        owner=owner,
        name=timezone.now().strftime("%Y-%m-%d %H:%M:%S"),
        text=text,
        recipients_count=len(rows),
        status="pending",
        scheduled_at=scheduled_at,
        free=phone.knot.is_expired(),
    )
    for row in rows:
        row.broadcast = broadcast
    TemplateBroadcastRecipient.objects.bulk_create(rows)
    args = [template.id, [row.recipient_phone for row in rows], phone.id]
    kwargs = {"components": components, "broadcast_id": broadcast.id}
    if scheduled_at and scheduled_at > timezone.now():
        task = PeriodicTask.objects.create(
            name=f"waba-broadcast-{broadcast.id}",
            task=tasks.send_message.name,
            clocked=ClockedSchedule.objects.create(clocked_time=scheduled_at),
            one_off=True,
            args=json.dumps(args),
            kwargs=json.dumps(kwargs),
        )
        broadcast.scheduled_task_id = str(task.id)
        broadcast.save(update_fields=["scheduled_task_id"])
    else:
        transaction.on_commit(lambda: tasks.send_message.delay(*args, **kwargs))
    return broadcast, True


def cancel(broadcast):
    """Cancel a broadcast that has not started: a send task takes only pending recipients. False: too late."""
    if broadcast.status != "pending":
        return False
    if broadcast.scheduled_task_id:
        PeriodicTask.objects.filter(id=broadcast.scheduled_task_id).update(enabled=False)
    broadcast.status = "cancelled"
    broadcast.save(update_fields=["status"])
    broadcast.recipients.filter(status="pending").update(status="cancelled")
    return True
