"""WhatsApp calls in amoCRM: the widget is a softphone of separator.waba.softphone.

A number with call_dest amo and an amo.Route rings in the widget of every amoCRM user of the route's installation
(operator `amo:<installation id>:<amoCRM user id>`). This module adds what amoCRM needs on top:
- routing `responsible`: the contact's responsible user rings alone for responsible_timeout seconds when online;
- the amoCRM incoming call card (notify_call) while the call rings;
- the amoCRM call log after the call, with the recording in the amoCRM file storage (tasks.log_call).
"""

import logging

from django.core.exceptions import ValidationError
from django.dispatch import receiver

from separator.waba import calling, softphone
from separator.waba.models import WebCall

from . import client as amo_client
from .models import AccountUser, Installation, Route
from .numbers import available_installations

logger = logging.getLogger("django")

KIND = "amo"


def operator_key(installation_id, amo_user_id):
    return f"{KIND}:{installation_id}:{int(amo_user_id)}"


def parse_operator(key):
    """(installation id, amoCRM user id) of an amo operator key, or (None, None)."""
    rest = softphone.operator_kind_id(key, KIND)
    installation_id, _sep, user_id = (rest or "").rpartition(":")
    return (installation_id, int(user_id)) if installation_id and user_id.isdigit() else (None, None)


def route_of(record):
    """The amoCRM route of the call's number while the integration is installed, or None."""
    return Route.objects.select_related("installation__account", "installation__app__site").filter(
        phone_id=record.phone_id, installation__active=True
    ).first()


def _operator(operator_id):
    installation_id, _sep, user_id = operator_id.rpartition(":")
    if not installation_id or not user_id.isdigit():
        return None
    try:
        installation = Installation.objects.select_related("account", "app").filter(
            pk=installation_id, active=True, app__telephony=True
        ).first()
    except ValueError:
        return None
    if not installation:
        return None
    linked = AccountUser.objects.select_related("user").filter(
        account=installation.account, amo_user_id=int(user_id)
    ).first()
    name = (linked.user.name or linked.user.email) if linked else f"amoCRM {user_id}"
    phones = Route.objects.filter(installation=installation, phone__call_dest=KIND).values_list("phone_id", flat=True)
    return softphone.Operator(operator_key(installation.pk, user_id), name, phones)


softphone.register_operators(KIND, _operator)


class AmoCrmRoute(softphone.CrmRoute):
    """Number page: which amoCRM account rings in its widget for a number with call_dest amo."""

    kind = KIND

    def accounts(self, user, phone):
        items = [(str(item.pk), item.account.domain) for item in available_installations(user)]
        route = Route.objects.select_related("installation__account").filter(phone=phone).first()
        if route and str(route.installation_id) not in dict(items):
            items.append((str(route.installation_id), route.installation.account.domain))
        return items

    def current(self, phone):
        route = Route.objects.filter(phone=phone).first()
        return str(route.installation_id) if route else ""

    def account(self, user, value):
        try:
            return available_installations(user).filter(pk=value).first() if value else None
        except ValidationError:
            return None

    def connect(self, phone, account):
        Route.objects.update_or_create(phone=phone, defaults={"installation": account})

    def disconnect(self, phone):
        Route.objects.filter(phone=phone).delete()


softphone.register_crm_route(AmoCrmRoute())


def close_widgets(installation_ids):
    """The integration was removed from amoCRM: open widgets of its users stop at once, not at their next ping."""
    for installation_id in installation_ids:
        for key in softphone.online_operators(f"{KIND}:{installation_id}:") or []:
            softphone.push_operator(key, {"type": "uninstalled"})


def responsible_first(record):
    """The online responsible user of the caller's contact, when the number routes to the responsible user first."""
    route = route_of(record)
    if not route or route.routing != Route.Routing.RESPONSIBLE:
        return None
    try:
        contact = amo_client.find_contact(route.installation, calling.e164(record.client))
    except Exception as error:
        logger.warning("amo: contact lookup failed for %s: %s", record.client, error)
        return None
    user_id = contact and contact.get("responsible_user_id")
    if not user_id:
        return None
    key = operator_key(route.installation_id, user_id)
    return ([key], route.responsible_timeout) if softphone.is_online(key) else None


softphone.register_ring_first(responsible_first)


@receiver(softphone.call_ringing, sender=WebCall)
def notify_ringing(sender, call, operators=None, **kwargs):
    """The amoCRM incoming call card for the users whose widget rings."""
    from . import tasks

    route = route_of(call)
    if not route:
        return
    users = None
    if operators is not None:
        ours = [parse_operator(key) for key in operators]
        users = [user_id for installation_id, user_id in ours if installation_id == str(route.installation_id)]
        if not users:
            return
    tasks.notify_call.delay(str(call.pk), users)


@receiver(softphone.call_ended, sender=WebCall)
def log_ended(sender, call, **kwargs):
    from . import tasks

    if route_of(call):
        tasks.log_call.delay(str(call.pk))
