from allauth.account.forms import SignupForm
# from allauth.socialaccount.forms import SignupForm as SocialSignupForm
from django.core.exceptions import ImproperlyConfigured
from django.contrib.auth import forms as admin_forms
from django.forms import EmailField
from django import forms
from django.utils.translation import gettext_lazy as _

from phonenumber_field.formfields import PhoneNumberField

from .models import User

try:
    from django_recaptcha.fields import ReCaptchaField
    from django_recaptcha.widgets import ReCaptchaV2Checkbox
except ImportError:
    ReCaptchaField = None


class UserAdminChangeForm(admin_forms.UserChangeForm):
    # Users who signed up with Telegram have no email.
    email = EmailField(label=_("email address"), required=False)

    class Meta(admin_forms.UserChangeForm.Meta):  # type: ignore[name-defined]
        model = User

    def clean_email(self):
        return self.cleaned_data.get("email") or None


class UserAdminCreationForm(admin_forms.UserCreationForm):
    """
    Form for User Creation in the Admin Area.
    To change user signup, see UserSignupForm and UserSocialSignupForm.
    """

    class Meta(admin_forms.UserCreationForm.Meta):  # type: ignore[name-defined]
        model = User
        fields = ("email",)
        field_classes = {"email": EmailField}
        error_messages = {
            "email": {"unique": _("This email has already been taken.")},
        }


class UserSignupForm(SignupForm):
    phone_number = PhoneNumberField(
        label=_("Phone number"),
        required=True,
        region="KZ",
        widget=forms.TextInput(
            attrs={
                "placeholder": "+77071234567",
            }
        )
    )

    def clean_phone_number(self):
        phone = self.cleaned_data.get('phone_number')
        if User.objects.filter(phone_number=phone).exists():
            raise forms.ValidationError(_("A user with this number already exists."))
        return phone

    def save(self, request):
        user = super().save(request)
        user.phone_number = self.cleaned_data.get("phone_number")
        user.save()
        return user


if ReCaptchaField is not None:
    class VendorSignupForm(UserSignupForm):
        # No data-callback: the widget's default onSubmit_<uuid> was defined by its inline script, which is gone
        # (templates/django_recaptcha/includes/js_v2_checkbox.html); the checkbox puts the token into the form itself.
        captcha = ReCaptchaField(widget=ReCaptchaV2Checkbox(attrs={"data-callback": ""}))
else:
    class VendorSignupForm(UserSignupForm):
        def __init__(self, *args, **kwargs):
            raise ImproperlyConfigured(
                "Vendor signup requires django-recaptcha. "
                "Install requirements/vendor.txt or use config.settings.vendor."
            )


# class UserSocialSignupForm(SocialSignupForm):
#     """
#     Renders the form when user has signed up using social accounts.
#     Default fields will be added automatically.
#     See UserSignupForm otherwise.
#     """
