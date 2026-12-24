"""Calls of WhatsApp numbers with call_dest b24: the portal whose telephony takes them (CallRoute).

The number is a SIP line of the portal (voximplant.sip.add); it needs no open line of the portal. The number page
picks the portal through the CRM route registry of separator.waba.softphone, like the accounts of amoCRM and Twenty.
"""

import logging
from collections import Counter

from django.core.exceptions import ValidationError

from separator.waba import softphone

from . import tasks
from .models import AppInstance, CallRoute
from .utils import admin_portals

logger = logging.getLogger(__name__)

KIND = "b24"


def available_instances(user):
    """Installations of our WABA app on the portals the user administers."""
    return (
        AppInstance.objects.filter(portal__in=admin_portals(user), app__connectors__service="waba")
        .select_related("portal", "app")
        .distinct()
    )


def _delete_sip_line(app_instance_id, voximplant_id):
    if voximplant_id:
        tasks.call_api.delay(app_instance_id, "voximplant.sip.delete", {"CONFIG_ID": voximplant_id})


class BitrixCrmRoute(softphone.CrmRoute):
    """Number page: which portal's telephony takes the calls of a number with call_dest b24."""

    kind = KIND

    def accounts(self, user, phone):
        instances = list(available_instances(user))
        route = CallRoute.objects.select_related("app_instance__portal", "app_instance__app").filter(phone=phone).first()
        if route and route.app_instance_id not in {item.pk for item in instances}:
            instances.append(route.app_instance)
        domains = Counter(item.portal.domain for item in instances if item.portal)
        items = []
        for item in instances:
            domain = item.portal.domain if item.portal else str(item.pk)
            label = f"{domain} ({item.app.name})" if domains[domain] > 1 and item.app else domain
            items.append((str(item.pk), label))
        return sorted(items, key=lambda pair: pair[1])

    def current(self, phone):
        route = CallRoute.objects.filter(phone=phone).first()
        return str(route.app_instance_id) if route else ""

    def account(self, user, value):
        try:
            return available_instances(user).filter(pk=value).first() if value else None
        except ValidationError:
            return None

    def connect(self, phone, account):
        """Add the number as a SIP line of the account's portal, synchronously: errors reach the caller and leave
        the previous route as it was. account None: register again on the current portal. Then the previous SIP
        line is deleted from its portal."""
        previous = CallRoute.objects.filter(phone=phone).first()
        if account is None:
            if not previous:
                raise ValueError("The number has no Bitrix24 portal")
            app_instance_id = previous.app_instance_id
        else:
            app_instance_id = account.pk
        tasks.register_voximplant_sip(phone.pk, app_instance_id)
        if previous:
            _delete_sip_line(previous.app_instance_id, previous.voximplant_id)

    def disconnect(self, phone):
        """Delete the number's SIP line from its portal's telephony and the route."""
        route = CallRoute.objects.filter(phone=phone).first()
        if route:
            _delete_sip_line(route.app_instance_id, route.voximplant_id)
            route.delete()


softphone.register_crm_route(BitrixCrmRoute())
