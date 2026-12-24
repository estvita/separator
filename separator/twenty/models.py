import secrets
import hashlib

from django.conf import settings
from django.db import models
from encrypted_fields.fields import EncryptedCharField


def generate_api_token():
    return secrets.token_urlsafe(32)


class TwentyAccount(models.Model):
    """One Twenty connection: a workspace member's own link to Separator (Twenty connection scope USER)."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="twenty_accounts")
    workspace_id = models.UUIDField(db_index=True)
    workspace_name = models.CharField(max_length=255, blank=True, db_default="")
    member_name = models.CharField(max_length=255, blank=True, db_default="")
    ingest_url = models.URLField(max_length=500)
    instance_url = models.URLField(max_length=500, blank=True, db_default="")
    token_digest = models.CharField(max_length=64, blank=True, db_default="")
    connection_token = EncryptedCharField(max_length=2000, blank=True, null=True)
    active = models.BooleanField(default=True)
    member_id = models.UUIDField(
        null=True, blank=True, help_text="Twenty workspace member of this connection, reported by the app"
    )

    def issue_token(self):
        token = generate_api_token()
        self.connection_token = token
        self.token_digest = hashlib.sha256(token.encode()).hexdigest()
        return token

    def __str__(self):
        workspace = self.workspace_name or self.instance_url or "Twenty"
        return f"{workspace} — {self.member_name}" if self.member_name else workspace


class TwentyCallRoute(models.Model):
    """A WhatsApp number with call_dest twenty whose calls the members of a Twenty workspace answer in the softphone.

    `account` is the connection that receives the call log and notifications; every active connection of the same
    workspace is an operator of the number.
    """

    phone = models.OneToOneField("waba.Phone", on_delete=models.CASCADE, related_name="twenty_call_route")
    account = models.ForeignKey(TwentyAccount, on_delete=models.CASCADE, related_name="call_routes")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.phone} -> {self.account}"
