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
