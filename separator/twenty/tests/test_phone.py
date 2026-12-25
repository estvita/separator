from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from separator.twenty import phone as twenty_phone
from separator.twenty.models import TwentyAccount, TwentyCallRoute
from separator.waba import softphone
from separator.waba.models import Phone, Waba, WebCall

RECEIVER = "https://crm.example.com/webhooks/server/registration/resolver"
WORKSPACE = "c61860d5-9378-4ac8-ae5e-5621da986ba8"
MEMBER = "0b4c6a52-5f0a-4c62-9f43-1a1d1f0d5e11"


class TwentyPhoneTests(TestCase):
    def setUp(self):
        User = get_user_model()
        site = Site.objects.create(domain="dev.example.com", name="dev")
        self.user = User.objects.create_user(email="owner@example.com", password="test-password", site=site)
        self.account = TwentyAccount.objects.create(
            owner=self.user, workspace_id=WORKSPACE, ingest_url=RECEIVER, instance_url="https://crm.example.com",
            member_name="Ann",
        )
        self.token = self.account.issue_token()
        self.account.save()
        self.colleague = TwentyAccount.objects.create(
            owner=User.objects.create_user(email="bob@example.com", password="x"), workspace_id=WORKSPACE,
            ingest_url=RECEIVER, instance_url="https://crm.example.com", member_name="Bob",
        )
        waba = Waba.objects.create(waba_id="twenty-waba", access_token="t", owner=self.user)
        self.phone = Phone.objects.create(
            phone_id="twenty-call", phone="+77000000001", owner=self.user, waba=waba, call_dest="twenty",
        )
        self.route = TwentyCallRoute.objects.create(phone=self.phone, account=self.account)
        self.push = mock.patch("separator.twenty.phone.push_messages.delay").start()
        self.addCleanup(mock.patch.stopall)

    def test_every_member_of_the_workspace_is_an_operator(self):
        operator = softphone.resolve(f"twenty:{self.colleague.pk}")
        self.assertEqual(operator.phone_ids, {self.phone.pk})
        self.assertEqual(operator.name, "Bob")
        self.assertEqual(operator.frame_origins, ["https://crm.example.com", "https://*.crm.example.com"])

    def test_cloud_workspaces_may_frame_the_softphone(self):
        TwentyAccount.objects.filter(pk=self.colleague.pk).update(instance_url="https://api.twenty.com")
        operator = softphone.resolve(f"twenty:{self.colleague.pk}")
        self.assertIn("https://*.twenty.com", operator.frame_origins)

    def test_inactive_connection_or_other_workspace_serves_nothing(self):
        TwentyAccount.objects.filter(pk=self.colleague.pk).update(active=False)
        self.assertIsNone(softphone.resolve(f"twenty:{self.colleague.pk}"))
        other = TwentyAccount.objects.create(
            owner=self.user, workspace_id="11111111-1111-1111-1111-111111111111", ingest_url=RECEIVER,
            instance_url="https://crm.example.com",
        )
        self.assertEqual(softphone.resolve(f"twenty:{other.pk}").phone_ids, set())

    def test_ticket_api_gives_a_softphone_link_and_keeps_the_member(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")
        response = client.post("/api/twenty/phone/ticket/", {"member_id": MEMBER}, format="json")
        self.assertEqual(response.status_code, 200)
        url = response.json()["url"]
        self.assertTrue(url.startswith("https://testserver/waba/phone/?t="))
        self.assertEqual(softphone.read_ticket(parse_qs(urlsplit(url).query)["t"][0]), f"twenty:{self.account.pk}")
        self.assertEqual(response.json()["lines"], 1)
        self.account.refresh_from_db()
        self.assertEqual(str(self.account.member_id), MEMBER)

    def test_ticket_api_refuses_a_bad_token(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(client.post("/api/twenty/phone/ticket/", {}, format="json").status_code, 401)

    def test_dial_api_asks_the_members_open_softphone_to_call(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")
        with mock.patch("separator.waba.softphone.is_online", return_value=True), \
                mock.patch("separator.waba.softphone.push_operator") as push:
            response = client.post("/api/twenty/phone/dial/", {"to": "+7 701 111-22-33"}, format="json")
        self.assertEqual(response.json(), {"status": "sent"})
        key, event = push.call_args.args
        self.assertEqual((key, event["type"], event["to"]), (f"twenty:{self.account.pk}", "dial_request", "77011112233"))

    def test_dial_api_reports_a_closed_softphone_and_refuses_bad_input(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")
        with mock.patch("separator.waba.softphone.is_online", return_value=False), \
                mock.patch("separator.waba.softphone.push_operator") as push:
            self.assertEqual(client.post("/api/twenty/phone/dial/", {"to": "77011112233"}, format="json").json(),
                             {"status": "offline"})
            self.assertEqual(client.post("/api/twenty/phone/dial/", {"to": "12"}, format="json").status_code, 400)
        push.assert_not_called()
        client.credentials(HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(client.post("/api/twenty/phone/dial/", {"to": "77011112233"}, format="json").status_code, 401)

    def test_ringing_call_is_pushed_to_the_workspace(self):
        call = WebCall.objects.create(phone=self.phone, client="77009998877", client_name="Alice")
        twenty_phone.notify_ringing(WebCall, call)
        account_id, payload = self.push.call_args.args
        self.assertEqual(account_id, self.account.pk)
        self.assertEqual(payload["messages"], [])
        self.assertEqual(payload["handle"], "+77000000001")
        item = payload["calls"][0]
        self.assertEqual((item["type"], item["status"], item["direction"]), ("ringing", "RINGING", "INBOUND"))
        self.assertEqual((item["client"], item["client_name"]), ("+77009998877", "Alice"))

    def test_ended_call_carries_the_operator_and_the_recording(self):
        TwentyAccount.objects.filter(pk=self.colleague.pk).update(member_id=MEMBER)
        call = WebCall.objects.create(
            phone=self.phone, client="77009998877", status=WebCall.Status.COMPLETED, duration=42,
            operator=f"twenty:{self.colleague.pk}", operator_name="Bob",
        )
        softphone.save_recording(call, b"audio")
        twenty_phone.log_call(WebCall, call)
        item = self.push.call_args.args[1]["calls"][0]
        self.assertEqual((item["type"], item["status"], item["duration"]), ("ended", "ANSWERED", 42))
        self.assertEqual(item["operator"], {"name": "Bob", "member_id": MEMBER})
        self.assertTrue(item["recording"].startswith("https://dev.example.com/waba/phone/api/recording/?t="))

    def test_number_without_a_route_pushes_nothing(self):
        self.route.delete()
        twenty_phone.notify_ringing(WebCall, WebCall.objects.create(phone=self.phone, client="1"))
        self.push.assert_not_called()

    def save_calls(self, user, account_id):
        self.client.force_login(user)
        with mock.patch("separator.waba.tasks.call_management"):
            return self.client.post(reverse("phone-details", args=[self.phone.phone_id]), {
                "action": "update_calling", "call_dest": "twenty", "crm_account_twenty": account_id,
            })

    def test_owner_chooses_the_workspace_of_the_number(self):
        self.route.delete()
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="disabled")
        self.save_calls(self.user, str(self.account.pk))
        self.assertEqual(TwentyCallRoute.objects.get(phone=self.phone).account, self.account)
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.call_dest, "twenty")

    def test_foreign_connection_is_refused(self):
        self.save_calls(self.user, str(self.colleague.pk))
        self.assertEqual(TwentyCallRoute.objects.get(phone=self.phone).account, self.account)

    def test_number_goes_to_one_crm(self):
        softphone.disconnect_other_crms(self.phone, "twenty")
        self.assertTrue(TwentyCallRoute.objects.filter(phone=self.phone).exists())
        softphone.disconnect_other_crms(self.phone, "amo")
        self.assertFalse(TwentyCallRoute.objects.filter(phone=self.phone).exists())

    def test_twenty_serves_only_numbers_with_its_destination(self):
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="amo")
        self.assertEqual(softphone.resolve(f"twenty:{self.colleague.pk}").phone_ids, set())
