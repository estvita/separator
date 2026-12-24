"""Admin helpers that keep secrets out of admin pages.

A secret typed in the admin is write-only: the page never carries its value (not even in a
password input), it only says whether one is set. Leaving the field empty keeps the stored value.
"""

from django import forms
from django.utils.translation import gettext_lazy as _


def mask(value, keep=4):
    """First characters of a secret and an ellipsis, enough to tell keys apart."""
    if not value:
        return "—"
    return f"{str(value)[:keep]}…"


class WriteOnlySecretsForm(forms.ModelForm):
    """ModelForm whose `secret_fields` are never rendered back to the page."""

    secret_fields: tuple = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        editing = not self.instance._state.adding
        for name in self.secret_fields:
            field = self.fields.get(name)
            if field is None:
                continue
            field.widget = forms.PasswordInput(render_value=False)
            field.initial = None
            self.initial.pop(name, None)
            if editing:
                field.required = False
                if getattr(self.instance, name, None):
                    field.help_text = _("Set. Leave empty to keep the current value.")
                else:
                    field.help_text = _("Not set.")

    def clean(self):
        cleaned = super().clean()
        if not self.instance._state.adding:
            for name in self.secret_fields:
                if name in self.fields and not cleaned.get(name):
                    cleaned[name] = getattr(self.instance, name)
        return cleaned
