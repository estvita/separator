from django import forms
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from .models import ChatBot, Connector, AppInstance, Command, CommandLang
from separator.bitrix.models import User as BitrixUser


def accessible_connectors(user):
    admin_portal_ids = BitrixUser.objects.filter(owner=user, admin=True, active=True).values_list('bitrix_id', flat=True)
    return Connector.objects.filter(
        Q(owner=user) | Q(chatbots__app_instance__portal__id__in=admin_portal_ids)
    ).distinct()

class ConnectorForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['url'].required = False
        self.fields['key'].required = False

    def clean(self):
        cleaned_data = super().clean()
        provider = cleaned_data.get("provider")
        url = cleaned_data.get("url")

        if provider and provider.type == "custom" and not url:
            self.add_error("url", _("Webhook URL is required for Custom API provider."))
        elif self.instance.pk and self.instance.chatbots.filter(bot_id__gt=0).exists() and not url:
            self.add_error("url", _("Webhook URL is required for registered bots."))

        return cleaned_data

    class Meta:
        model = Connector
        fields = ['provider', 'key', 'url']
        widgets = {
            'provider': forms.Select(attrs={'class': 'form-control'}),
            'key': forms.PasswordInput(attrs={'class': 'form-control'}),
            'url': forms.URLInput(attrs={'class': 'form-control'}),
        }

class ChatBotForm(forms.ModelForm):
    app_instance = forms.ModelChoiceField(
        queryset=AppInstance.objects.none(), required=True, label=_("Bitrix24"),
        widget=forms.Select(attrs={"class": "form-control"})
    )
    class Meta:
        model = ChatBot
        fields = ['name', 'bot_type', 'app_instance', 'connector']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'bot_type': forms.Select(choices=[("openline", _("Open Lines")), ("bot", _("Chat Bot")), ("supervisor", _("Supervisor"))],
                                     attrs={'class': 'form-control'}),
            'connector': forms.Select(attrs={'class': 'form-control'}),
        }
    def __init__(self, *args, **kwargs):
        user = kwargs.pop("user")
        super().__init__(*args, **kwargs)
        
        admin_portal_ids = BitrixUser.objects.filter(owner=user, admin=True, active=True).values_list('bitrix_id', flat=True)
        
        self.fields['app_instance'].queryset = AppInstance.objects.filter(
            Q(owner=user) | Q(portal__id__in=admin_portal_ids),
            app__bitbot=True
        ).distinct()
        
        self.fields['connector'].queryset = accessible_connectors(user)
        if self.instance.pk and self.instance.bot_id:
            self.fields['bot_type'].disabled = True
            self.fields['app_instance'].disabled = True

class CommandCreateForm(forms.ModelForm):
    class Meta:
        model = Command
        fields = ['command', 'common', 'hidden', 'extranet']
        widgets = {
            'command': forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('help')}),
            'common': forms.Select(choices=[('Y', 'Y'), ('N', 'N')], attrs={'class': 'form-control'}),
            'hidden': forms.Select(choices=[('N', 'N'), ('Y', 'Y')], attrs={'class': 'form-control'}),
            'extranet': forms.Select(choices=[('N', 'N'), ('Y', 'Y')], attrs={'class': 'form-control'}),
        }

class CommandLangForm(forms.ModelForm):
    class Meta:
        model = CommandLang
        fields = ['language', 'title', 'params']
        widgets = {
            'language': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'ru'}),
            'title': forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('Title')}),
            'params': forms.TextInput(attrs={'class': 'form-control', 'placeholder': _('Optional')}),
        }
