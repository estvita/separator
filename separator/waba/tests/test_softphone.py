"""Browser softphone of numbers with a softphone call_dest (separator.waba.softphone).

Webhook bodies follow Meta's WhatsApp Business Calling API documentation (user-initiated and business-initiated
calls: connect, terminate, call status), not the existing code.
"""

from datetime import timedelta
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from separator.users.models import User
from separator.waba import calling, softphone
from separator.waba import utils as waba_utils
from separator.waba.models import App, Phone, Waba, WebCall, WebCallRecording

WABA_ID = "366634483210360"
PHONE_ID = "436666719526789"
BUSINESS = "13175551399"
CLIENT = "16315553601"
CALL_ID = "wacid.ABGGFjFVU2AfAgo6V-Hc5eCgK5Gh"
OUT_CALL_ID = "wacid.HBgLMTIxODU1NTI4MjgVAgARGCAyODRQIAFRoA"


def _change(value):
    value = {"messaging_product": "whatsapp",
             "metadata": {"phone_number_id": PHONE_ID, "display_phone_number": BUSINESS}, **value}
    return {"object": "whatsapp_business_account",
            "entry": [{"id": WABA_ID, "changes": [{"value": value, "field": "calls"}]}]}


def connect_webhook(call_id=CALL_ID):
    """Call Connect webhook (user-initiated calls, Part 1)."""
    return _change({
        "contacts": [{"profile": {"name": "Alice"}, "wa_id": CLIENT}],
        "calls": [{"id": call_id, "to": BUSINESS, "from": CLIENT, "event": "connect", "timestamp": "1671644824",
                   "session": {"sdp_type": "offer", "sdp": "v=0 offer"}}],
    })


def terminate_webhook(duration=480, call_id=CALL_ID, direction="USER_INITIATED"):
    """Call Terminate webhook (user-initiated calls, Part 4; business-initiated calls, Part 4)."""
    return _change({
        "contacts": [{"profile": {"name": "Alice"}, "wa_id": CLIENT}],
        "calls": [{"id": call_id, "to": BUSINESS, "from": CLIENT, "event": "terminate", "direction": direction,
                   "timestamp": "1749197480", "status": ["Completed"], "start_time": "1671644824",
                   "end_time": "1671644944", "duration": duration}],
    })


def outbound_connect_webhook(opaque, call_id=OUT_CALL_ID):
    """Call Connect webhook of a business-initiated call (business-initiated calls, Part 3)."""
    return _change({
        "contacts": [{"profile": {"name": "Alice"}, "wa_id": CLIENT}],
        "calls": [{"biz_opaque_callback_data": opaque, "session": {"sdp_type": "answer", "sdp": "v=0 answer"},
                   "from": BUSINESS, "id": call_id, "to": CLIENT, "event": "connect", "timestamp": "1749196895",
                   "direction": "BUSINESS_INITIATED"}],
    })


def call_status_webhook(status, call_id=OUT_CALL_ID):
    """Call status webhook: RINGING / ACCEPTED / REJECTED (business-initiated calls, Part 3)."""
    return _change({"statuses": [{"id": call_id, "type": "call", "status": status, "timestamp": "1749197000",
                                  "recipient_id": CLIENT}]})


def process(data):
    entry = data["entry"][0]
    return waba_utils._process_waba_change(data, entry, entry["changes"][0], app_id=None, host=None)


def meta_error(code, message="error"):
    """call_api raises Exception(resp.json()) on a Graph API error."""
    return Exception({"error": {"message": message, "type": "OAuthException", "code": code}})


class SoftphoneTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="meta-app", client_secret="s", access_token="t")
        self.waba = Waba.objects.create(app=app, waba_id=WABA_ID, access_token="t", owner=self.user)
        self.phone = Phone.objects.create(
            phone="+" + BUSINESS, phone_id=PHONE_ID, waba=self.waba, owner=self.user,
            call_dest="twenty", calling="enabled", sip_status="disabled",
        )
        self.operator = softphone.resolve(f"user:{self.user.pk}")
        self.graph = mock.patch("separator.waba.calling.call_api", return_value={"success": True}).start()
        self.push_phone = mock.patch("separator.waba.softphone.push_phone").start()
        self.push_operator = mock.patch("separator.waba.softphone.push_operator").start()
        self.finish_now = mock.patch("separator.waba.tasks.finish_web_call.delay").start()
        self.finish_later = mock.patch("separator.waba.tasks.finish_web_call.apply_async").start()
        self.addCleanup(mock.patch.stopall)

    def graph_actions(self):
        return [c.kwargs["payload"]["action"] for c in self.graph.call_args_list]

    def ring(self):
        process(connect_webhook())
        return WebCall.objects.get(wa_call_id=CALL_ID)


class OperatorTests(SoftphoneTestBase):
    def test_owner_serves_own_web_numbers(self):
        self.assertEqual(self.operator.key, f"user:{self.user.pk}")
        self.assertEqual(self.operator.phone_ids, {self.phone.pk})

    def test_numbers_with_other_destinations_are_not_served(self):
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="pbx")
        self.assertEqual(softphone.resolve(f"user:{self.user.pk}").phone_ids, set())

    def test_unknown_kind_or_inactive_user(self):
        self.assertIsNone(softphone.resolve("nobody:1"))
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertIsNone(softphone.resolve(f"user:{self.user.pk}"))


class IncomingTests(SoftphoneTestBase):
    def test_connect_rings_softphones_of_the_number_and_signals(self):
        with mock.patch.object(softphone.call_ringing, "send_robust", return_value=[]) as ringing:
            result = process(connect_webhook())
        call = WebCall.objects.get()
        self.assertEqual(result["calls"][0]["status"], "ringing")
        self.assertEqual((call.client, call.client_name, call.status), (CLIENT, "Alice", WebCall.Status.RINGING))
        phone_id, event = self.push_phone.call_args.args
        self.assertEqual(phone_id, self.phone.pk)
        self.assertEqual((event["type"], event["sdp"], event["phone"]), ("incoming", "v=0 offer", "+" + CLIENT))
        ringing.assert_called_once_with(sender=WebCall, call=mock.ANY, operators=None)
        self.graph.assert_not_called()

    def test_numbers_of_other_destinations_are_skipped(self):
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="pbx")
        self.assertEqual(process(connect_webhook())["status"], "skipped")
        self.assertFalse(WebCall.objects.exists())

    def test_duplicate_connect_is_ignored(self):
        process(connect_webhook())
        self.assertEqual(process(connect_webhook())["calls"][0]["status"], "duplicate")
        self.assertEqual(self.push_phone.call_count, 1)

    def test_expired_subscription_rejects_without_error(self):
        Phone.objects.filter(pk=self.phone.pk).update(calls_date_end=timezone.now() - timedelta(days=1))
        result = process(connect_webhook())
        call = WebCall.objects.get()
        self.assertEqual(result["calls"][0]["status"], "subscription ended")
        self.assertEqual((call.status, call.note), (WebCall.Status.REJECTED, calling.EXPIRED_NOTE))
        self.assertEqual(self.graph_actions(), ["reject"])
        self.push_phone.assert_not_called()
        self.finish_now.assert_called_once_with(str(call.pk))

    def test_first_operator_takes_the_call(self):
        call = self.ring()
        other = softphone.Operator("twenty:9", "Bob", {self.phone.pk})

        first = softphone.answer(self.operator, str(call.pk), "v=0 answer")
        second = softphone.answer(other, str(call.pk), "v=0 answer")

        call.refresh_from_db()
        self.assertEqual(first, {"type": "accepted", "call_id": str(call.pk)})
        self.assertEqual(second, {"type": "taken", "call_id": str(call.pk)})
        self.assertEqual((call.status, call.operator, call.offer), (WebCall.Status.ANSWERED, self.operator.key, ""))
        self.assertEqual(self.graph_actions(), ["pre_accept", "accept"])
        self.assertEqual(self.graph.call_args.kwargs["payload"]["session"], {"sdp_type": "answer", "sdp": "v=0 answer"})
        self.push_phone.assert_called_with(self.phone.pk, {
            "type": "taken", "call_id": str(call.pk), "operator": self.operator.key,
        })

    def test_operator_without_the_number_cannot_answer(self):
        call = self.ring()
        stranger = softphone.Operator("twenty:9", "Bob", set())
        self.assertEqual(softphone.answer(stranger, str(call.pk), "v=0")["type"], "taken")
        self.graph.assert_not_called()

    def test_terminate_after_answer_waits_for_the_recording(self):
        call = self.ring()
        softphone.answer(self.operator, str(call.pk), "v=0 answer")
        process(terminate_webhook(duration=480))
        call.refresh_from_db()
        self.assertEqual((call.status, call.duration), (WebCall.Status.COMPLETED, 480))
        self.finish_later.assert_called_once_with((str(call.pk),), countdown=softphone.RECORDING_WAIT)

    def test_terminate_without_recording_setting_finishes_now(self):
        Phone.objects.filter(pk=self.phone.pk).update(web_recording=False)
        call = self.ring()
        softphone.answer(self.operator, str(call.pk), "v=0 answer")
        process(terminate_webhook())
        self.finish_later.assert_called_once_with((str(call.pk),), countdown=0)

    def test_unanswered_call_is_missed(self):
        call = self.ring()
        process(terminate_webhook(duration=0))
        call.refresh_from_db()
        self.assertEqual(call.status, WebCall.Status.MISSED)
        self.push_phone.assert_called_with(self.phone.pk, {"type": "ended", "call_id": str(call.pk)})
        self.finish_later.assert_called_once_with((str(call.pk),), countdown=0)

    def test_hangup_terminates_the_answered_call(self):
        call = self.ring()
        softphone.answer(self.operator, str(call.pk), "v=0 answer")
        softphone.hangup(self.operator, str(call.pk))
        self.assertEqual(self.graph_actions(), ["pre_accept", "accept", "terminate"])

    def test_ringing_calls_are_shown_to_a_softphone_that_connects_later(self):
        call = self.ring()
        self.assertEqual([event["call_id"] for event in softphone.ringing_calls(self.operator)], [str(call.pk)])
        softphone.answer(self.operator, str(call.pk), "v=0 answer")
        self.assertEqual(softphone.ringing_calls(self.operator), [])

    def test_lost_softphone_ends_the_call(self):
        call = self.ring()
        softphone.answer(self.operator, str(call.pk), "v=0 answer")
        with mock.patch("separator.waba.softphone.call_alive", return_value=False):
            self.assertEqual(softphone.drop_if_lost(str(call.pk)), {"status": "terminated"})
        call.refresh_from_db()
        self.assertEqual((call.status, call.note), (WebCall.Status.COMPLETED, softphone.LOST_NOTE))
        self.assertEqual(self.graph_actions()[-1], "terminate")


class OutgoingTests(SoftphoneTestBase):
    def setUp(self):
        super().setUp()
        self.graph.return_value = {"messaging_product": "whatsapp", "calls": [{"id": OUT_CALL_ID}]}

    def test_dial_sends_connect_with_the_offer(self):
        result = softphone.dial(self.operator, "+1 (631) 555-3601", "v=0 offer")
        record = WebCall.objects.get()
        self.assertEqual(result, {"type": "dialing", "call_id": str(record.pk)})
        self.assertEqual(self.graph.call_args.kwargs["payload"], {
            "messaging_product": "whatsapp", "to": CLIENT, "action": "connect",
            "session": {"sdp_type": "offer", "sdp": "v=0 offer"}, "biz_opaque_callback_data": str(record.pk),
        })
        self.assertEqual((record.wa_call_id, record.operator), (OUT_CALL_ID, self.operator.key))

    def test_no_call_permission_is_reported(self):
        self.graph.side_effect = meta_error(138006, "No approved call permission")
        result = softphone.dial(self.operator, CLIENT, "v=0 offer")
        record = WebCall.objects.get()
        self.assertEqual((result["type"], result["error"]), ("dial_failed", "permission"))
        self.assertEqual((record.status, record.note), (WebCall.Status.FAILED, calling.DIAL_ERRORS[138006][1]))
        self.finish_now.assert_called_once_with(str(record.pk))

    def test_line_must_belong_to_the_operator(self):
        other = Phone.objects.create(phone="+77010000000", phone_id="999", waba=self.waba, call_dest="twenty")
        self.assertEqual(softphone.dial(self.operator, CLIENT, "v=0", other.pk), {"type": "dial_failed", "error": "line"})

    def test_busy_operator_cannot_dial(self):
        softphone.dial(self.operator, CLIENT, "v=0 offer")
        self.assertEqual(softphone.dial(self.operator, CLIENT, "v=0 offer")["error"], "busy")

    def test_answer_status_and_end_go_to_the_calling_operator(self):
        softphone.dial(self.operator, CLIENT, "v=0 offer")
        record = WebCall.objects.get()

        process(outbound_connect_webhook(str(record.pk)))
        process(call_status_webhook("RINGING"))
        process(call_status_webhook("ACCEPTED"))
        process(terminate_webhook(duration=60, call_id=OUT_CALL_ID, direction="BUSINESS_INITIATED"))

        events = [c.args for c in self.push_operator.call_args_list]
        self.assertEqual(events[0], (self.operator.key, {"type": "remote_answer", "call_id": str(record.pk),
                                                         "sdp": "v=0 answer"}))
        self.assertEqual([event[1]["type"] for event in events[1:]], ["ringing", "accepted"])
        record.refresh_from_db()
        self.assertEqual((record.status, record.duration), (WebCall.Status.COMPLETED, 60))

    def test_client_rejects(self):
        softphone.dial(self.operator, CLIENT, "v=0 offer")
        process(call_status_webhook("REJECTED"))
        record = WebCall.objects.get()
        self.assertEqual((record.status, record.note), (WebCall.Status.REJECTED, calling.REJECTED_NOTE))


class FinishTests(SoftphoneTestBase):
    def test_call_ended_is_sent_once(self):
        call = self.ring()
        process(terminate_webhook(duration=0))
        with mock.patch.object(softphone.call_ended, "send_robust", return_value=[]) as ended:
            self.assertEqual(softphone.finish(str(call.pk))["status"], "finished")
            self.assertEqual(softphone.finish(str(call.pk))["status"], "already finished or still going")
        ended.assert_called_once_with(sender=WebCall, call=mock.ANY)

    def test_a_call_in_progress_is_not_finished(self):
        call = self.ring()
        self.assertEqual(softphone.finish(str(call.pk))["status"], "already finished or still going")

    def test_a_failing_subscriber_does_not_break_the_call(self):
        call = self.ring()
        process(terminate_webhook(duration=0))
        with mock.patch.object(softphone.call_ended, "send_robust", return_value=[("r", RuntimeError("down"))]):
            self.assertEqual(softphone.finish(str(call.pk))["status"], "finished")


class PageTests(SoftphoneTestBase):
    def test_owner_opens_the_page(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("waba-phone"))
        self.assertEqual(response.status_code, 200)
        session = response.context["session"]
        self.assertEqual(softphone.read_session(session), self.operator.key)

    def test_anonymous_is_sent_to_login(self):
        response = self.client.get(reverse("waba-phone"))
        self.assertEqual(response.status_code, 302)

    def test_ticket_opens_the_page_and_allows_the_operators_frames(self):
        operator = softphone.Operator("test:1", "Bob", {self.phone.pk}, ["https://crm.example.com"])
        with mock.patch.dict(softphone._resolvers, {"test": lambda operator_id: operator}):
            response = self.client.get(reverse("waba-phone"), {"t": softphone.make_ticket("test:1")})
        self.assertEqual(response.status_code, 200)
        self.assertIn("https://crm.example.com", response["Content-Security-Policy"])

    # The language codes of config/settings/vendor.py; config/settings/base.py has en-US and ru-RU.
    @override_settings(LANGUAGES=[("en", "English"), ("ru", "Russian")])
    def test_page_follows_the_crm_language_and_theme(self):
        operator = softphone.Operator("test:1", "Bob", {self.phone.pk})
        with mock.patch.dict(softphone._resolvers, {"test": lambda operator_id: operator}):
            for lang, expected in (("ru-RU", "ru"), ("en", "en"), ("fr-FR", "en")):
                response = self.client.get(reverse("waba-phone"), {
                    "t": softphone.make_ticket("test:1"), "lang": lang, "theme": "dark",
                })
                self.assertContains(response, f'<html lang="{expected}" data-bs-theme="dark">')
            response = self.client.get(reverse("waba-phone"), {"t": softphone.make_ticket("test:1"), "theme": "x"})
        self.assertNotContains(response, "data-bs-theme")

    def test_twenty_frame_leaves_the_site_link_to_the_app(self):
        def page(key, **params):
            operator = softphone.Operator(key, "Bob", {self.phone.pk})
            with mock.patch.dict(softphone._resolvers, {key.partition(":")[0]: lambda operator_id: operator}):
                return self.client.get(reverse("waba-phone"), {"t": softphone.make_ticket(key), **params})

        link = 'target="_blank" rel="noopener">testserver</a>'
        self.assertNotContains(page("twenty:1", embedded="1"), "testserver</")
        self.assertContains(page("twenty:1"), link)
        self.assertContains(page("amo:1:2", embedded="1"), link)

    def test_bad_ticket_is_refused(self):
        response = self.client.get(reverse("waba-phone"), {"t": "forged"})
        self.assertEqual(response.status_code, 403)

    def test_session_api_gives_the_socket_and_lines(self):
        response = self.client.post(
            reverse("waba-phone-session"), HTTP_X_PHONE_SESSION=softphone.make_session(self.operator.key)
        )
        data = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(softphone.read_ws_ticket(data["ws_url"].split("ticket=")[1]), self.operator.key)
        self.assertEqual(data["lines"], [{"id": self.phone.pk, "phone": "+" + BUSINESS, "record": True}])
        self.assertTrue(data["ws_url"].startswith("/ws/waba/phone/?ticket="))

    def test_session_api_refuses_without_a_session(self):
        self.assertEqual(self.client.post(reverse("waba-phone-session")).status_code, 401)


class RecordingTests(SoftphoneTestBase):
    def upload(self, call, operator_key=None):
        return self.client.post(
            reverse("waba-phone-recording-upload", args=[call.pk]),
            {"file": SimpleUploadedFile("call.webm", b"webm", content_type="audio/webm")},
            HTTP_X_PHONE_SESSION=softphone.make_session(operator_key or self.operator.key),
        )

    def answered(self):
        call = self.ring()
        softphone.answer(self.operator, str(call.pk), "v=0 answer")
        return call

    def test_upload_after_the_end_finishes_the_call(self):
        call = self.answered()
        process(terminate_webhook())
        with mock.patch("separator.waba.softphone_views.remux_webm", return_value=b"fixed"):
            response = self.upload(call)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(bytes(WebCallRecording.objects.get(call=call).data), b"fixed")
        self.finish_now.assert_called_once_with(str(call.pk))

    def test_upload_during_the_call_waits_for_the_webhook(self):
        call = self.answered()
        with mock.patch("separator.waba.softphone_views.remux_webm", return_value=b"fixed"):
            self.upload(call)
        self.finish_now.assert_not_called()

    def test_only_the_operator_of_the_call_uploads(self):
        call = self.answered()
        self.assertEqual(self.upload(call, "user:999999").status_code, 401)

    def test_recording_disabled(self):
        call = self.answered()
        Phone.objects.filter(pk=self.phone.pk).update(web_recording=False)
        self.assertEqual(self.upload(call).status_code, 403)

    def test_signed_link_serves_the_recording(self):
        call = self.answered()
        softphone.save_recording(call, b"audio")
        url = softphone.recording_url(call, "dev.example.com")
        self.assertTrue(url.startswith("https://dev.example.com/waba/phone/api/recording/?t="))
        response = self.client.get(url.replace("https://dev.example.com", ""))
        self.assertEqual((response.status_code, response.content), (200, b"audio"))
        self.assertEqual(self.client.get(reverse("waba-phone-recording"), {"t": "forged"}).status_code, 403)

    def test_no_link_without_a_recording(self):
        self.assertIsNone(softphone.recording_url(self.answered(), "dev.example.com"))

    def test_old_recordings_are_removed(self):
        call = self.answered()
        softphone.save_recording(call, b"audio")
        WebCallRecording.objects.update(created_at=timezone.now() - timedelta(days=3))
        other = WebCall.objects.create(phone=self.phone, client=CLIENT)
        softphone.save_recording(other, b"new")
        self.assertEqual(list(WebCallRecording.objects.values_list("call_id", flat=True)), [other.pk])


class RoutingTests(TestCase):
    def test_websocket_route(self):
        from separator.waba.routing import websocket_urlpatterns

        self.assertEqual([p.pattern.regex.pattern for p in websocket_urlpatterns], [r"ws/waba/phone/$"])
