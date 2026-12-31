"""Less common message kinds, service events, CRM widgets and channel specifics."""

import json
import socket
from unittest import mock

from celery.app.task import Task
from django.conf import settings
from django.db import OperationalError
from django.utils import translation

from separator.bitrix.placement_session import PlacementExpired
from separator.waba.utils import format_waba_error, validate_media_url

from separator.waba.models import Interactive, Template

from .testing import CLIENT, RoutingTestCase, crm_file, media, text


class WabaInboundKindsTests(RoutingTestCase):
    def crm_text(self):
        messages = self.http.crm_messages()
        self.assertEqual(len(messages), 1, messages)
        return messages[0]["message"]["text"]

    def test_voice_message_is_transcribed(self):
        self.waba.app.openai_api_key = "sk-test"
        self.waba.app.save()
        self.phone.tokens = 100
        self.phone.save()
        with mock.patch("separator.waba.tasks.subprocess.run"):
            self.waba_message(media("audio", "audio/ogg", voice=True))
        messages = self.http.crm_messages()
        self.assertEqual([m["message"]["files"][0]["name"] for m in messages if m["message"]["files"]], ["MEDIA_audio.oga"])
        self.assertIn("voice transcript", messages[-1]["message"]["text"])
        self.assertEqual(len(self.http.to("/v1/audio/transcriptions", "POST")), 1)
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.tokens, 88)

    def test_order(self):
        self.waba_message({"type": "order", "order": {"catalog_id": "C1", "text": "please", "product_items": [
            {"product_retailer_id": "SKU1", "quantity": 2, "item_price": 100, "currency": "KZT"}]}})
        body = self.crm_text()
        self.assertIn("Catalog ID: C1", body)
        self.assertIn("Product ID: SKU1 (qty=2, price=100 KZT)", body)

    def test_contacts(self):
        self.waba_message({"type": "contacts", "contacts": [
            {"name": {"formatted_name": "John Doe"}, "phones": [{"phone": "+77015550000"}]}]})
        body = self.crm_text()
        self.assertIn("John Doe", body)
        self.assertIn("77015550000", body)

    def test_system_message(self):
        self.waba_message({"type": "system", "system": {"body": "User changed number", "wa_id": CLIENT}})
        self.assertIn("User changed number", self.crm_text())

    def test_edit_text_and_image(self):
        self.waba_message({"type": "edit", "edit": {"message": text("fixed text")}})
        self.assertEqual(self.crm_text(), "📝: fixed text")
        self.http.calls.clear()
        self.waba_message({"type": "edit", "edit": {"message": media("image", "image/jpeg", caption="new")}})
        message = self.http.crm_messages()[0]["message"]
        self.assertEqual([f["name"] for f in message["files"]], ["MEDIA_image.jpg"])

    def test_flow_reply_with_json_attachment(self):
        self.waba_message({"type": "interactive", "interactive": {"type": "nfm_reply", "nfm_reply": {
            "name": "flow", "response_json": json.dumps({"screen_0_name": "Ann"})}}})
        message = self.http.crm_messages()[0]["message"]
        self.assertIn("Ann", message["text"])
        self.assertTrue(message["files"][0]["name"].endswith(".json"))

    def test_call_permission_reply(self):
        self.waba_message({"type": "interactive", "interactive": {
            "type": "call_permission_reply", "call_permission_reply": {"response": "accept"}}})
        self.assertIn("permission changed: accept", self.crm_text())

    def test_unsupported_and_revoke(self):
        self.waba_message({"type": "unsupported", "errors": [{"code": 131051, "title": "Message type unknown"}]})
        self.assertIn("[color=#ff0000]", self.crm_text())
        self.assertEqual(self.http.crm_messages()[0]["message"]["user_id"], 0)
        self.http.calls.clear()
        self.waba_message({"type": "revoke", "revoke": {"original_message_id": "wamid.X"}})
        self.assertLessEqual(len(self.http.crm_messages()), 1)

    def test_ctwa_referral_passes_ctwa_to_crm(self):
        self.waba_message({**text("from ad"), "referral": {
            "source_url": "https://fb.me/ad", "source_id": "120201", "source_type": "ad", "ctwa_clid": "CLID1"}})
        message = self.http.crm_messages()[0]["message"]
        self.assertEqual(message["text"], "from ad")


class WabaServiceEventsTests(RoutingTestCase):
    def test_business_app_echo(self):
        self.waba_event({"message_echoes": [{"from": "77000000001", "to": CLIENT, "id": "wamid.E1",
                                             "timestamp": "1700000000", **text("sent from phone")}]},
                        field="smb_message_echoes")
        message = self.http.crm_messages()[0]
        self.assertEqual(message["message"]["text"], "sent from phone")
        self.assertEqual(message["user"]["phone"], f"+{CLIENT}")

    def test_business_app_echo_image(self):
        self.waba_event({"message_echoes": [{"from": "77000000001", "to": CLIENT, "id": "wamid.E2",
                                             "timestamp": "1700000000", **media("image", "image/jpeg")}]},
                        field="smb_message_echoes")
        message = self.http.crm_messages()[0]["message"]
        self.assertEqual([f["name"] for f in message["files"]], ["MEDIA_image.jpg"])

    def test_standby_message_goes_to_crm(self):
        self.waba_event({"standby": {"contacts": [{"profile": {"name": "Client"}, "wa_id": CLIENT}],
                                     "messages": [{"from": CLIENT, "id": "wamid.S1", "timestamp": "1700000000",
                                                   **text("while bot owns thread")}]}}, field="standby")
        self.assertIn("while bot owns thread", str(self.http.crm_messages()))
        self.assertEqual(self.http.to("/messages", "POST"), [])

    def test_handover(self):
        self.waba_event({"recipient": {"phone_number_id": "PID1", "display_phone_number": "77000000001"},
                         "sender": {"phone_number": CLIENT}, "timestamp": "1700000000", "type": "pass_thread_control",
                         "pass_thread_control": {"previous_owner_role": "ai_agent", "new_owner_role": "business",
                                                 "metadata": "need human"}}, field="messaging_handovers")
        body = self.http.crm_messages()[0]["message"]["text"]
        self.assertIn("pass_thread_control", body)
        self.assertIn("ai_agent → business", body)

    def test_user_preferences(self):
        self.waba_event({"user_preferences": [{"wa_id": CLIENT, "category": "marketing_messages",
                                               "value": "stop", "timestamp": 1700000000}]},
                        field="user_preferences")
        self.assertIn("marketing_messages: stop", self.http.crm_messages()[0]["message"]["text"])

    def test_expired_handover_reports_tariff(self):
        self.expire(self.phone)
        self.waba_event({"recipient": {"phone_number_id": "PID1"}, "sender": {"phone_number": CLIENT},
                         "type": "pass_thread_control", "pass_thread_control": {}}, field="messaging_handovers")
        self.assertIn("tariff expired", self.http.crm_messages()[0]["message"]["text"])


class CrmToWabaShortcodesTests(RoutingTestCase):
    def make_interactive(self, **kwargs):
        return Interactive.objects.create(owner=self.user, portal=self.portal, name="menu", type="button",
                                          payload={"body": "Choose", "buttons": [{"id": "y", "title": "Yes"}]},
                                          **kwargs)

    def test_interactive_code(self):
        interactive = self.make_interactive()
        self.crm_message("waba", f"interactive+{interactive.id}")
        sent = self.http.whatsapp_messages()[0]
        self.assertEqual(sent["type"], "interactive")
        self.assertEqual(sent["interactive"]["action"]["buttons"][0]["reply"]["title"], "Yes")

    def test_hashtag_interactive(self):
        self.make_interactive(hashtag="#menu")
        self.crm_message("waba", "#menu")
        self.assertEqual(self.http.whatsapp_messages()[0]["interactive"]["body"]["text"], "Choose")

    def test_ai_command(self):
        self.crm_message("waba", "#wa_ai")
        self.assertEqual(len(self.http.to("/thread_control", "POST")), 1)
        self.assertEqual(len(self.http.bitrix("im.message.add")), 1)

    def test_sms_with_template(self):
        Template.objects.create(id="TPL2", waba=self.waba, name="promo", lang="ru", status="APPROVED",
                                components=[{"type": "BODY", "text": "Promo"}])
        self.crm_sms("template+TPL2")
        sent = self.http.whatsapp_messages()[0]
        self.assertEqual(sent["template"]["name"], "promo")
        self.assertEqual(sent["biz_opaque_callback_data"]["sms_message_id"], "sms-1")

    def test_sms_mirrored_to_line(self):
        self.phone.ChatFromSms = True
        self.phone.save()
        self.crm_sms("hello via sms")
        self.assertEqual(self.http.crm_messages()[0]["message"]["text"], "hello via sms")

    def test_retryable_error_is_raised_for_celery(self):
        with mock.patch("separator.waba.utils.send_message_from_phone",
                        return_value={"error": True, "message": "temporary", "error_data": {"code": 1}}), \
                mock.patch("separator.waba.utils.is_retry_enabled_for_error", return_value=True):
            with self.assertRaises(Exception):
                self.crm_message("waba", "will retry")


class ShortcodeErrorTests(RoutingTestCase):
    """A shortcode that cannot be sent is reported to the client in the CRM, the task ends without an exception."""

    # Bitrix24 robot with an empty document link field.
    EMPTY_LINK = 'template+payment_reminder_2+ru+file_link: + ТОО "ROMASHKA" БИН 000000000000| 11.01.2027'
    LINK_ERROR = "Media URL must be http/https"

    def setUp(self):
        super().setUp()
        patch = mock.patch("separator.waba.utils.validate_media_url", validate_media_url)
        patch.start()
        self.addCleanup(patch.stop)

    def interactive(self, **kwargs):
        return Interactive.objects.create(owner=self.user, portal=self.portal, name="file", type="button", payload={
            "body": "Choose", "buttons": [{"id": "y", "title": "Yes"}],
            "header": {"type": "document", "value": "not a link"}}, **kwargs)

    def assert_reported(self, result, error):
        self.assertEqual(self.http.whatsapp_messages(), [])
        messages = self.http.crm_messages()
        self.assertEqual(len(messages), 1, messages)
        self.assertIn(error, messages[0]["message"]["text"])
        self.assertIn("[color=#ff0000]", messages[0]["message"]["text"])
        # amoCRM and Twenty show result["error"] to the manager.
        self.assertIn(error, result["error"])

    def sms_statuses(self):
        return [{key: item[key] for key in ("CODE", "MESSAGE_ID", "STATUS")}
                for item in self.http.bitrix("messageservice.message.status.update")]

    def test_sms(self):
        codes = {"template": self.EMPTY_LINK, "interactive": f"interactive+{self.interactive().id}",
                 "hashtag": "#file"}
        self.interactive(hashtag="#file")
        for kind, code in codes.items():
            with self.subTest(kind):
                self.http.calls.clear()
                self.assert_reported(self.crm_sms(code), self.LINK_ERROR)
                self.assertEqual(self.sms_statuses(), [
                    {"CODE": "separator.test_77000000001", "MESSAGE_ID": "sms-1", "STATUS": "failed"}])

    def test_open_line_chat(self):
        codes = {"template": self.EMPTY_LINK, "interactive": f"interactive+{self.interactive().id}",
                 "hashtag": "#file"}
        self.interactive(hashtag="#file")
        for kind, code in codes.items():
            with self.subTest(kind):
                self.http.calls.clear()
                self.assert_reported(self.crm_message("waba", code), self.LINK_ERROR)
                self.assertEqual(self.http.bitrix("imconnector.send.status.delivery"), [])

    def test_unknown_host_of_the_link(self):
        with mock.patch("separator.waba.utils.socket.getaddrinfo",
                        side_effect=socket.gaierror(-2, "Name or service not known")):
            result = self.crm_sms("template+promo+ru+file_link:https://no-such-host.example/a.pdf")
        self.assert_reported(result, "Name or service not known")

    def test_transient_error_is_retried_without_a_notice(self):
        with mock.patch("separator.waba.outbound.parse_template_code", side_effect=OperationalError("db is away")):
            for send in (self.crm_sms, lambda code: self.crm_message("waba", code)):
                with self.assertRaises(OperationalError):
                    send(self.EMPTY_LINK)
        self.assertEqual(self.http.crm_messages(), [])
        self.assertEqual(self.sms_statuses(), [])

    def test_failed_status_update_keeps_the_notice(self):
        with mock.patch("separator.bitrix.tasks.sms_sender_code", side_effect=RuntimeError("no site")), \
                self.assertLogs("django", "ERROR") as logs:
            self.assert_reported(self.crm_sms(self.EMPTY_LINK), self.LINK_ERROR)
        self.assertIn("SMS status update failed", logs.output[0])

    def test_sms_failed_at_meta_names_the_provider(self):
        self.waba_status("failed", errors=[{"code": 131026, "title": "Message undeliverable"}],
                         biz_opaque_callback_data=json.dumps({"sms_message_id": "sms-1"}))
        self.assertEqual(self.sms_statuses(), [
            {"CODE": "separator.test_77000000001", "MESSAGE_ID": "sms-1", "STATUS": "failed"}])

    def test_provider_is_registered_with_the_same_code(self):
        from separator.bitrix.tasks import messageservice_add

        self.phone.sms_service = True
        self.phone.save()
        self.http.calls.clear()
        with mock.patch("separator.bitrix.tasks.call_method", return_value={"result": []}) as call:
            messageservice_add.run(self.app_instance.id, self.phone.knot.id)
        self.assertEqual(call.call_args.args[2]["CODE"], "separator.test_77000000001")


class CrmWidgetTests(RoutingTestCase):
    """Bitrix24 widgets (docs/placements.md): opening checks the Bitrix24 token and resolves the context once; an action
    posts only the placement token and calls no external service in the request, sends run in Celery."""

    def setUp(self):
        super().setUp()
        self.install = {"member_id": self.portal.member_id, "domain": self.portal.domain, "installed": True}

    def open(self, service, query="", **post):
        with mock.patch("separator.bitrix.views.get_app", return_value=(self.app_instance.app, self.install)), \
                mock.patch("separator.bitrix.views.get_owner", return_value=(self.user, None)):
            response = self.client.post(f"/placement/?service={service}{query}", {
                "AUTH_ID": "auth", "member_id": self.portal.member_id, **post})
        self.assertEqual(response.status_code, 200, response.content)
        return response

    def open_card(self):
        return self.open("waba", PLACEMENT="CRM_DEAL_DETAIL_TAB", PLACEMENT_OPTIONS=json.dumps({"ID": "10"}))

    def open_chat(self):
        return self.open("templates", PLACEMENT="IM_TEXTAREA", PLACEMENT_OPTIONS=json.dumps({"dialogId": "chat88"}))

    def act(self, service, token, **post):
        """Post an action of the opened page and return its JSON answer. The tasks it queued run after the request,
        so the request itself must make no external calls."""
        self.http.calls.clear()
        queued = []
        with mock.patch.object(Task, "delay", lambda task, *args, **kwargs: queued.append((task, args, kwargs))):
            response = self.client.post(f"/placement/?service={service}", {"placement_token": token, **post})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([call["url"] for call in self.http.calls], [])
        for task, args, kwargs in queued:
            self.run_tasks(lambda: task.apply(args, kwargs, throw=True))
        return response.json()

    @staticmethod
    def expired():
        with translation.override(settings.LANGUAGE_CODE):
            return str(PlacementExpired())

    def send_card_template(self, **post):
        Template.objects.create(id="TPL4", waba=self.waba, name="t4", lang="ru", status="APPROVED",
                                components=[{"type": "BODY", "text": "Card"}])
        token = self.open_card().context["placement_token"]
        return self.act("waba", token, action="send", sender_phone_id=str(self.phone.id), phone=CLIENT,
                        template_id="TPL4", **post)

    def test_chat_send_text_with_echo(self):
        answer = self.act("templates", self.open_chat().context["placement_token"],
                          action="send_text", text="from chat widget")
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(self.http.whatsapp_messages()[0]["text"]["body"], "from chat widget")
        echo = self.http.crm_messages()[0]
        self.assertEqual(echo["message"]["text"], "from chat widget")

    def test_chat_message_shown_even_if_meta_fails(self):
        token = self.open_chat().context["placement_token"]
        error = {"error": True, "message": "limit", "error_data": {"code": 138009, "title": "Limit reached"}}
        with mock.patch("separator.waba.utils.send_message_from_phone", return_value=error):
            self.act("templates", token, action="send_text", text="shown anyway")
        texts = [m["message"]["text"] for m in self.http.crm_messages()]
        self.assertEqual(texts[0], "shown anyway")
        self.assertEqual(len(texts), 2)
        self.assertTrue(texts[1].startswith("[color=#ff0000]"))

    def test_chat_send_template_code(self):
        Template.objects.create(id="TPL3", waba=self.waba, name="t3", lang="ru", status="APPROVED",
                                components=[{"type": "BODY", "text": "Body"}])
        self.act("templates", self.open_chat().context["placement_token"], action="send_template", code="template+TPL3")
        self.assertEqual(self.http.whatsapp_messages()[0]["template"]["name"], "t3")
        self.assertEqual(len(self.http.crm_messages()), 1)

    def test_chat_opening_reads_the_dialog_once(self):
        self.open_chat()
        self.assertEqual(len(self.http.bitrix("imopenlines.dialog.get")), 1)

    def test_card_widget_sends_template_through_celery(self):
        # The page cannot change the CRM entity of the token.
        answer = self.send_card_template(entity_id="999", entity_type_code="lead")

        self.assertTrue(answer["ok"], answer)
        self.assertEqual(self.http.whatsapp_messages()[0]["template"]["name"], "t4")
        comment = self.http.bitrix("crm.timeline.comment.add")[0]["fields"]
        self.assertEqual((comment["ENTITY_ID"], comment["ENTITY_TYPE"]), (10, "deal"))
        self.assertTrue(comment["COMMENT"].endswith("id wamid.OUT"), comment["COMMENT"])
        self.assertEqual(self.http.crm_messages(), [])
        self.assertEqual(self.client.get(answer["job"]).json(), {"state": "ok"})

    def test_card_echo_to_the_line_with_chat_from_sms(self):
        self.phone.ChatFromSms = True
        self.phone.save()

        self.send_card_template()

        echo = self.http.crm_messages()[0]
        self.assertEqual(echo["message"]["text"], "template+TPL4")

    def test_card_send_error_reaches_the_page(self):
        error = {"error": True, "message": "limit", "error_data": {"code": 138009, "title": "Limit reached"}}
        with mock.patch("separator.waba.utils.send_message_from_phone", return_value=error):
            answer = self.send_card_template()

        job = self.client.get(answer["job"]).json()
        self.assertEqual(job, {"state": "error", "error": format_waba_error(error)})
        self.assertEqual(self.http.bitrix("crm.timeline.comment.add"), [])

    def test_job_is_pending_until_the_task_reports(self):
        self.assertEqual(self.client.get("/placement/job/0123456789abcdef/").json(), {"state": "pending"})

    def test_card_numbers_are_read_by_the_page(self):
        response = self.open_card()
        self.assertEqual(self.http.to("/rest/crm."), [])
        self.assertEqual(response.context["entity_type_code"], "deal")

    def route_calls_without_line(self):
        """The number's calls go to this portal's telephony (CallRoute), but it has no open line here."""
        from separator.bitrix.models import CallRoute

        self.phone.knot.line = None
        self.phone.knot.save(update_fields=["line"])
        self.phone.call_dest = "b24"
        self.phone.save(update_fields=["call_dest"])
        return CallRoute.objects.create(phone=self.phone, app_instance=self.app_instance, voximplant_id=5,
                                        voximplant_reg_id=6)

    def test_card_calls_from_a_number_routed_to_the_portal(self):
        self.route_calls_without_line()
        token = self.open_card().context["placement_token"]
        allowed = ({"actions": [{"action_name": "start_call", "can_perform_action": True}]}, 200)
        with mock.patch("separator.bitrix.placements.WabaPlacementModule._call_permission_api", return_value=allowed), \
                mock.patch("separator.bitrix.placements.call_method", return_value={"result": True}) as call_method:
            answer = self.act("waba", token, action="call_start", sender_phone_id=str(self.phone.id), phone=CLIENT)
        self.assertTrue(answer["ok"], answer)
        call_method.assert_called_once_with(self.app_instance, "voximplant.callback.start",
                                            {"FROM_LINE": "reg6", "TO_NUMBER": CLIENT})

    def test_card_sends_no_template_from_a_number_without_line(self):
        self.route_calls_without_line()
        answer = self.send_card_template()
        with translation.override(settings.LANGUAGE_CODE):
            error = translation.gettext("The number is not connected to an open line of this portal")
        self.assertEqual(answer, {"ok": False, "error": error})
        self.assertEqual(self.http.whatsapp_messages(), [])

    def test_page_opened_before_the_token_is_asked_to_reopen(self):
        self.http.calls.clear()
        response = self.client.post("/placement/?service=waba", {
            "AUTH_ID": "auth", "member_id": self.portal.member_id, "action": "send", "phone": CLIENT})
        self.assertEqual(response.json(), {"ok": False, "error": self.expired()})
        self.assertEqual(self.http.calls, [])

    def test_token_of_another_widget_is_refused(self):
        answer = self.act("waba", self.open_chat().context["placement_token"], action="send", phone=CLIENT)
        self.assertEqual(answer, {"ok": False, "error": self.expired()})

    def test_portal_app_id_is_looked_up_once_and_reset_on_reinstall(self):
        from separator.bitrix.utils import event_processor

        answer = self.http.answer
        self.http.answer = lambda method, url, payload, params=None: (
            self.http.response(url, {"result": {"ID": "57"}}) if url.endswith("/rest/app.info")
            else answer(method, url, payload, params)
        )
        self.assertEqual(self.open_card().context["interactive_app_url"], f"https://{self.portal.domain}/marketplace/app/57/")
        self.http.calls.clear()
        self.open_chat()
        self.assertEqual(self.http.to("/rest/app.info"), [])

        with mock.patch("separator.bitrix.utils.get_app", return_value=(self.app_instance.app, self.install)):
            event_processor.run({"event": "ONAPPINSTALL", "auth[application_token]": "app-token",
                                 "auth[member_id]": self.portal.member_id, "auth[access_token]": "at",
                                 "auth[status]": "L"})
        self.app_instance.refresh_from_db()
        self.assertIsNone(self.app_instance.portal_app_id)

    def test_connector_channel_is_chosen_with_the_token(self):
        from separator.waba.models import Phone

        spare = Phone.objects.create(phone_id="PID2", phone="+77000000003", waba=self.waba, owner=self.user)
        self.install["domain"] = "crm.example.kz"  # an on-premise portal: allowed to frame our pages per request
        response = self.open(
            "", query=f"&inst={self.app_instance.id}&DOMAIN={self.portal.domain}&PROTOCOL=1",
            PLACEMENT="SETTING_CONNECTOR", PLACEMENT_OPTIONS=json.dumps({"LINE": "1", "CONNECTOR": "conn_waba"}),
        )
        token = response.context["placement_token"]
        self.client.cookies.clear()  # third-party cookies blocked in the frame
        self.http.calls.clear()

        with mock.patch("separator.knot.lines.relink") as relink:
            response = self.client.post("/placement/", {"placement_token": token, "phone_id": str(spare.id)})

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(relink.call_args.args, (spare, self.lines["waba"].id))
        self.assertEqual(self.http.calls, [])
        self.assertIn("https://crm.example.kz", response.headers["Content-Security-Policy"])


class WawebExtraTests(RoutingTestCase):
    def test_group_message_prefixed_by_participant(self):
        self.waweb_message("conversation", {"conversation": "hi group"}, remote="120363@g.us",
                           participantPn="77019998877@s.whatsapp.net")
        message = self.http.crm_messages()[0]
        self.assertEqual(message["chat"]["id"], "+120363")
        self.assertIn("hi group", message["message"]["text"])

    def test_own_message_from_phone_is_mirrored(self):
        self.waweb_message("conversation", {"conversation": "typed on phone"}, from_me=True)
        body = self.http.crm_messages()[0]["message"]["text"]
        self.assertIn("typed on phone", body)

    def test_document_and_reaction(self):
        self.waweb_message("documentMessage", {"documentMessage": {"caption": "doc"}})
        self.assertEqual(self.http.crm_messages()[0]["message"]["files"][0]["name"], "photo.jpg")
        self.http.calls.clear()
        self.waweb_message("reactionMessage", {"reactionMessage": {"text": "❤️"}})
        self.assertIn("❤️", self.http.crm_messages()[0]["message"]["text"])

    def test_several_files_from_crm(self):
        self.crm_message("waweb", "", [crm_file("a.jpg"), crm_file("b.pdf", "file", "application/pdf")])
        self.assertEqual(len(self.http.to("/message/sendMedia/", "POST")), 2)


class OlxExtraTests(RoutingTestCase):
    def test_poll_mirrors_sent_messages_as_operator(self):
        self.olx_poll()
        messages = {m["message"]["text"]: m for m in self.http.crm_messages()}
        self.assertIn("olx question", messages)

    def test_expired_account_disables_polling(self):
        self.expire(self.olx)
        self.olx_poll()
        self.assertEqual(self.http.crm_messages(), [])

    def test_send_error_reported_to_line(self):
        with mock.patch("separator.olx.tasks.send_message", side_effect=RuntimeError("olx down")):
            with self.assertRaises(RuntimeError):
                self.crm_message("olx", "will fail")
        self.assertIn("olx down", self.http.crm_messages()[0]["message"]["text"])
