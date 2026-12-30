import uuid

from django.conf import settings
from django.db import models
from django.contrib.sites.models import Site
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from encrypted_fields.fields import EncryptedCharField

from separator.bitrix.models import Bitrix
from separator.voip.models import Server, Extension

class App(models.Model):
    class AuthFlow(models.TextChoices):
        POPUP = "popup", "Popup"
        MANUAL = "manual", "Manual"
        HOSTED = "hosted", "Hosted"

    name = models.CharField(max_length=255, default="separator.biz")
    showObaForm = models.BooleanField(default=False, help_text="Show Official Business Account application form")
    events = models.BooleanField(default=False, help_text="Chek for save inbound events")
    auth_flow = models.CharField(max_length=20, choices=AuthFlow.choices, default=AuthFlow.POPUP)
    business_app_onboarding = models.BooleanField(
        default=False,
        help_text="Enable WhatsApp Business App onboarding/coexistence Embedded Signup flow",
    )
    register = models.BooleanField(default=True, help_text="Register phone numbers after onboarding")
    subscribe = models.BooleanField(default=True, help_text="Subscribe WABAs to webhook events")
    sites = models.ManyToManyField(Site, related_name="waba_apps", blank=True)
    client_id = models.CharField(max_length=255, editable=True, default='')
    config_id = models.CharField(max_length=255, editable=True, default='')
    es_version = models.CharField(
        max_length=10,
        default="v4",
        verbose_name="ES Version",
    )
    session_info_version = models.CharField(
        max_length=10,
        default="3",
        verbose_name="Session Info Version",
    )
    client_secret = EncryptedCharField(max_length=500, editable=True, default='')
    access_token = EncryptedCharField(max_length=2000, default='',
                                    help_text="System admin user access_token")
    openai_api_key = EncryptedCharField(max_length=2000, blank=True, null=True)
    api_version = models.IntegerField(default=20)
    verify_token = models.CharField(
        max_length=100,
        default=uuid.uuid4,
        editable=False,
        unique=True,
    )
    skip_type = models.CharField(max_length=1020, editable=True, default='revoke', help_text="do not process msg types")
    sip_server = models.ForeignKey(Server, on_delete=models.SET_NULL, blank=True, null=True)
    fallback_app = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="fallback_apps",)
    def __str__(self):
        return f"{self.client_id} ({self.name})"


class PartnerApp(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="waba_partner_apps")
    app = models.ForeignKey(App, on_delete=models.CASCADE, related_name="partner_apps")
    name = models.CharField(max_length=255)
    webhook_url = models.URLField(max_length=200)
    redirect_url = models.URLField()
    verify_token = models.CharField(
        max_length=100,
        default=uuid.uuid4,
        editable=False,
        unique=True,
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.name} ({self.id})"


class Waba(models.Model):
    app = models.ForeignKey(App, on_delete=models.SET_NULL, null=True, blank=True)
    partner_app = models.ForeignKey(
        PartnerApp,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="wabas",
    )
    waba_id = models.CharField(max_length=255, editable=True, unique=True)
    dataset = models.PositiveBigIntegerField(default=0)
    access_token = EncryptedCharField(max_length=2000)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    subscribed = models.BooleanField(default=True, help_text="Subscribed to webhook events")

    def __str__(self):
        return f"{self.waba_id}"


class Phone(models.Model):
    TYPES_CHOICES = [
        ('cloud', 'cloud'),
        ('app', 'app'),
    ]
    TRANSCRIBE_MODEL_CHOICES = [
        ("gpt-4o-mini-transcribe", "gpt-4o-mini-transcribe"),
        ("gpt-4o-transcribe", "gpt-4o-transcribe"),
        ("gpt-4o-transcribe-diarize", "gpt-4o-transcribe-diarize"),
    ]
    phone = models.CharField(max_length=20, unique=True, null=True, blank=True)
    type = models.CharField(max_length=10, choices=TYPES_CHOICES, default="cloud")
    pin = models.CharField(max_length=6, default="000000")
    phone_id = models.CharField(max_length=50, unique=True)
    sms_service = models.BooleanField(default=True)
    skip_errors = models.BooleanField(default=False, help_text="Do not send errors from FB to Bitrix")
    ChatFromSms = models.BooleanField(default=False)
    read_receipts = models.BooleanField(default=False)
    file_proxy = models.BooleanField(default=True, help_text="Proxy inbound files to Bitrix instead of saving temp files")
    tokens = models.PositiveIntegerField(default=0)
    transcribe_model = models.CharField(
        max_length=50,
        choices=TRANSCRIBE_MODEL_CHOICES,
        default="gpt-4o-mini-transcribe",
    )
    waba = models.ForeignKey(Waba, on_delete=models.CASCADE, related_name="phones", null=True, blank=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    availableInB24 = models.BooleanField(default=True)
    availabletoB24admins = models.BooleanField(default=True)

    # Calling settings
    STATUS_CHOICES = [
        ('enabled', 'ENABLED'),
        ('disabled', 'DISABLED'),
    ]
    STRP_PROTOCOL = [
        ('DTLS', 'DTLS'),
        ('SDES', 'SDES'),
    ]
    CALL_DEST = [
        ('disabled', 'Disabled'),
        ('b24', 'Bitrix24'),
        ('ext', 'SIP Extension'),
        ('pbx', 'SIP Server'),
        ('amo', 'amoCRM'),
        ('twenty', 'Twenty'),
    ]
    # Calls of these destinations ring in the browser softphone (separator.waba.softphone) and in the CRM's route.
    SOFTPHONE_DESTS = ("amo", "twenty")
    # Destinations with a CRM account picked on the number page (softphone.crm_route): b24 is the portal's telephony.
    CRM_DESTS = ("b24", *SOFTPHONE_DESTS)

    call_dest = models.CharField(max_length=10, choices=CALL_DEST, default="disabled", blank=True)
    calling = models.CharField(max_length=10, choices=STATUS_CHOICES, default="disabled", blank=True)
    srtp_key_exchange_protocol = models.CharField(max_length=10, choices=STRP_PROTOCOL, default="SDES", blank=True)
    callback_permission_status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="enabled", blank=True)
    sip_status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="enabled", blank=True)
    sip_user_password = models.CharField(max_length=250, null=True, blank=True, help_text="Whatsapp Cloud SIP Password")
    sip_hostname = models.CharField(max_length=200, blank=True)
    sip_port = models.PositiveIntegerField(default=5061, blank=True)
    additional_codecs = models.BooleanField(default=False, help_text="Enable PCMA, PCMU")
    sip_extensions = models.ForeignKey(Extension, on_delete=models.SET_NULL, null=True, blank=True)
    calls_date_end = models.DateTimeField(null=True, blank=True)
    web_recording = models.BooleanField(
        default=True, db_default=True, help_text="Browser softphone records answered calls (call_dest amo or twenty)"
    )

    def calls_expired(self):
        return bool(self.calls_date_end and timezone.now() > self.calls_date_end)

    def save(self, *args, **kwargs):
        if self.phone:
            self.phone = '+' + ''.join(filter(str.isdigit, self.phone))
        super().save(*args, **kwargs)
    def __str__(self):
        return f"{self.phone} ({self.phone_id})"
    

MEDIA_FORMATS = frozenset({"IMAGE", "VIDEO", "DOCUMENT", "GIF"})


def _example_values(example, keys):
    values = []
    for key in keys:
        item = example.get(key)
        if isinstance(item, list) and item and isinstance(item[0], list):
            values.extend(item[0])
        elif isinstance(item, list):
            values.extend(item)
        elif item:
            values.append(item)
    return values


class Template(models.Model):
    """A message template of a WABA, only an APPROVED one can be sent; id is Meta's template id, components are stored
    as Meta returns them."""
    id = models.CharField(primary_key=True, max_length=255)
    waba = models.ForeignKey(Waba, on_delete=models.CASCADE, related_name="templates")
    category = models.CharField(max_length=64, default="MARKETING")
    name = models.CharField(max_length=255)
    lang = models.CharField(max_length=10)
    status = models.CharField(max_length=255)
    components = models.JSONField(default=list, blank=True, help_text="Template components as Meta returns them")
    availableInB24 = models.BooleanField(default=True)
    default = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.name} ({self.lang})"

    @cached_property
    def parts(self):
        """Components with their parameters. A part's index is its position in components, a button's index its
        position in the buttons; named params are (name, example), positional params are examples in order (position
        = list index + 1). A URL button with {{...}} in its url is dynamic: it takes one parameter, the url suffix."""
        parts = []
        for index, component in enumerate(self.components or []):
            example = component.get("example") or {}
            buttons = []
            for button_index, button in enumerate(component.get("buttons") or []):
                button_type = str(button.get("type") or "").upper()
                url = button.get("url") or ""
                button_example = button.get("example")
                if isinstance(button_example, list):
                    button_example = button_example[0] if button_example else None
                buttons.append({
                    "index": button_index,
                    "type": button_type,
                    "text": button.get("text"),
                    "url": url,
                    "example": button_example,
                    "dynamic": button_type == "URL" and "{{" in url,
                })
            parts.append({
                "index": index,
                "type": str(component.get("type") or "").upper(),
                "format": str(component.get("format") or "").upper() or None,
                "text": component.get("text"),
                "named": [
                    (item["param_name"], item.get("example"))
                    for key in ("header_text_named_params", "body_text_named_params")
                    for item in example.get(key) or []
                    if item.get("param_name")
                ],
                "positional": _example_values(example, ("header_text", "body_text")),
                "buttons": buttons,
            })
        return parts

    @property
    def header_format(self):
        return next((part["format"] for part in self.parts if part["type"] == "HEADER"), None)


class Interactive(models.Model):
    TYPE_CHOICES = [
        ("button", _("Reply buttons")),
        ("list", _("List")),
        ("cta_url", _("CTA URL")),
        ("voice_call", _("Call button")),
        ("call_permission_request", _("Call permission request")),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="waba_interactives")
    portal = models.ForeignKey(Bitrix, on_delete=models.CASCADE, related_name="waba_interactives", null=True, blank=True)
    name = models.CharField(max_length=255)
    type = models.CharField(max_length=32, choices=TYPE_CHOICES)
    payload = models.JSONField(default=dict)
    hashtag = models.CharField(max_length=255, blank=True, default="")

    def __str__(self):
        return self.name


Interactive.add_to_class("global", models.BooleanField(default=False))


class TemplateBroadcast(models.Model):
    STATUS_CHOICES = [
        ("pending", "pending"),
        ("sent", "sent"),
        ("delivered", "delivered"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
    ]

    template = models.ForeignKey(Template, on_delete=models.SET_NULL, null=True, blank=True, related_name="broadcasts")
    phone = models.ForeignKey(Phone, on_delete=models.CASCADE, related_name="broadcasts")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    name = models.CharField(max_length=255)
    text = models.TextField(null=True, blank=True)
    recipients_count = models.PositiveIntegerField(default=0)
    delivered_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=128, choices=STATUS_CHOICES, default="pending")
    scheduled_at = models.DateTimeField(null=True, blank=True)
    scheduled_task_id = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    free = models.BooleanField(
        default=False, db_default=False,
        help_text="Sent within the free limit with an unpaid knot: no broadcast marker, statuses not tracked",
    )

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Broadcast"
        verbose_name_plural = "Broadcasts"


class TemplateBroadcastRecipient(models.Model):
    STATUS_CHOICES = [
        ("pending", "pending"),
        # Taken by a send task: the request to Meta is under way, or its outcome is unknown.
        ("sending", "sending"),
        ("sent", "sent"),
        ("delivered", "delivered"),
        ("failed", "failed"),
        ("cancelled", "cancelled"),
    ]

    broadcast = models.ForeignKey(TemplateBroadcast, on_delete=models.CASCADE, related_name="recipients")
    recipient_phone = models.CharField(max_length=128)
    wamid = models.CharField(max_length=255, null=True, blank=True)
    status = models.CharField(max_length=128, choices=STATUS_CHOICES, default="pending")
    error_json = models.JSONField(null=True, blank=True)
    components = models.JSONField(
        null=True, blank=True,
        help_text="Meta components of this recipient (CSV broadcast); empty: the broadcast's shared components",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.recipient_phone} ({self.status})"

    @property
    def param_texts(self):
        """Values of the text parameters this recipient was sent, in order."""
        return [
            parameter["text"]
            for component in self.components or []
            for parameter in component.get("parameters") or []
            if parameter.get("type") == "text"
        ]

    class Meta:
        verbose_name = "Recipient"
        verbose_name_plural = "Recipients"


class Event(models.Model):
    waba = models.ForeignKey(Waba, on_delete=models.CASCADE, related_name="events", null=True, blank=True)
    date = models.DateTimeField(auto_now_add=True)
    content = models.TextField(null=True, blank=True)

    def __str__(self):
        return f"{self.id}"


class Error(models.Model):
    code = models.PositiveIntegerField()
    subcode = models.PositiveIntegerField(null=True, blank=True)
    type = models.CharField(max_length=255, null=True, blank=True)
    original = models.BooleanField(default=True)
    fallback = models.BooleanField(default=False)
    retry = models.BooleanField(default=True)
    details = models.TextField(null=True, blank=True)
    message = models.TextField(null=True, blank=True)
    
    def __str__(self):
        if self.subcode:
            return f"{self.code}:{self.subcode}"
        return f"{self.code}"


class Ctwa(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    waba = models.ForeignKey(Waba, on_delete=models.CASCADE, related_name="ctwas")
    waba_phone = models.ForeignKey(Phone, on_delete=models.CASCADE, related_name="ctwas", null=True, blank=True)
    phone = models.CharField(max_length=128, null=True, blank=True)
    clid = models.CharField(max_length=2048)
    source_type = models.CharField(max_length=64, null=True, blank=True)
    source_id = models.PositiveBigIntegerField(default=0)
    source_url = models.CharField(max_length=1024, null=True, blank=True)

    def __str__(self):
        return f"{self.id}"


class CtwaEvents(models.Model):
    ctwa = models.ForeignKey(Ctwa, on_delete=models.CASCADE, related_name="events")
    date = models.DateTimeField()
    event = models.CharField(max_length=128)

    def __str__(self):
        return f"{self.date} - {self.event}"


class ApiCall(models.Model):
    METHOD_CHOICES = [
        ("get", "get"),
        ("post", "post"),
        ("delete", "delete")
    ]
    waba = models.ForeignKey(Waba, on_delete=models.CASCADE, null=True, blank=True)
    phone = models.ForeignKey(Phone, on_delete=models.CASCADE, null=True, blank=True)
    method = models.CharField(max_length=16, choices=METHOD_CHOICES)
    endpoint = models.CharField(max_length=1024, null=True, blank=True)
    payload = models.JSONField(blank=True, null=True)


class WebCall(models.Model):
    """WhatsApp call of a number with a softphone call_dest (amo, twenty), answered in the browser softphone (/waba/phone/)."""

    class Direction(models.TextChoices):
        INBOUND = "inbound", "Inbound"
        OUTBOUND = "outbound", "Outbound"

    class Status(models.TextChoices):
        RINGING = "ringing", "Ringing"
        ANSWERING = "answering", "Answering"
        ANSWERED = "answered", "Answered"
        COMPLETED = "completed", "Completed"
        MISSED = "missed", "Missed"
        REJECTED = "rejected", "Rejected"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    phone = models.ForeignKey(Phone, on_delete=models.CASCADE, related_name="web_calls")
    wa_call_id = models.CharField(
        max_length=255, unique=True, null=True, blank=True,
        help_text="WhatsApp call id; empty until Meta accepts an outgoing call request",
    )
    direction = models.CharField(max_length=10, choices=Direction.choices, default=Direction.INBOUND)
    client = models.CharField(max_length=64, help_text="WhatsApp user phone or BSUID")
    client_name = models.CharField(max_length=255, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RINGING)
    operator = models.CharField(
        max_length=64, blank=True, help_text="Who answered or placed the call: <kind>:<id>, e.g. user:12, twenty:5"
    )
    operator_name = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    answered_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    duration = models.PositiveIntegerField(default=0)
    note = models.CharField(max_length=255, blank=True, help_text="Call result text")
    offer = models.TextField(blank=True, help_text="SDP offer from Meta, kept until the call is answered or ends")
    finished = models.BooleanField(default=False, help_text="The end of the call was announced to subscribers (CRMs)")

    class Meta:
        verbose_name = "Voice call"
        verbose_name_plural = "Voice Calls"

    def __str__(self):
        return self.wa_call_id or str(self.pk)


class WebCallRecording(models.Model):
    """Softphone recording (webm/opus) kept until subscribers fetch it; old ones are removed on later uploads."""

    call = models.OneToOneField(WebCall, on_delete=models.CASCADE, primary_key=True, related_name="recording")
    data = models.BinaryField()
    created_at = models.DateTimeField(auto_now_add=True)
