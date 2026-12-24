from django.contrib import admin
from django import forms
from django.urls import reverse
from django.utils.html import format_html_join
from .models import Server, Extension
from separator.admin_secrets import WriteOnlySecretsForm

# Register your models here.
class ServerAdminForm(WriteOnlySecretsForm):
    secret_fields = ("client_secret",)

    class Meta:
        model = Server
        fields = '__all__'
        widgets = {
            'client_id': forms.TextInput(),
        }

@admin.register(Server)
class ServerAdmin(admin.ModelAdmin):
    form = ServerAdminForm
    list_display = ('domain', 'sip_port', 'gql_scopes')
    list_per_page = 30


@admin.register(Extension)
class ExtensionAdmin(admin.ModelAdmin):
    exclude = ('password',)
    autocomplete_fields = ['owner']
    search_fields = ['number', 'server__domain']
    list_display = ('number', 'waba_phones', 'owner')
    list_select_related = ('owner',)
    list_per_page = 30

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('phone_set')

    @admin.display(description='WABA phone')
    def waba_phones(self, instance):
        phones = instance.phone_set.all()
        if not phones:
            return '-'
        return format_html_join(
            ', ',
            '<a href="{}">{}</a>',
            ((reverse('admin:waba_phone_change', args=[phone.pk]), phone.phone or phone.phone_id) for phone in phones),
        )