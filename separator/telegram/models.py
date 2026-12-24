import secrets

from django.conf import settings
from django.db import models
from django.db.models import Q
from encrypted_fields.fields import EncryptedCharField


def generate_secret():
    return secrets.token_urlsafe(48)


class Bot(models.Model):
    """Telegram bot connected by its owner; the channel of a knot."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    token = EncryptedCharField(max_length=2000)
    bot_id = models.BigIntegerField(unique=True)
    username = models.CharField(max_length=64)
    first_name = models.CharField(max_length=255, blank=True)
    # Sent by Telegram in X-Telegram-Bot-Api-Secret-Token: identifies the bot on the shared webhook URL.
    secret_token = models.CharField(max_length=128, unique=True, default=generate_secret)
    webhook_url = models.CharField(max_length=255, blank=True)
    can_connect_to_business = models.BooleanField(default=False)
    is_managed = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"@{self.username}"


class ManagerBot(models.Model):
    """Bot that creates managed bots for the users of the sites linked to it in their site profiles.

    https://core.telegram.org/bots/features#managed-bots"""

    name = models.CharField(max_length=255, blank=True)
    token = EncryptedCharField(max_length=2000)
    bot_id = models.BigIntegerField(unique=True)
    username = models.CharField(max_length=64)
    # Sent by Telegram in X-Telegram-Bot-Api-Secret-Token: tells the manager bot's updates on the shared webhook URL.
    secret_token = models.CharField(max_length=128, unique=True, default=generate_secret)
    webhook_url = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name or f"@{self.username}"


class Account(models.Model):
    """Telegram account a user signs in with (separator.telegram.login)."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="telegram_account")
    telegram_id = models.BigIntegerField(unique=True)
    username = models.CharField(max_length=64, blank=True)
    name = models.CharField(max_length=255, blank=True)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Telegram account"

    def __str__(self):
        return f"{self.name or self.telegram_id} → {self.user}"


class BusinessConnection(models.Model):
    """Telegram Business account connected to a bot (https://core.telegram.org/bots/api#businessconnection)."""

    bot = models.ForeignKey(Bot, on_delete=models.CASCADE, related_name="business_connections")
    connection_id = models.CharField(max_length=255, unique=True)
    tg_user_id = models.BigIntegerField()
    user_chat_id = models.BigIntegerField()
    user = models.JSONField(default=dict, blank=True)
    rights = models.JSONField(default=dict, blank=True)
    is_enabled = models.BooleanField(default=True)
    date = models.DateTimeField(null=True, blank=True)
    updated = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.name} → @{self.bot.username}"

    @property
    def name(self):
        return user_name(self.user) or str(self.tg_user_id)

    def can(self, right):
        return bool((self.rights or {}).get(right))


class Chat(models.Model):
    """Private Telegram chat of a client and its open line chat in the CRM.

    The CRM chat id is the client's Telegram id (tg_chat_id): the direct chat with the bot and the chats
    through Business accounts of one client are one chat in the CRM."""

    bot = models.ForeignKey(Bot, on_delete=models.CASCADE, related_name="chats")
    business_connection = models.ForeignKey(
        BusinessConnection, on_delete=models.CASCADE, related_name="chats", null=True, blank=True
    )
    tg_chat_id = models.BigIntegerField()
    last_incoming_at = models.DateTimeField(null=True, blank=True)
    last_incoming_message_id = models.BigIntegerField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["bot", "tg_chat_id"],
                condition=Q(business_connection__isnull=True),
                name="telegram_bot_chat_unique",
            ),
            models.UniqueConstraint(
                fields=["business_connection", "tg_chat_id"],
                condition=Q(business_connection__isnull=False),
                name="telegram_business_chat_unique",
            ),
        ]

    def __str__(self):
        return str(self.tg_chat_id)


def user_name(user):
    """'First Last (@username)' of a Telegram User or private Chat object."""
    user = user or {}
    name = " ".join(part for part in (user.get("first_name"), user.get("last_name")) if part)
    username = user.get("username")
    if name and username:
        return f"{name} (@{username})"
    return name or (f"@{username}" if username else "")
