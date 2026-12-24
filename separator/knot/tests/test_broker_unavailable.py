"""Incoming WABA message while the Celery broker (Redis) is unreachable.

With WABA_SEND_BITRIX_MESSAGES_ASYNC the message goes to Bitrix24 through `send_messages.delay()`.
When that publish fails, the task's own retry needs the same broker; Celery then rejects the running
message without requeue and it is lost. The message must reach Bitrix24 directly instead.
Meta webhook payloads follow the WhatsApp Cloud API "messages" webhook.
"""

from types import SimpleNamespace
from unittest import mock

from celery.signals import celeryd_init
from django.test import SimpleTestCase, override_settings
from kombu.exceptions import OperationalError

from config.celery_app import WORKER_PUBLISH_RETRY_POLICY
from separator.bitrix import tasks as bitrix_tasks

from .testing import CLIENT, RoutingTestCase


@override_settings(WABA_SEND_BITRIX_MESSAGES_ASYNC=True)
class IncomingMessageWithoutBrokerTests(RoutingTestCase):
    def test_message_is_sent_to_bitrix_directly(self):
        with mock.patch.object(
            bitrix_tasks.send_messages, "delay", side_effect=OperationalError("Connection closed by server."),
        ) as delay:
            self.waba_message({"type": "text", "text": {"body": "hello"}})

        delay.assert_called_once()
        [message] = self.http.crm_messages()
        self.assertEqual(message["message"]["text"], "hello")
        self.assertIn(CLIENT, message["user"]["id"])


class WorkerPublishRetryPolicyTests(SimpleTestCase):
    def test_worker_start_sets_long_publish_retry_policy(self):
        conf = SimpleNamespace()
        celeryd_init.send(sender="worker@test", instance=None, conf=conf, options={})
        self.assertEqual(conf.task_publish_retry_policy, WORKER_PUBLISH_RETRY_POLICY)
