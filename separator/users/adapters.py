from __future__ import annotations

import typing

from allauth.account.adapter import DefaultAccountAdapter
from allauth.core import context
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.conf import settings

if typing.TYPE_CHECKING:
    from allauth.socialaccount.models import SocialLogin
    from django.http import HttpRequest

    from separator.users.models import User


class AccountAdapter(DefaultAccountAdapter):
    def is_open_for_signup(self, request: HttpRequest) -> bool:
        return getattr(settings, "ACCOUNT_ALLOW_REGISTRATION", True)

    def send_mail(self, template_prefix, email, context):
        from separator.users.tasks import send_allauth_email_task

        ctx = context.copy()
        if 'request' in ctx:
            del ctx['request']
        
        if 'user' in ctx:
            ctx['user_id'] = ctx['user'].pk
            del ctx['user']

        # After the commit: requests run in a transaction (ATOMIC_REQUESTS), and on signup the worker would look
        # for a user that is not committed yet and skip the confirmation email.
        send_allauth_email_task.delay_on_commit(template_prefix, email, ctx)

    def is_reauthentication_required(self, *, app, **kwargs):
        """A client of the messenger login has neither a password nor a verified email to confirm the account with:
        allauth would answer 403 instead of the page (e.g. of turning on MFA)."""
        required = super().is_reauthentication_required(app=app, **kwargs)
        return required and bool(self.get_reauthentication_methods(context.request.user))


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    def is_open_for_signup(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
    ) -> bool:
        return getattr(settings, "ACCOUNT_ALLOW_REGISTRATION", True)

    def populate_user(
        self,
        request: HttpRequest,
        sociallogin: SocialLogin,
        data: dict[str, typing.Any],
    ) -> User:
        """
        Populates user information from social provider info.

        See: https://docs.allauth.org/en/latest/socialaccount/advanced.html#creating-and-populating-user-instances
        """
        user = super().populate_user(request, sociallogin, data)
        if not user.name:
            if name := data.get("name"):
                user.name = name
            elif first_name := data.get("first_name"):
                user.name = first_name
                if last_name := data.get("last_name"):
                    user.name += f" {last_name}"
        return user
