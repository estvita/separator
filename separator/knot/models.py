from django.db import models
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.core.exceptions import ValidationError
from django.utils import timezone

from separator.users.models import Message

CHANNEL_SERVICES = {"waba_phone": "waba", "waweb_session": "waweb", "olx_user": "olx", "telegram_bot": "telegram"}
CHANNEL_FIELDS = tuple(CHANNEL_SERVICES)
CRM_FIELDS = ("line", "amo_source", "twenty_account")
# Channels that carry text with an unpaid knot (the hitchhiker tariff), and the code of users.Message with its signature.
HITCHHIKER_SERVICES = {"waba"}
HITCHHIKER_CODE = "hitchhiker"


def exactly_one_channel():
    condition = Q()
    for field in CHANNEL_FIELDS:
        condition |= Q(**{f"{other}__isnull": other != field for other in CHANNEL_FIELDS})
    return condition


def at_most_one_crm():
    condition = Q(**{f"{field}__isnull": True for field in CRM_FIELDS})
    for field in CRM_FIELDS:
        condition |= Q(**{f"{other}__isnull": other != field for other in CRM_FIELDS})
    return condition


class KnotQuerySet(models.QuerySet):
    def owned(self, **lookup):
        """Filter by the channel owner, e.g. owned(owner=user) or owned(owner__site_id=1)."""
        condition = Q()
        for field in CHANNEL_FIELDS:
            condition |= Q(**{f"{field}__{key}": value for key, value in lookup.items()})
        return self.filter(condition)

    def of_service(self, service):
        """Knots of one channel type, e.g. of_service("olx")."""
        field = next(field for field, code in CHANNEL_SERVICES.items() if code == service)
        return self.filter(**{f"{field}__isnull": False})

    def with_owner_id(self):
        return self.annotate(channel_owner_id=Coalesce(*(f"{field}__owner_id" for field in CHANNEL_FIELDS)))


class Knot(models.Model):
    waba_phone = models.OneToOneField(
        "waba.Phone", on_delete=models.CASCADE, related_name="knot", null=True, blank=True
    )
    waweb_session = models.OneToOneField(
        "waweb.Session", on_delete=models.CASCADE, related_name="knot", null=True, blank=True
    )
    olx_user = models.OneToOneField(
        "olx.OlxUser", on_delete=models.CASCADE, related_name="knot", null=True, blank=True
    )
    telegram_bot = models.OneToOneField(
        "telegram.Bot", on_delete=models.CASCADE, related_name="knot", null=True, blank=True
    )
    line = models.OneToOneField(
        "bitrix.Line", on_delete=models.SET_NULL, related_name="knot", null=True, blank=True
    )
    amo_source = models.OneToOneField(
        "amo.Source", on_delete=models.SET_NULL, related_name="knot", null=True, blank=True
    )
    twenty_account = models.ForeignKey(
        "twenty.TwentyAccount", on_delete=models.SET_NULL, related_name="knots",
        null=True, blank=True, db_constraint=False, db_index=False,
    )
    date_end = models.DateTimeField(null=True, blank=True)
    broadcast_limit = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Free broadcast messages per calendar month; empty = site default; 0 = unlimited",
    )

    objects = KnotQuerySet.as_manager()

    class Meta:
        constraints = [
            models.CheckConstraint(name="knot_exactly_one_channel", condition=exactly_one_channel()),
            models.CheckConstraint(name="knot_at_most_one_crm", condition=at_most_one_crm()),
        ]

    def __str__(self):
        date_end = self.date_end.strftime("%Y-%m-%d") if self.date_end else "—"
        return f"{self.pk} ({date_end})"

    def clean(self):
        super().clean()
        if sum(bool(value) for value in (self.line_id, self.amo_source_id, self.twenty_account_id)) > 1:
            raise ValidationError("A channel can be linked to only one CRM")
        if self.twenty_account_id and self.owner_id != self.twenty_account.owner_id:
            raise ValidationError({"twenty_account": "The Twenty account must belong to the channel owner"})

    @property
    def channel(self):
        for field in CHANNEL_FIELDS:
            if getattr(self, f"{field}_id"):
                return getattr(self, field)
        return None

    @property
    def owner(self):
        channel = self.channel
        return channel.owner if channel else None

    @property
    def owner_id(self):
        channel = self.channel
        return channel.owner_id if channel else None

    @property
    def service(self):
        for field, service in CHANNEL_SERVICES.items():
            if getattr(self, f"{field}_id"):
                return service
        return None

    @property
    def label(self):
        """Human name of the channel: list labels and the name of a new CRM line."""
        channel = self.channel
        service = self.service
        if service == "waba":
            return channel.phone or channel.phone_id or "WhatsApp"
        if service == "waweb":
            return channel.phone or str(channel.session)
        if service == "olx":
            return channel.name or channel.olx_id
        if service == "telegram":
            return f"@{channel.username}"
        return ""

    @property
    def crm_connected(self):
        """Linked to a CRM: a Bitrix24 line or an amoCRM source."""
        return bool(self.line_id or self.amo_source_id or self.twenty_account_id)

    def attach_line(self, line):
        if self.amo_source_id or self.twenty_account_id:
            raise ValidationError("Disconnect the current CRM before linking a Bitrix24 line")
        Knot.objects.filter(line=line).exclude(pk=self.pk).update(line=None)
        self.line = line
        self.save(update_fields=["line"])

    def is_expired(self):
        return bool(self.date_end and timezone.now() > self.date_end)

    def hitchhiker_text(self):
        """The hitchhiker tariff: an unpaid knot carries text, signed with this text when it goes from the CRM.
        "" when the knot is paid, the channel has no such tariff or the owner's site has no signature."""
        if not self.is_expired() or self.service not in HITCHHIKER_SERVICES:
            return ""
        owner = self.owner
        if not owner or not owner.site_id:
            return ""
        texts = Message.objects.filter(code=HITCHHIKER_CODE, sites=owner.site_id).order_by("pk")
        return (texts.values_list("message", flat=True).first() or "").strip()

    def is_blocked(self):
        """Unpaid and without the hitchhiker tariff: nothing is delivered in either direction."""
        return self.is_expired() and not self.hitchhiker_text()
