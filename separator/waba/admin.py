import json

from django.contrib import admin, messages
from django.db import transaction
from django.utils.html import format_html
from django.urls import reverse
from django import forms
from urllib.parse import urlencode
from separator.knot import lines as knot_lines
import separator.waba.utils as waba_utils

from .models import (
    App,
    ApiCall,
    PartnerApp,
    Waba,
    Phone,
    Template,
    Interactive,
    Event,
    Error,
    Ctwa,
    CtwaEvents,
    WebCall,
)
from .tasks import call_management, force_sync_waba_phones
from separator.knot.admin import KnotInline
from separator.admin_secrets import WriteOnlySecretsForm

class AppAdminForm(WriteOnlySecretsForm):
    secret_fields = ("client_secret", "access_token", "openai_api_key")

    class Meta:
        model = App
        fields = '__all__'


class ApiCallAdminForm(forms.ModelForm):
    app = forms.ModelChoiceField(queryset=App.objects.all(), required=False)

    class Meta:
        model = ApiCall
        fields = "__all__"

@admin.register(App)
class AppAdmin(admin.ModelAdmin):
    form = AppAdminForm
    search_fields = ("name", "client_id")
    list_display = (
        "name",
        "client_id",
        "api_version",
        "es_version",
        "auth_flow",
    )


@admin.register(PartnerApp)
class PartnerAppAdmin(admin.ModelAdmin):
    list_display = ("name", "id", "owner", "app", "active")
    list_filter = ("active", "app")
    search_fields = ("name", "id", "owner__email", "webhook_url", "redirect_url")
    autocomplete_fields = ("owner", "app")
    readonly_fields = ("id", "created_at", "updated_at")


class TemplateInline(admin.TabularInline):
    model = Template
    extra = 0
    # Meta's id is an editable key: the admin puts such a key into the page only when the inline excludes it, and
    # without it no WABA with templates can be saved.
    exclude = ("id",)
    fields = ("template_link", "category", "lang", "status", "default")
    readonly_fields = ("template_link", "category", "lang", "status")

    def template_link(self, instance):
        if not instance.pk:
            return "-"
        url = reverse("admin:waba_template_change", args=[instance.pk])
        return format_html('<a href="{}">{}</a>', url, instance.name)

class PhoneInline(admin.TabularInline):
    model = Phone
    extra = 0
    fields = ("phone_link", "phone_id")
    readonly_fields = ("phone_link", "phone_id")

    def phone_link(self, instance):
        if not instance.pk:
            return "-"
        url = reverse("admin:waba_phone_change", args=[instance.pk])
        return format_html('<a href="{}">{}</a>', url, instance.phone)

@admin.register(Waba)
class WabaAdmin(admin.ModelAdmin):
    autocomplete_fields = ['owner', 'partner_app']
    list_display = ("waba_id", "web_link", "owner", "app", "partner_app", "subscribed")
    list_filter = ("subscribed", "app", "partner_app")
    search_fields = ["waba_id", "owner__email"]
    readonly_fields = ("ctwa_records_link",)
    exclude = ("access_token",)
    inlines = [PhoneInline, TemplateInline]
    actions = ["force_sync_phones", "force_sync_templates"]

    @admin.action(description="Получить телефы")
    def force_sync_phones(self, request, queryset):
        for waba in queryset:
            force_sync_waba_phones.delay(waba.id)
        self.message_user(
            request,
            f"Запущено получение телефонов для {queryset.count()} WABA.",
            messages.SUCCESS,
        )

    @admin.action(description="Получить шаблоны")
    def force_sync_templates(self, request, queryset):
        for waba in queryset:
            waba_utils.save_approved_templates.delay(waba.id)
        self.message_user(
            request,
            f"Запущено получение шаблонов для {queryset.count()} WABA.",
            messages.SUCCESS,
        )

    def web_link(self, instance):
        if not instance.waba_id:
            return "-"
        url = reverse("waba-account-details", args=[instance.waba_id])
        return format_html('<a href="{}" target="_blank" rel="noopener">Open</a>', url)
    web_link.short_description = "Web"

    def ctwa_records_link(self, instance):
        if not instance.pk:
            return "-"
        base_url = reverse("admin:waba_ctwa_changelist")
        query = urlencode({"q": instance.waba_id})
        return format_html('<a href="{}?{}">CTWA records</a>', base_url, query)
    ctwa_records_link.short_description = "CTWA"

@admin.register(Template)
class TemplateAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "lang", "waba", "status", "category")
    list_filter = ["category", "status", "lang"]
    search_fields = ["waba__waba_id", "id", "name", "waba__owner__email"]
    readonly_fields = ("components",)


@admin.register(Interactive)
class InteractiveAdmin(admin.ModelAdmin):
    autocomplete_fields = ["owner", "portal"]
    list_display = ("id", "name", "type", "global", "hashtag", "portal", "owner")
    list_filter = ("type", "global")
    search_fields = ("id", "name", "hashtag", "portal__domain", "owner__email")


@admin.register(Phone)
class PhoneAdmin(admin.ModelAdmin):
    autocomplete_fields = ['owner', 'waba', 'sip_extensions']
    inlines = (KnotInline,)
    list_display = ("phone_id", "phone", "web_link", "owner", "waba_link", "knot__date_end", "calls_date_end", "type", "file_proxy", "read_receipts")
    list_select_related = ("owner", "waba", "knot")
    search_fields = ("phone", "phone_id", "owner__email")
    list_filter = ("calling", "type", "file_proxy", "read_receipts")
    fieldsets = (
        (None, {
            "fields": (
                "phone",
                "phone_id",
                "type",
                "waba",
                "owner",
            )
        }),
        ("Bitrix24", {
            "fields": (
                "sms_service",
                "ChatFromSms",
                "read_receipts",
                "file_proxy",
                "tokens",
                "transcribe_model",
                "availableInB24",
                "availabletoB24admins",
            )
        }),
        ("Calling", {
            "fields": (
                "calls_date_end",
                "call_dest",
                "calling",
                "srtp_key_exchange_protocol",
                "callback_permission_status",
                "sip_status",
                "sip_hostname",
                "sip_port",
                "sip_extensions",
            )
        }),
    )

    def web_link(self, instance):
        if not instance.phone_id:
            return "-"
        url = reverse("phone-details", args=[instance.phone_id])
        return format_html('<a href="{}" target="_blank" rel="noopener">Open</a>', url)
    web_link.short_description = "Web"

    def waba_link(self, instance):
        if not instance.waba_id:
            return "-"
        url = reverse("admin:waba_waba_change", args=[instance.waba_id])
        return format_html('<a href="{}">{}</a>', url, instance.waba.waba_id)
    waba_link.short_description = "WABA"

    def save_model(self, request, obj, form, change):

        super().save_model(request, obj, form, change)

        transaction.on_commit(lambda: call_management.delay(obj.id))

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        line_id = obj.knot.line_id
        if line_id:
            def send_connect():
                try:
                    knot_lines.relink(obj, line_id, request=request)
                    messages.info(request, "Line connected")
                except Exception as e:
                    messages.warning(request, f"Error: {e}")
            transaction.on_commit(send_connect)


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ("id", "date", "waba")
    search_fields = ["waba__waba_id", "waba__app__client_id", "content"]
    list_filter = ("date",)


@admin.register(Error)
class ErrorAdmin(admin.ModelAdmin):
    list_display = ("code", "subcode", "type", "retry", "original", "fallback", "message")
    search_fields = ("code", "subcode", "type", "details", "message")
    list_filter = ("retry", "original", "fallback", "type")


@admin.register(Ctwa)
class CtwaAdmin(admin.ModelAdmin):
    list_display = ("id", "waba_link")
    search_fields = ("id", "clid", "waba__id", "waba__waba_id")
    inlines = []

    def waba_link(self, instance):
        if not instance.waba_id:
            return "-"
        url = reverse("admin:waba_waba_change", args=[instance.waba_id])
        return format_html('<a href="{}">{}</a>', url, instance.waba.waba_id)
    waba_link.short_description = "WABA"


class CtwaEventsInline(admin.TabularInline):
    model = CtwaEvents
    extra = 0
    fields = ("date", "event")
    readonly_fields = ("date", "event")


CtwaAdmin.inlines = [CtwaEventsInline]

@admin.register(ApiCall)
class ApiCallAdmin(admin.ModelAdmin):
    form = ApiCallAdminForm
    autocomplete_fields = ["waba", "phone"]
    fields = ("app", "waba", "phone", "method", "endpoint", "payload")
    list_display = ("id", "waba", "phone", "method", "endpoint")
    search_fields = ("endpoint", "waba__waba_id", "phone__phone", "phone__phone_id")
    list_filter = ("method",)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)

        try:
            payload = obj.payload or {}
            endpoint = (obj.endpoint or "").strip().strip("/")
            selected_app = form.cleaned_data.get("app")
            waba = None
            app = None
            base_endpoint = ""

            if obj.phone_id:
                if not obj.phone.waba:
                    raise ValueError("selected phone has no WABA")
                waba = obj.phone.waba
                app = waba.app
                base_endpoint = obj.phone.phone_id
            elif obj.waba_id:
                waba = obj.waba
                app = waba.app
                base_endpoint = waba.waba_id
            elif selected_app:
                app = selected_app
            else:
                raise ValueError("choose app, waba or phone")

            if base_endpoint and endpoint:
                endpoint = f"{base_endpoint}/{endpoint}"
            elif base_endpoint:
                endpoint = base_endpoint

            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object")
            if not app:
                raise ValueError("app is required")

            result = waba_utils.call_api(
                app=None if waba else app,
                waba=waba,
                endpoint=endpoint,
                method=obj.method,
                payload=payload,
            )
            result_json = json.dumps(result, ensure_ascii=False, indent=2, default=str)
            self.message_user(
                request,
                format_html("<pre style='white-space:pre-wrap'>{}</pre>", result_json),
                level=messages.SUCCESS,
            )
        except Exception as e:
            self.message_user(request, f"WABA API error: {e}", level=messages.ERROR)


@admin.register(WebCall)
class WebCallAdmin(admin.ModelAdmin):
    list_display = ("id", "phone", "direction", "client", "status", "operator", "duration", "created_at", "finished")
    list_filter = ("status", "direction", "finished")
    search_fields = ("wa_call_id", "client", "operator")
    readonly_fields = [field.name for field in WebCall._meta.fields]
