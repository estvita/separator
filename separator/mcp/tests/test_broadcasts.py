"""What the broadcast tools of the MCP server do for the client (separator/mcp/broadcasts.py)."""

import json
from datetime import timedelta
from unittest import mock

import requests
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.sites.models import Site
from django.utils import timezone
from django_celery_beat.models import ClockedSchedule, PeriodicTask

from separator.knot.models import Knot
from separator.users.models import SiteProfile, User
from separator.waba import tasks
from separator.waba.models import Phone, TemplateBroadcast, TemplateBroadcastRecipient, Waba

from ..server import TOOLS, instructions
from ..broadcasts import (
    BROADCAST_ERRORS_LIMIT, BROADCAST_INSTRUCTIONS, SKIPPED_SHOWN, STAFF_BROADCAST_INSTRUCTIONS,
)
from .testing import Agent
from .test_channels import ChannelCase


ANN, BOB = "77011234567", "77011234568"
BODY = {"type": "BODY", "text": "Hi {{1}}, {{2}} off", "example": {"body_text": [["Ann", "20%"]]}}
LINK = "https://files.example/sale.jpg"
PUBLIC, PRIVATE = "93.184.215.14", "10.0.0.98"


class BroadcastStateTests(ChannelCase):
    def broadcast(self, *statuses, **fields):
        broadcast = TemplateBroadcast.objects.create(**{
            "template": self.template(), "phone": self.phone, "owner": self.user, "name": "Sale",
            "recipients_count": len(statuses), **fields,
        })
        TemplateBroadcastRecipient.objects.bulk_create(
            TemplateBroadcastRecipient(broadcast=broadcast, recipient_phone=f"7701000{n:04d}", status=status)
            for n, status in enumerate(statuses)
        )
        return broadcast

    def test_the_state_counts_recipients_and_errors(self):
        broadcast = self.broadcast("sent", "read", "read", "failed", "failed", "failed", "failed", status="sent")
        errors = [
            # The answer to a request: Cloud API, "Error codes".
            {"error": {"message": "(#131049) Not delivered", "code": 131049, "error_data": {"details": "Meta chose not to deliver"}}},
            # An item of the status webhook.
            {"id": "wamid", "status": "failed", "errors": [
                {"code": 131049, "title": "Not delivered", "error_data": {"details": "Meta chose not to deliver"}}]},
            {"id": "wamid", "status": "failed", "errors": [{"code": 131026, "title": "Message undeliverable"}]},
            {"error": "No answer from Meta"},  # our own
        ]
        failed = broadcast.recipients.filter(status="failed").order_by("pk")
        for recipient, error in zip(failed, errors, strict=True):
            recipient.error_json = error
            recipient.save()

        (listed,) = self.ok("client_read", sections=["waba_broadcasts"])["waba_broadcasts"]
        data = self.ok("broadcast_read", broadcast_id=listed["id"])

        self.assertEqual((data["status"], data["template"], data["phone"]), ("sent", "sale", "+77000000001"))
        self.assertEqual(data["recipients"], {"failed": 4, "read": 2, "sent": 1})
        self.assertEqual(data["errors"][0], {"code": 131049, "message": "Meta chose not to deliver", "recipients": 2})
        self.assertCountEqual(data["errors"][1:], [
            {"code": 131026, "message": "Message undeliverable", "recipients": 1},
            {"code": None, "message": "No answer from Meta", "recipients": 1},
        ])

    def test_the_number_of_errors_is_limited(self):
        broadcast = self.broadcast(*["failed"] * (BROADCAST_ERRORS_LIMIT + 2))
        for recipient in broadcast.recipients.all():
            recipient.error_json = {"error": f"Error {recipient.pk}"}
            recipient.save()
        self.assertEqual(len(self.ok("broadcast_read", broadcast_id=broadcast.pk)["errors"]), BROADCAST_ERRORS_LIMIT)

    def test_cancel_stops_the_schedule_and_the_recipients(self):
        clocked = ClockedSchedule.objects.create(clocked_time=timezone.now() + timedelta(days=1))
        task = PeriodicTask.objects.create(name="waba-broadcast-1", task="x", clocked=clocked, one_off=True)
        broadcast = self.broadcast("pending", "pending", scheduled_task_id=str(task.pk))

        data = self.ok("broadcast_cancel", broadcast_id=broadcast.pk)

        self.assertEqual((data["status"], data["recipients"]), ("cancelled", {"cancelled": 2}))
        task.refresh_from_db()
        self.assertFalse(task.enabled)
        self.assertEqual(LogEntry.objects.get().get_edited_object(), broadcast)
        data = self.refused("not_pending", "broadcast_cancel", broadcast_id=broadcast.pk)
        self.assertEqual(data["status"], "cancelled")
        self.assertEqual(LogEntry.objects.count(), 1)

    def test_a_started_broadcast_goes_on(self):
        broadcast = self.broadcast("sent", "pending", status="sent")
        self.refused("not_pending", "broadcast_cancel", broadcast_id=broadcast.pk)
        self.assertEqual(broadcast.recipients.filter(status="pending").count(), 1)

    def test_a_missing_broadcast(self):
        for name in ("broadcast_read", "broadcast_cancel"):
            self.refused("broadcast_not_found", name, broadcast_id=12345)
            self.refused("invalid_arguments", name, broadcast_id=2**63)


class LaunchCase(ChannelCase):
    def setUp(self):
        super().setUp()
        site = Site.objects.create(domain="limit.example", name="limit")
        SiteProfile.objects.create(site=site, owner=self.user)
        self.user.site = site
        self.user.save()
        self.sale = self.template(components=[BODY])
        self.knot(date_end=timezone.now() + timedelta(days=30))
        patcher = mock.patch.object(tasks.send_message, "delay")
        self.delay = patcher.start()
        self.addCleanup(patcher.stop)

    def knot(self, **fields):
        Knot.objects.filter(waba_phone=self.phone).update(**fields)

    def unpaid(self, limit):
        self.knot(date_end=timezone.now() - timedelta(days=1), broadcast_limit=limit)

    def message(self, *phones, **extra):
        return {
            "phone": "+7 700 000 00 01", "template": "sale", "lang": "ru",
            "recipients": [{"phone": phone} for phone in phones or (ANN, BOB)],
            "variables": {"1": "friend", "2": "20%"}, **extra,
        }

    def launch(self, *phones, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.ok("broadcast_launch", **self.message(*phones, **extra))


class LimitBeforeTheBroadcastTests(LaunchCase):
    """The agent names the limit of every number before the user prepares anything."""

    def left(self):
        (row,) = self.ok("client_read", sections=["waba_phones"])["waba_phones"]
        return row["broadcasts_left"]

    def test_messages_left_of_a_number(self):
        self.assertIsNone(self.left(), "a paid number has no limit")
        self.unpaid(limit=0)
        self.assertIsNone(self.left(), "0 is no limit")
        self.unpaid(limit=3)
        self.assertEqual(self.left(), 3)
        self.launch()
        self.assertEqual(self.left(), 1)
        self.unpaid(limit=1)
        self.assertEqual(self.left(), 0)

    def test_the_number_is_the_one_of_the_preview(self):
        self.unpaid(limit=345)
        self.assertEqual(self.ok("broadcast_preview", **self.message())["broadcasts_left"], 345)

    def test_the_order_is_in_the_instructions(self):
        self.assertIn(BROADCAST_INSTRUCTIONS, instructions(self.user, TOOLS))
        self.assertEqual(instructions(AnonymousUser(), TOOLS), instructions(self.user, TOOLS))


class StaffTests(LaunchCase):
    """A staff user's agent works with many clients: it names the one whose account sends the broadcast."""

    def setUp(self):
        super().setUp()
        self.user.name, self.user.phone_number, self.user.phone_verified = "Owner", "+77015550001", True
        self.user.save()
        self.staff = User.objects.create(email="staff@example.com", is_staff=True)
        self.staff.user_permissions.set(Permission.objects.filter(codename="add_templatebroadcast"))
        self.agent = Agent(self.staff)

    def message(self, *phones, **extra):
        return super().message(*phones, client_phone="+77015550001", **extra)

    def test_the_client_is_named_by_email_or_phone(self):
        for client in ({"name": "Owner", "email": "owner@example.com"}, {"name": "Owner", "phone": "+77015550001"}):
            with self.subTest(client):
                self.assertEqual(self.ok("broadcast_preview", **self.message())["client"], client)
                self.assertEqual(self.launch()["client"], client)
            User.objects.filter(pk=self.user.pk).update(email=None)
        self.assertEqual(TemplateBroadcast.objects.get().owner, self.user)
        self.assertEqual(LogEntry.objects.get().user, self.staff)

    def test_only_an_agent_with_any_client_is_told_to_name_the_client(self):
        self.assertIn(STAFF_BROADCAST_INSTRUCTIONS, instructions(self.staff, TOOLS))
        self.assertNotIn(STAFF_BROADCAST_INSTRUCTIONS, instructions(self.user, TOOLS))
        self.assertNotIn(STAFF_BROADCAST_INSTRUCTIONS, instructions(User.objects.create(is_staff=True), TOOLS))

    def test_without_the_permission_the_own_account_sends_it(self):
        self.staff.user_permissions.clear()
        self.refused("invalid_arguments", "broadcast_launch", **self.message())
        self.refused("phone_not_found", "broadcast_launch", **super().message())
        Phone.objects.update(owner=self.staff)
        Waba.objects.update(owner=self.staff)
        self.assertNotIn("client", self.ok("broadcast_preview", **super().message()))


class PreviewTests(LaunchCase):
    def test_nothing_is_saved_or_sent(self):
        with self.captureOnCommitCallbacks(execute=True):
            data = self.ok("broadcast_preview", **self.message())
        self.assertEqual(data, {
            "phone": "+77000000001", "template": "sale", "category": "MARKETING", "text": "Hi friend, 20% off",
            "recipients_count": 2, "broadcasts_left": None, "skipped_count": 0, "skipped": [],
        })
        self.assertFalse(TemplateBroadcast.objects.exists() or LogEntry.objects.exists() or self.delay.called)

    def test_the_text_is_that_of_the_first_recipient(self):
        message = self.message(variables={"2": "20%"})
        message["recipients"] = [{"phone": ANN, "variables": {"1": "Ann"}}, {"phone": BOB, "variables": {"1": "Bob"}}]
        self.assertEqual(self.ok("broadcast_preview", **message)["text"], "Hi Ann, 20% off")

    def test_who_is_skipped_and_why(self):
        message = self.message(variables={"2": "20%"})
        message["recipients"] = [
            {"phone": "+7 (701) 123-45-67", "variables": {"1": "Ann"}},
            {"phone": ANN, "variables": {"1": "Ann again"}},
            {"phone": "12345", "variables": {"1": "Eve"}},
            {"phone": BOB, "variables": {"1": "  "}},
        ]
        data = self.ok("broadcast_preview", **message)
        self.assertEqual((data["recipients_count"], data["skipped_count"]), (1, 3))
        self.assertEqual(data["skipped"], [
            {"phone": ANN, "reason": "repeated phone number"},
            {"phone": "12345", "reason": "invalid phone number"},
            {"phone": BOB, "reason": "no value of 1"},
        ])
        data = self.refused("no_recipients", "broadcast_preview", **self.message(*["1"] * (SKIPPED_SHOWN + 5)))
        self.assertEqual((data["skipped_count"], len(data["skipped"])), (SKIPPED_SHOWN + 5, SKIPPED_SHOWN))

    def test_variables_that_do_not_fit_the_template(self):
        data = self.refused("invalid_variables", "broadcast_preview", **self.message(variables={"1": "x", "name": "y"}))
        self.assertEqual((data["variables"], data["missing"], data["unknown"]), (["1", "2"], ["2"], ["name"]))

    def test_a_template_that_cannot_be_sent(self):
        self.refused("template_not_found", "broadcast_preview", **self.message(lang="en"))
        self.template("T2", "paused", status="PAUSED")
        self.refused("template_not_approved", "broadcast_preview", **self.message(template="paused"))
        self.template("T3", "cards", components=[BODY, {"type": "CAROUSEL", "cards": []}])
        self.template("T4", "coupon", components=[BODY, {"type": "BUTTONS", "buttons": [{"type": "COPY_CODE"}]}])
        for name in ("cards", "coupon"):
            self.refused("unsupported_template", "broadcast_preview", **self.message(template=name))

    def test_over_the_limit(self):
        self.unpaid(limit=1)
        for name in ("broadcast_preview", "broadcast_launch"):
            data = self.refused("limit_exceeded", name, **self.message())
            self.assertEqual((data["broadcasts_left"], data["limit"], data["recipients_count"]), (1, 1, 2))
        self.assertFalse(TemplateBroadcast.objects.exists())

    def test_wrong_calls(self):
        for extra in (
            {"recipients": []}, {"recipients": [{"phone": ANN, "name": "Ann"}]}, {"recipients": [ANN]},
            {"recipients": [{"phone": ANN}] * 1001}, {"variables": {"1": 5}}, {"scheduled_at": "tomorrow"},
        ):
            with self.subTest(str(extra)[:60]):
                self.refused("invalid_arguments", "broadcast_preview", **self.message(**extra))
        self.refused("phone_not_found", "broadcast_preview", **self.message(phone="+77000000009"))
        type(self.waba).objects.update(app=None)
        self.refused("app_not_connected", "broadcast_preview", **self.message())


class LaunchTests(LaunchCase):
    def test_sent_now(self):
        data = self.launch()
        broadcast = TemplateBroadcast.objects.get()
        self.assertEqual((data["created"], data["id"], data["status"]), (True, broadcast.pk, "pending"))
        self.assertEqual((data["text"], data["recipients_count"]), ("Hi friend, 20% off", 2))
        self.assertEqual((broadcast.owner, broadcast.free, broadcast.scheduled_at), (self.user, False, None))
        self.delay.assert_called_once_with("T1", [ANN, BOB], self.phone.pk, broadcast_id=broadcast.pk, components=[
            {"type": "body", "parameters": [{"type": "text", "text": "friend"}, {"type": "text", "text": "20%"}]},
        ])
        entry = LogEntry.objects.get()
        self.assertEqual((entry.user, entry.get_edited_object()), (self.user, broadcast))
        self.assertNotIn(ANN, entry.change_message)

    def test_every_recipient_gets_their_own_values(self):
        message = self.message(variables={"2": "20%"})
        message["recipients"] = [{"phone": ANN, "variables": {"1": "Ann"}},
                                 {"phone": BOB, "variables": {"1": "Bob", "2": "30%"}}]
        with self.captureOnCommitCallbacks(execute=True):
            self.ok("broadcast_launch", **message)
        self.assertEqual({row.recipient_phone: row.param_texts for row in TemplateBroadcastRecipient.objects.all()},
                         {ANN: ["Ann", "20%"], BOB: ["Bob", "30%"]})
        self.assertIsNone(self.delay.call_args.kwargs["components"])

    def test_the_same_broadcast_again_is_not_sent(self):
        """The agent lost the answer and repeats the call, also when nothing is left of the limit."""
        self.unpaid(limit=2)
        first, again = self.launch(), self.launch()
        self.assertEqual((again["created"], again["id"]), (False, first["id"]))
        self.assertEqual((self.delay.call_count, LogEntry.objects.count()), (1, 1))
        TemplateBroadcast.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        self.refused("limit_exceeded", "broadcast_launch", **self.message())

    def test_other_values_make_another_broadcast(self):
        message = self.message(ANN, variables={"2": "20%"})
        for name in ("Ann", "Anna"):
            message["recipients"] = [{"phone": ANN, "variables": {"1": name}}]
            self.assertTrue(self.ok("broadcast_launch", **message)["created"])

    def test_scheduled_and_cancelled(self):
        start = (timezone.now() + timedelta(days=1)).replace(microsecond=0)
        data = self.launch(scheduled_at=start.isoformat())
        broadcast = TemplateBroadcast.objects.get()
        task = PeriodicTask.objects.get(pk=broadcast.scheduled_task_id)
        self.assertEqual((broadcast.scheduled_at, task.clocked.clocked_time, task.one_off), (start, start, True))
        self.assertEqual(json.loads(task.args), ["T1", [ANN, BOB], self.phone.pk])
        self.assertFalse(self.delay.called)

        self.ok("broadcast_cancel", broadcast_id=data["id"])

        task.refresh_from_db()
        self.assertFalse(task.enabled)
        self.assertTrue(self.launch(scheduled_at=start.isoformat())["created"], "a cancelled one is no repeat")

    def test_a_wrong_time(self):
        now = timezone.now()
        for value in ("tomorrow", (now + timedelta(days=1)).replace(tzinfo=None).isoformat(),
                      (now - timedelta(minutes=1)).isoformat(), (now + timedelta(days=29)).isoformat()):
            with self.subTest(value):
                self.refused("invalid_time", "broadcast_launch", **self.message(scheduled_at=value))
        self.assertFalse(TemplateBroadcast.objects.exists())


class HeaderTests(LaunchCase):
    """A file goes to Meta by a link that only the public internet can give."""

    def setUp(self):
        super().setUp()
        self.sale.components = [{"type": "HEADER", "format": "IMAGE"}, BODY]
        self.sale.save()
        self.answers = {LINK: self.answer()}
        self.addresses = {"files.example": PUBLIC, "inside.example": PRIVATE}
        for target, fake in (
            ("separator.waba.utils.requests.request", self.request),
            ("separator.waba.utils.socket.getaddrinfo", lambda host, port, **_: [(0, 0, 0, "", (self.addresses[host], port))]),
        ):
            patcher = mock.patch(target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("separator.waba.utils.upload_media_for_phone", return_value={"id": "MEDIA"})
        self.upload = patcher.start()
        self.addCleanup(patcher.stop)
        self.requested = []

    @staticmethod
    def answer(content=b"jpeg", kind="image/jpeg", status=200, **headers):
        response = requests.Response()
        response.status_code, response._content, response._content_consumed = status, content, True
        response.headers.update({"Content-Type": kind, "Content-Length": str(len(content)), **headers})
        return response

    def request(self, method, url, **kwargs):
        self.requested.append(url)
        return self.answers[url]

    def test_the_file_is_uploaded_once_at_the_launch(self):
        self.ok("broadcast_preview", **self.message(media_url=LINK))
        self.assertFalse(self.upload.called)
        self.launch(media_url=LINK)
        self.assertEqual(self.upload.call_args.args[1:3], (b"jpeg", "image/jpeg"))
        self.assertEqual(self.delay.call_args.kwargs["components"][0],
                         {"type": "header", "parameters": [{"type": "image", "image": {"id": "MEDIA"}}]})
        self.assertFalse(self.launch(media_url=LINK)["created"])
        self.assertEqual(self.upload.call_count, 1)

    def test_addresses_of_the_internal_network_are_not_read(self):
        self.answers["https://files.example/moved"] = self.answer(status=302, Location="https://inside.example/x")
        for url in ("https://inside.example/x", "http://files.example/sale.jpg", "https://files.example/moved"):
            for name in ("broadcast_preview", "broadcast_launch"):
                with self.subTest(url, tool=name):
                    self.requested.clear()
                    self.refused("media_error", name, **self.message(media_url=url))
                    self.assertNotIn("https://inside.example/x", self.requested)
                    self.assertNotIn("http://files.example/sale.jpg", self.requested)
        self.assertFalse(self.upload.called or TemplateBroadcast.objects.exists())

    def test_a_link_that_gives_no_file(self):
        for answer in (self.answer(kind="text/html; charset=utf-8"), self.answer(kind="application/pdf"),
                       self.answer(status=404), self.answer(**{"Content-Length": str(26 * 2**20)})):
            self.answers[LINK] = answer
            self.refused("media_error", "broadcast_preview", **self.message(media_url=LINK))

    def test_a_refusal_of_meta(self):
        self.upload.return_value = {"error": True, "message": "Unsupported file"}
        data = self.refused("media_error", "broadcast_launch", **self.message(media_url=LINK))
        self.assertIn("Unsupported file", data["message"])
        self.assertFalse(TemplateBroadcast.objects.exists())

    def test_the_header_and_the_arguments_must_match(self):
        place = {"latitude": 43.2, "longitude": 76.9, "name": "Office", "address": "Abay 1"}
        self.refused("invalid_header", "broadcast_preview", **self.message())
        self.refused("invalid_header", "broadcast_preview", **self.message(media_url=LINK, location=place))
        self.sale.components = [{"type": "HEADER", "format": "LOCATION"}, BODY]
        self.sale.save()
        self.refused("invalid_header", "broadcast_preview", **self.message(media_url=LINK))
        self.launch(location=place)
        (parameter,) = self.delay.call_args.kwargs["components"][0]["parameters"]
        self.assertEqual(parameter["location"], {"latitude": "43.2", "longitude": "76.9", "name": "Office", "address": "Abay 1"})
