from django.db import models
from typing import ClassVar

from django.contrib.sites.models import Site
from django.contrib.auth.models import AbstractUser
from django.db.models import CharField
from django.db.models import EmailField
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from phonenumber_field.modelfields import PhoneNumberField

from .managers import UserManager


class User(AbstractUser):
    """
    Default custom user model for separator.
    If adding fields that need to be filled at user signup,
    check forms.SignupForm and forms.SocialSignupForms accordingly.
    """

    # First and last name do not cover name patterns around the globe
    site = models.ForeignKey(Site, on_delete=models.SET_NULL, related_name='users', blank=True, null=True)
    name = CharField(_("Name of User"), blank=True, null=True, max_length=255)
    first_name = CharField(_("First Name"), blank=True, null=True, max_length=150)
    last_name = CharField(_("Last Name"), blank=True, null=True, max_length=150)
    # Empty for users who signed up with a messenger (separator.users.messenger_login); never "" because of unique.
    email = EmailField(_("email address"), unique=True, null=True, blank=True)
    phone_number = PhoneNumberField(_("Phone number"), blank=True, null=True)
    # Confirmed by the user (Telegram contact or WhatsApp number); MCP finds clients by verified phones only.
    phone_verified = models.BooleanField(_("Phone verified"), default=False, db_default=False)
    integrator = models.BooleanField(default=False)
    username = None  # type: ignore[assignment]

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    objects: ClassVar[UserManager] = UserManager()

    def __str__(self):
        return self.email or (str(self.phone_number) if self.phone_number else f"user {self.pk}")

    def save(self, *args, **kwargs):
        if not self.email:
            self.email = None
        super().save(*args, **kwargs)

    def get_absolute_url(self) -> str:
        """Get URL for user's detail view.

        Returns:
            str: URL for user detail.

        """
        return reverse("users:detail", kwargs={"pk": self.id})

    def has_usable_password(self) -> bool:
        """
        Return False if set_unusable_password() has been called for this user
        or if the password is explicitly empty.
        """
        if not self.password:
            return False
        return super().has_usable_password()
    

class Message(models.Model):
    sites = models.ManyToManyField(Site, related_name="messages", blank=True)
    code = models.CharField(max_length=255)
    message = models.TextField()

    def __str__(self):
        return self.code
    

class Theme(models.TextChoices):
    """Looks of the pages on base.html, drawn in static/css/project.css under [data-theme="<value>"]."""

    LIGHT = "light", _("Light")
    DARK = "dark", _("Dark")
    STEPPE = "steppe", _("Steppe")
    NEWSPAPER = "newspaper", _("Newspaper")
    TERMINAL = "terminal", _("Terminal")
    RETRO = "retro", _("Retro 95")
    AI = "ai", _("Made by AI")
    RANDOM = "random", _("Random")


class SiteProfile(models.Model):
    site = models.OneToOneField(Site, on_delete=models.CASCADE, related_name='profile')
    owner = models.ForeignKey(User, on_delete=models.CASCADE)
    hide_language_selector = models.BooleanField(default=False)
    hide_pbx = models.BooleanField(default=False)
    broadcast_limit = models.PositiveIntegerField(
        default=0, db_default=0,
        help_text="Default free broadcast messages per calendar month for a number; 0 = unlimited",
    )
    theme = models.CharField(
        _("Theme"),
        max_length=20,
        choices=Theme.choices,
        default=Theme.LIGHT,
        db_default=Theme.LIGHT,
        help_text=_("Look of the site. Random: every visitor gets one of the themes for a day."),
    )
    # No database constraint or index: the table exists in production (docs/compatibility.md) and holds a few rows.
    telegram_manager_bot = models.ForeignKey(
        "telegram.ManagerBot",
        on_delete=models.SET_NULL,
        related_name="site_profiles",
        null=True,
        blank=True,
        db_constraint=False,
        db_index=False,
    )
    # Technical WhatsApp number: inbound login codes on it sign users in (separator.users.messenger_login).
    whatsapp_phone = models.ForeignKey(
        "waba.Phone",
        on_delete=models.SET_NULL,
        related_name="site_profiles",
        null=True,
        blank=True,
        db_constraint=False,
        db_index=False,
        help_text="WhatsApp number that receives sign-in codes",
    )

    def __str__(self):
        return self.site.domain

    @classmethod
    def for_request(cls, request):
        """Profile of the site with the request host, with its sign-in channels: one query per request, kept on it.

        The manager bot's token is not loaded: pages need only its username."""
        if not hasattr(request, "_site_profile"):
            domain = request.get_host().split(":")[0]
            request._site_profile = (
                cls.objects.select_related("site", "telegram_manager_bot", "whatsapp_phone")
                .defer("telegram_manager_bot__token")
                .filter(site__domain__iexact=domain)
                .first()
            )
        return request._site_profile
