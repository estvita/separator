"""Routing channels to amoCRM accounts (used by the channel pages and the amoCRM widget):
softphone calls of WhatsApp numbers and chat messages of WhatsApp numbers and OLX accounts."""

import logging
import uuid

from django.db import transaction

from . import client
from .models import Installation, Route, Source

logger = logging.getLogger("django")

PHONE_FIELDS = ("call_dest", "calling", "sip_status", "srtp_key_exchange_protocol")


def available_installations(user):
    """amoCRM accounts the user may route calls to."""
    return Installation.objects.for_user(user).filter(active=True, app__telephony=True).select_related("account")


def chat_installations(user, service):
    """amoCRM accounts the user may route chat messages of a channel service (waba, olx) to."""
    return Installation.objects.for_user(user).filter(active=True, app__service=service).select_related(
        "account", "app"
    )


def channel_name(knot):
    channel = knot.channel
    if knot.service == "waba":
        return channel.phone or channel.phone_id
    if knot.service == "olx":
        return f"OLX {channel.name or channel.olx_id}"
    return str(channel)


def _create_amo_source(source):
    app = source.installation.app
    item = {"name": source.name, "external_id": source.external_id}
    if app.chat_channel_code:
        item["origin_code"] = app.chat_channel_code
    data = client.request(source.installation, "POST", "/api/v4/sources", json=[item])
    created = ((data.get("_embedded") or {}).get("sources") or [{}])[0]
    return created.get("id")


def connect_chat(knot, installation):
    """Bring the channel's messages into the amoCRM account through the app's chat source.

    A channel connected to a Bitrix24 line is refused: one channel talks to one CRM.
    """
    if knot.line_id:
        raise ValueError("The channel is connected to a Bitrix24 line; disconnect it there first")
    if installation.app.service != knot.service:
        raise ValueError("This amoCRM application does not serve this channel")
    if knot.amo_source_id and knot.amo_source.installation_id != installation.pk:
        disconnect_chat(knot)

    source = knot.amo_source if knot.amo_source_id else None
    if not source:
        # A random code, not the knot id: knot ids repeat across our servers connected to one amoCRM account, and
        # amoCRM keeps one source per code of the integration.
        source = Source.objects.create(installation=installation, external_id=uuid.uuid4().hex, name=channel_name(knot))
    if not source.source_id:
        try:
            source.source_id = _create_amo_source(source)
            source.save(update_fields=["source_id"])
        except client.AmoError as error:
            # Messages still carry source.external_id; the amoCRM source can be created on the next save.
            logger.warning("amo: source for knot %s not created: %s", knot.pk, error)
    knot.amo_source = source
    knot.save(update_fields=["amo_source"])
    if not Source.objects.filter(installation=installation, is_default=True).exists():
        # The first number of the account becomes the default one.
        set_default_source(source)
    return source


def set_default_source(source):
    """The number that sends manager messages coming through an amoCRM source of no number (e.g. the app's own)."""
    with transaction.atomic():
        Source.objects.filter(installation_id=source.installation_id, is_default=True).exclude(pk=source.pk).update(
            is_default=False
        )
        Source.objects.filter(pk=source.pk).update(is_default=True)
    source.is_default = True


def default_source_choices(installation, user):
    """Connected numbers of the account the user may make the default one (own numbers; any for a superuser)."""
    from separator.knot.models import Knot

    sources = Source.objects.filter(installation=installation, knot__isnull=False).select_related("knot")
    if not user.is_superuser:
        sources = sources.filter(knot__in=Knot.objects.owned(owner=user))
    return sources.order_by("name")


def disconnect_chat(knot):
    """Stop bringing the channel's messages into amoCRM. Returns False when it was not connected."""
    source = knot.amo_source if knot.amo_source_id else None
    if not source:
        return False
    knot.amo_source = None
    knot.save(update_fields=["amo_source"])
    source.delete()  # signals.delete_amo_source removes it in amoCRM
    if source.is_default:
        # The earliest connected number of the account takes over.
        successor = Source.objects.filter(installation_id=source.installation_id).order_by("pk").first()
        if successor:
            set_default_source(successor)
    return True


def connect_phone(phone, installation):
    """Send the number's calls to the widget of the amoCRM account (call_dest amo); routes of other CRMs are removed.

    A number not yet on the browser softphone is switched to it (Graph API calling with DTLS): Meta settings are
    applied synchronously; on failure the number and its route are restored and the error raised.
    """
    from separator.waba import softphone
    from separator.waba import tasks as waba_tasks
    from separator.waba.models import Phone

    old_route = Route.objects.filter(phone=phone).first()
    old_installation_id = old_route.installation_id if old_route else None
    route, _created = Route.objects.update_or_create(phone=phone, defaults={"installation": installation})
    if phone.call_dest in Phone.SOFTPHONE_DESTS:
        # Meta already sends the calls to the softphone: only the CRM changes.
        if phone.call_dest != "amo":
            phone.call_dest = "amo"
            phone.save(update_fields=["call_dest"])
        softphone.disconnect_other_crms(phone, "amo")
        return route

    previous = {field: getattr(phone, field) for field in PHONE_FIELDS}
    phone.call_dest = "amo"
    phone.calling = "enabled"
    phone.sip_status = "disabled"
    # Browser WebRTC accepts only DTLS-SRTP; SDES offers are rejected.
    phone.srtp_key_exchange_protocol = "DTLS"
    phone.save(update_fields=list(PHONE_FIELDS))
    try:
        waba_tasks.call_management(phone.id)
    except Exception:
        for field, value in previous.items():
            setattr(phone, field, value)
        phone.save(update_fields=list(PHONE_FIELDS))
        if old_route:
            Route.objects.filter(pk=route.pk).update(installation_id=old_installation_id)
        else:
            route.delete()
        raise
    softphone.disconnect_other_crms(phone, "amo")
    return route


def disconnect_phone(phone):
    """Stop ringing the number's calls in amoCRM. The number keeps call_dest amo and rings only in its owner's
    softphone.

    Returns False when the number was not connected to amoCRM.
    """
    deleted, _per_model = Route.objects.filter(phone=phone).delete()
    return bool(deleted)
