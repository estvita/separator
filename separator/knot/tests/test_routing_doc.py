"""Payload variants taken from the Meta and Bitrix24 webhook references."""

from unittest import mock

from .testing import CLIENT, CLIENT_BSUID, RoutingTestCase, media, text


class MetaReferenceTests(RoutingTestCase):
    def test_user_with_username_only_bsuid(self):
        self.waba_message(text("no phone"), phone_hidden=True)
        message = self.http.crm_messages()[0]
        self.assertEqual(message["message"]["text"], "no phone")
        self.assertEqual(message["user"]["id"], CLIENT_BSUID)

    def test_reply_to_bsuid_user(self):
        self.crm_message("waba", "answer", chat=CLIENT_BSUID)
        sent = self.http.whatsapp_messages()[0]
        self.assertEqual(sent["recipient"], CLIENT_BSUID)
        self.assertNotIn("to", sent)

    def test_media_without_url_is_requested_by_id(self):
        message = media("image", "image/jpeg")
        message["image"].pop("url")
        self.waba_message(message)
        self.assertEqual(len(self.http.to("graph.facebook.com/v20.0/MEDIA_image", "GET")), 1)
        self.assertEqual([f["name"] for f in self.http.crm_messages()[0]["message"]["files"]], ["MEDIA_image.jpg"])

    def test_forwarded_message(self):
        self.waba_message({**text("fwd"), "context": {"forwarded": True}})
        self.assertIn("fwd", self.http.crm_messages()[0]["message"]["text"])

    def test_statuses_sent_read_played_are_silent(self):
        for status in ("sent", "read", "played"):
            self.waba_status(status)
        self.assertEqual(self.http.crm_messages(), [])

    def test_failed_status_to_bsuid_user_reaches_line(self):
        self.waba_status("failed", phone_hidden=True, errors=[{"code": 131026, "title": "Message undeliverable"}])
        messages = self.http.crm_messages()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["user"]["id"], CLIENT_BSUID)

    def test_failed_status_to_bsuid_user_uses_default_template(self):
        from separator.waba.models import Template

        Template.objects.create(id="DEF", waba=self.waba, name="fallback", lang="ru", status="APPROVED",
                                default=True)
        from separator.waba.utils import redis_client

        redis_client.set("wamid:wamid.OUT", "original text", ex=60)
        with mock.patch("separator.waba.utils.save_error_data",
                        return_value=mock.Mock(fallback=True, retry=False)):
            self.waba_status("failed", phone_hidden=True, errors=[{"code": 131047, "title": "Re-engagement"}])
        sent = self.http.whatsapp_messages()[0]
        self.assertEqual(sent["recipient"], CLIENT_BSUID)
        self.assertEqual(sent["template"]["name"], "fallback")

    def test_voice_without_url_is_transcribed(self):
        self.waba.app.openai_api_key = "sk-test"
        self.waba.app.save()
        self.phone.tokens = 100
        self.phone.save()
        message = media("audio", "audio/ogg", voice=True)
        message["audio"].pop("url")
        with mock.patch("separator.waba.tasks.subprocess.run"):
            self.waba_message(message)
        self.assertIn("voice transcript", self.http.crm_messages()[-1]["message"]["text"])

    def test_echo_to_bsuid_user(self):
        self.waba_event({"contacts": [{"user_id": CLIENT_BSUID, "profile": {"username": "client_username"}}],
                         "message_echoes": [{"from": "77000000001", "to_user_id": CLIENT_BSUID, "id": "wamid.E3",
                                             "timestamp": 1700000000, **text("echo no phone")}]},
                        field="smb_message_echoes")
        message = self.http.crm_messages()[0]
        self.assertEqual(message["message"]["text"], "echo no phone")
        self.assertEqual(message["user"]["id"], CLIENT_BSUID)

    def test_echo_revoke_and_edit(self):
        base = {"from": "77000000001", "to": CLIENT, "to_user_id": CLIENT_BSUID, "timestamp": 1700000000}
        self.waba_event({"message_echoes": [{**base, "id": "wamid.E4", "type": "revoke",
                                             "revoke": {"original_message_id": "wamid.X"}}]},
                        field="smb_message_echoes")
        self.waba_event({"message_echoes": [{**base, "id": "wamid.E5", "type": "edit", "edit": {
            "original_message_id": "wamid.X", "message": text("edited from app")}}]}, field="smb_message_echoes")
        self.assertIn("edited from app", str(self.http.crm_messages()))

    def test_standby_echo_of_bot_message(self):
        self.waba_event({"standby": {"message_echoes": [{"id": "wamid.B1", "timestamp": "1700000000", "message": {
            "to": CLIENT, "recipient": CLIENT_BSUID, "type": "text", "recipient_type": "individual",
            "biz_opaque_callback_data": '{"originator": "meta_ai"}', "text": {"body": "bot answer"}}}]}},
            field="standby")
        message = self.http.crm_messages()[0]["message"]
        self.assertIn("bot answer", message["text"])
        self.assertIn("meta_ai", message["text"])


class BitrixReferenceTests(RoutingTestCase):
    def test_message_add_with_message_user_id(self):
        from separator.bitrix.utils import event_processor

        self.run_tasks(lambda: event_processor.run({
            "event": "ONIMCONNECTORMESSAGEADD", "event_handler_id": "555", "ts": "1773759161",
            "auth[application_token]": "app-token", "auth[user_id]": "27", "auth[domain]": "test.bitrix24.kz",
            "auth[member_id]": "member1", "data[CONNECTOR]": "conn_waba", "data[LINE]": "1",
            "data[MESSAGES][0][im][chat_id]": "1807", "data[MESSAGES][0][im][message_id]": "86497",
            "data[MESSAGES][0][message][user_id]": "27",
            "data[MESSAGES][0][message][text]": "[b]Светлана Иванова:[/b] [br]Добрый день!",
            "data[MESSAGES][0][chat][id]": CLIENT}))
        self.assertEqual(self.http.whatsapp_messages()[0]["text"]["body"], "Светлана Иванова: \nДобрый день!")
        delivery = self.http.bitrix("imconnector.send.status.delivery")[0]
        self.assertEqual(delivery["MESSAGES"][0]["im"], {"chat_id": "1807", "message_id": "86497"})


class OlxReferenceTests(RoutingTestCase):
    """OLX Partner API (test/partner_api.yaml)."""

    def test_inbound_attachment_is_downloaded_with_token(self):
        attachment_url = "https://www.olx.kz/api/partner/threads/55/messages/101/attachments/0"
        self.http.olx_messages[0]["attachments"] = [{"name": "photo.jpg", "url": attachment_url}]
        self.olx_poll()
        self.assertEqual(len(self.http.to("/attachments/0", "GET")), 1)
        files = self.http.crm_messages()[0]["message"]["files"]
        self.assertEqual(files[0]["name"], "photo.jpg")
        self.assertNotIn("olx.kz", files[0]["url"])
        self.assertEqual(self.http.to("/attachments/0", "GET")[0]["headers"]["Authorization"], "Bearer olx")

    def test_cv_is_passed_as_file(self):
        self.http.olx_messages[0]["cvs"] = [{"name": "cv.pdf", "url": "https://www.olx.kz/api/partner/cv/1"}]
        self.olx_poll()
        self.assertEqual([f["name"] for f in self.http.crm_messages()[0]["message"]["files"]], ["cv.pdf"])

    def test_existing_thread_keeps_its_crm_chat(self):
        self.olx_poll()
        self.assertEqual({m["chat"]["id"] for m in self.http.crm_messages()}, {"55-OLX1-9"})
        self.olx_thread.refresh_from_db()
        self.assertEqual((self.olx_thread.thread_uuid, self.olx_thread.crm_chat_id), ("thread-55", "55-OLX1-9"))
        self.assertEqual(self.olx_thread.last_message_uuid, "msg-102")

    def test_new_thread_gets_own_crm_chat_id(self):
        self.http.olx_threads = [{"uuid": "thread-new", "advert_id": 8, "interlocutor_id": 10, "total_count": 1,
                                  "unread_count": 1}]
        self.http.olx_messages = [{"uuid": "m-1", "type": "received", "text": "hello new", "is_read": False,
                                   "created_at": "2026-11-30T11:00:00Z", "attachments": []}]
        self.olx_poll()
        from separator.olx.models import OlxThread

        thread = OlxThread.objects.get(thread_uuid="thread-new")
        self.assertEqual(thread.crm_chat_id, f"olx-{thread.pk}")
        self.assertIsNone(thread.thread_id)
        message = self.http.crm_messages()[0]
        self.assertEqual((message["chat"]["id"], message["message"]["text"]), (thread.crm_chat_id, "hello new"))

        self.http.calls.clear()
        self.crm_message("olx", "reply new", chat=thread.crm_chat_id)
        self.assertEqual(len(self.http.to("/threads/thread-new/messages", "POST")), 1)

    def test_reply_uses_thread_uuid_and_is_not_echoed(self):
        self.olx_poll()
        self.http.calls.clear()
        self.crm_message("olx", "operator reply")
        self.assertEqual(len(self.http.to("/threads/thread-55/messages", "POST")), 1)
        self.http.calls.clear()
        self.http.olx_messages.append({"id": 501, "uuid": "msg-501", "type": "sent", "text": "operator reply",
                                       "is_read": True, "created_at": "2026-11-30 10:05:00", "attachments": []})
        self.http.olx_threads[0]["total_count"] = 3
        self.olx_poll()
        self.assertEqual(self.http.crm_messages(), [])

    def test_reply_to_legacy_chat_before_first_poll(self):
        self.crm_message("olx", "early reply")
        self.assertEqual(len(self.http.to("/threads/55/messages", "POST")), 1)
        self.olx_thread.refresh_from_db()
        self.assertEqual((self.olx_thread.crm_chat_id, self.olx_thread.interlocutor_id), ("55-OLX1-9", 9))

    def test_threads_are_paginated(self):
        self.http.olx_threads = [{"uuid": f"t-{i}", "advert_id": i, "interlocutor_id": i, "total_count": 0,
                                  "unread_count": 0} for i in range(60)]
        self.olx_poll()
        pages = [c["params"] for c in self.http.to("/api/partner/threads", "GET") if "params" in c]
        self.assertEqual(pages, [{"offset": 0, "limit": 50}, {"offset": 50, "limit": 50}])
        from separator.olx.models import OlxThread

        self.assertEqual(OlxThread.objects.filter(olx_user=self.olx, thread_uuid__startswith="t-").count(), 60)

    def test_outbound_attachment_format(self):
        from .testing import crm_file

        self.crm_message("olx", "with file", [crm_file("a.jpg")])
        body = self.http.to("/threads/55/messages", "POST")[0]["json"]
        self.assertEqual(set(body), {"text", "attachments"})
        self.assertEqual(body["attachments"], [{"url": "https://test.bitrix24.kz/download/a.jpg"}])

    def test_version_header_on_every_call(self):
        self.olx_poll()
        olx_calls = self.http.to("olx.kz")
        self.assertTrue(olx_calls)
        self.assertEqual({c["headers"].get("Version") for c in olx_calls}, {"2.0"})
