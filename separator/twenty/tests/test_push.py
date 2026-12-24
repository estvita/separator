from unittest.mock import Mock, patch

import requests
from celery.exceptions import Retry
from django.contrib.auth import get_user_model
from django.test import TestCase

from separator.twenty.models import TwentyAccount
from separator.twenty.target import TwentyTarget
from separator.twenty.tasks import push_messages
from separator.waba.models import Phone

RECEIVER = "https://crm.example.com/webhooks/server/registration/resolver"
PAYLOAD = {"knot": 1, "messages": []}


class PushMessagesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="owner@example.com", password="test-password")
        self.account = TwentyAccount.objects.create(owner=self.user, ingest_url=RECEIVER,
                                                    workspace_id="c61860d5-9378-4ac8-ae5e-5621da986ba8")
        self.account.issue_token()
        self.account.save()

    def _push(self, response=None, error=None):
        post = Mock(return_value=response, side_effect=error)
        with patch("separator.twenty.tasks.requests.post", post), \
                patch.object(push_messages, "retry", side_effect=Retry()) as retry:
            try:
                result = push_messages(self.account.pk, PAYLOAD)
            except Retry:
                result = Retry
        return result, post, retry

    def test_unavailable_twenty_is_retried(self):
        for response, error in ((Mock(status_code=503), None), (Mock(status_code=429), None),
                                (None, requests.ConnectionError("down"))):
            with self.subTest(response=response, error=error):
                result, _, retry = self._push(response, error)
                self.assertIs(result, Retry)
                retry.assert_called_once()

    def test_refused_push_is_not_retried(self):
        result, _, retry = self._push(Mock(status_code=404, text="Not found"))
        self.assertEqual(result, 404)
        retry.assert_not_called()

    def test_inactive_account_is_skipped(self):
        self.account.active = False
        self.account.save(update_fields=["active"])
        result, post, retry = self._push(Mock(status_code=200))
        self.assertIsNone(result)
        post.assert_not_called()
        retry.assert_not_called()

    def test_push_carries_workspace_and_connection_token(self):
        result, post, _ = self._push(Mock(status_code=200))
        self.assertEqual(result, 200)
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"],
                         f"Bearer {self.account.connection_token}")
        self.assertEqual(post.call_args.kwargs["json"]["workspace_id"], str(self.account.workspace_id))
        self.assertFalse(post.call_args.kwargs["allow_redirects"])

    def test_message_time_is_fixed_when_queued(self):
        knot = Phone.objects.create(phone_id="twenty-push", phone="+77000000001", owner=self.user).knot
        knot.twenty_account = self.account
        knot.save(update_fields=["twenty_account"])
        with patch("separator.twenty.target.push_messages.delay", return_value=Mock(id="task")) as delay:
            TwentyTarget(knot, self.account).send_message("77009998877", "Hello", message_id="wamid.1")
        self.assertEqual(delay.call_args.args[1]["service"], "waba")
        message = delay.call_args.args[1]["messages"][0]
        self.assertEqual(message["external_id"], "wamid.1")
        self.assertTrue(message["received_at"].endswith("+00:00"))
