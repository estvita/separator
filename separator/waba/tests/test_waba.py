import json
from collections import Counter
from datetime import timedelta
from unittest import mock

import requests
from django_celery_beat.models import ClockedSchedule, IntervalSchedule, PeriodicTask
from django_celery_beat.schedulers import DatabaseScheduler
from kombu.exceptions import OperationalError as KombuOperationalError
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from django.conf import settings
from django.contrib.sites.models import Site
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import OperationalError
from django.db.models.query import QuerySet
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation

from config.celery_app import app as celery_app
from separator.knot.models import Knot
from separator.knot.tests.testing import relative
from separator.users.models import SiteProfile, User
from separator.waba import broadcast_csv, tasks as waba_tasks, utils as waba_utils, views
from separator.waba.models import App, Phone, Template, TemplateBroadcast, TemplateBroadcastRecipient, Waba
from separator.waba.tasks import send_single_message


class MediaProxyTests(TestCase):
    def setUp(self):
        user = User.objects.create(email="owner@example.com")
        fallback = App.objects.create(client_id="fallback", client_secret="s", access_token="fallback-token")
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token", fallback_app=fallback)
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=user)

    def test_media_downloaded_with_token_that_requested_url(self):
        """Media URL from GET /{media-id} opens only with the same token (fallback app's when it is set)."""
        url = waba_utils.build_media_proxy_url("example.com", self.phone, "MID1", "audio.oga")
        media_info = mock.Mock(status_code=200, content=b"{}", json=lambda: {"url": "https://lookaside.fbsbx.com/m"})
        media = mock.Mock(status_code=200, headers={"Content-Type": "audio/ogg"})
        media.iter_content.return_value = [b"OggS"]
        with mock.patch("requests.get", side_effect=[media_info, media]) as get:
            resp = self.client.get(relative(url))
            body = b"".join(resp.streaming_content)
        api, download = get.call_args_list
        self.assertEqual((resp.status_code, body), (200, b"OggS"))
        self.assertEqual(api.kwargs["headers"]["Authorization"], "Bearer fallback-token")
        self.assertEqual(download.args[0], "https://lookaside.fbsbx.com/m")
        self.assertEqual(download.kwargs["headers"]["Authorization"], "Bearer fallback-token")


def _status_webhook(*statuses, field="messages", **value):
    """Status messages webhook as Meta documents it (webhooks/reference/messages/status)."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "102290129340398",
            "changes": [{
                "field": field,
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "15550783881", "phone_number_id": "106540352242922"},
                    "statuses": [
                        {"id": f"wamid.{index}", "status": status, "timestamp": "1750030073",
                         "recipient_id": "16505551234", **extra}
                        for index, (status, extra) in enumerate(statuses)
                    ],
                    **value,
                },
            }],
        }],
    }


class StatusWebhookQueueTests(TestCase):
    def post(self, payload):
        with mock.patch("separator.waba.api.views.event_processing") as event_processing, \
                mock.patch("separator.waba.api.views.messages_processing") as messages_processing:
            resp = self.client.post("/api/waba/", data=json.dumps(payload), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        return event_processing.delay.called or messages_processing.delay.called

    def test_ignored_statuses_not_queued(self):
        self.assertFalse(self.post(_status_webhook(("sent", {}), ("delivered", {}), ("read", {}), ("played", {}))))

    def test_failed_status_queued(self):
        failed = {"errors": [{"code": 131049, "title": "This message was not delivered to maintain healthy "
                              "ecosystem engagement."}]}
        self.assertTrue(self.post(_status_webhook(("delivered", {}), ("failed", failed))))

    def test_broadcast_status_queued(self):
        self.assertTrue(self.post(_status_webhook(("delivered", {"biz_opaque_callback_data": '{"broadcast": true}'}))))

    def test_other_callback_data_not_queued(self):
        self.assertFalse(self.post(_status_webhook(("read", {"biz_opaque_callback_data": '{"bitrix_user_id": "1"}'}))))

    def test_status_with_message_queued(self):
        message = {"from": "16505551234", "id": "wamid.in", "timestamp": "1750030073", "type": "text",
                   "text": {"body": "hi"}}
        self.assertTrue(self.post(_status_webhook(("read", {}), messages=[message])))

    def test_other_fields_queued(self):
        self.assertTrue(self.post({"entry": [{"id": "1", "changes": [
            {"field": "message_template_status_update", "value": {"event": "APPROVED"}}]}]}))

    @override_settings(WABA_IGNORED_STATUSES=["read"])
    def test_ignored_list_from_settings(self):
        self.assertTrue(self.post(_status_webhook(("delivered", {}))))
        self.assertFalse(self.post(_status_webhook(("read", {}))))

    @override_settings(WABA_IGNORED_STATUSES=["failed"])
    def test_failed_never_ignored(self):
        self.assertTrue(self.post(_status_webhook(("failed", {}))))


class BroadcastCallbackDataTests(TestCase):
    def setUp(self):
        user = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=user)
        self.template = Template.objects.create(id="T1", waba=waba, category="UTILITY", name="hello", lang="en",
                                                status="APPROVED")

    def send(self, broadcast_id=None):
        if broadcast_id:
            TemplateBroadcastRecipient.objects.create(broadcast_id=broadcast_id, recipient_phone="16505551234")
        with mock.patch("separator.waba.utils.call_api", return_value={"messages": [{"id": "wamid.1"}]}) as call_api:
            send_single_message(self.template.id, "16505551234", self.phone.id, broadcast_id=broadcast_id)
        return call_api.call_args.kwargs["payload"]

    def test_broadcast_message_marked(self):
        broadcast = TemplateBroadcast.objects.create(phone=self.phone, name="b", template=self.template)
        payload = self.send(broadcast.id)
        self.assertEqual(json.loads(payload["biz_opaque_callback_data"]), {"broadcast": True})

    def test_message_without_broadcast_not_marked(self):
        self.assertNotIn("biz_opaque_callback_data", self.send())

    def test_free_broadcast_not_marked(self):
        """A free broadcast (unpaid knot) goes without the marker, so its statuses are dropped by the webhook."""
        broadcast = TemplateBroadcast.objects.create(phone=self.phone, name="b", template=self.template, free=True)
        self.assertNotIn("biz_opaque_callback_data", self.send(broadcast.id))


class BroadcastStatusTests(TestCase):
    """Statuses update broadcast recipients only for messages sent with the broadcast marker."""

    def setUp(self):
        user = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        waba = Waba.objects.create(app=app, waba_id="102290129340398", access_token="waba-token", owner=user)
        phone = Phone.objects.create(phone="+15550783881", phone_id="106540352242922", waba=waba, owner=user)
        broadcast = TemplateBroadcast.objects.create(phone=phone, name="b", free=True)
        self.recipient = TemplateBroadcastRecipient.objects.create(
            broadcast=broadcast, recipient_phone="16505551234", wamid="wamid.0", status="sent",
        )

    def process(self, extra):
        data = _status_webhook(("delivered", extra))
        entry = data["entry"][0]
        waba_utils._process_waba_change(data, entry, entry["changes"][0], app_id=None, host=None)
        self.recipient.refresh_from_db()
        return self.recipient.status

    def test_status_without_marker_ignored(self):
        self.assertEqual(self.process({}), "sent")

    def test_status_with_marker_updates_recipient(self):
        self.assertEqual(self.process({"biz_opaque_callback_data": '{"broadcast": true}'}), "delivered")


class FreeBroadcastTests(TestCase):
    """Broadcast page: free within the monthly limit while the knot is unpaid; a paid knot has no limit."""

    def setUp(self):
        site = Site.objects.create(domain="free.example", name="free")
        self.user = User.objects.create(email="owner@example.com", site=site)
        self.profile = SiteProfile.objects.create(site=site, owner=self.user)
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=self.user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=self.user)
        self.template = Template.objects.create(id="T1", waba=waba, category="UTILITY", name="hello", lang="en",
                                                status="APPROVED")
        self.client.force_login(self.user)
        self.set_knot(date_end=timezone.now() - timedelta(days=1))

    def set_knot(self, **fields):
        Knot.objects.filter(waba_phone=self.phone).update(**fields)

    def set_site_limit(self, limit):
        SiteProfile.objects.filter(pk=self.profile.pk).update(broadcast_limit=limit)

    def sent_before(self, count, free=True, status="sent", created_at=None):
        broadcast = TemplateBroadcast.objects.create(phone=self.phone, owner=self.user, name="old", free=free)
        TemplateBroadcastRecipient.objects.bulk_create(
            TemplateBroadcastRecipient(broadcast=broadcast, recipient_phone=str(index), status=status)
            for index in range(count)
        )
        if created_at:
            TemplateBroadcast.objects.filter(pk=broadcast.pk).update(created_at=created_at)
        return broadcast

    def post(self, recipients):
        data = {"action": "send_message", "phone_id": self.phone.id, "template": self.template.id,
                "recipient_phone": "\n".join(recipients)}
        with mock.patch.object(views.waba_tasks.send_message, "delay") as delay, \
                mock.patch.object(views.waba_utils, "build_template_components_payload", return_value=[]) as build, \
                self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("broadcast-page"), data)
        self.build = build
        return delay

    def new_broadcast(self):
        return TemplateBroadcast.objects.exclude(name="old").first()

    def recipients(self, count):
        return [f"1650555{index:04d}" for index in range(count)]

    def test_unpaid_knot_without_limit_sends_free(self):
        delay = self.post(self.recipients(5))
        self.assertTrue(delay.called)
        self.assertTrue(self.new_broadcast().free)
        self.assertIs(self.build.call_args.kwargs["check_tariff"], False)

    def test_over_site_limit_rejected_before_media_upload(self):
        self.set_site_limit(10)
        self.sent_before(8)
        delay = self.post(self.recipients(5))
        self.assertFalse(delay.called)
        self.assertFalse(self.build.called)
        self.assertIsNone(self.new_broadcast())

    def test_within_site_limit_sent(self):
        self.set_site_limit(10)
        self.sent_before(5)
        self.assertTrue(self.post(self.recipients(5)).called)

    def test_number_limit_wins_over_site_limit(self):
        self.set_site_limit(10)
        self.set_knot(broadcast_limit=100)
        self.sent_before(8)
        self.assertTrue(self.post(self.recipients(5)).called)

    def test_number_limit_zero_is_unlimited(self):
        self.set_site_limit(10)
        self.set_knot(broadcast_limit=0)
        self.sent_before(8)
        self.assertTrue(self.post(self.recipients(5)).called)

    def test_cancelled_and_last_month_not_counted(self):
        self.set_site_limit(10)
        month_start = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        self.sent_before(8, status="cancelled")
        self.sent_before(8, created_at=month_start - timedelta(days=1))
        self.assertTrue(self.post(self.recipients(5)).called)

    def test_sent_recipients_of_cancelled_broadcast_counted(self):
        self.set_site_limit(10)
        broadcast = self.sent_before(8)
        TemplateBroadcast.objects.filter(pk=broadcast.pk).update(status="cancelled")
        self.assertFalse(self.post(self.recipients(5)).called)

    def test_duplicates_counted_once(self):
        self.set_site_limit(3)
        self.post(["16505550001", "16505550001", "16505550002", " 16505550003 "])
        broadcast = self.new_broadcast()
        self.assertEqual(broadcast.recipients_count, 3)
        self.assertEqual(broadcast.recipients.count(), 3)

    def test_paid_knot_has_no_limit(self):
        self.set_site_limit(10)
        self.set_knot(date_end=timezone.now() + timedelta(days=1))
        self.sent_before(8)
        self.assertTrue(self.post(self.recipients(5)).called)
        self.assertFalse(self.new_broadcast().free)

    def test_paid_broadcasts_do_not_use_free_limit(self):
        self.set_site_limit(10)
        self.sent_before(8, free=False)
        self.assertTrue(self.post(self.recipients(5)).called)

    # The language codes of config/settings/vendor.py; config/settings/base.py has en-US and ru-RU.
    @override_settings(LANGUAGES=[("en", "English"), ("ru", "Russian")])
    def test_page_lists_unpaid_number_with_its_limit(self):
        self.set_site_limit(500)
        self.sent_before(380)
        with translation.override("en"):
            content = self.client.get(reverse("broadcast-page")).content.decode()
        self.assertIn("+15550000001 — free: 120 of 500 messages left this month", content)


def _graph_response(payload, status=200):
    """Graph API response; errors follow Meta's shape {"error": {"message", "type", "code", "fbtrace_id"}}."""
    return mock.Mock(status_code=status, content=b"{}", json=lambda: payload,
                     raise_for_status=mock.Mock(side_effect=None if status < 400 else requests.HTTPError(str(status))))


ROUTING_NOT_ENABLED = {"error": {"message": "Conversation routing is not enabled for this phone number.",
                                 "type": "OAuthException", "code": 100, "fbtrace_id": "AbC"}}


class RoutingRolesTests(TestCase):
    """GET /{phone_number_id}/routing_roles as documented in whatsapp/conversation-routing/routing-roles.

    Alerts are compared in English, and pages in the site language through site_text(), so the test does not depend
    on a compiled Russian catalog.
    """

    def setUp(self):
        translation.activate("en-US")
        self.addCleanup(translation.deactivate)
        self.user = User.objects.create(email="owner@example.com", is_superuser=True, is_staff=True)
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=self.user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=self.user)

    def roles(self, payload, status=200):
        with mock.patch("requests.get", return_value=_graph_response(payload, status)) as get:
            result = waba_utils.get_phone_routing_roles(self.phone)
        self.assertTrue(get.call_args.args[0].endswith("/PID1/routing_roles"))
        return result

    def test_roles_are_returned_with_enabled_flag(self):
        self.assertEqual(self.roles({"roles": ["customer_service", "escalation"], "is_standby": False}),
                         {"enabled": True, "roles": ["customer_service", "escalation"], "is_standby": False})

    def test_routing_not_enabled_is_a_state_not_an_error(self):
        self.assertEqual(self.roles(ROUTING_NOT_ENABLED, status=400), {"enabled": False})

    def test_other_meta_errors_are_raised(self):
        unsupported = {"error": {"message": "Unsupported get request. Object with ID 'PID1' does not exist, cannot "
                                            "be loaded due to missing permissions, or does not support this "
                                            "operation.", "type": "GraphMethodException", "code": 100,
                                 "fbtrace_id": "AbC"}}
        with self.assertRaises(Exception) as ctx:
            self.roles(unsupported, status=400)
        self.assertEqual(ctx.exception.args[0], unsupported)

    def levels(self, routing, calling="disabled"):
        self.phone.calling = calling
        return [(item["level"], item["title"]) for item in views.build_routing_items(routing, self.phone)]

    def test_items_for_routing_states(self):
        self.assertEqual(self.levels({"enabled": False}),
                         [("info", "Conversation routing is not enabled")])
        self.assertEqual(self.levels({"enabled": True, "roles": [], "is_standby": False}),
                         [("danger", "Messages and calls of this number do not reach us")])
        self.assertEqual(self.levels({"enabled": True, "roles": [], "is_standby": True}),
                         [("danger", "Messages and calls of this number do not reach us"), ("info", "Standby")])
        self.assertEqual(
            self.levels({"enabled": True, "roles": ["customer_service", "ctwa", "marketing", "utility"],
                         "is_standby": False}), [])
        self.assertEqual(self.levels({"error": "boom"}), [("warning", "Conversation routing was not checked")])

    def test_items_warn_about_missing_service_and_calls(self):
        self.assertEqual(
            self.levels({"enabled": True, "roles": ["ctwa", "marketing", "utility"], "is_standby": False},
                        calling="enabled"),
            [("warning", "Customer messages go to another app"), ("warning", "Calls go to another app")])
        self.assertEqual(
            self.levels({"enabled": True, "roles": ["customer_service", "calls"], "is_standby": False},
                        calling="enabled"),
            [("info", "These messages go to another app")])

    @staticmethod
    def site_text(message):
        """The message as an unprefixed page renders it: in settings.LANGUAGE_CODE."""
        with translation.override(settings.LANGUAGE_CODE):
            return translation.gettext(message)

    def check_status(self, *responses):
        self.client.force_login(self.user)
        with translation.override(settings.LANGUAGE_CODE):
            url = reverse("phone-details", args=["PID1"])
        with mock.patch("requests.get", side_effect=list(responses)):
            resp = self.client.post(url, {"action": "check_phone_status", "tab": "status"})
        self.assertEqual(resp.status_code, 200)
        return resp

    def test_routing_roles_join_phone_status(self):
        resp = self.check_status(_graph_response({"status": "CONNECTED", "id": "PID1"}),
                                 _graph_response({"roles": [], "is_standby": False}))
        routing = {"enabled": True, "roles": [], "is_standby": False}
        self.assertEqual(resp.context["phone_status_data"], {"status": "CONNECTED", "id": "PID1",
                                                             "routing_roles": routing})
        self.assertIn(("routing_roles.enabled", "True"), resp.context["phone_status_rows"])
        self.assertFalse(resp.context["phone_status_summary"]["ok"])
        self.assertContains(resp, self.site_text("Messages and calls of this number do not reach us"))

    def test_routing_info_keeps_ok(self):
        resp = self.check_status(_graph_response({"status": "CONNECTED", "id": "PID1"}), _graph_response(
            {"roles": ["customer_service"], "is_standby": True}))
        summary = resp.context["phone_status_summary"]
        self.assertTrue(summary["ok"])
        self.assertEqual([item["title"] for item in summary["items"]],
                         [self.site_text("These messages go to another app"), self.site_text("Standby")])
        self.assertContains(resp, self.site_text("Standby"))

    def test_routing_error_does_not_hide_phone_status(self):
        resp = self.check_status(_graph_response({"status": "CONNECTED", "id": "PID1"}),
                                 _graph_response({"error": {"message": "boom", "code": 2}}, 500))
        data = resp.context["phone_status_data"]
        self.assertEqual(data["status"], "CONNECTED")
        self.assertIn("boom", data["routing_roles"]["error"])
        self.assertFalse(resp.context["phone_status_summary"]["ok"])

    def test_phone_status_error_keeps_routing(self):
        resp = self.check_status(_graph_response({"error": {"message": "boom", "code": 2}}, 500),
                                 _graph_response({"roles": ["customer_service"], "is_standby": False}))
        self.assertIn("boom", resp.context["phone_status_error"])
        self.assertEqual(resp.context["phone_status_data"], {
            "routing_roles": {"enabled": True, "roles": ["customer_service"], "is_standby": False}})
        self.assertFalse(resp.context["phone_status_summary"]["ok"])


# Components as GET /{template_id} and /{waba_id}/message_templates return them (whatsapp/templates/components).
TEMPLATE_COMPONENTS = [
    {"type": "HEADER", "format": "TEXT", "text": "Hi {{name}}",
     "example": {"header_text_named_params": [{"param_name": "name", "example": "Ann"}]}},
    {"type": "BODY", "text": "Order {{1}} ships {{2}}", "example": {"body_text": [["A1", "today"]]}},
    {"type": "FOOTER", "text": "Thanks"},
    {"type": "BUTTONS", "buttons": [
        {"type": "QUICK_REPLY", "text": "Stop"},
        {"type": "URL", "text": "Track", "url": "https://shop.example/t/{{1}}", "example": ["https://shop.example/t/A1"]},
    ]},
]


def _meta_template(template_id, status="APPROVED", category="UTILITY", components=TEMPLATE_COMPONENTS):
    return {"id": template_id, "name": f"name_{template_id}", "language": "en", "category": category,
            "status": status, "components": components}


class TemplateTests(TestCase):
    """Templates keep Meta's components as received; every reader works from Template.parts."""

    def setUp(self):
        user = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        self.waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=self.waba, owner=user)
        self.template = Template.objects.create(id="T1", waba=self.waba, category="UTILITY", name="hello", lang="en",
                                                status="APPROVED", components=TEMPLATE_COMPONENTS)

    def test_parts(self):
        header, body, footer, buttons = self.template.parts
        self.assertEqual(header["named"], [("name", "Ann")])
        self.assertEqual(body["positional"], ["A1", "today"])
        self.assertEqual(footer["text"], "Thanks")
        self.assertEqual([button["dynamic"] for button in buttons["buttons"]], [False, True])
        self.assertEqual(buttons["buttons"][1]["example"], "https://shop.example/t/A1")
        self.assertEqual(self.template.header_format, "TEXT")

    def test_send_form_data_takes_one_query(self):
        Template.objects.create(id="T2", waba=self.waba, name="b", lang="en", status="APPROVED",
                                components=TEMPLATE_COMPONENTS)
        with self.assertNumQueries(1):
            data = waba_utils.serialize_templates_for_frontend(Template.objects.filter(waba=self.waba))
        components = data[0]["components"]
        self.assertEqual([item["id"] for item in components], [0, 1, 2, 3])
        self.assertEqual(components[0]["named_params"], [{"name": "name"}])
        self.assertEqual(components[1]["positional_params"], [{"position": 1}, {"position": 2}])
        self.assertEqual([button["positional_params"] for button in components[3]["buttons"]], [[], [{"position": 1}]])

    def test_payload_and_history_text_from_form(self):
        form = {"param__0__named__name": "Bob", "param__1__pos__1": "B2", "param__1__pos__2": "now",
                "param__btn__1__pos__1": "B2"}
        self.assertEqual(waba_utils.build_template_components_payload(self.template, form, {}, self.phone), [
            {"type": "header", "parameters": [{"type": "text", "parameter_name": "name", "text": "Bob"}]},
            {"type": "body", "parameters": [{"type": "text", "text": "B2"}, {"type": "text", "text": "now"}]},
            {"type": "button", "sub_type": "url", "index": "1", "parameters": [{"type": "text", "text": "B2"}]},
        ])
        self.assertEqual(waba_utils.build_broadcast_text(self.template, form),
                         "Hi Bob\nOrder B2 ships now\nThanks\nBUTTON: Stop\nBUTTON: Track https://shop.example/t/B2")

    def test_missing_form_value_is_refused(self):
        # A page opened before the release posts fields named by the old component ids.
        with self.assertRaises(ValueError):
            waba_utils.build_template_components_payload(self.template, {"param__101__pos__1": "x"}, {}, self.phone)

    def test_bitrix_code_is_parsed_back(self):
        from separator.waba.outbound import parse_template_code

        code = waba_utils.build_bitrix_template_code(self.template)
        self.assertEqual(code, "template+T1+name:Ann|A1|today|button_param:A1")
        self.assertEqual(parse_template_code(code)["template"]["components"], [
            {"type": "header", "parameters": [{"type": "text", "parameter_name": "name", "text": "Ann"}]},
            {"type": "body", "parameters": [{"type": "text", "text": "A1"}, {"type": "text", "text": "today"}]},
            {"type": "button", "sub_type": "url", "index": "1", "parameters": [{"type": "text", "text": "A1"}]},
        ])

    def sync(self, *pages):
        with mock.patch("separator.waba.utils.call_api", side_effect=list(pages)) as call_api:
            waba_utils.save_approved_templates(self.waba.id)
        return call_api

    def test_sync_reads_every_page_and_keeps_local_settings(self):
        Template.objects.filter(id="T1").update(default=True, availableInB24=False, components=[], category="MARKETING")
        broadcast = TemplateBroadcast.objects.create(phone=self.phone, name="b", template=self.template)
        Template.objects.create(id="T2", waba=self.waba, name="gone", lang="en", status="APPROVED")
        call_api = self.sync(
            {"data": [_meta_template("T1")], "paging": {"cursors": {"after": "C1"}, "next": "https://graph/next"}},
            {"data": [_meta_template("T3", status="REJECTED"), _meta_template("T4")], "paging": {"cursors": {}}},
        )
        self.assertEqual(call_api.call_args_list[1].kwargs["payload"]["after"], "C1")
        template = Template.objects.get(id="T1")
        self.assertEqual((template.default, template.availableInB24), (True, False))
        self.assertEqual((template.category, template.components), ("UTILITY", TEMPLATE_COMPONENTS))
        broadcast.refresh_from_db()
        self.assertEqual(broadcast.template_id, "T1")
        self.assertEqual(sorted(self.waba.templates.values_list("id", flat=True)), ["T1", "T4"])

    def test_sync_changes_nothing_when_a_page_fails(self):
        Template.objects.create(id="T2", waba=self.waba, name="kept", lang="en", status="APPROVED")
        with self.assertRaises(Exception):
            self.sync({"data": [_meta_template("T1", components=[])], "paging": {"cursors": {"after": "C1"},
                                                                                "next": "https://graph/next"}},
                      Exception("boom"))
        self.assertEqual(Template.objects.get(id="T1").components, TEMPLATE_COMPONENTS)
        self.assertTrue(Template.objects.filter(id="T2").exists())

    @staticmethod
    def webhook(field, **value):
        return {"id": "WABA1", "changes": [{"field": field, "value": {"message_template_id": 1, **value}}]}

    def test_status_webhook_records_other_statuses(self):
        Template.objects.create(id="1", waba=self.waba, name="t", lang="en", status="APPROVED")
        waba_utils.message_template_status_update(self.webhook("message_template_status_update", event="PAUSED"))
        self.assertEqual(Template.objects.get(id="1").status, "PAUSED")

    def test_components_webhook_takes_category_from_meta(self):
        Template.objects.create(id="1", waba=self.waba, name="t", lang="en", status="APPROVED", category="UTILITY")
        with mock.patch("separator.waba.utils.call_api", return_value=_meta_template("1")) as call_api:
            waba_utils.message_template_components_update(self.webhook("message_template_components_update"))
        self.assertEqual(call_api.call_args.kwargs["endpoint"], "1")
        template = Template.objects.get(id="1")
        self.assertEqual((template.category, template.components), ("UTILITY", TEMPLATE_COMPONENTS))


class BroadcastCsvTests(TestCase):
    """Broadcast recipients from a CSV file: a phone column, then one column per text variable of the template."""

    HEADER = "phone;header_name;1;2;button_2"

    def setUp(self):
        site = Site.objects.create(domain="csv.example", name="csv")
        self.user = User.objects.create(email="owner@example.com", site=site)
        SiteProfile.objects.create(site=site, owner=self.user)
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        self.waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=self.user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=self.waba, owner=self.user)
        self.template = Template.objects.create(id="T1", waba=self.waba, category="UTILITY", name="hello", lang="en",
                                                status="APPROVED", components=TEMPLATE_COMPONENTS)
        Knot.objects.filter(waba_phone=self.phone).update(date_end=timezone.now() + timedelta(days=30))
        self.client.force_login(self.user)

    @staticmethod
    def csv(text, encoding="utf-8-sig"):
        return SimpleUploadedFile("recipients.csv", text.encode(encoding), content_type="text/csv")

    def parse(self, *lines, encoding="utf-8-sig"):
        return broadcast_csv.parse_recipients_csv(self.csv("\r\n".join(lines), encoding), self.template)

    def test_columns(self):
        self.assertEqual(broadcast_csv.csv_columns(self.template), [
            ("header_name", "param__0__named__name"),
            ("1", "param__1__pos__1"),
            ("2", "param__1__pos__2"),
            ("button_2", "param__btn__1__pos__1"),
        ])
        phone_variable = Template(id="T2", waba=self.waba, components=[{
            "type": "BODY", "text": "Call {{phone}}",
            "example": {"body_text_named_params": [{"param_name": "phone", "example": "1"}]},
        }])
        self.assertEqual(broadcast_csv.csv_columns(phone_variable), [("body_phone", "param__0__named__phone")])

    def test_utf8_with_semicolons(self):
        parsed = self.parse(self.HEADER, "+7 (701) 123-45-67;Анна;A1;завтра;a1")
        self.assertEqual(parsed.rows, [("77011234567", {
            "param__0__named__name": "Анна", "param__1__pos__1": "A1", "param__1__pos__2": "завтра",
            "param__btn__1__pos__1": "a1",
        })])
        self.assertEqual(parsed.skipped, [])

    def test_cp1251_with_commas_and_extra_columns(self):
        parsed = self.parse("Phone,Header_Name,1,2,button_2,note", "77011234567,Иван,A1,B1,x,extra", encoding="cp1251")
        self.assertEqual(parsed.rows[0][1]["param__0__named__name"], "Иван")

    def test_missing_column_rejects_file(self):
        with self.assertRaisesMessage(ValueError, "2, button_2"):
            self.parse("phone;header_name;1", "77011234567;Ann;A1")

    def test_bad_rows_skipped_with_their_numbers(self):
        parsed = self.parse(
            self.HEADER,
            "77011234567;Ann;A1;B1;x",
            "7.70112E+10;Ann;A1;B1;x",  # Excel lost the digits
            "123;Ann;A1;B1;x",
            "77011234567;Bob;A2;B2;y",  # repeated phone
            ";;;;",  # blank rows are not reported
            "77011234568;Eve;;B3;z",
            '77011234569;"Multi\nline";A4;B4;w',
        )
        self.assertEqual([phone for phone, _values in parsed.rows], ["77011234567", "77011234569"])
        self.assertEqual(parsed.rows[1][1]["param__0__named__name"], "Multi line")
        self.assertEqual([line for line, _reason in parsed.skipped], [3, 4, 5, 7])

    def test_cell_escaped_in_reason(self):
        """Messages are rendered as HTML, so a cell goes into the report escaped."""
        parsed = self.parse(self.HEADER, "77011234567;Ann;A1;B1;x", "<b>x</b>;Ann;A1;B1;x")
        reason = parsed.skipped[0][1]
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", reason)
        self.assertNotIn("<b>", reason)

    def test_file_without_rows_or_too_large_rejected(self):
        with self.assertRaises(ValueError):
            self.parse(self.HEADER, "123;a;b;c;d")
        too_large = SimpleUploadedFile("big.csv", b"x" * (broadcast_csv.MAX_CSV_BYTES + 1))
        with self.assertRaises(ValueError):
            broadcast_csv.parse_recipients_csv(too_large, self.template)

    def test_uploaded_header_media_reused(self):
        template = Template(id="T3", waba=self.waba, components=[
            {"type": "HEADER", "format": "IMAGE"},
            {"type": "BODY", "text": "Hi {{1}}", "example": {"body_text": [["Ann"]]}},
        ])
        media = {"type": "header", "parameters": [{"type": "image", "image": {"id": "M1"}}]}
        with mock.patch.object(waba_utils, "upload_media_for_phone") as upload:
            payload = waba_utils.build_template_components_payload(
                template, {"param__1__pos__1": "Bob"}, {}, self.phone, header_media=media
            )
        self.assertFalse(upload.called)
        self.assertEqual(payload, [media, {"type": "body", "parameters": [{"type": "text", "text": "Bob"}]}])

    def post(self, *lines):
        data = {"action": "send_message", "phone_id": self.phone.id, "template": self.template.id,
                "recipient_phone": "19990000000", "recipients_csv": self.csv("\r\n".join(lines))}
        with mock.patch.object(views.waba_tasks.send_message, "delay") as delay, \
                self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("broadcast-page"), data, follow=True)
        return delay, [message.level_tag for message in response.context["messages"]]

    def test_broadcast_keeps_components_of_each_recipient(self):
        delay, levels = self.post(self.HEADER, "77011234567;Ann;A1;today;a1", "77011234568;Bob;B1;now;b1", "1;x;x;x;x")
        broadcast = TemplateBroadcast.objects.get()
        recipients = {item.recipient_phone: item for item in broadcast.recipients.all()}
        # The phone list field is ignored when a file is attached.
        self.assertEqual((broadcast.recipients_count, sorted(recipients)), (2, ["77011234567", "77011234568"]))
        self.assertEqual(recipients["77011234568"].components, [
            {"type": "header", "parameters": [{"type": "text", "parameter_name": "name", "text": "Bob"}]},
            {"type": "body", "parameters": [{"type": "text", "text": "B1"}, {"type": "text", "text": "now"}]},
            {"type": "button", "sub_type": "url", "index": "1", "parameters": [{"type": "text", "text": "b1"}]},
        ])
        self.assertEqual(recipients["77011234568"].param_texts, ["Bob", "B1", "now", "b1"])
        self.assertEqual(delay.call_args.args[1], ["77011234567", "77011234568"])
        self.assertIsNone(delay.call_args.kwargs["components"])
        self.assertEqual(levels, ["success", "warning"])

    def test_free_limit_counts_rows_of_the_file(self):
        Knot.objects.filter(waba_phone=self.phone).update(date_end=timezone.now() - timedelta(days=1))
        SiteProfile.objects.filter(owner=self.user).update(broadcast_limit=1)
        delay, levels = self.post(self.HEADER, "77011234567;Ann;A1;today;a1", "77011234568;Bob;B1;now;b1")
        self.assertFalse(delay.called)
        self.assertFalse(TemplateBroadcast.objects.exists())
        self.assertEqual(levels, ["error"])

    def test_send_message_gives_each_recipient_their_components(self):
        broadcast = TemplateBroadcast.objects.create(phone=self.phone, name="b", template=self.template)
        TemplateBroadcastRecipient.objects.create(broadcast=broadcast, recipient_phone="1", components=[{"type": "own"}])
        TemplateBroadcastRecipient.objects.create(broadcast=broadcast, recipient_phone="2")
        with mock.patch.object(waba_tasks.send_single_message, "delay") as delay:
            waba_tasks.send_message(self.template.id, ["1", "2"], self.phone.id, components=[{"type": "shared"}],
                                    broadcast_id=broadcast.id)
        self.assertEqual([call.kwargs["components"] for call in delay.call_args_list],
                         [[{"type": "own"}], [{"type": "shared"}]])


class BroadcastFailureTests(TestCase):
    """Failures around a broadcast send: whatever is retried or redelivered, each recipient gets one message.

    Celery runs the tasks eagerly here, and an eager retry runs the task again at once, so a mocked
    failure shows how many requests Meta would receive.
    """

    RECIPIENTS = ["77010000001", "77010000002", "77010000003", "77010000004"]
    OK = {"messages": [{"id": "wamid.1"}]}

    def setUp(self):
        user = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=user)
        self.template = Template.objects.create(id="T1", waba=waba, category="UTILITY", name="hello", lang="en",
                                                status="APPROVED")
        self.broadcast = TemplateBroadcast.objects.create(phone=self.phone, name="b", template=self.template,
                                                          recipients_count=len(self.RECIPIENTS))
        TemplateBroadcastRecipient.objects.bulk_create([
            TemplateBroadcastRecipient(broadcast=self.broadcast, recipient_phone=number) for number in self.RECIPIENTS
        ])

    def send_one(self, recipient=RECIPIENTS[0]):
        return waba_tasks.send_single_message.apply(
            args=(self.template.id, recipient, self.phone.id), kwargs={"broadcast_id": self.broadcast.id},
        )

    def recipient(self, number=RECIPIENTS[0]):
        return TemplateBroadcastRecipient.objects.get(broadcast=self.broadcast, recipient_phone=number)

    def test_read_timeout_not_resent(self):
        """Meta may have accepted the message before the response timed out: a resend can be a duplicate."""
        with mock.patch.object(waba_utils, "call_api", side_effect=[requests.ReadTimeout(), self.OK]) as call_api:
            self.send_one()
        self.assertEqual(call_api.call_count, 1)
        recipient = self.recipient()
        self.assertEqual(recipient.status, "failed")
        self.assertIn("may have been delivered", recipient.error_json["error"])

    def test_connection_dropped_mid_request_not_resent(self):
        """The connection broke after the request went out: Meta may have accepted it."""
        dropped = requests.ConnectionError(ProtocolError("Connection aborted.", ConnectionResetError()))
        with mock.patch.object(waba_utils, "call_api", side_effect=[dropped, self.OK]) as call_api:
            self.send_one()
        self.assertEqual(call_api.call_count, 1)

    def test_request_not_sent_retried(self):
        """No connection to Meta means it got nothing, so the send is retried and the recipient gets it."""
        refused = requests.ConnectionError(MaxRetryError(None, "/messages", NewConnectionError(None, "refused")))
        for error in (requests.ConnectTimeout(), refused):
            TemplateBroadcastRecipient.objects.update(status="pending")
            with self.subTest(error=error), \
                    mock.patch.object(waba_utils, "call_api", side_effect=[error, self.OK]) as call_api:
                self.send_one()
                self.assertEqual((call_api.call_count, self.recipient().status), (2, "sent"))

    def test_cancelled_recipient_not_sent(self):
        TemplateBroadcastRecipient.objects.update(status="cancelled")
        with mock.patch.object(waba_utils, "call_api", return_value=self.OK) as call_api:
            self.send_one()
        self.assertFalse(call_api.called)

    def test_database_error_after_send_not_resent(self):
        """Meta accepted the message, then saving its status failed (e.g. a Patroni switchover)."""
        real_update = QuerySet.update
        failed = []

        def flaky_update(queryset, **kwargs):
            if queryset.model is TemplateBroadcastRecipient and kwargs.get("wamid") and not failed:
                failed.append(True)
                raise OperationalError("server closed the connection unexpectedly")
            return real_update(queryset, **kwargs)

        with mock.patch.object(waba_utils, "call_api", return_value=self.OK) as call_api, \
                mock.patch.object(QuerySet, "update", flaky_update):
            self.send_one()
        self.assertEqual((failed, call_api.call_count), ([True], 1))
        self.assertEqual((self.recipient().status, self.recipient().wamid), ("sent", "wamid.1"))

    def test_redelivered_task_not_resent(self):
        """The broker hands the same task out again (worker killed with acks_late, visibility timeout)."""
        with mock.patch.object(waba_utils, "call_api", return_value=self.OK) as call_api:
            self.send_one()
            self.send_one()
        self.assertEqual(call_api.call_count, 1)

    def test_broker_error_during_fan_out_queues_each_recipient_once(self):
        """Redis fails while send_message queues the recipients; its retry must not queue the first ones again."""
        failed = []

        def flaky_delay(template, recipient, *args, **kwargs):
            if recipient == self.RECIPIENTS[2] and not failed:
                failed.append(True)
                raise KombuOperationalError("Connection to Redis lost")
            return mock.Mock(id=f"task-{recipient}")

        with mock.patch.object(waba_tasks.send_single_message, "delay", side_effect=flaky_delay) as delay:
            waba_tasks.send_message.apply(
                args=(self.template.id, self.RECIPIENTS, self.phone.id), kwargs={"broadcast_id": self.broadcast.id},
            )
        queued = Counter(call.args[1] for call in delay.call_args_list)
        queued[self.RECIPIENTS[2]] -= 1  # the failed call queued nothing
        self.assertEqual(failed, [True])
        self.assertEqual(dict(queued), {number: 1 for number in self.RECIPIENTS})


class BroadcastDoubleSubmitTests(TestCase):
    """The broadcast form sent twice in a row (a double click) schedules one broadcast."""

    def setUp(self):
        site = Site.objects.create(domain="double.example", name="double")
        self.user = User.objects.create(email="owner@example.com", site=site)
        SiteProfile.objects.create(site=site, owner=self.user)
        app = App.objects.create(client_id="main", client_secret="s", access_token="app-token")
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=self.user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=self.user)
        self.template = Template.objects.create(id="T1", waba=waba, category="UTILITY", name="hello", lang="en",
                                                status="APPROVED", components=[{"type": "BODY", "text": "Hello"}])
        Knot.objects.filter(waba_phone=self.phone).update(date_end=timezone.now() + timedelta(days=30))
        self.client.force_login(self.user)
        # The form sends the time to the minute.
        self.schedule_at = (timezone.now() + timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M")

    def post(self, recipients):
        data = {"action": "send_message", "phone_id": self.phone.id, "template": self.template.id,
                "recipient_phone": "\n".join(recipients), "schedule_at": self.schedule_at}
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("broadcast-page"), data)

    def test_same_broadcast_twice_scheduled_once(self):
        self.post(["77010000001", "77010000002"])
        self.post(["77010000001", "77010000002"])
        self.assertEqual(TemplateBroadcast.objects.count(), 1)
        self.assertEqual(PeriodicTask.objects.filter(name__startswith="waba-broadcast-").count(), 1)

    def test_other_recipients_scheduled(self):
        self.post(["77010000001"])
        self.post(["77010000002"])
        self.assertEqual(TemplateBroadcast.objects.count(), 2)

    def test_cancelled_on_its_page(self):
        self.post(["77010000001"])
        broadcast = TemplateBroadcast.objects.get()
        self.client.post(reverse("broadcast-details", args=[broadcast.id]), {"action": "cancel_broadcast"})
        broadcast.refresh_from_db()
        self.assertEqual((broadcast.status, broadcast.recipients.get().status), ("cancelled", "cancelled"))
        self.assertFalse(PeriodicTask.objects.get(name__startswith="waba-broadcast-").enabled)


class ScheduledBroadcastBeatTests(TestCase):
    """beat (django_celery_beat DatabaseScheduler) fires a scheduled broadcast once, also when the schedule reloads."""

    def setUp(self):
        clocked = ClockedSchedule.objects.create(clocked_time=timezone.now() - timedelta(seconds=1))
        self.task = PeriodicTask.objects.create(
            name="waba-broadcast-1", task=waba_tasks.send_message.name, clocked=clocked, one_off=True,
            args=json.dumps(["T1", ["77010000001"], 1]), kwargs=json.dumps({"broadcast_id": 1}),
        )
        # close_old_connections() would close the connection of the test transaction.
        patcher = mock.patch("django_celery_beat.schedulers.close_old_connections")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sent = []
        self.scheduler = self.new_scheduler()

    def new_scheduler(self):
        scheduler = DatabaseScheduler(app=celery_app)
        # Its exit hook would sync after the test database is gone.
        self.addCleanup(scheduler._finalize.cancel)
        scheduler.producer = mock.Mock()
        scheduler.apply_async = lambda entry, **kwargs: self.sent.append(entry.name)
        return scheduler

    def broadcasts_sent(self):
        return self.sent.count(self.task.name)

    def test_fired_once(self):
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(self.broadcasts_sent(), 1)

    def test_fired_once_when_another_task_changes(self):
        """OLX and new broadcasts write PeriodicTask rows, and beat reloads the schedule from the database."""
        self.scheduler.tick()
        every_minute = IntervalSchedule.objects.create(every=1, period=IntervalSchedule.MINUTES)
        PeriodicTask.objects.create(name="other", task="separator.olx.tasks.get_threads", interval=every_minute)
        self.scheduler.tick()
        self.scheduler.tick()
        self.assertEqual(self.broadcasts_sent(), 1)

    def test_fired_once_by_a_new_beat(self):
        """beat restarts (deploy, failover) after the broadcast fired."""
        self.scheduler.tick()
        self.scheduler.sync()
        self.new_scheduler().tick()
        self.assertEqual(self.broadcasts_sent(), 1)
