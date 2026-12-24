import json
from urllib.parse import urlencode

import requests
from django import forms
from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html

from separator.admin_secrets import WriteOnlySecretsForm

from . import chats, client
from .models import Account, AccountUser, App, Installation, Route, Source


def knot_link(knot):
    """Link to the knot (channel <-> CRM) in the admin."""
    if not knot:
        return "—"
    return format_html('<a href="{}">{}</a>', reverse("admin:knot_knot_change", args=[knot.pk]), knot)


class AppForm(WriteOnlySecretsForm):
    secret_fields = ("client_secret", "chat_secret")

    class Meta:
        model = App
        fields = "__all__"


@admin.register(App)
class AppAdmin(admin.ModelAdmin):
    form = AppForm
    autocomplete_fields = ("owner",)
    list_display = ("name", "code", "widget_code", "service", "site", "telephony", "has_chats", "redirect_uri")
    readonly_fields = ("redirect_uri",)


class AccountUserInline(admin.TabularInline):
    """amoCRM users linked to separator.biz users from the widget; deleting a row unlinks the user."""

    model = AccountUser
    extra = 0
    fields = ("amo_user_id", "user", "created_at")
    readonly_fields = ("created_at",)
    autocomplete_fields = ("user",)


@admin.register(Account)
class AccountAdmin(admin.ModelAdmin):
    list_display = ("domain", "account_id", "owner")
    search_fields = ("domain", "subdomain", "account_id")
    autocomplete_fields = ("owner",)
    inlines = (AccountUserInline,)


class ApiRequestForm(forms.Form):
    """One amoCRM API request from the admin; nothing is stored."""

    installation = forms.ModelChoiceField(
        queryset=Installation.objects.select_related("account", "app").order_by("account__domain", "app__name")
    )
    api = forms.ChoiceField(label="API", choices=[
        ("rest", "REST — https://<account>/api/v4/… (OAuth token of the installation)"),
        ("chats", "Chats API — amojo (signed with the channel secret of the app)"),
    ])
    method = forms.ChoiceField(choices=[(m, m) for m in ("GET", "POST", "PATCH", "DELETE")])
    path = forms.CharField(
        max_length=1024, initial="/api/v4/account",
        help_text="Placeholders: {account_id} {amojo_id} {scope_id} {channel_id}",
    )
    params = forms.CharField(
        required=False, label="Query", help_text="JSON object",
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": '{"limit": 250}'}),
    )
    body = forms.CharField(
        required=False, label="Body", help_text="JSON", widget=forms.Textarea(attrs={"rows": 10}),
    )

    def _json(self, name, kind):
        raw = (self.cleaned_data.get(name) or "").strip()
        if not raw:
            return None
        try:
            value = json.loads(raw)
        except ValueError as error:
            raise forms.ValidationError(f"Invalid JSON: {error}")
        if kind and not isinstance(value, kind):
            raise forms.ValidationError("Must be a JSON object")
        return value

    def clean_params(self):
        return self._json("params", dict)

    def clean_body(self):
        return self._json("body", None)

    def clean(self):
        cleaned = super().clean()
        installation = cleaned.get("installation")
        api_path = cleaned.get("path") or ""
        if not installation or not api_path:
            return cleaned
        if not api_path.startswith("/"):
            self.add_error("path", "The path starts with /")
            return cleaned
        values = {
            "account_id": installation.account.account_id,
            "amojo_id": installation.account.amojo_id,
            "scope_id": installation.scope_id,
            "channel_id": installation.app.chat_channel_id,
        }
        for key, value in values.items():
            if "{" + key + "}" in api_path:
                if not value:
                    self.add_error("path", f"The installation has no {key}")
                    return cleaned
                api_path = api_path.replace("{" + key + "}", str(value))
        if cleaned.get("api") == "chats" and not installation.app.has_chats:
            self.add_error("api", "The app has no Chats API channel (channel ID and secret)")
        cleaned["resolved_path"] = api_path
        return cleaned


def run_api_request(data):
    """(status, response) of the request described by a valid ApiRequestForm."""
    installation, method, api_path = data["installation"], data["method"], data["resolved_path"]
    params, body = data["params"], data["body"]
    try:
        if data["api"] == "chats":
            if params:
                api_path += ("&" if "?" in api_path else "?") + urlencode(params)
            result = chats.request(installation.app, installation.account.domain, method, api_path, body)
        else:
            result = client.request(installation, method, api_path, json=body, params=params)
    except client.AmoError as error:
        return error.status, error.body
    except requests.RequestException as error:
        return "network error", str(error)
    return 200, result


@admin.register(Installation)
class InstallationAdmin(admin.ModelAdmin):
    list_display = ("account", "app", "active", "expires_at", "owner")
    list_filter = ("app", "active")
    exclude = ("access_token", "refresh_token")
    autocomplete_fields = ("owner",)
    readonly_fields = ("expires_at",)

    def get_urls(self):
        return [
            path("api/", self.admin_site.admin_view(self.api_view), name="amo_installation_api"),
        ] + super().get_urls()

    def api_view(self, request):
        """amoCRM API console: send one request with the installation's credentials and show the answer."""
        if not request.user.is_superuser:
            raise PermissionDenied
        status = result = None
        if request.method == "POST":
            form = ApiRequestForm(request.POST)
            if form.is_valid():
                status, result = run_api_request(form.cleaned_data)
                if not isinstance(result, str):
                    result = json.dumps(result, ensure_ascii=False, indent=2, default=str)
        else:
            form = ApiRequestForm(initial={"installation": request.GET.get("installation") or None})
        return TemplateResponse(request, "admin/amo/api_console.html", {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "title": "amoCRM API",
            "form": form,
            "status": status,
            "result": result,
        })


@admin.register(Route)
class RouteAdmin(admin.ModelAdmin):
    list_display = ("phone", "installation", "routing", "responsible_timeout", "unknown_number", "knot_link")
    list_filter = ("routing", "unknown_number")
    search_fields = ("phone__phone", "installation__account__domain")
    raw_id_fields = ("phone",)
    readonly_fields = ("knot_link",)

    @admin.display(description="Knot")
    def knot_link(self, obj):
        return knot_link(getattr(obj.phone, "knot", None))


@admin.register(Source)
class SourceAdmin(admin.ModelAdmin):
    list_display = ("name", "external_id", "source_id", "installation", "is_default", "knot_link")
    search_fields = ("name", "external_id", "installation__account__domain")
    readonly_fields = ("knot_link",)

    @admin.display(description="Knot")
    def knot_link(self, obj):
        return knot_link(getattr(obj, "knot", None))
