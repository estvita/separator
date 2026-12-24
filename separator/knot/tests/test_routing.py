"""Message and file routing between channels and the CRM, all external services faked."""

from separator.waba.models import Template

from .testing import CLIENT, FILE_HOST, JPEG, RoutingTestCase, crm_file, media, relative, text


class WabaToCrmTests(RoutingTestCase):
    def assert_one_crm_message(self):
        messages = self.http.crm_messages()
        self.assertEqual(len(messages), 1, messages)
        payload = self.http.bitrix("imconnector.send.messages")[0]
        self.assertEqual((payload["CONNECTOR"], payload["LINE"]), ("conn_waba", "1"))
        return messages[0]

    def test_text(self):
        self.waba_message(text("hello"))
        message = self.assert_one_crm_message()
        self.assertEqual(message["message"]["text"], "hello")
        self.assertEqual(message["user"]["phone"], f"+{CLIENT}")

    def test_file_names(self):
        cases = [
            (media("image", "image/jpeg", caption="photo"), "MEDIA_image.jpg"),
            (media("video", "video/mp4"), "MEDIA_video.mp4"),
            (media("audio", "audio/ogg"), "MEDIA_audio.oga"),
            (media("document", "application/pdf", filename="contract.pdf"), "contract.pdf"),
            (media("sticker", "image/webp"), "MEDIA_sticker.webp"),
        ]
        for message, filename in cases:
            with self.subTest(filename):
                self.http.calls.clear()
                self.waba_message(message)
                files = self.assert_one_crm_message()["message"]["files"]
                self.assertEqual([f["name"] for f in files], [filename])
                self.assertIn("/media/temp/?", files[0]["url"])

    def test_file_proxy_link(self):
        self.phone.file_proxy = True
        self.phone.save()
        self.waba_message(media("image", "image/jpeg"))
        files = self.assert_one_crm_message()["message"]["files"]
        self.assertIn("/media/temp/?", files[0]["url"])
        self.assertFalse(self.http.to("lookaside"))
        response = self.client.get(relative(files[0]["url"]))
        self.assertEqual(b"".join(response.streaming_content), JPEG)

    def test_location_contacts_interactive_reaction(self):
        cases = [
            ({"type": "location", "location": {"latitude": 43.2, "longitude": 76.9, "name": "Office"}}, "Name: Office"),
            ({"type": "button", "button": {"text": "Yes", "payload": "yes"}}, "Yes"),
            ({"type": "interactive", "interactive": {"type": "button_reply",
                                                     "button_reply": {"id": "b1", "title": "Confirm"}}}, "Confirm"),
            ({"type": "interactive", "interactive": {"type": "list_reply",
                                                     "list_reply": {"id": "l1", "title": "Item"}}}, "Item"),
            ({"type": "reaction", "reaction": {"message_id": "wamid.X", "emoji": "👍"}}, "👍"),
        ]
        for message, expected in cases:
            with self.subTest(message["type"]):
                self.http.calls.clear()
                self.waba_message(message)
                self.assertIn(expected, self.assert_one_crm_message()["message"]["text"])

    def test_failed_status_reported_to_line(self):
        self.waba_status("failed", errors=[{"code": 131047, "title": "Re-engagement message"}])
        self.assertIn("[color=#ff0000]", self.assert_one_crm_message()["message"]["text"])

    def test_delivered_status_is_silent(self):
        self.waba_status("delivered")
        self.assertEqual(self.http.crm_messages(), [])

    def test_expired_knot_blocks_inbound(self):
        self.expire(self.phone)
        self.waba_message(text("late"))
        self.assertNotIn("late", str(self.http.crm_messages()))

    def test_channel_without_line_stays_silent(self):
        self.phone.knot.line = None
        self.phone.knot.save()
        self.waba_message(text("nobody"))
        self.assertEqual(self.http.crm_messages(), [])


class CrmToWabaTests(RoutingTestCase):
    def assert_delivered(self):
        self.assertEqual(len(self.http.bitrix("imconnector.send.status.delivery")), 1)

    def test_text_with_operator_prefix(self):
        self.crm_message("waba", "[b]Operator:[/b] [br]Hello from CRM")
        sent = self.http.whatsapp_messages()
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["to"], CLIENT)
        self.assertEqual(sent[0]["text"]["body"], "Operator: \nHello from CRM")
        self.assert_delivered()

    def test_file_as_link(self):
        self.crm_message("waba", "caption", [crm_file("a.jpg")])
        sent = self.http.whatsapp_messages()[0]
        self.assertEqual(sent["image"]["link"], "https://test.bitrix24.kz/download/a.jpg")
        self.assertEqual(sent["image"]["caption"], "caption")
        self.assertEqual(self.http.media_uploads(), [])

    def test_files_uploaded_every_time(self):
        self.app_instance.fileAsUrl = False
        self.app_instance.save()
        files = [crm_file("a.jpg"), crm_file("doc.pdf", "file", "application/pdf")]
        for _ in range(2):
            self.crm_message("waba", "", files)
        self.assertEqual(len(self.http.media_uploads()), 4)
        sent = self.http.whatsapp_messages()
        self.assertEqual([m["type"] for m in sent], ["image", "document"] * 2)
        self.assertEqual(sent[1]["document"], {"id": "MEDIA_UP", "filename": "doc.pdf"})

    def test_template_with_file_header(self):
        Template.objects.create(id="TPL1", waba=self.waba, name="hello", lang="ru", status="APPROVED",
                                components=[{"type": "HEADER", "format": "IMAGE"}, {"type": "BODY", "text": "Hi"}])
        self.crm_message("waba", f"template+TPL1+file_link:{FILE_HOST}/h.jpg")
        sent = self.http.whatsapp_messages()[0]
        self.assertEqual(sent["template"]["name"], "hello")
        self.assertEqual(sent["template"]["components"][0]["parameters"][0], {"type": "image", "image": {"id": "MEDIA_UP"}})
        self.assertEqual(len(self.http.media_uploads()), 1)

    def test_block_command(self):
        self.crm_message("waba", "#wa_block")
        self.assertEqual(len(self.http.to("/block_users", "POST")), 1)
        self.assertEqual(self.http.whatsapp_messages(), [])

    def test_sms_provider(self):
        self.crm_sms("sms text")
        sent = self.http.whatsapp_messages()
        self.assertEqual(sent[0]["text"]["body"], "sms text")
        self.assertEqual(sent[0]["biz_opaque_callback_data"]["sms_message_id"], "sms-1")

    def test_expired_knot_reports_error_without_sending(self):
        self.expire(self.phone)
        self.crm_message("waba", "to expired")
        self.assertEqual(self.http.whatsapp_messages(), [])
        self.assertIn("tariff expired", self.http.crm_messages()[0]["message"]["text"])

    def test_line_without_channel(self):
        self.phone.knot.line = None
        self.phone.knot.save()
        self.assertEqual(self.crm_message("waba", "lost"), "Channel not found for Bitrix line")
        self.assertEqual(self.http.whatsapp_messages(), [])

    def test_line_unlink_event(self):
        from separator.bitrix.utils import event_processor

        self.run_tasks(lambda: event_processor.run({
            "event": "ONIMCONNECTORSTATUSDELETE", "auth[application_token]": "app-token",
            "data[line]": "1", "data[connector]": "conn_waba"}))
        self.phone.knot.refresh_from_db()
        self.assertIsNone(self.phone.knot.line_id)


class WawebRoutingTests(RoutingTestCase):
    def test_inbound_text(self):
        self.waweb_message("conversation", {"conversation": "hi waweb"})
        message = self.http.crm_messages()[0]
        self.assertEqual(message["message"]["text"], "hi waweb")
        self.assertEqual(self.http.bitrix("imconnector.send.messages")[0]["LINE"], "2")

    def test_inbound_image(self):
        self.waweb_message("imageMessage", {"imageMessage": {"caption": "cap"}})
        message = self.http.crm_messages()[0]["message"]
        self.assertEqual([f["name"] for f in message["files"]], ["photo.jpg"])

    def test_inbound_location(self):
        self.waweb_message("locationMessage", {"locationMessage": {"degreesLatitude": 43.2, "degreesLongitude": 76.9}})
        self.assertIn("google.com/maps", self.http.crm_messages()[0]["message"]["text"])

    def test_outbound_text_and_file(self):
        self.crm_message("waweb", "reply waweb")
        self.assertEqual(self.http.to("/message/sendText/", "POST")[0]["json"]["text"], "reply waweb")
        self.crm_message("waweb", "", [crm_file("a.jpg")])
        self.assertEqual(len(self.http.to("/message/sendMedia/", "POST")), 1)
        self.assertEqual(len(self.http.bitrix("imconnector.send.status.delivery")), 2)

    def test_expired_session_is_silent(self):
        self.expire(self.session)
        self.waweb_message("conversation", {"conversation": "late"})
        self.assertEqual(self.http.crm_messages(), [])


class OlxRoutingTests(RoutingTestCase):
    def test_poll_delivers_new_messages(self):
        self.olx_poll()
        texts = [m["message"]["text"] for m in self.http.crm_messages()]
        self.assertIn("olx question", texts)
        self.assertEqual(self.http.bitrix("imconnector.send.messages")[0]["LINE"], "3")

    def test_outbound_text_and_file(self):
        self.crm_message("olx", "reply olx", [crm_file("a.jpg")])
        sent = self.http.to("olx.kz/api/partner/threads/55/messages", "POST")[0]["json"]
        self.assertEqual(sent["text"], "reply olx")
        self.assertEqual(sent["attachments"], [{"url": "https://test.bitrix24.kz/download/a.jpg"}])


class SharedLineTests(RoutingTestCase):
    """WhatsApp Web and OLX connectors on the same Bitrix open line."""

    def setUp(self):
        super().setUp()
        from separator.bitrix.utils import line_for

        self.lines["olx"] = line_for(self.portal, self.lines["waweb"].line_id, self.connectors["olx"])
        self.olx.knot.attach_line(self.lines["olx"])

    def test_operator_messages_reach_own_channel(self):
        self.crm_message("waweb", "reply waweb")
        self.crm_message("olx", "reply olx")
        self.assertEqual(self.http.to("/message/sendText/", "POST")[0]["json"]["text"], "reply waweb")
        self.assertEqual(self.http.to("olx.kz/api/partner/threads/55/messages", "POST")[0]["json"]["text"],
                         "reply olx")

    def test_inbound_keeps_own_connector(self):
        self.waweb_message("conversation", {"conversation": "hi waweb"})
        self.olx_poll()
        sent = {(p["CONNECTOR"], p["LINE"]) for p in self.http.bitrix("imconnector.send.messages")}
        self.assertEqual(sent, {("conn_waweb", "2"), ("conn_olx", "2")})

    def test_connector_settings_keep_other_binding(self):
        import json

        from django.test import RequestFactory

        from separator.bitrix.placements import settings_connector

        request = RequestFactory().post(
            f"/placement/?DOMAIN={self.portal.domain}&inst={self.app_instance.id}",
            {"PLACEMENT_OPTIONS": json.dumps({"LINE": "2", "CONNECTOR": "conn_waba"})},
        )
        request.user = self.user
        settings_connector(request, self.user)
        self.session.knot.refresh_from_db()
        self.olx.knot.refresh_from_db()
        self.assertEqual(self.session.knot.line.connector.code, "conn_waweb")
        self.assertEqual(self.olx.knot.line.connector.code, "conn_olx")

    def test_connector_off_unlinks_only_its_channel(self):
        from separator.bitrix.utils import event_processor

        self.run_tasks(lambda: event_processor.run({
            "event": "ONIMCONNECTORSTATUSDELETE", "auth[application_token]": "app-token",
            "data[line]": "2", "data[connector]": "conn_olx"}))
        self.session.knot.refresh_from_db()
        self.olx.knot.refresh_from_db()
        self.assertIsNone(self.olx.knot.line_id)
        self.assertEqual(self.session.knot.line_id, self.lines["waweb"].id)

    def test_line_delete_unlinks_all_channels(self):
        from separator.bitrix.models import Line
        from separator.bitrix.utils import event_processor

        self.run_tasks(lambda: event_processor.run({
            "event": "ONIMCONNECTORLINEDELETE", "auth[application_token]": "app-token", "data": "2"}))
        self.session.knot.refresh_from_db()
        self.olx.knot.refresh_from_db()
        self.assertIsNone(self.session.knot.line_id)
        self.assertIsNone(self.olx.knot.line_id)
        self.assertFalse(Line.objects.filter(portal=self.portal, line_id="2").exists())
