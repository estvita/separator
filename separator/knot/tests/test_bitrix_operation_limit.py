"""Incoming WABA message while Bitrix24 blocks imconnector.send.messages.

Bitrix24 (https://apidocs.bitrix24.ru/limits.html): after the method exceeds its accumulated
execution time, the next call returns HTTP 429 OPERATION_TIME_LIMIT and the method stays
blocked for the application for 5 minutes. The message must be delivered after the block,
not lost. Meta webhook payloads follow the WhatsApp Cloud API "messages" webhook.
"""

from unittest import mock

from django.core.cache import cache

from separator.bitrix import tasks as bitrix_tasks
from separator.bitrix.crest import OPERATION_TIME_LIMIT_BLOCK_SECONDS

from .testing import CLIENT, RoutingTestCase


class OperationTimeLimitHttp:
    def __init__(self, http):
        self.http = http
        self.original_answer = http.answer

    def answer(self, method, url, payload, params=None):
        if url.endswith("/rest/imconnector.send.messages"):
            return self.http.response(url, {
                "error": "OPERATION_TIME_LIMIT",
                "error_description": "Method is blocked due to operation time limit.",
            }, status=429)
        return self.original_answer(method, url, payload, params)


class IncomingMessageDuringOperationLimitTests(RoutingTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.http.answer = OperationTimeLimitHttp(self.http).answer
        patcher = mock.patch.object(bitrix_tasks.send_messages, "apply_async")
        self.deferred = patcher.start()
        self.addCleanup(patcher.stop)

    def text(self, body):
        return {"type": "text", "text": {"body": body}}

    def deferred_message(self, call):
        args, kwargs = call.args[0], call.args[1]
        return {"client": args[1], "text": args[2], "countdown": call.kwargs["countdown"], **kwargs}

    def test_message_is_delivered_after_block_instead_of_lost(self):
        self.waba_message(self.text("hello"))

        self.assertEqual(len(self.http.to("/rest/imconnector.send.messages")), 1)
        self.deferred.assert_called_once()
        message = self.deferred_message(self.deferred.call_args)
        self.assertEqual(message["client"], f"+{CLIENT}")
        self.assertEqual(message["text"], "hello")
        self.assertTrue(message["message_id"].startswith("wamid.IN"))
        self.assertGreaterEqual(message["countdown"], OPERATION_TIME_LIMIT_BLOCK_SECONDS)

    def test_messages_during_block_are_deferred_without_calling_bitrix(self):
        self.waba_message(self.text("first"))
        self.waba_message(self.text("second"))

        self.assertEqual(len(self.http.to("/rest/imconnector.send.messages")), 1)
        texts = [self.deferred_message(call)["text"] for call in self.deferred.call_args_list]
        self.assertEqual(texts, ["first", "second"])
        self.assertTrue(all(
            self.deferred_message(call)["countdown"] > 0 for call in self.deferred.call_args_list
        ))
