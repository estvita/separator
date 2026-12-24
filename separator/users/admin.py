from allauth.account.decorators import secure_admin_login
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import admin as auth_admin
from django.utils.translation import gettext_lazy as _

from .forms import UserAdminChangeForm
from .forms import UserAdminCreationForm
from .models import User, Message, SiteProfile

import os
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from rest_framework.authtoken.admin import TokenAdmin as DrfTokenAdmin
from rest_framework.authtoken.models import Token, TokenProxy

from separator.admin_secrets import mask

from separator.bitrix.models import Bitrix, AppInstance
from separator.waweb.models import Session
from separator.olx.models import OlxUser
from separator.waba.models import Phone
from separator.asterx.models import Server as AsterxServer
from separator.bitbot.models import ChatBot
from separator.knot.models import Knot
from separator.telegram.models import Account as TelegramAccount


bases = (auth_admin.UserAdmin,)
if os.environ.get("DJANGO_SETTINGS_MODULE") == "config.settings.vendor":
    from hijack.contrib.admin import HijackUserAdminMixin
    bases = (HijackUserAdminMixin, auth_admin.UserAdmin)

if settings.DJANGO_ADMIN_FORCE_ALLAUTH:
    # Force the `admin` sign in process to go through the `django-allauth` workflow:
    # https://docs.allauth.org/en/latest/common/admin.html#admin
    admin.autodiscover()
    admin.site.login = secure_admin_login(admin.site.login)  # type: ignore[method-assign]


class OlxUserInline(admin.TabularInline):
    model = OlxUser
    extra = 0
    can_delete = False
    fields = ("olx_link", "status")
    readonly_fields = ("olx_link", "status")

    def olx_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_olxuser_change" % obj._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, obj.olx_id)
        return ""
    
class TelegramAccountInline(admin.TabularInline):
    model = TelegramAccount
    extra = 0
    fields = ("telegram_id", "username", "name", "created")
    readonly_fields = fields


class PhoneInline(admin.TabularInline):
    model = Phone
    extra = 0
    can_delete = False
    fields = ("phone_link", "phone_id")
    readonly_fields = ("phone_link", "phone_id")

    def phone_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_phone_change" % obj._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, obj.phone)
        return ""
    phone_link.short_description = "WABA"

class WaWebInline(admin.TabularInline):
    model = Session
    extra = 0
    can_delete = False
    fields = ("session_link", "status")
    readonly_fields = ("session_link", "status")

    def session_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_session_change" % obj._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, obj.phone)
        return ""


class AsterxServerInline(admin.TabularInline):
    model = AsterxServer
    extra = 0
    can_delete = False
    fields = ("server_link", "date_end")
    readonly_fields = ("server_link",)

    def server_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_server_change" % obj._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, obj.name)
        return ""

    server_link.short_description = "AsterX"


class ChatBotInline(admin.TabularInline):
    model = ChatBot
    extra = 0
    can_delete = False
    fields = ("chatbot_link", "date_end")
    readonly_fields = ("chatbot_link",)

    def chatbot_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_chatbot_change" % obj._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, obj.name)
        return ""

    chatbot_link.short_description = "BitBot"


class AppInstanceInline(admin.TabularInline):
    model = AppInstance
    extra = 0
    can_delete = False
    fields = ("admin_link", "status")
    readonly_fields = ("admin_link", "status")

    def admin_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_appinstance_change" % obj._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, str(obj))
        return ""

class BitrixInline(admin.TabularInline):
    model = Bitrix
    extra = 0
    can_delete = False
    fields = ("admin_link",)
    readonly_fields = ("admin_link",)

    def admin_link(self, obj):
        if obj.id:
            url = reverse("admin:%s_bitrix_change" % Bitrix._meta.app_label, args=[obj.id])
            return format_html('<a href="{}">{}</a>', url, obj.domain)
        return ""


# Token.__str__ is the key itself: admin titles, breadcrumbs, delete confirmations and the
# action log (LogEntry.object_repr) would print it. Code always reads token.key explicitly.
Token.__str__ = lambda self: f"Token {mask(self.key)}"

admin.site.unregister(TokenProxy)


@admin.register(TokenProxy)
class TokenAdmin(DrfTokenAdmin):
    # The key is never shown, only its first characters; TokenProxy keeps it out of URLs too
    # (the admin addresses a token by its user id). Search by a known key still works.
    list_display = ("masked_key", "user", "created")
    search_fields = ("key", "user__email", "user__name")
    search_help_text = None
    autocomplete_fields = ("user",)
    fields = ("user", "masked_key", "created")
    readonly_fields = ("masked_key", "created")

    @admin.display(description="Key")
    def masked_key(self, obj):
        return mask(obj.key)

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(User)
class UserAdmin(*bases):
    inlines = [
        BitrixInline,
        AppInstanceInline,
        AsterxServerInline,
        ChatBotInline,
        WaWebInline,
        PhoneInline,
        OlxUserInline,
        TelegramAccountInline,
    ]
    form = UserAdminChangeForm
    add_form = UserAdminCreationForm
    readonly_fields = getattr(auth_admin.UserAdmin, "readonly_fields", ()) + ("token_link", "knots_list")
    fieldsets = (
        (None, {"fields": ("email", "password")}),
        (_("Personal info"), {"fields": ("site", "name", "phone_number", "phone_verified", "integrator", "token_link")}),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                ),
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
        ("Knots", {"fields": ("knots_list",)}),
    )
    list_display = ["email", "name", "phone_number", "phone_verified", "site", "integrator"]
    list_filter = ("integrator", "phone_verified", "is_staff", "is_active", "is_superuser", "site")
    autocomplete_fields = ['site']
    list_per_page = 30
    search_fields = ["name", "email", "phone_number", "telegram_account__telegram_id", "telegram_account__username"]
    ordering = ["id"]
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": ("email", "password1", "password2"),
            },
        ),
    )

    def token_link(self, obj):
        if not obj or not obj.pk:
            return "-"

        token = Token.objects.filter(user=obj).first()
        if not token:
            return "Token not created"

        url = reverse(
            f"admin:{TokenProxy._meta.app_label}_{TokenProxy._meta.model_name}_change",
            args=[obj.pk],
        )
        return format_html('<a href="{}">{}</a>', url, mask(token.key))

    token_link.short_description = "Token"

    @admin.display(description="Knots")
    def knots_list(self, obj):
        if not obj or not obj.pk:
            return "-"
        knots = (
            Knot.objects.owned(owner=obj)
            .select_related("waba_phone", "waweb_session", "olx_user", "line", "line__portal")
            .order_by("date_end", "id")
        )
        rows = format_html_join(
            "",
            '<tr><td><a href="{}">{}</a></td><td>{}</td><td>{}</td><td>{}</td></tr>',
            (
                (
                    reverse("admin:knot_knot_change", args=[knot.pk]),
                    knot.pk,
                    f"{knot.service}: {knot.channel}",
                    knot.line or "-",
                    knot.date_end.strftime("%Y-%m-%d %H:%M") if knot.date_end else "-",
                )
                for knot in knots
            ),
        )
        if not rows:
            return "-"
        return format_html(
            "<table><thead><tr><th>ID</th><th>Channel</th><th>Line</th><th>Date end</th></tr></thead>"
            "<tbody>{}</tbody></table>",
            rows,
        )


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ("id", "code", "sites_list")
    filter_horizontal = ("sites",)
    list_per_page = 30

    def sites_list(self, obj):
        return ", ".join(obj.sites.values_list("domain", flat=True))

    sites_list.short_description = "Sites"

@admin.register(SiteProfile)
class SiteProfileAdmin(admin.ModelAdmin):
    list_display = ("site", "owner", "telegram_manager_bot", "whatsapp_phone")
    autocomplete_fields = ["site", "owner", "telegram_manager_bot", "whatsapp_phone"]
