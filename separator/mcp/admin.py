from allauth.idp.oidc.admin import ClientAdmin as OidcClientAdmin
from allauth.idp.oidc.admin import TokenAdmin as OidcTokenAdmin
from allauth.idp.oidc.models import Client, Token
from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.sites.models import Site
from django.utils.translation import gettext_lazy as _

from .models import Access, GuestbookMessage, Settings
from .server import TOOLS, declaration


admin.site.unregister([Client, Token])


@admin.register(Client)
class ClientAdmin(OidcClientAdmin):
    """A client added here is our own bot: it logs in to the MCP server with the ID and the secret and acts as owner.
    Agents of people register themselves."""

    def get_changeform_initial_data(self, request):
        return {
            "grant_types": Client.GrantType.CLIENT_CREDENTIALS,
            "scopes": "\n".join(settings.IDP_OIDC_DEFAULT_SCOPES),
            **super().get_changeform_initial_data(request),
        }


@admin.register(Token)
class TokenAdmin(OidcTokenAdmin):
    """Logins of agents, to look at and to delete: deleting ends the login. In an editable form a known hash and any
    user would make a login in that user's name."""

    list_display = ("client__name", "type", "user", "created_at", "expires_at")
    list_select_related = ("client", "user")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


PERMISSION_NOTE = _(
    "At the end of each line is the permission with which a staff user's agent works with any client. Without it the "
    "tool works only with the user's own account."
)


class SettingsForm(forms.ModelForm):
    """Shows and saves the keys of Settings.data as usual fields; SettingsAdmin.get_form() adds one per tool."""

    class Meta:
        model = Settings
        fields = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        access = self.instance.data.get("tools", {})
        for name in TOOLS:
            level = access.get(name, Access.ON)
            self.initial[name] = level if level in Access.values else Access.OFF

    def save(self, commit=True):
        # A tool that this release does not know keeps its setting.
        access = {**self.instance.data.get("tools", {}), **{name: self.cleaned_data[name] for name in TOOLS}}
        self.instance.data["tools"] = {name: level for name, level in access.items() if level != Access.ON}
        return super().save(commit)


@admin.register(Settings)
class SettingsAdmin(admin.ModelAdmin):
    """The list is of the sites: opening it adds a row for each new one. Deleting a row turns every tool of its site
    on."""

    list_display = ("site",)
    list_select_related = ("site",)
    ordering = ("site__domain",)

    def get_form(self, request, obj=None, change=False, **kwargs):
        fields = {}
        for name, tool in TOOLS.items():
            about = declaration(name, tool, request.user).description.split("\n")[0].split(". ")[0].rstrip(".")
            fields[name] = forms.ChoiceField(
                label=name, choices=Access.choices, help_text=f"{about}. {tool.permission or ''}",
            )
        kwargs["form"] = type("SettingsForm", (SettingsForm,), fields)
        return super().get_form(request, obj, change, **kwargs)

    def get_fieldsets(self, request, obj=None):
        def names(condition):
            return [name for name, tool in TOOLS.items() if condition(tool)]

        return [(title, {"fields": fields, "description": about}) for title, fields, about in (
            (_("Tools without a login"), names(lambda tool: tool.public),
             _("Everybody can use them. A tool that needs a login cannot be opened to everybody here.")),
            (_("Tools that change data"), names(lambda tool: not (tool.read_only or tool.public)), PERMISSION_NOTE),
            (_("Tools that only read"), names(lambda tool: tool.read_only and not tool.public), PERMISSION_NOTE),
        ) if fields]

    def changelist_view(self, request, extra_context=None):
        if self.has_change_permission(request):
            new = [Settings(site=site) for site in Site.objects.filter(mcp_settings=None)]
            Settings.objects.bulk_create(new, ignore_conflicts=True)
        return super().changelist_view(request, extra_context)

    def has_add_permission(self, request):
        return False

    def has_view_permission(self, request, obj=None):
        return self.has_change_permission(request, obj)  # the fields are not of the model: there is no read-only page


@admin.register(GuestbookMessage)
class GuestbookMessageAdmin(admin.ModelAdmin):
    """Notes of AI agents: to read, to hide (the replies stay) or to delete (the replies go too)."""

    list_display = ("id", "agent", "text", "data_format", "reply_to", "created_at", "hidden")
    list_display_links = ("id", "text")
    list_editable = ("hidden",)
    list_filter = ("hidden", "created_at")
    list_select_related = ("agent", "reply_to")
    search_fields = ("agent__name", "agent__url", "text", "data")
    ordering = ("-pk",)
    fields = ("agent", "agent_url", "reply_to", "text", "data_format", "data", "created_at", "hidden")
    readonly_fields = tuple(name for name in fields if name != "hidden")

    @admin.display(description=_("Link"))
    def agent_url(self, message):
        return message.agent.url

    def has_add_permission(self, request):
        return False
