from unittest import mock

from django.test import TestCase

from separator.users import tasks
from separator.users.adapters import AccountAdapter
from separator.users.models import User


class AccountEmailTests(TestCase):
    def test_email_task_is_queued_after_the_commit(self):
        """Requests run in a transaction (ATOMIC_REQUESTS): a task queued before the commit reaches the worker while
        the new user is not in the database yet, and the confirmation email of a signup is skipped."""
        user = User.objects.create_user(email="new@example.com", password="pw-123456!")

        with mock.patch.object(tasks.send_allauth_email_task, "delay") as delay:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                AccountAdapter().send_mail(
                    "account/email/email_confirmation_signup", user.email, {"user": user, "key": "k"}
                )
                delay.assert_not_called()

        self.assertEqual(len(callbacks), 1)
        delay.assert_called_once_with(
            "account/email/email_confirmation_signup", user.email, {"key": "k", "user_id": user.pk}
        )


class ReauthenticationTests(TestCase):
    """A page that confirms the account first opens to a client who has nothing to confirm it with."""

    def test_only_a_client_without_a_password_skips_the_confirmation(self):
        user = User.objects.create(email=None, phone_number="+77011234567", phone_verified=True)
        user.set_unusable_password()
        user.save()
        self.client.force_login(user)
        page = "/accounts/2fa/totp/activate/"
        self.assertEqual(self.client.get(page).status_code, 200)

        user.set_password("pw-123456!")
        user.save()
        self.client.force_login(user)
        response = self.client.get(page)
        self.assertEqual((response.status_code, response.url.split("?")[0]), (302, "/accounts/reauthenticate/"))
