"""Linking a channel to a CRM line. Channels call this, never the CRM module directly."""


def available(request, service):
    """(portals, app instances, free lines) of the user's CRM accounts for the service."""
    from separator.bitrix.utils import get_instances

    return get_instances(request, service)


def connect(request, line_selector, channel, service, portals=None):
    """Attach the channel to an existing line or create one ("create__<instance id>"); reports via messages.

    portals: the user's CRM accounts from available(); only their lines and installations are accepted.
    """
    from separator.bitrix.utils import connect_line

    return connect_line(request, line_selector, channel, service, portals=portals)


def relink(channel, line_selector, request=None, portals=None):
    """Attach a channel to a line, raising on failure; problems with the old line go to request messages.

    portals: the user's CRM accounts from available(); only their lines and installations are accepted.
    """
    from separator.bitrix.lines import relink as relink_knot

    return relink_knot(channel.knot, line_selector, request=request, portals=portals)


def unlink(channel, request=None):
    """Detach a channel from its line."""
    from separator.bitrix.lines import unlink as unlink_knot

    return unlink_knot(channel.knot, request=request)


def candidates(user, service, portal):
    """Knots of the user's channels of the service that a line of the portal may take: free ones,
    and for WABA also numbers already on a line of this portal (they are moved)."""
    from django.db.models import Q

    from .models import CHANNEL_SERVICES, Knot

    field = next(field for field, code in CHANNEL_SERVICES.items() if code == service)
    condition = Q(pk__in=Knot.objects.owned(owner=user).filter(
        line__isnull=True, amo_source__isnull=True, twenty_account__isnull=True
    ).values("pk"))
    if service == "waba":
        condition |= Q(line__portal=portal)
    knots = Knot.objects.of_service(service).filter(condition)
    if service == "telegram":
        knots = knots.filter(telegram_bot__is_active=True)
    return knots.select_related("line", field)


def status_label(line):
    from separator.bitrix.lines import line_status_label

    return line_status_label(line)


def portal_lines(portals):
    from separator.bitrix.models import Line

    return Line.objects.filter(portal__in=portals, connector__isnull=True).select_related("portal").order_by(
        "portal__domain", "name", "line_id"
    )


def is_crm_admin(user, knot):
    """User is an active admin of the CRM account the knot's line belongs to."""
    if not knot.line_id or not knot.line.portal_id:
        return False
    from separator.bitrix.models import User as BitrixUser

    return BitrixUser.objects.filter(owner=user, bitrix_id=knot.line.portal_id, admin=True, active=True).exists()
