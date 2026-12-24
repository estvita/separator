from django.contrib import admin
from django.db import transaction
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _
from django import forms
import requests
from .models import Session, Server
from separator.knot import lines as knot_lines
from separator.knot.admin import KnotInline
from separator.admin_secrets import WriteOnlySecretsForm


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    exclude = ('apikey',)
    autocomplete_fields = ['owner', 'server']
    inlines = (KnotInline,)
    list_display = ('session', 'server', 'phone', 'knot__date_end', 'status', 'owner')
    list_select_related = ("server", "owner", "knot")
    search_fields = ("session", 'phone', "owner__email", "knot__line__name")
    list_filter = ("status", "server")
    readonly_fields = ('session',)
    list_per_page = 30

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        obj = form.instance
        line = obj.knot.line
        if obj.phone and line:
            line_id = line.id

            def send_connect():
                try:
                    resp = knot_lines.connect(request, line_id, obj, "waweb")
                    messages.info(request, resp)
                except Exception as e:
                    messages.warning(request, f"Error: {e}")

            transaction.on_commit(send_connect)

class ServerForm(WriteOnlySecretsForm):
    url = forms.CharField(label="Server URL", help_text="https://evolution.example.com")
    secret_fields = ("api_key",)

    class Meta:
        model = Server
        fields = '__all__'

    def clean(self):
        cleaned_data = super().clean()
        url = cleaned_data.get("url")
        api_key = cleaned_data.get("api_key")

        if url and api_key:
            try:
                # Проверка соединения с Evolution API
                headers = {"apikey": api_key}
                response = requests.get(url, headers=headers, timeout=5)
                
                if response.status_code != 200:
                    raise ValidationError(f"Connection error: {response.status_code} {response.text}")
                
                data = response.json()
                self.evolution_data = data
                
            except requests.RequestException as e:
                raise ValidationError(f"Failed to connect to server: {str(e)}")

        return cleaned_data

@admin.register(Server)
class ServerAdmin(admin.ModelAdmin):
    form = ServerForm
    list_display = ('url', 'max_connections', 'connected')
    search_fields = ['url']
    fieldsets = (
        (None, {
            'fields': ('url', 'api_key', 'max_connections')
        }),
        (_('Default settings for new sessions'), {
            'fields': ('groups_ignore', 'always_online', 'read_messages', 'sync_history'),
            'description': _('These settings will be applied by default when creating new sessions.')
        }),
    )

    def connected(self, obj):
        return obj.sessions.filter(status='open').count()

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if hasattr(form, 'evolution_data'):
            messages.success(request, f"Server connected successfully. Data: {form.evolution_data}")