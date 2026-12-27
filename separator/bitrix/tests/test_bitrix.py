"""Bitrix24 OPERATION_TIME_LIMIT handling.

Behaviour follows https://apidocs.bitrix24.ru/limits.html: when the accumulated
execution time of a method exceeds the limit, the next call of that method is
blocked for the application for 5 minutes; classic methods get HTTP 429 with
error OPERATION_TIME_LIMIT and no Retry-After header. Other methods and other
applications keep working.
"""

import pickle
from unittest import mock

from django.contrib.sites.models import Site
from django.core.cache import cache
from django.test import TestCase

from separator.bitrix import crest, tasks
from separator.bitrix.crest import (
    OPERATION_TIME_LIMIT_BLOCK_SECONDS,
    BitrixOperationTimeLimitError,
    call_method,
)
from separator.bitrix.models import App, AppInstance, Bitrix, Credential
from separator.bitrix.models import User as B24User

METHOD = "imconnector.send.messages"
NOW = 1_778_747_192.0


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)
        self.headers = {}

    def json(self):
        return self._payload


def operation_time_limit():
    return FakeResponse(429, {
        "error": "OPERATION_TIME_LIMIT",
        "error_description": "Method is blocked due to operation time limit.",
    })


def ok():
    return FakeResponse(200, {"result": True, "time": {"operating": 0.5}})


class BitrixTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        site, _ = Site.objects.update_or_create(id=1, defaults={"domain": "separator.test", "name": "separator"})
        self.portal = Bitrix.objects.create(domain="walldecor.bitrix24.kz", member_id="member1")
        b24_user = B24User.objects.create(bitrix=self.portal, admin=True, active=True, user_id=1)
        app = App.objects.create(name="b24", client_id="b24", client_secret="secret", site=site)
        self.app_instance = AppInstance.objects.create(app=app, portal=self.portal, auth_status="L")
        Credential.objects.create(app_instance=self.app_instance, user=b24_user, access_token="at", refresh_token="rt")
        other_app = App.objects.create(name="b24-other", client_id="b24-other", client_secret="secret", site=site)
        self.other_instance = AppInstance.objects.create(app=other_app, portal=self.portal, auth_status="L")
        Credential.objects.create(app_instance=self.other_instance, user=b24_user, access_token="at2",
                                  refresh_token="rt2")

        self.clock = mock.patch.object(crest.time, "time", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def post(self, *responses):
        patcher = mock.patch.object(crest.requests, "post", side_effect=list(responses))
        post = patcher.start()
        self.addCleanup(patcher.stop)
        return post

    def block(self):
        with mock.patch.object(crest.requests, "post", return_value=operation_time_limit()):
            with self.assertRaises(BitrixOperationTimeLimitError):
                call_method(self.app_instance, METHOD, {})


class OperationTimeLimitTests(BitrixTestCase):
    def test_429_raises_dedicated_error_with_five_minute_delay(self):
        self.post(operation_time_limit())

        with self.assertRaises(BitrixOperationTimeLimitError) as ctx:
            call_method(self.app_instance, METHOD, {"LINE": "16"})

        self.assertEqual(ctx.exception.retry_after, OPERATION_TIME_LIMIT_BLOCK_SECONDS)
        self.assertEqual(OPERATION_TIME_LIMIT_BLOCK_SECONDS, 300)
        self.assertIn("OPERATION_TIME_LIMIT", str(ctx.exception))

    def test_blocked_method_is_not_sent_to_bitrix(self):
        self.block()
        post = self.post(ok())

        with mock.patch.object(crest.time, "time", return_value=NOW + 120):
            with self.assertRaises(BitrixOperationTimeLimitError) as ctx:
                call_method(self.app_instance, METHOD, {})

        post.assert_not_called()
        self.assertEqual(ctx.exception.retry_after, 180)

    def test_other_methods_of_same_app_keep_working(self):
        self.block()
        post = self.post(ok())

        self.assertEqual(call_method(self.app_instance, "imopenlines.session.start", {})["result"], True)
        post.assert_called_once()

    def test_same_method_of_other_app_keeps_working(self):
        self.block()
        post = self.post(ok())

        self.assertEqual(call_method(self.other_instance, METHOD, {})["result"], True)
        post.assert_called_once()

    def test_method_is_called_again_after_block_expires(self):
        self.block()
        cache.delete(crest._operation_time_limit_key(self.app_instance, METHOD))
        post = self.post(ok())

        self.assertEqual(call_method(self.app_instance, METHOD, {})["result"], True)
        post.assert_called_once()

    def test_other_429_errors_do_not_block_method(self):
        self.post(FakeResponse(429, {"error": "SOMETHING_ELSE"}), ok())

        with self.assertRaises(Exception) as ctx:
            call_method(self.app_instance, METHOD, {})

        self.assertNotIsInstance(ctx.exception, BitrixOperationTimeLimitError)
        self.assertEqual(call_method(self.app_instance, METHOD, {})["result"], True)

    def test_error_survives_celery_serialization(self):
        restored = pickle.loads(pickle.dumps(BitrixOperationTimeLimitError("blocked", 120)))

        self.assertEqual(restored.retry_after, 120)


class SendMessagesOperationTimeLimitTests(BitrixTestCase):
    def run_send_messages(self):
        retry = mock.patch.object(tasks.send_messages, "retry", side_effect=lambda **kw: RuntimeError(kw))
        retry_mock = retry.start()
        self.addCleanup(retry.stop)
        with self.assertRaises(RuntimeError):
            tasks.send_messages.run(str(self.app_instance.id), "+77011234567", "text", "thoth_waba", "16",
                                    pushName="Naz", message_id="wamid.1")
        return retry_mock.call_args.kwargs

    def test_retries_after_block_when_bitrix_returns_429(self):
        self.post(operation_time_limit())

        kwargs = self.run_send_messages()

        self.assertIsInstance(kwargs["exc"], BitrixOperationTimeLimitError)
        self.assertGreaterEqual(kwargs["countdown"], OPERATION_TIME_LIMIT_BLOCK_SECONDS)
        self.assertEqual(kwargs["max_retries"], tasks.SEND_MESSAGES_OPERATION_LIMIT_MAX_RETRIES)

    def test_retries_after_remaining_block_without_calling_bitrix(self):
        self.block()
        post = self.post(ok())

        with mock.patch.object(crest.time, "time", return_value=NOW + 240):
            kwargs = self.run_send_messages()

        post.assert_not_called()
        self.assertGreaterEqual(kwargs["countdown"], 60)
        self.assertLess(kwargs["countdown"], OPERATION_TIME_LIMIT_BLOCK_SECONDS)

    def test_other_errors_keep_default_retry(self):
        self.post(FakeResponse(500, {"error": "INTERNAL_SERVER_ERROR"}))

        kwargs = self.run_send_messages()

        self.assertNotIn("countdown", kwargs)
        self.assertNotIn("max_retries", kwargs)


class AutoFinishChatTests(BitrixTestCase):
    """imopenlines.crm.chat.get (ACTIVE_ONLY defaults to Y) lists the active chats of a CRM entity:
    [{"CHAT_ID": "1763", "CONNECTOR_ID": "livechat", "CONNECTOR_TITLE": "..."}]. Each chat is finished
    by its own finish_openline_chat task."""

    DATA = {"document_id[2]": "DEAL_15"}

    def run_auto_finish(self):
        with mock.patch.object(tasks.finish_openline_chat, "delay") as delay:
            result = tasks.auto_finish_chat(self.app_instance.id, self.DATA)
        return result, delay

    def test_every_active_chat_is_queued(self):
        post = self.post(FakeResponse(200, {"result": [
            {"CHAT_ID": "1139", "CONNECTOR_ID": "livechat", "CONNECTOR_TITLE": "Online chat"},
            {"CHAT_ID": "1763", "CONNECTOR_ID": "telegrambot", "CONNECTOR_TITLE": "Telegram"},
        ]}))

        result, delay = self.run_auto_finish()

        self.assertIn("imopenlines.crm.chat.get", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"],
                         {"auth": "at", "CRM_ENTITY_TYPE": "DEAL", "CRM_ENTITY": "15"})
        self.assertEqual(delay.call_args_list,
                         [mock.call(self.app_instance.id, "1139"), mock.call(self.app_instance.id, "1763")])
        self.assertEqual(result, "queued chats: ['1139', '1763']")

    def test_no_active_chats(self):
        self.post(FakeResponse(200, {"result": []}))

        result, delay = self.run_auto_finish()

        delay.assert_not_called()
        self.assertEqual(result, "no active chats")


class FinishOpenlineChatTests(BitrixTestCase):
    """imopenlines.operator.another.finish answers 400 NOT_LOAD_SESSION_OR_CHAT
    when the chat has no session to finish: nothing to do, not an error."""

    def test_chat_is_finished(self):
        post = self.post(FakeResponse(200, {"result": True}))

        result = tasks.finish_openline_chat(self.app_instance.id, "1139")

        self.assertIn("imopenlines.operator.another.finish", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["json"], {"auth": "at", "CHAT_ID": "1139"})
        self.assertEqual(result["result"], True)

    def test_not_load_session_or_chat_is_ignored(self):
        self.post(FakeResponse(400, {"error": "NOT_LOAD_SESSION_OR_CHAT",
                                     "error_description": "Session or chat failed to load"}))

        result = tasks.finish_openline_chat(self.app_instance.id, "1139")

        self.assertEqual(result, "chat 1139 not finished: NOT_LOAD_SESSION_OR_CHAT")

    def test_other_finish_error_raises(self):
        self.post(FakeResponse(400, {"error": "ERROR_ARGUMENT", "error_description": "bad"}))

        with self.assertRaisesRegex(Exception, "ERROR_ARGUMENT"):
            tasks.finish_openline_chat(self.app_instance.id, "1139")
