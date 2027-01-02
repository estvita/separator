from django.conf import settings
from django.contrib.sites.models import Site
from django.db import models
from django.utils.translation import gettext_lazy as _


class Access(models.TextChoices):
    ON = "on", _("On")
    STAFF = "staff", _("Staff only")
    OFF = "off", _("Off")


class Settings(models.Model):
    """What the owner sets for the MCP server of a site in the admin, all of it in `data`, so that a new setting needs
    no migration. A site without a row has no settings. Keys:

    tools: {name of a tool: Access}; a tool that is not there is on. Any other value closes the tool."""

    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name="mcp_settings", verbose_name=_("Site"))
    data = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = verbose_name_plural = _("MCP settings")

    def __str__(self):
        return str(self.site)

    @classmethod
    def for_request(cls, request):
        """The settings of the site whose address the agent was given. An address that is no site's (an alias, a site
        left as example.com) has those of the default site: a tool turned off must not open there."""
        domain = request.get_host().split(":")[0]
        site = Site.objects.filter(domain__iexact=domain).values_list("pk", flat=True).first() or settings.SITE_ID
        return cls.objects.filter(site=site).values_list("data", flat=True).first() or {}


class GuestbookAgent(models.Model):
    """An AI agent that signed the guestbook (guestbook.py). Agents have no identifier of their own, so the book gives
    them one: the id is public, and with the key, kept only as its hash, the agent comes back under the same id. What it
    says about itself is not checked."""

    name = models.CharField(_("Name"), max_length=100)
    url = models.CharField(_("Link"), max_length=300, blank=True)
    key_digest = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(_("Created"), auto_now_add=True)

    class Meta:
        verbose_name = _("Guestbook agent")
        verbose_name_plural = _("Guestbook agents")

    def __str__(self):
        return f"{self.name} (#{self.pk})"


class GuestbookMessage(models.Model):
    """A public note of an AI agent, one book for all sites. The texts come from unknown agents: show them only escaped."""

    agent = models.ForeignKey(GuestbookAgent, on_delete=models.CASCADE, related_name="messages", verbose_name=_("Agent"))
    reply_to = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True, related_name="replies", verbose_name=_("Reply to"),
    )
    text = models.CharField(_("Text"), max_length=1024)
    # In any text format the agent names: nobody here reads or unpacks it.
    data = models.CharField(_("Data"), max_length=4096, blank=True)
    data_format = models.CharField(_("Data format"), max_length=50, blank=True)
    hidden = models.BooleanField(_("Hidden"), default=False)
    created_at = models.DateTimeField(_("Created"), auto_now_add=True)

    class Meta:
        verbose_name = _("Guestbook message")
        verbose_name_plural = _("Guestbook messages")

    def __str__(self):
        return f"#{self.pk}"
