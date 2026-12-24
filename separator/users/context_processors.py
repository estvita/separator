from django.conf import settings

from separator.users import messenger_login

# Pages where base.html does not ask to verify the phone: the profile has the "Verify" button, and the code page is
# the verification itself.
PHONE_PROMPT_HIDDEN_ON = {"users:update", "messenger-login"}


def allauth_settings(request):
    """Expose some settings from django-allauth in templates."""
    return {
        "ACCOUNT_ALLOW_REGISTRATION": settings.ACCOUNT_ALLOW_REGISTRATION,
    }


def phone_verification(request):
    """PHONE_UNVERIFIED: the signed-in user (not a superuser) has no verified phone and the site has a messenger to
    verify it with; base.html then asks to verify it, except on PHONE_PROMPT_HIDDEN_ON."""
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and not user.is_superuser and not user.phone_verified):
        return {"PHONE_UNVERIFIED": False}
    match = getattr(request, "resolver_match", None)
    if match and match.view_name in PHONE_PROMPT_HIDDEN_ON:
        return {"PHONE_UNVERIFIED": False}
    return {"PHONE_UNVERIFIED": any(messenger_login.channels(request).values())}
