"""The hitchhiker tariff: an unpaid WABA knot carries signed text while the owner's site has a signature."""

from datetime import timedelta
from unittest import mock

from django.contrib.sites.models import Site
from django.test import TestCase
from django.utils import timezone

from separator.knot.models import HITCHHIKER_CODE, Knot
from separator.users.models import Message, User
from separator.waba.models import Error, Phone, Template, TemplateBroadcast, TemplateBroadcastRecipient
from separator.waweb.models import Session

from .testing import CLIENT, RoutingTestCase, crm_file, media, text

SIGNATURE = "free integration gulin.kz"


def sign(site, body=SIGNATURE):
    message = Message.objects.create(code=HITCHHIKER_CODE, message=body)
    message.sites.add(site)
    return message


class HitchhikerRuleTests(TestCase):
    def setUp(self):
        self.site = Site.objects.create(domain="free.example", name="free")
        self.user = User.objects.create(email="owner@example.com", site=self.site)
        self.knot = Phone.objects.create(phone_id="p1", owner=self.user).knot
        sign(self.site)

    def unpaid(self, knot):
        Knot.objects.filter(pk=knot.pk).update(date_end=timezone.now() - timedelta(days=1))
        return Knot.objects.get(pk=knot.pk)

    def assert_rule(self, knot, signature, blocked):
        self.assertEqual((knot.hitchhiker_text(), knot.is_blocked()), (signature, blocked))

    def test_unpaid_knot_is_signed(self):
        self.assert_rule(self.unpaid(self.knot), SIGNATURE, False)

    def test_paid_knot_is_not_signed(self):
        self.assert_rule(self.knot, "", False)
        self.knot.date_end = timezone.now() + timedelta(days=1)
        self.assert_rule(self.knot, "", False)

    def test_other_site_or_empty_text_blocks(self):
        knot = self.unpaid(self.knot)
        Message.objects.update(message="  ")
        self.assert_rule(knot, "", True)
        Message.objects.all().delete()
        sign(Site.objects.create(domain="other.example", name="other"))
        self.assert_rule(knot, "", True)

    def test_owner_without_site_and_no_owner_block(self):
        User.objects.filter(pk=self.user.pk).update(site=None)
        self.assert_rule(self.unpaid(self.knot), "", True)
        self.assert_rule(self.unpaid(Phone.objects.create(phone_id="p2").knot), "", True)

    def test_other_channels_block(self):
        self.assert_rule(self.unpaid(Session.objects.create(owner=self.user).knot), "", True)


class HitchhikerCase(RoutingTestCase):
    def setUp(self):
        super().setUp()
        self.user.site = Site.objects.get(pk=1)
        self.user.save(update_fields=["site"])
        sign(self.user.site)
        self.expire(self.phone)

    def crm_texts(self):
        return [message["message"].get("text") for message in self.http.crm_messages()]

    def sent_texts(self):
        return [message["text"]["body"] for message in self.http.whatsapp_messages()]


class HitchhikerCrmToWabaTests(HitchhikerCase):
    def test_text_is_signed(self):
        self.crm_message("waba", "[b]Operator:[/b] [br]Hello")
        self.assertEqual(self.sent_texts(), [f"Operator: \nHello\n\n{SIGNATURE}"])
        self.assertEqual(self.crm_texts(), [])
        self.assertEqual(len(self.http.bitrix("imconnector.send.status.delivery")), 1)

    def test_paid_text_is_not_signed(self):
        Knot.objects.filter(waba_phone=self.phone).update(date_end=timezone.now() + timedelta(days=1))
        self.crm_message("waba", "Hello")
        self.assertEqual(self.sent_texts(), ["Hello"])

    def test_sms_provider_is_signed(self):
        self.crm_sms("sms text")
        self.assertEqual(self.sent_texts(), [f"sms text\n\n{SIGNATURE}"])

    def test_widget_text_is_signed_once_and_echoed_as_written(self):
        from separator.waba.tasks import send_phone_message

        message = {"messaging_product": "whatsapp", "to": CLIENT, **text("from widget")}
        for _ in range(2):
            send_phone_message.run(self.phone.pk, message, crm_echo={"client": CLIENT, "text": "from widget"})
        self.assertEqual(self.sent_texts(), [f"from widget\n\n{SIGNATURE}"] * 2)
        self.assertEqual(self.crm_texts(), ["from widget"] * 2)

    def test_file_is_not_sent(self):
        # The second file is over WhatsApp's limit: with a paid knot it goes as a text with a link.
        for raw in ("", "[b]Operator:[/b] [br]"):
            for file in (crm_file("a.jpg"), {**crm_file("big.zip", "file", "application/zip"), "size": str(200 * 1024 ** 2)}):
                with self.subTest(raw=raw, file=file["name"]):
                    self.http.calls.clear()
                    self.crm_message("waba", raw, [file])
                    self.assertEqual(self.http.whatsapp_messages(), [])
                    self.assertEqual(self.http.media_uploads(), [])
                    self.assertEqual(len(self.crm_texts()), 1)
                    self.assertIn("files are not sent", self.crm_texts()[0])
                    self.assertEqual(self.http.bitrix("imconnector.send.status.delivery"), [])

    def test_text_of_a_file_is_sent(self):
        self.crm_message("waba", "[b]Operator:[/b] [br]the offer", [crm_file("a.jpg"), crm_file("b.jpg")])
        self.assertEqual(self.sent_texts(), [f"Operator: \nthe offer\n\n{SIGNATURE}"])
        self.assertEqual(len(self.crm_texts()), 1)
        self.assertIn("files are not sent", self.crm_texts()[0])

    def test_file_notice_reaches_a_number_that_skips_errors(self):
        Phone.objects.filter(pk=self.phone.pk).update(skip_errors=True)
        self.crm_message("waba", "", [crm_file("a.jpg")])
        self.assertEqual(len(self.crm_texts()), 1)

    def test_template_is_not_sent(self):
        Template.objects.create(id="TPL1", waba=self.waba, name="hello", lang="ru", status="APPROVED",
                                components=[{"type": "BODY", "text": "Hi"}])
        self.crm_message("waba", "template+TPL1+")
        self.assertEqual(self.http.whatsapp_messages(), [])
        self.assertIn("tariff expired", self.crm_texts()[0])

    def test_no_fallback_to_the_default_template(self):
        Template.objects.create(id="TPL1", waba=self.waba, name="hello", lang="ru", status="APPROVED", default=True,
                                components=[{"type": "BODY", "text": "{{1}}"}])
        Error.objects.update_or_create(code=131047, defaults={"message": "window", "fallback": True})
        with mock.patch("separator.waba.utils.redis_client") as redis, \
                mock.patch("separator.waba.tasks.send_default_template.delay") as fallback:
            redis.get.return_value = b"saved text"
            self.waba_status("failed", errors=[{"code": 131047, "title": "Re-engagement message"}])
            fallback.assert_not_called()
            self.assertEqual(len(self.crm_texts()), 1)

            # The same failure of a paid number goes to the template.
            Knot.objects.filter(waba_phone=self.phone).update(date_end=None)
            self.waba_status("failed", errors=[{"code": 131047, "title": "Re-engagement message"}])
            fallback.assert_called_once()


class HitchhikerWabaToCrmTests(HitchhikerCase):
    def assert_no_files(self):
        self.assertTrue(all(not message["message"].get("files") for message in self.http.crm_messages()))
        self.assertEqual(self.http.to("lookaside"), [])

    def test_text_is_delivered_unsigned(self):
        self.waba_message(text("hello"))
        self.assertEqual(self.crm_texts(), ["hello"])

    def test_text_like_messages_are_delivered(self):
        cases = [
            ({"type": "location", "location": {"latitude": 43.2, "longitude": 76.9, "name": "Office"}}, "Name: Office"),
            ({"type": "interactive", "interactive": {"type": "button_reply",
                                                     "button_reply": {"id": "b1", "title": "Confirm"}}}, "Confirm"),
            ({"type": "contacts", "contacts": [{"name": {"formatted_name": "Jane"}}]}, "Jane"),
        ]
        for message, expected in cases:
            with self.subTest(message["type"]):
                self.http.calls.clear()
                self.waba_message(message)
                self.assertIn(expected, self.crm_texts()[0])

    def test_files_are_left_out(self):
        cases = [
            (media("image", "image/jpeg", caption="photo"), ["photo\n", "MEDIA_image.jpg", "file not delivered"]),
            (media("audio", "audio/ogg", voice=True), ["WhatsApp audio", "file not delivered"]),
            (media("document", "application/pdf", filename="contract.pdf"), ["contract.pdf", "file not delivered"]),
            ({"type": "edit", "edit": {"message": media("image", "image/jpeg", caption="new")}},
             ["📝: new\n", "file not delivered"]),
        ]
        for proxy in (False, True):
            Phone.objects.filter(pk=self.phone.pk).update(file_proxy=proxy)
            for message, expected in cases:
                with self.subTest(message["type"], proxy=proxy):
                    self.http.calls.clear()
                    self.waba_message(message)
                    self.assertEqual(len(self.crm_texts()), 1)
                    for part in expected:
                        self.assertIn(part, self.crm_texts()[0])
                    self.assert_no_files()

    def test_form_answer_goes_without_its_file(self):
        self.waba_message({"type": "interactive", "interactive": {
            "type": "nfm_reply", "nfm_reply": {"name": "flow", "body": "Sent", "response_json": '{"city": "Almaty"}'}}})
        self.assertIn("Almaty", self.crm_texts()[0])
        self.assert_no_files()

    def test_business_app_echo(self):
        def echo(message):
            self.waba_event({"message_echoes": [{"from": "77000000001", "to": CLIENT, "id": "wamid.E1",
                                                 "timestamp": "1700000000", **message}]}, field="smb_message_echoes")

        echo(text("sent from phone"))
        echo(media("image", "image/jpeg", caption="photo"))
        self.assertEqual(self.crm_texts()[0], "sent from phone")
        self.assertIn("photo\n", self.crm_texts()[1])
        self.assertIn("file not delivered", self.crm_texts()[1])
        self.assert_no_files()

    def test_handover_and_preferences_are_delivered(self):
        self.waba_event({"recipient": {"phone_number_id": "PID1"}, "sender": {"phone_number": CLIENT},
                         "type": "pass_thread_control", "pass_thread_control": {}}, field="messaging_handovers")
        self.waba_event({"user_preferences": [{"wa_id": CLIENT, "category": "marketing_messages",
                                               "value": "stop", "timestamp": 1700000000}]}, field="user_preferences")
        self.assertIn("pass_thread_control", self.crm_texts()[0])
        self.assertIn("marketing_messages: stop", self.crm_texts()[1])

    def test_failure_of_a_message_is_reported_but_not_of_a_free_broadcast(self):
        failed = {"errors": [{"code": 131026, "title": "Message undeliverable"}]}
        broadcast = TemplateBroadcast.objects.create(phone=self.phone, owner=self.user, name="b", free=True)
        recipient = TemplateBroadcastRecipient.objects.create(broadcast=broadcast, recipient_phone=CLIENT,
                                                              wamid="wamid.OUT", status="sent")
        self.waba_status("failed", **failed)
        self.assertEqual(self.crm_texts(), [])

        recipient.delete()
        self.waba_status("failed", **failed)
        self.assertEqual(len(self.crm_texts()), 1)
