import uuid

from django.conf import settings
from django.contrib.sites.models import Site
from django.db import models
from encrypted_fields.fields import EncryptedCharField


class App(models.Model):
    """amoCRM integration (client_id/secret from the "Keys and scopes" tab of the integration)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, related_name="amo_apps", blank=True, null=True
    )
    site = models.ForeignKey(Site, on_delete=models.SET_NULL, related_name="amo_apps", blank=True, null=True)
    name = models.CharField(max_length=255)
    code = models.SlugField(max_length=20, unique=True, help_text="Slug of the OAuth redirect URL")
    widget_code = models.CharField(
        max_length=100, blank=True, db_default="",
        help_text='Widget code in amoCRM ("Keys and scopes" tab); the widget is configured with it on install',
    )
    client_id = models.CharField(max_length=255, unique=True, help_text="Integration ID (client_uuid)")
    client_secret = EncryptedCharField(max_length=255)
    telephony = models.BooleanField(default=False, help_text="WhatsApp calls in the amoCRM widget")

    class Service(models.TextChoices):
        WABA = "waba", "WhatsApp Cloud"
        OLX = "olx", "OLX"

    service = models.CharField(
        max_length=20, choices=Service.choices, default=Service.WABA,
        help_text="Channels whose messages the app brings into amoCRM (knot service)",
    )
    chat_channel_id = models.CharField(max_length=255, blank=True, help_text="Chats API channel ID from amoCRM support")
    chat_channel_code = models.CharField(max_length=255, blank=True, help_text="Chats API channel code, e.g. amo.ext.xxx")
    chat_secret = EncryptedCharField(max_length=255, blank=True, null=True, help_text="Chats API channel secret")
    chat_bot_id = models.CharField(
        max_length=255, blank=True, db_default="",
        help_text="Chats API bot ID (bot.id from amoCRM support's channel registration): sender ref_id of bot messages",
    )

    def __str__(self):
        return self.name

    @property
    def has_chats(self):
        return bool(self.chat_channel_id and self.chat_secret)

    @property
    def host_site(self):
        """Site the app is served from: an app without a site is offered on every site and served from the default one."""
        return self.site if self.site_id else Site.objects.get_current()

    @property
    def base_url(self):
        return f"https://{self.host_site.domain}"

    @property
    def redirect_uri(self):
        return f"{self.base_url}/amo/oauth/{self.code}/"


class Account(models.Model):
    """amoCRM account (portal)."""

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, related_name="amo_accounts", blank=True, null=True
    )
    account_id = models.PositiveBigIntegerField(unique=True)
    subdomain = models.CharField(max_length=255)
    domain = models.CharField(max_length=255, help_text="Account host, e.g. example.amocrm.ru")
    amojo_id = models.CharField(max_length=255, blank=True)

    def __str__(self):
        return self.domain


class InstallationQuerySet(models.QuerySet):
    def for_user(self, user):
        """Installations the user manages: own ones, or all for a superuser."""
        return self if user.is_superuser else self.filter(owner=user)


class Installation(models.Model):
    """App installed into an account; holds the OAuth tokens."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    app = models.ForeignKey(App, on_delete=models.CASCADE, related_name="installations")
    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="installations")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, related_name="amo_installations", blank=True, null=True
    )
    access_token = EncryptedCharField(max_length=2000, blank=True, null=True)
    refresh_token = EncryptedCharField(max_length=2000, blank=True, null=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)
    scope_id = models.CharField(max_length=255, blank=True, help_text="Chats API scope of the account")

    objects = InstallationQuerySet.as_manager()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app", "account"], name="amo_installation_unique")]

    def __str__(self):
        return f"{self.app} on {self.account}"


class Source(models.Model):
    """amoCRM lead source of one channel (WABA number, OLX account): the amoCRM counterpart of bitrix.Line."""

    installation = models.ForeignKey(Installation, on_delete=models.CASCADE, related_name="sources")
    external_id = models.CharField(max_length=36, help_text="Source code in amoCRM, sent with every chat message")
    source_id = models.PositiveBigIntegerField(null=True, blank=True, help_text="Source ID in amoCRM")
    name = models.CharField(max_length=255)
    pipeline_id = models.PositiveBigIntegerField(null=True, blank=True)
    is_default = models.BooleanField(
        default=False, help_text="Sends manager messages that come through an amoCRM source of no number"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["installation", "external_id"], name="amo_source_unique"),
            models.UniqueConstraint(
                fields=["installation"], condition=models.Q(is_default=True), name="amo_source_one_default"
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.installation.account})"


class WriteFirstChat(models.Model):
    """Chat a manager opened with "Write first": amoCRM knows it by its own conversation id until the client's
    first reply is imported with conversation_ref_id (chat-api-reference), after which the row is dropped."""

    source = models.ForeignKey(Source, on_delete=models.CASCADE, related_name="write_first_chats")
    conversation_id = models.CharField(max_length=255, help_text="Our conversation_id: the client of the channel")
    amo_conversation_id = models.CharField(max_length=255, help_text="conversation.id from the amoCRM hook")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source", "conversation_id"], name="amo_write_first_chat_unique"),
        ]

    def __str__(self):
        return f"{self.conversation_id} -> {self.amo_conversation_id}"


class Route(models.Model):
    """WhatsApp number (call_dest amo) whose softphone calls ring in the widget of an amoCRM account, with the
    amoCRM call settings of that number. Recording is the number's own setting (Phone.web_recording)."""

    class Routing(models.TextChoices):
        ALL = "all", "All operators"
        RESPONSIBLE = "responsible", "Responsible user first"

    class UnknownNumber(models.TextChoices):
        NOTHING = "nothing", "Do nothing"
        CONTACT = "contact", "Create a contact"
        UNSORTED = "unsorted", "Incoming lead in Unsorted"

    phone = models.OneToOneField("waba.Phone", on_delete=models.CASCADE, related_name="amo_route")
    installation = models.ForeignKey(Installation, on_delete=models.CASCADE, related_name="routes")
    routing = models.CharField(max_length=20, choices=Routing.choices, default=Routing.ALL)
    responsible_timeout = models.PositiveSmallIntegerField(
        default=15, help_text="Seconds the responsible user rings alone before everyone is called"
    )
    unknown_number = models.CharField(
        max_length=20, choices=UnknownNumber.choices, default=UnknownNumber.CONTACT,
        help_text="What a call from a number without an amoCRM contact creates",
    )

    def __str__(self):
        return f"{self.phone} -> {self.installation.account}"

    def save_call_settings(self, data):
        """Call settings of the number from a settings form."""
        if data.get("routing") in self.Routing.values:
            self.routing = data["routing"]
        try:
            self.responsible_timeout = min(max(int(data.get("responsible_timeout") or 15), 5), 40)
        except ValueError:
            pass
        if data.get("unknown_number") in self.UnknownNumber.values:
            self.unknown_number = data["unknown_number"]
        self.save(update_fields=["routing", "responsible_timeout", "unknown_number"])
        self.phone.web_recording = data.get("recording") == "on"
        self.phone.save(update_fields=["web_recording"])


class AccountUser(models.Model):
    """amoCRM user linked to a separator.biz user after confirming the email from the widget."""

    account = models.ForeignKey(Account, on_delete=models.CASCADE, related_name="users")
    amo_user_id = models.PositiveBigIntegerField()
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="amo_users")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["account", "amo_user_id"], name="amo_account_user_unique")]

    def __str__(self):
        return f"{self.amo_user_id} ({self.account}) -> {self.user}"


