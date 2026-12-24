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
