import uuid

from django.conf import settings
from urllib.parse import urlencode, urljoin
from django.utils.translation import gettext_lazy as _
from django.contrib.sites.models import Site
from django.db import models
from django.utils import timezone
from django.core.exceptions import ValidationError
from encrypted_fields.fields import EncryptedCharField


def generate_uuid():
    return f"gulin_{uuid.uuid4()}"

def validate_svg(file):
    if not file.name.lower().endswith('.svg'):
        raise ValidationError('Only SVG files!')

class Connector(models.Model):
    TYPE_CHOICES = [
        ('olx', 'OLX'),
        ('waweb', 'WhatsApp Web'),
        ('waba', 'WhatsApp Cloud'),
        ('telegram', 'Telegram'),
    ]
    code = models.CharField(max_length=255, default=generate_uuid, unique=True)
    service = models.CharField(max_length=255, choices=TYPE_CHOICES, blank=True, null=True)
    name = models.CharField(max_length=255, default="separator.biz", unique=False)
    icon = models.FileField(upload_to='connector_icons/', blank=True, null=True, validators=[validate_svg])
    default_line_params = models.JSONField(blank=True, null=True)

    def __str__(self):
        return self.name
    

class App(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    save_events = models.BooleanField(default=False, help_text="Chek for save inbound events")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    site = models.ForeignKey(
        Site, on_delete=models.SET_NULL, related_name="apps", blank=True, null=True
    )
    name = models.CharField(max_length=255, blank=True, unique=False)
    handler = models.CharField(max_length=1000, blank=True, help_text="Base URL")
    page_url = models.CharField(max_length=255, blank=True, default="/")
    autologin = models.BooleanField(default=True)
    min_version = models.PositiveIntegerField(default=0)
    events = models.TextField(blank=True, default="ONAPPUNINSTALL")
    connectors = models.ManyToManyField(Connector, blank=True, related_name='apps')
    asterx = models.BooleanField(default=False, help_text=_("Chek for AsterX connector"))
    vendor = models.BooleanField(default=False, help_text=_("Chek for Separator partner App"))
    bitbot = models.BooleanField(default=False, help_text=_("Chek for BitBot App"))
    client_id = models.CharField(max_length=255, blank=True, unique=False)
    client_secret = EncryptedCharField(max_length=255, blank=True)

    def __str__(self):
        return self.name

    def get_base_handler_url(self):
        if self.handler:
            return self.handler.rstrip("/") + "/"
        if self.site:
            return f"https://{self.site}/"
        return ""

    def get_bitrix_handler_url(self):
        base_url = self.get_base_handler_url()
        if not base_url:
            return ""
        return urljoin(base_url, "api/bitrix/")

    def get_bitrix_sms_handler_url(self, service=None):
        base_url = self.get_base_handler_url()
        if not base_url:
            return ""
        handler_url = urljoin(base_url, "api/bitrix/sms/")
        if service:
            handler_url = f"{handler_url}?{urlencode({'service': service})}"
        return handler_url


class Bitrix(models.Model):
    PROTOCOL_CHOICES = [
        ('http', 'HTTP'),
        ('https', 'HTTPS'),
    ]
    protocol = models.CharField(max_length=5, choices=PROTOCOL_CHOICES, default='https')
    domain = models.CharField(max_length=255)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    member_id = models.CharField(max_length=255, unique=True, blank=True, null=True)
    license = models.CharField(max_length=255, blank=True)
    license_expired = models.BooleanField(default=False)

    def __str__(self):
        return self.domain

class User(models.Model):
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, 
                              on_delete=models.CASCADE, related_name='bitrix_owners',
                              blank=True, null=True)
    bitrix = models.ForeignKey(Bitrix, on_delete=models.CASCADE, related_name='users',
        blank=True,
        null=True)
    user_id = models.PositiveIntegerField()
    admin = models.BooleanField(default=False)
    active = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.user_id} ({self.bitrix.domain})"


class AppInstance(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, blank=True, null=True
    )
    app = models.ForeignKey(App, on_delete=models.SET_NULL, related_name="installations", blank=True, null=True)
    portal = models.ForeignKey(
        Bitrix, on_delete=models.CASCADE, related_name="installations", blank=True, null=True
    )
    auth_status = models.CharField(max_length=1)
    application_token = models.CharField(max_length=255, blank=True)
    storage_id = models.CharField(max_length=255, blank=True)
    status = models.IntegerField(default=0, blank=True)
    fileAsUrl = models.BooleanField(default=True, help_text="Send file as URL, not base64")
    portal_app_id = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="ID of the application on the portal (app.info), for links to its page; reset on reinstall",
    )

    def __str__(self):
        app_name = self.app.name if self.app else "—"
        portal_domain = self.portal.domain if self.portal else "—"
        return f"{app_name} on {portal_domain}"

    def get_feature_grant(self, code):
        if not code or not self.portal_id:
            return None
        return self.portal.feature_grants.filter(feature__code=code).select_related("feature").first()

    def has_active_feature(self, code):
        grant = self.get_feature_grant(code)
        if not grant:
            return False
        if grant.feature and not grant.feature.active:
            return False
        if grant.date_end and grant.date_end <= timezone.now():
            return False
        return True


class Credential(models.Model):
    app_instance = models.ForeignKey(AppInstance, on_delete=models.CASCADE, related_name='credentials',
                               blank=True, null=True)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='credentials',
                             blank=True, null=True)
    access_token = EncryptedCharField(max_length=2000, blank=True)
    refresh_token = EncryptedCharField(max_length=2000, blank=True)
    refresh_date = models.DateTimeField(blank=True, null=True)


class ImNotify(models.Model):
    app = models.ForeignKey(App, on_delete=models.SET_NULL, related_name="messages", blank=True, null=True)
    app_instance = models.ForeignKey(AppInstance, on_delete=models.CASCADE, related_name='messages',
                                     null=True, blank=True)
    message = models.TextField()
    sent_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.message


class ApiCall(models.Model):
    app = models.ForeignKey(
        App,
        on_delete=models.SET_NULL,
        related_name="apicalls",
        null=True,
        blank=True,
    )
    app_instance = models.ForeignKey(AppInstance, on_delete=models.CASCADE, related_name='apicalls',
                                     null=True, blank=True)
    admin = models.BooleanField(default=False)
    method = models.CharField(max_length=512)
    payload = models.JSONField(blank=True, null=True)

    def __str__(self):
        return self.method


class Line(models.Model):
    line_id = models.CharField(max_length=50)
    name = models.CharField(max_length=255, default="openline")
    connector = models.ForeignKey(Connector, on_delete=models.SET_NULL, related_name="lines", blank=True, null=True)
    portal = models.ForeignKey(Bitrix, on_delete=models.CASCADE, related_name="lines", blank=True, null=True)

    class Meta:
        # connector=None: the open line itself (name, line choice); with a connector: a channel binding to the line.
        constraints = [
            models.UniqueConstraint(
                fields=["portal", "line_id", "connector"],
                nulls_distinct=False,
                name="bitrix_line_connector_unique",
            ),
        ]

    def __str__(self):
        return f"Line {self.line_id} for {self.portal}"


class Feature(models.Model):
    apps = models.ManyToManyField(App, related_name="features", blank=True)
    name = models.CharField(max_length=255)
    code = models.CharField(max_length=255, blank=True, null=True, unique=True)
    link = models.CharField(max_length=1000, blank=True)
    method = models.CharField(max_length=512)
    placements = models.TextField(blank=True, null=True)
    payload = models.JSONField(blank=True, null=True, default=dict)
    active = models.BooleanField(default=True)

    def __str__(self):
        return self.name


class FeatureGrant(models.Model):
    portal = models.ForeignKey(Bitrix, on_delete=models.CASCADE, related_name="feature_grants", blank=True, null=True)
    feature = models.ForeignKey(Feature, on_delete=models.CASCADE, related_name="grants")
    date_end = models.DateTimeField(blank=True, null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("portal", "feature"),
                name="bitrix_featuregrant_portal_feature_unique",
            )
        ]

    def __str__(self):
        return self.feature.code or f"FeatureGrant {self.pk}"
    
class VerificationCode(models.Model):
    portal = models.OneToOneField(Bitrix, on_delete=models.SET_NULL, blank=True, null=True)
    code = models.UUIDField(default=uuid.uuid4)
    expires_at = models.DateTimeField()

    def is_valid(self):
        return self.expires_at > timezone.now()


class Events(models.Model):
    app = models.ForeignKey(
        App,
        on_delete=models.SET_NULL,
        related_name="event_records",
        blank=True,
        null=True,
    )
    portal = models.ForeignKey(Bitrix, on_delete=models.CASCADE, related_name="events", blank=True, null=True)
    content = models.TextField(null=True, blank=True)
    def __str__(self):
        return f"{self.id}"


class CallRoute(models.Model):
    """A WhatsApp number with call_dest b24: its calls go to the telephony of this installation's portal, where the
    number is a SIP line (voximplant.sip.add). The number needs no open line of the portal."""

    phone = models.OneToOneField("waba.Phone", on_delete=models.CASCADE, related_name="bitrix_call_route")
    app_instance = models.ForeignKey(AppInstance, on_delete=models.CASCADE, related_name="call_routes")
    voximplant_id = models.PositiveIntegerField(blank=True, null=True, help_text="SIP line ID (voximplant.sip.add ID)")
    voximplant_reg_id = models.PositiveIntegerField(blank=True, null=True, help_text="SIP registration ID (REG_ID)")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.phone} -> {self.app_instance}"
