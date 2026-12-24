import requests
from django import forms
from django.contrib import admin, messages
from django.utils.translation import gettext_lazy as _

from separator.knot.admin import KnotInline

from .client import TelegramError
from .models import Bot, BusinessConnection, Chat, ManagerBot
from .services import manager_profile, set_manager_webhook


class BusinessConnectionInline(admin.TabularInline):
    model = BusinessConnection
    extra = 0
    can_delete = False
    fields = ("connection_id", "tg_user_id", "user", "rights", "is_enabled", "updated")
    readonly_fields = fields


@admin.register(Bot)
class BotAdmin(admin.ModelAdmin):
    inlines = [KnotInline, BusinessConnectionInline]
    list_display = ("username", "bot_id", "owner", "is_active", "is_managed", "can_connect_to_business", "created")
    list_filter = ("is_active", "is_managed", "can_connect_to_business")
    search_fields = ("username", "bot_id", "first_name", "owner__email")
    autocomplete_fields = ("owner",)
    readonly_fields = ("bot_id", "webhook_url", "created")
    exclude = ("token", "secret_token")


@admin.register(Chat)
class ChatAdmin(admin.ModelAdmin):
    list_display = ("tg_chat_id", "bot", "business_connection", "last_incoming_at")
    search_fields = ("tg_chat_id", "bot__username")
    list_select_related = ("bot", "business_connection")
    raw_id_fields = ("bot", "business_connection")


class ManagerBotForm(forms.ModelForm):
    # Write-only: the stored token is never shown; an empty field keeps it.
    new_token = forms.CharField(
        label=_("Token"), required=False, strip=True,
        widget=forms.PasswordInput(render_value=False),
        help_text=_("From @BotFather. Leave empty to keep the current token."),
    )

    class Meta:
        model = ManagerBot
        fields = ("name", "is_active")

    def clean(self):
        cleaned = super().clean()
        token = cleaned.get("new_token")
        if not token and not self.instance.pk:
            self.add_error("new_token", _("Token is required."))
        elif token:
            try:
                manager_profile(self.instance, token)
            except (TelegramError, requests.RequestException) as e:
                self.add_error("new_token", _("Telegram did not accept the token: %(error)s") % {"error": e})
            else:
                duplicate = ManagerBot.objects.filter(bot_id=self.instance.bot_id).exclude(pk=self.instance.pk)
                if duplicate.exists():
                    self.add_error("new_token", _("This bot is already added."))
        return cleaned


@admin.register(ManagerBot)
class ManagerBotAdmin(admin.ModelAdmin):
    form = ManagerBotForm
    list_display = ("__str__", "username", "bot_id", "sites", "is_active", "created")
    list_filter = ("is_active",)
    search_fields = ("name", "username", "bot_id")
    # secret_token is never shown: whoever has it can send the webhook updates as Telegram does.
    readonly_fields = ("username", "bot_id", "sites", "webhook_url", "created")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("site_profiles__site")

    @admin.display(description=_("Sites"))
    def sites(self, obj):
        return ", ".join(profile.site.domain for profile in obj.site_profiles.all()) or "-"

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        # The webhook URL is shared by all sites: the admin host reaches it like any other.
        try:
            set_manager_webhook(obj, request.get_host())
        except (TelegramError, requests.RequestException) as e:
            messages.error(request, _("Webhook is not set: %(error)s") % {"error": e})
