from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from separator.knot import crm as knot_crm
from separator.telegram.models import Bot, BusinessConnection, Chat
from separator.telegram.tasks import handle_deleted
from separator.twenty.models import TwentyAccount
from separator.twenty.target import TwentyTarget
from separator.users.models import Message
from separator.waba.models import Phone, Template, Waba

RECEIVER = "https://crm.example.com/webhooks/server/registration/resolver"
WORKSPACE = "c61860d5-9378-4ac8-ae5e-5621da986ba8"
BODY = [{"type": "BODY", "text": "Hi {{name}}",
         "example": {"body_text_named_params": [{"param_name": "name", "example": "Jane"}]}}]


class TwentyApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="owner@example.com", password="test-password")
        self.account = TwentyAccount.objects.create(owner=self.user, workspace_id=WORKSPACE, ingest_url=RECEIVER)
        self.token = self.account.issue_token()
        self.account.save()
        self.waba = Waba.objects.create(waba_id="twenty-waba", access_token="t", owner=self.user)
        self.phone = Phone.objects.create(phone_id="twenty-api", phone="+77000000001", owner=self.user, waba=self.waba)
        self.knot = self.phone.knot
        self.knot.twenty_account = self.account
        self.knot.save(update_fields=["twenty_account"])
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")

    def post(self, path, data):
        return self.client.post(path, data, format="json")

    def test_status_reports_activity_and_expired_channels(self):
        self.knot.date_end = timezone.now() - timedelta(days=1)
        self.knot.save(update_fields=["date_end"])
        response = self.post("/api/twenty/connect/status/", {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"active": True, "knots": 1, "expired": [self.knot.label]})

        self.account.active = False
        self.account.save(update_fields=["active"])
        self.assertFalse(self.post("/api/twenty/connect/status/", {}).json()["active"])

    def test_status_refuses_unknown_token(self):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(self.post("/api/twenty/connect/status/", {}).status_code, 401)

    def test_read_sends_waba_read_receipt(self):
        with patch("separator.waba.utils.read_status.delay") as delay:
            response = self.post("/api/twenty/read/", {"knot": self.knot.pk, "thread": "77009998877",
                                                       "message_id": "wamid.in"})
        self.assertEqual(response.json(), {"read": True})
        delay.assert_called_once_with(self.waba.pk, "twenty-api", "wamid.in")

    def test_read_skips_expired_channel(self):
        self.knot.date_end = timezone.now() - timedelta(days=1)
        self.knot.save(update_fields=["date_end"])
        with patch("separator.waba.utils.read_status.delay") as delay:
            response = self.post("/api/twenty/read/", {"knot": self.knot.pk, "thread": "77009998877",
                                                       "message_id": "wamid.in"})
        self.assertEqual(response.json(), {"read": False})
        delay.assert_not_called()

    def test_hitchhiker_channel_sends_signed_text(self):
        self.user.site = Site.objects.create(domain="free.example", name="free")
        self.user.save(update_fields=["site"])
        Message.objects.create(code="hitchhiker", message="free integration").sites.add(self.user.site)
        self.knot.date_end = timezone.now() - timedelta(days=1)
        self.knot.save(update_fields=["date_end"])
        self.assertEqual(self.post("/api/twenty/connect/status/", {}).json()["expired"], [])

        message = {"knot": self.knot.pk, "thread": "77009998877", "text": "Hello", "idempotency_key": "h1"}
        with patch("separator.waba.utils.call_api", return_value={"messages": [{"id": "wamid.out"}]}) as call_api:
            self.assertEqual(self.post("/api/twenty/send/", message).json()["external_id"], "wamid.out")
            self.assertEqual(call_api.call_args.kwargs["payload"]["text"], {"body": "Hello\n\nfree integration", "preview_url": False})

            call_api.reset_mock()
            with patch("separator.twenty.target.push_messages.delay"):
                response = self.post("/api/twenty/send/", {
                    **message, "text": "", "idempotency_key": "h2",
                    "files": [{"link": "https://crm.example.com/file/a.jpg", "name": "a.jpg", "mime": "image/jpeg"}],
                })
            call_api.assert_not_called()
        self.assertEqual(response.status_code, 422)
        self.assertIn("files are not sent", response.json()["error"])

    def test_read_refuses_knot_of_another_connection(self):
        other = Phone.objects.create(phone_id="twenty-other", phone="+77000000002", owner=self.user).knot
        response = self.post("/api/twenty/read/", {"knot": other.pk, "thread": "77009998877"})
        self.assertEqual(response.status_code, 403)

    def test_templates_lists_approved_templates_with_params(self):
        Template.objects.create(id="t1", waba=self.waba, name="hello", lang="en", status="APPROVED", components=BODY)
        Template.objects.create(id="t2", waba=self.waba, name="draft", lang="en", status="PENDING")
        response = self.post("/api/twenty/templates/", {"knot": self.knot.pk})
        self.assertEqual(response.json()["templates"], [
            {"id": "t1", "name": "hello", "lang": "en", "category": "MARKETING", "params": ["name"]},
        ])

    def test_send_template_builds_shortcode_of_own_template(self):
        Template.objects.create(id="t1", waba=self.waba, name="hello", lang="en", status="APPROVED", components=BODY)
        with patch("separator.twenty.views.knot_channels.send_from_crm",
                   return_value={"messages": [{"id": "wamid.out"}]}) as send:
            response = self.post("/api/twenty/send/", {
                "knot": self.knot.pk, "thread": "77009998877", "idempotency_key": "k1",
                "template": {"name": "hello", "params": {"name": "Jane"}},
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["external_id"], "wamid.out")
        self.assertEqual(send.call_args.args[3]["shortcode_text"], "template+t1+name:Jane")

    def test_send_refuses_unknown_and_foreign_templates(self):
        foreign_waba = Waba.objects.create(waba_id="twenty-foreign", access_token="t")
        Template.objects.create(id="t9", waba=foreign_waba, name="hello", lang="en", status="APPROVED")
        with patch("separator.twenty.views.knot_channels.send_from_crm") as send:
            unknown = self.post("/api/twenty/send/", {"knot": self.knot.pk, "thread": "77009998877",
                                                      "idempotency_key": "k2", "template": {"name": "hello"}})
            foreign = self.post("/api/twenty/send/", {"knot": self.knot.pk, "thread": "77009998877",
                                                      "idempotency_key": "k3", "text": "template+t9+"})
        self.assertEqual(unknown.status_code, 422)
        self.assertEqual(foreign.status_code, 403)
        send.assert_not_called()


class TwentyTargetEventTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(email="owner@example.com", password="test-password")
        self.account = TwentyAccount.objects.create(owner=user, workspace_id=WORKSPACE, ingest_url=RECEIVER)
        self.knot = Phone.objects.create(phone_id="twenty-events", phone="+77000000001", owner=user).knot
        self.knot.twenty_account = self.account
        self.knot.save(update_fields=["twenty_account"])
        self.target = TwentyTarget(self.knot, self.account)

    def queued(self, call):
        with patch("separator.twenty.target.push_messages.delay", return_value=Mock(id="task")) as delay:
            call()
        return delay.call_args.args[1]

    def test_read_status_is_pushed_as_event(self):
        payload = self.queued(lambda: knot_crm.message_read(self.target, "77009998877", "wamid.out"))
        self.assertEqual(payload["messages"], [])
        self.assertEqual(payload["handle"], "+77000000001")
        event = payload["events"][0]
        self.assertEqual((event["type"], event["thread"], event["external_id"]), ("read", "77009998877", "wamid.out"))

    def test_deleted_messages_are_pushed_as_event(self):
        payload = self.queued(lambda: self.assertTrue(knot_crm.messages_deleted(self.target, "1", ["a", "b"])))
        self.assertEqual(payload["events"][0]["external_ids"], ["a", "b"])

    def test_crm_without_read_tracking_ignores_events(self):
        crm = Mock(spec=["send_message"])
        knot_crm.message_read(crm, "1", "m")
        self.assertFalse(knot_crm.messages_deleted(crm, "1", ["m"]))


class TelegramDeletedTests(TestCase):
    def test_deleted_business_messages_go_to_twenty_instead_of_a_notice(self):
        user = get_user_model().objects.create_user(email="owner@example.com", password="test-password")
        account = TwentyAccount.objects.create(owner=user, workspace_id=WORKSPACE, ingest_url=RECEIVER)
        bot = Bot.objects.create(owner=user, token="1:t", bot_id=1, username="sep_bot")
        bot.knot.twenty_account = account
        bot.knot.save(update_fields=["twenty_account"])
        connection = BusinessConnection.objects.create(bot=bot, connection_id="bc1", tg_user_id=77, user_chat_id=77, is_enabled=True)
        chat = Chat.objects.create(bot=bot, business_connection=connection, tg_chat_id=555)
        with patch("separator.twenty.target.push_messages.delay", return_value=Mock(id="task")) as delay:
            result = handle_deleted(bot, {"business_connection_id": "bc1", "chat": {"id": 555},
                                          "message_ids": [10, 11]})
        self.assertEqual(result, "deleted in CRM")
        payload = delay.call_args.args[1]
        self.assertEqual(payload["messages"], [])
        self.assertEqual(payload["events"][0]["external_ids"], [f"tg:{chat.pk}:10", f"tg:{chat.pk}:11"])
