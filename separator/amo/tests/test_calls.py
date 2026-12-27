"""WhatsApp calls in amoCRM: the widget is a softphone of separator.waba.softphone (engine tests:
separator/waba/tests/test_softphone.py). Webhook payloads follow the Meta Calling API docs (Call Connect / Call Terminate
webhooks); amoCRM requests follow POST /api/v2/events (phone_call), POST /api/v4/calls and
POST /api/v4/leads/unsorted/sip."""

import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.conf import settings
from django.contrib.sites.models import Site
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from separator.amo import auth, calls, client, tasks
from separator.amo.models import Account, AccountUser, App, Installation, Route
from separator.amo.target import AmoChatTarget
from separator.users.models import User
from separator.waba import softphone
from separator.waba import utils as waba_utils
from separator.waba.models import App as WabaApp
from separator.waba.models import Phone, Waba, WebCall, WebCallRecording

# Leads for the vendor's own Bitrix24 come from the private separator.home module.
needs_home = skipUnless("separator.home" in settings.INSTALLED_APPS, "separator.home is not installed")

WABA_ID = "366634483210360"
PHONE_ID = "436666719526789"
BUSINESS = "13175551399"
CLIENT = "16315553601"
CALL_ID = "wacid.ABGGFjFVU2AfAgo6V-Hc5eCgK5Gh"
SECRET = "test-secret"
CLIENT_UUID = "fb7739d6-0bf1-4d53-a718-bc2474d3388e"
DRIVE = "https://drive-b.amocrm.ru"
DRIVE_LINK = f"{DRIVE}/download/2113fd3d-01e2-5e9c-bbc0-80a37430fbfe/9f0969a4-bc7e-442a-8546-9d363624f092/call.webm"


def connect_webhook(call_id=CALL_ID):
    """Call Connect webhook (Meta docs, user-initiated calls, Part 1)."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": WABA_ID,
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": PHONE_ID, "display_phone_number": BUSINESS},
                    "contacts": [{"profile": {"name": "Alice"}, "wa_id": CLIENT}],
                    "calls": [{
                        "id": call_id,
                        "to": BUSINESS,
                        "from": CLIENT,
                        "event": "connect",
                        "timestamp": "1671644824",
                        "session": {"sdp_type": "offer", "sdp": "v=0 offer"},
                    }],
                },
                "field": "calls",
            }],
        }],
    }


def terminate_webhook(duration=480, call_id=CALL_ID):
    """Call Terminate webhook (Meta docs, user-initiated calls, Part 4)."""
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": WABA_ID,
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"phone_number_id": PHONE_ID, "display_phone_number": BUSINESS},
                    "contacts": [{"profile": {"name": "Alice"}, "wa_id": CLIENT}],
                    "calls": [{
                        "id": call_id,
                        "to": BUSINESS,
                        "from": CLIENT,
                        "event": "terminate",
                        "direction": "USER_INITIATED",
                        "timestamp": "1749197480",
                        "status": ["Completed"],
                        "start_time": "1671644824",
                        "end_time": "1671644944",
                        "duration": duration,
                    }],
                },
                "field": "calls",
            }],
        }],
    }


def process(data):
    entry = data["entry"][0]
    return waba_utils._process_waba_change(data, entry, entry["changes"][0], app_id=None, host=None)


def jwt(claims, secret=SECRET):
    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    head, body = enc({"alg": "HS256", "typ": "JWT"}), enc(claims)
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"




def widget_token(user_id=501):
    now = int(time.time())
    return jwt({"client_uuid": CLIENT_UUID, "account_id": 33397378, "user_id": user_id,
                "iat": now, "nbf": now, "exp": now + 1800})


class AmoTestBase(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="owner@example.com")
        site = Site.objects.create(domain="dev.example.com", name="dev")
        waba_app = WabaApp.objects.create(client_id="meta-app", client_secret="s", access_token="t")
        self.waba = Waba.objects.create(app=waba_app, waba_id=WABA_ID, access_token="t", owner=self.user)
        self.app = App.objects.create(
            name="separator", code="separator", client_id=CLIENT_UUID, client_secret=SECRET, site=site, telephony=True
        )
        account = Account.objects.create(account_id=33397378, subdomain="separator", domain="separator.amocrm.ru")
        self.installation = Installation.objects.create(
            app=self.app, account=account, owner=self.user, access_token="access", refresh_token="refresh",
            expires_at=timezone.now() + timedelta(hours=10),
        )
        self.phone = Phone.objects.create(
            phone="+" + BUSINESS, phone_id=PHONE_ID, waba=self.waba, owner=self.user,
            call_dest="amo", calling="enabled", sip_status="disabled", srtp_key_exchange_protocol="DTLS",
        )
        self.route = Route.objects.create(phone=self.phone, installation=self.installation)
        self.graph = mock.patch("separator.waba.calling.call_api", return_value={"success": True}).start()
        self.push_phone = mock.patch("separator.waba.softphone.push_phone").start()
        self.push_operator = mock.patch("separator.waba.softphone.push_operator").start()
        self.online = mock.patch("separator.waba.softphone.is_online", return_value=False).start()
        self.ring_all = mock.patch("separator.waba.tasks.ring_web_call_all.apply_async").start()
        self.notify = mock.patch("separator.amo.tasks.notify_call.delay").start()
        self.log_delay = mock.patch("separator.amo.tasks.log_call.delay").start()
        self.find = mock.patch("separator.amo.client.find_contact", return_value=None).start()
        self.addCleanup(mock.patch.stopall)

    def operator(self, user_id=501):
        return softphone.resolve(calls.operator_key(self.installation.pk, user_id))

    def ring(self):
        process(connect_webhook())
        return WebCall.objects.get(wa_call_id=CALL_ID)

    def finished_call(self, duration=30):
        call = self.ring()
        softphone.answer(self.operator(), str(call.pk), "v=0 answer")
        with mock.patch("separator.waba.tasks.finish_web_call.apply_async"):
            process(terminate_webhook(duration=duration))
        call.refresh_from_db()
        return call


class AmoOperatorTests(AmoTestBase):
    def test_widget_user_serves_the_routed_numbers(self):
        AccountUser.objects.create(account=self.installation.account, amo_user_id=501, user=self.user)
        operator = self.operator()
        self.assertEqual(operator.key, f"amo:{self.installation.pk}:501")
        self.assertEqual(operator.phone_ids, {self.phone.pk})
        self.assertEqual(operator.name, "owner@example.com")
        self.assertEqual(self.operator(777).name, "amoCRM 777")

    def test_route_works_only_for_softphone_numbers(self):
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="pbx")
        self.assertEqual(self.operator().phone_ids, set())

    def test_removed_integration_has_no_operators(self):
        Installation.objects.filter(pk=self.installation.pk).update(active=False)
        self.assertIsNone(self.operator())
        self.assertEqual(calls.parse_operator("amo:5:77"), ("5", 77))
        self.assertEqual(calls.parse_operator("user:5"), (None, None))

    def test_widget_ticket_points_to_the_softphone(self):
        resp = self.client.post("/amo/widget/ticket/", HTTP_X_AUTH_TOKEN=widget_token())
        self.assertEqual(resp.status_code, 200)
        url = resp.json()["ws_url"]
        self.assertIn("/ws/waba/phone/?ticket=", url)
        ticket = url.split("ticket=", 1)[1]
        self.assertEqual(softphone.read_ws_ticket(ticket), f"amo:{self.installation.pk}:501")

    def test_disconnect_hook_closes_open_widgets(self):
        keys = [f"amo:{self.installation.pk}:501"]
        signature = hmac.new(SECRET.encode(), f"{CLIENT_UUID}|33397378".encode(), hashlib.sha256).hexdigest()
        with mock.patch("separator.waba.softphone.online_operators", return_value=keys) as online:
            resp = self.client.get("/api/amo/", {
                "account_id": "33397378", "client_uuid": CLIENT_UUID, "signature": signature,
            })
        self.assertEqual(resp.status_code, 200)
        online.assert_called_once_with(f"amo:{self.installation.pk}:")
        self.push_operator.assert_called_once_with(keys[0], {"type": "uninstalled"})
        self.installation.refresh_from_db()
        self.assertFalse(self.installation.active)
        self.assertFalse(self.installation.refresh_token)

        bad = self.client.get("/api/amo/", {
            "account_id": "33397378", "client_uuid": CLIENT_UUID, "signature": "0" * 64,
        })
        self.assertEqual(bad.status_code, 403)


class AmoRingTests(AmoTestBase):
    """Routing all / responsible and the amoCRM incoming call card."""

    def test_all_rings_every_softphone_and_notifies_every_user(self):
        call = self.ring()
        self.assertEqual(self.push_phone.call_args.args[0], self.phone.pk)
        self.notify.assert_called_once_with(str(call.pk), None)
        self.ring_all.assert_not_called()

    def test_responsible_online_rings_first(self):
        Route.objects.filter(pk=self.route.pk).update(routing="responsible", responsible_timeout=12)
        self.find.return_value = {"id": 1, "responsible_user_id": 777}
        self.online.return_value = True

        call = self.ring()

        self.assertEqual(self.find.call_args.args[1], "+" + CLIENT)
        key = f"amo:{self.installation.pk}:777"
        self.online.assert_called_with(key)
        self.assertEqual(self.push_operator.call_args.args[0], key)
        self.assertEqual(self.push_operator.call_args.args[1]["sdp"], "v=0 offer")
        self.push_phone.assert_not_called()
        self.notify.assert_called_once_with(str(call.pk), [777])
        self.ring_all.assert_called_once_with((str(call.pk),), countdown=12)

    def test_responsible_offline_or_unknown_rings_everyone(self):
        Route.objects.filter(pk=self.route.pk).update(routing="responsible")
        self.find.return_value = {"id": 1, "responsible_user_id": 777}
        self.ring()
        self.push_phone.assert_called_once()
        self.ring_all.assert_not_called()

    def test_contact_lookup_failure_rings_everyone(self):
        Route.objects.filter(pk=self.route.pk).update(routing="responsible")
        self.find.side_effect = client.AmoError(500, "down")
        self.ring()
        self.push_phone.assert_called_once()

    def test_removed_integration_still_rings_other_softphones(self):
        Installation.objects.filter(pk=self.installation.pk).update(active=False)
        self.ring()
        self.push_phone.assert_called_once()
        self.notify.assert_not_called()

    def test_notify_call_sends_phone_call_event(self):
        call = self.ring()
        with mock.patch("separator.amo.client.request", return_value={}) as amo:
            tasks.notify_call(str(call.pk))
        self.assertEqual(amo.call_args.args[1:3], ("POST", "/api/v2/events/"))
        self.assertEqual(amo.call_args.kwargs["json"], {"add": [{"type": "phone_call", "phone_number": CLIENT}]})

    def test_tasks_of_the_previous_release_are_skipped(self):
        with mock.patch("separator.amo.client.request") as amo:
            self.assertEqual(tasks.notify_call("00000000-0000-0000-0000-000000000000")["status"], "skipped")
            self.assertEqual(tasks.log_call("00000000-0000-0000-0000-000000000000")["status"], "no amoCRM route")
            self.assertEqual(tasks.ring_all("x"), {"status": "skipped"})
            self.assertEqual(tasks.check_alive("x"), {"status": "skipped"})
        amo.assert_not_called()


class AmoLogTests(AmoTestBase):
    """The finished call goes to the amoCRM call log."""

    def test_finished_call_is_logged_once_with_operator(self):
        call = self.finished_call(duration=480)
        with mock.patch("separator.waba.softphone.recording_url", return_value=None):
            softphone.finish(str(call.pk))
            softphone.finish(str(call.pk))
        self.log_delay.assert_called_once_with(str(call.pk))

        with mock.patch("separator.amo.client.request", return_value={}) as amo:
            tasks.log_call(str(call.pk))
        method, path = amo.call_args.args[1:3]
        item = amo.call_args.kwargs["json"][0]
        self.assertEqual((method, path), ("POST", "/api/v4/calls"))
        self.assertEqual((item["direction"], item["uniq"], item["duration"], item["phone"]),
                         ("inbound", CALL_ID, 480, CLIENT))
        self.assertEqual((item["call_status"], item["call_responsible"], item["source"]), (4, 501, "separator"))
        self.assertNotIn("link", item)

    def test_call_answered_elsewhere_has_no_responsible_amo_user(self):
        call = self.ring()
        WebCall.objects.filter(pk=call.pk).update(operator=f"user:{self.user.pk}", status="completed", duration=5)
        call.refresh_from_db()
        self.assertNotIn("call_responsible", tasks.call_payload(call, self.installation))

    def test_number_without_route_is_not_logged(self):
        call = self.finished_call()
        self.route.delete()
        softphone.finish(str(call.pk))
        self.log_delay.assert_not_called()

    def test_log_creates_contact_for_unknown_number(self):
        call = self.finished_call()
        not_found = client.AmoError(400, {"errors": [{"title": "Entity not found", "status": 263}]})
        with mock.patch("separator.amo.client.log_call", side_effect=[not_found, {"ok": True}]) as log, \
                mock.patch("separator.amo.client.create_contact", return_value={"id": 5}) as create:
            self.assertEqual(tasks.log_call(str(call.pk)), {"ok": True})
        self.assertEqual(create.call_args.args[1:], ("+" + CLIENT, "Alice"))
        self.assertEqual(log.call_count, 2)

    def test_log_without_contact_creation_is_skipped(self):
        Route.objects.filter(pk=self.route.pk).update(unknown_number="nothing")
        call = self.finished_call()
        not_found = client.AmoError(400, {"errors": [{"title": "Entity not found", "status": 263}]})
        with mock.patch("separator.amo.client.log_call", side_effect=[not_found]), \
                mock.patch("separator.amo.client.create_contact") as create:
            self.assertEqual(tasks.log_call(str(call.pk))["status"], "skipped")
        create.assert_not_called()

    def test_unknown_incoming_call_goes_to_unsorted(self):
        """POST /api/v4/leads/unsorted/sip (unsorted-api): source, lead + contact, sip metadata."""
        Route.objects.filter(pk=self.route.pk).update(unknown_number="unsorted")
        call = self.finished_call()
        not_found = client.AmoError(400, {"errors": [{"title": "Entity not found", "status": 263}]})
        with mock.patch("separator.amo.client.log_call", side_effect=[not_found]) as log, \
                mock.patch("separator.amo.client.request", return_value={"_total_items": 1}) as request, \
                mock.patch("separator.amo.client.create_contact") as create:
            self.assertEqual(tasks.log_call(str(call.pk)), {"_total_items": 1})
        create.assert_not_called()
        self.assertEqual(log.call_count, 1)
        method, path = request.call_args.args[1:3]
        self.assertEqual((method, path), ("POST", "/api/v4/leads/unsorted/sip"))
        item = request.call_args.kwargs["json"][0]
        self.assertEqual(set(item), {"source_name", "source_uid", "created_at", "_embedded", "metadata"})
        contact = item["_embedded"]["contacts"][0]
        self.assertEqual(contact["name"], "Alice")
        self.assertEqual(contact["custom_fields_values"][0]["values"][0]["value"], "+" + CLIENT)
        self.assertEqual(len(item["_embedded"]["leads"]), 1)
        meta = item["metadata"]
        self.assertEqual((meta["phone"], meta["uniq"], meta["duration"], meta["call_responsible"]),
                         ("+" + CLIENT, call.wa_call_id, 30, 501))
        self.assertIs(meta["is_call_event_needed"], True)
        for key in ("service_code", "called_at", "from"):
            self.assertIn(key, meta)

    def test_unknown_outgoing_call_gets_contact_not_unsorted(self):
        Route.objects.filter(pk=self.route.pk).update(unknown_number="unsorted")
        call = self.finished_call()
        WebCall.objects.filter(pk=call.pk).update(direction="outbound")
        not_found = client.AmoError(400, {"errors": [{"title": "Entity not found", "status": 263}]})
        with mock.patch("separator.amo.client.log_call", side_effect=[not_found, {"ok": True}]), \
                mock.patch("separator.amo.client.add_unsorted_sip") as unsorted, \
                mock.patch("separator.amo.client.create_contact", return_value={"id": 5}) as create:
            self.assertEqual(tasks.log_call(str(call.pk)), {"ok": True})
        unsorted.assert_not_called()
        create.assert_called_once()

    def test_refused_outgoing_call_is_logged_without_whatsapp_id(self):
        call = WebCall.objects.create(phone=self.phone, direction="outbound", client=CLIENT, status="failed",
                                      operator=f"amo:{self.installation.pk}:501", note="No permission",
                                      ended_at=timezone.now())
        payload = tasks.call_payload(call, self.installation)
        self.assertEqual((payload["uniq"], payload["call_status"], payload["call_result"]),
                         (str(call.pk), tasks.STATUS_NOT_REACHED, "No permission"))

    def logged(self, contact_name):
        call = self.finished_call()
        logged = {"_embedded": {"calls": [{"id": 1, "entity_id": 67, "entity_type": "contact"}]}}

        def amo(installation, method, path, **kwargs):
            if path == "/api/v4/calls":
                return logged
            if method == "GET":
                return {"id": 67, "name": contact_name}
            return {"id": 67}

        with mock.patch("separator.amo.client.request", side_effect=amo) as request:
            tasks.log_call(str(call.pk))
        return [(c.args[1], c.args[2], c.kwargs.get("json")) for c in request.call_args_list]

    def test_nameless_contact_gets_whatsapp_name(self):
        self.assertIn(("PATCH", "/api/v4/contacts/67", {"name": "Alice"}), self.logged(""))

    def test_named_contact_is_not_renamed(self):
        self.assertFalse([r for r in self.logged("Иван Петров") if r[0] == "PATCH"])

    def test_naming_failure_does_not_fail_logged_call(self):
        call = self.finished_call()
        logged = {"_embedded": {"calls": [{"id": 1, "entity_id": 67, "entity_type": "contact"}]}}

        def amo(installation, method, path, **kwargs):
            if path == "/api/v4/calls":
                return logged
            if method == "GET":
                return {"id": 67, "name": ""}
            raise client.AmoError(400, {"errors": {"67": "Contact not found"}})

        with mock.patch("separator.amo.client.request", side_effect=amo):
            self.assertEqual(tasks.log_call(str(call.pk)), logged)


class AmoRecordingTests(AmoTestBase):
    """The widget uploads the browser recording; the call log puts it into the amoCRM file storage (Files API:
    account drive_url, upload session, parts by next_url, file model with _links.download.href)."""

    @staticmethod
    def fake_ffmpeg(args, **kwargs):
        with open(args[-1], "wb") as fh:
            fh.write(b"remuxed-webm")

    def upload(self, call, user_id=501):
        with mock.patch("separator.waba.softphone_views.subprocess.run", side_effect=self.fake_ffmpeg):
            return self.client.post(
                f"/amo/calls/{call.pk}/recording/",
                {"file": SimpleUploadedFile("call.webm", b"webm", content_type="audio/webm")},
                HTTP_X_AUTH_TOKEN=widget_token(user_id),
            )

    @staticmethod
    def response(data):
        resp = mock.Mock(status_code=200, content=b"{}")
        resp.json.return_value = data
        return resp

    def test_upload_file_follows_files_api(self):
        replies = [
            self.response({"drive_url": DRIVE}),
            self.response({"session_id": 7, "upload_url": f"{DRIVE}/upload/t1", "max_file_size": 314572800,
                           "max_part_size": 4}),
            self.response({"session_id": 7, "next_url": f"{DRIVE}/upload/t2"}),
            self.response({"uuid": "f1", "name": "x", "_links": {"download": {"href": DRIVE_LINK}}}),
        ]
        with mock.patch("separator.amo.client.requests.request", side_effect=replies) as http:
            result = client.upload_file(self.installation, "x.mp3", b"123456", "audio/mpeg")

        self.assertEqual(result["_links"]["download"]["href"], DRIVE_LINK)
        sent = [(c.args[0], c.args[1], c.kwargs.get("params"), c.kwargs.get("json"), c.kwargs.get("data"))
                for c in http.call_args_list]
        self.assertEqual(sent, [
            ("GET", "https://separator.amocrm.ru/api/v4/account", {"with": "drive_url"}, None, None),
            ("POST", f"{DRIVE}/v1.0/sessions", None,
             {"file_name": "x.mp3", "file_size": 6, "content_type": "audio/mpeg"}, None),
            ("POST", f"{DRIVE}/upload/t1", None, None, b"1234"),
            ("POST", f"{DRIVE}/upload/t2", None, None, b"56"),
        ])
        self.assertTrue(all(c.kwargs["headers"] == {"Authorization": "Bearer access"} for c in http.call_args_list))

    def test_upload_after_terminate_finishes_the_call(self):
        call = self.finished_call()
        with mock.patch("separator.waba.tasks.finish_web_call.delay") as finish:
            resp = self.upload(call)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(bytes(WebCallRecording.objects.get(call=call).data), b"remuxed-webm")
        finish.assert_called_once_with(str(call.pk))

    def test_upload_before_terminate_waits_for_terminate(self):
        call = self.ring()
        softphone.answer(self.operator(), str(call.pk), "v=0 answer")
        with mock.patch("separator.waba.tasks.finish_web_call.delay") as finish:
            self.assertEqual(self.upload(call).status_code, 200)
        finish.assert_not_called()

    def test_only_the_answering_user_uploads(self):
        call = self.finished_call()
        self.assertEqual(self.upload(call, user_id=502).status_code, 404)

    def test_upload_refused_when_recording_is_disabled(self):
        call = self.finished_call()
        Phone.objects.filter(pk=self.phone.pk).update(web_recording=False)
        self.assertEqual(self.upload(call).status_code, 403)

    def test_log_puts_the_recording_into_amo_storage(self):
        call = self.finished_call()
        WebCallRecording.objects.create(call=call, data=b"remuxed-webm")
        stored = {"uuid": "f1", "_links": {"download": {"href": DRIVE_LINK}}}
        with mock.patch("separator.amo.client.upload_file", return_value=stored) as upload, \
                mock.patch("separator.amo.client.request", return_value={}) as amo:
            tasks.log_call(str(call.pk))
        self.assertEqual(upload.call_args.args[1:], (f"{call.pk}.webm", b"remuxed-webm", "audio/webm"))
        item = amo.call_args.kwargs["json"][0]
        self.assertEqual((item["call_status"], item["call_result"], item["link"]),
                         (tasks.STATUS_HELD, tasks.HELD_NOTE, DRIVE_LINK))


class AmoPhonePageTests(AmoTestBase):
    """Calls tab of the WABA phone page: destination amo with the amoCRM account of the number."""

    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.url = f"/waba/phone/{PHONE_ID}/"

    def save(self, call_dest="amo", **data):
        with mock.patch("separator.waba.tasks.call_management") as manage:
            self.client.post(self.url, {"action": "update_calling", "call_dest": call_dest, "web_recording": "on",
                                        **data})
        return manage

    def test_page_offers_the_account_of_the_amo_destination(self):
        page = self.client.get(self.url)
        self.assertContains(page, '<option value="amo" selected>')
        self.assertContains(page, 'name="crm_account_amo"')
        self.assertContains(page, f'<option value="{self.installation.pk}" selected>')
        self.assertNotContains(page, '<option value="web"')

    def test_current_account_is_kept(self):
        manage = self.save(crm_account_amo=str(self.installation.pk))
        manage.assert_called_once_with(self.phone.pk)
        self.assertEqual(Route.objects.get(phone=self.phone).installation, self.installation)

    def test_account_choice_connects_amo(self):
        self.route.delete()
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="disabled", calling="disabled")
        self.save(crm_account_amo=str(self.installation.pk))
        self.assertEqual(Route.objects.get(phone=self.phone).installation, self.installation)
        self.phone.refresh_from_db()
        self.assertEqual((self.phone.call_dest, self.phone.srtp_key_exchange_protocol), ("amo", "DTLS"))

    def test_foreign_or_missing_account_is_refused(self):
        self.route.delete()
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="disabled", calling="disabled")
        foreign = Installation.objects.create(
            app=self.app, account=Account.objects.create(account_id=7, subdomain="x", domain="x.amocrm.ru"),
            owner=User.objects.create(email="other@example.com"),
        )
        for data in ({"crm_account_amo": str(foreign.pk)}, {"crm_account_amo": "not-a-uuid"}, {}):
            self.save(**data).assert_not_called()
        self.assertFalse(Route.objects.filter(phone=self.phone).exists())
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.call_dest, "disabled")

    def test_switching_to_twenty_removes_the_amo_route(self):
        from separator.twenty.models import TwentyAccount, TwentyCallRoute

        account = TwentyAccount.objects.create(
            owner=self.user, workspace_id="c61860d5-9378-4ac8-ae5e-5621da986ba8", instance_url="https://crm.example.com",
            ingest_url="https://crm.example.com/webhooks/server/x/y",
        )
        self.save(call_dest="twenty", crm_account_twenty=str(account.pk))
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.call_dest, "twenty")
        self.assertEqual(TwentyCallRoute.objects.get(phone=self.phone).account, account)
        self.assertFalse(Route.objects.filter(phone=self.phone).exists())


class AmoTokenTests(AmoTestBase):
    def test_expired_access_token_is_refreshed_before_request(self):
        Installation.objects.filter(pk=self.installation.pk).update(expires_at=timezone.now())
        self.installation.refresh_from_db()
        token_resp = mock.Mock(status_code=200, json=lambda: {
            "access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 86400,
        })
        api_resp = mock.Mock(status_code=200, content=b"{}", json=lambda: {})
        with mock.patch("separator.amo.client.requests.post", return_value=token_resp) as post, \
                mock.patch("separator.amo.client.requests.request", return_value=api_resp) as req:
            client.log_call(self.installation, [{}])

        body = post.call_args.kwargs["json"]
        self.assertEqual((body["grant_type"], body["refresh_token"]), ("refresh_token", "refresh"))
        self.assertEqual(body["redirect_uri"], "https://dev.example.com/amo/oauth/separator/")
        self.assertEqual(req.call_args.kwargs["headers"]["Authorization"], "Bearer new-access")
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.refresh_token, "new-refresh")

    def test_disposable_token(self):
        now = int(time.time())
        claims = {"client_uuid": CLIENT_UUID, "account_id": 33397378, "user_id": 501,
                  "iat": now, "nbf": now, "exp": now + 1800}
        app, parsed = auth.verify_disposable_token(jwt(claims))
        self.assertEqual((app, parsed["user_id"]), (self.app, 501))

        with self.assertRaises(auth.InvalidToken):
            auth.verify_disposable_token(jwt(claims, secret="other"))
        with self.assertRaises(auth.InvalidToken):
            auth.verify_disposable_token(jwt({**claims, "exp": now - 3600}))


class AmoAccountPagesTests(AmoTestBase):
    def test_list_like_portals(self):
        self.client.force_login(self.user)
        page = self.client.get("/amo/")
        self.assertContains(page, f"/amo/{self.installation.pk}/")
        self.assertContains(page, "+" + BUSINESS)

    # The language codes of config/settings/vendor.py; config/settings/base.py has en-US and ru-RU.
    @override_settings(LANGUAGES=[("en", "English"), ("ru", "Russian")])
    def test_cabinet_in_english_under_language_prefix(self):
        """The language switcher adds /en to the path; external amo paths keep working without a prefix."""
        self.client.force_login(self.user)
        en = self.client.get("/en/amo/")
        self.assertEqual(en.status_code, 200)
        self.assertEqual(en.wsgi_request.LANGUAGE_CODE, "en")
        self.assertContains(en, f"/en/amo/{self.installation.pk}/")
        self.assertEqual(self.client.get(f"/en/amo/{self.installation.pk}/").status_code, 200)
        ru = self.client.get("/amo/")
        self.assertEqual(ru.wsgi_request.LANGUAGE_CODE, "ru")
        self.assertContains(ru, f"/amo/{self.installation.pk}/")

    def test_owner_saves_settings_of_each_number(self):
        other_phone = Phone.objects.create(phone="+15550000002", phone_id="PID2", waba=self.waba, owner=self.user,
                                           call_dest="amo", calling="enabled", sip_status="disabled")
        other_route = Route.objects.create(phone=other_phone, installation=self.installation)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(f"/amo/{self.installation.pk}/"), "+15550000002")

        resp = self.client.post(f"/amo/{self.installation.pk}/", {
            "route": self.route.pk, "routing": "responsible", "responsible_timeout": "99", "unknown_number": "unsorted",
        })
        self.assertEqual(resp.status_code, 302)
        self.route.refresh_from_db()
        other_route.refresh_from_db()
        self.assertEqual((self.route.routing, self.route.responsible_timeout), ("responsible", 40))
        self.assertEqual(self.route.unknown_number, "unsorted")
        self.phone.refresh_from_db()
        other_phone.refresh_from_db()
        self.assertFalse(self.phone.web_recording)
        self.assertEqual((other_route.routing, other_phone.web_recording), ("all", True))

    def test_other_user_cannot_see_or_change(self):
        other = User.objects.create(email="other@example.com")
        self.client.force_login(other)
        self.assertNotContains(self.client.get("/amo/"), "separator.amocrm.ru")
        self.assertEqual(self.client.get(f"/amo/{self.installation.pk}/").status_code, 404)
        resp = self.client.post(f"/amo/{self.installation.pk}/", {"route": self.route.pk, "routing": "responsible"})
        self.assertEqual(resp.status_code, 404)
        self.route.refresh_from_db()
        self.assertEqual(self.route.routing, "all")

class AmoLinkingTests(AmoTestBase):
    """Binding an amoCRM installation to a separator.biz user: signed state and the widget link."""

    def setUp(self):
        super().setUp()
        Installation.objects.filter(pk=self.installation.pk).update(owner=None)
        self.installation.account.owner = None
        self.installation.account.save(update_fields=["owner"])
        self.other = User.objects.create(email="other@example.com")

    def oauth(self, state=""):
        tokens = {"access_token": "a", "refresh_token": "r", "expires_in": 86400}
        # GET /api/v4/account: current_user_id is the user the token belongs to (amoCRM docs, account-info).
        account = {"id": 33397378, "subdomain": "separator", "amojo_id": "x", "current_user_id": 501}
        with mock.patch("separator.amo.client.exchange_code", return_value=tokens), \
                mock.patch("separator.amo.client.get_account", return_value=account):
            return self.client.get("/amo/oauth/separator/", {
                "code": "c", "referer": "separator.amocrm.ru", "state": state,
            })

    def test_install_from_site_links_granting_amo_user(self):
        from django.core import signing
        from separator.amo.models import AccountUser
        self.oauth(state=signing.dumps(self.other.pk, salt="amo-connect"))
        link = AccountUser.objects.get(account=self.installation.account, amo_user_id=501)
        self.assertEqual(link.user, self.other)

    def test_market_install_links_no_amo_user(self):
        from separator.amo.models import AccountUser
        self.oauth()
        self.assertFalse(AccountUser.objects.exists())

    @needs_home
    def test_install_from_site_makes_bitrix_lead(self):
        from django.core import signing
        User.objects.filter(pk=self.other.pk).update(phone_number="+77011234567")
        with mock.patch("separator.home.tasks.prepare_lead.delay") as lead:
            self.oauth(state=signing.dumps(self.other.pk, salt="amo-connect"))
        lead.assert_called_once_with(self.other.pk, "App installed: separator")

    @needs_home
    def test_install_without_phone_defers_lead_to_profile(self):
        from django.core import signing
        with mock.patch("separator.home.tasks.prepare_lead.delay") as lead:
            self.oauth(state=signing.dumps(self.other.pk, salt="amo-connect"))
        lead.assert_not_called()
        self.assertEqual(self.client.session["installed_app"], "separator")

    @needs_home
    def test_market_install_makes_no_lead(self):
        with mock.patch("separator.home.tasks.prepare_lead.delay") as lead:
            self.oauth()
        lead.assert_not_called()

    def test_existing_amo_user_link_is_kept(self):
        from django.core import signing
        from separator.amo.models import AccountUser
        AccountUser.objects.create(account=self.installation.account, amo_user_id=501, user=self.user)
        self.oauth(state=signing.dumps(self.other.pk, salt="amo-connect"))
        self.assertEqual(AccountUser.objects.get(amo_user_id=501).user, self.user)

    def test_install_configures_widget(self):
        """Without saved settings amoCRM keeps the widget "not_configured" and does not load it on working pages."""
        App.objects.filter(pk=self.app.pk).update(widget_code="separator")
        with mock.patch("separator.amo.client.request", return_value={}) as amo:
            self.oauth()
        amo.assert_called_once_with(mock.ANY, "POST", "/api/v4/widgets/separator", json={"note": ""})
        self.assertEqual(amo.call_args.args[0].pk, self.installation.pk)

    def test_widget_error_does_not_break_install(self):
        App.objects.filter(pk=self.app.pk).update(widget_code="separator")
        with mock.patch("separator.amo.client.request", side_effect=client.AmoError(403, "forbidden")):
            resp = self.oauth()
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(Installation.objects.filter(pk=self.installation.pk).exists())

    def test_connect_signs_user_into_state(self):
        self.client.force_login(self.other)
        resp = self.client.get("/amo/connect/", {"app": self.app.pk}, HTTP_HOST="dev.example.com")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith("https://www.amocrm.ru/oauth?"))
        self.assertIn(f"client_id={CLIENT_UUID}", resp["Location"])

    def test_connect_to_kommo_opens_kommo_window(self):
        self.client.force_login(self.other)
        resp = self.client.get("/amo/connect/", {"app": self.app.pk, "platform": "kommo"}, HTTP_HOST="dev.example.com")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp["Location"].startswith("https://www.kommo.com/oauth?"))
        self.assertIn(f"client_id={CLIENT_UUID}", resp["Location"])

    def test_connect_to_amocrm_by_choice(self):
        self.client.force_login(self.other)
        resp = self.client.get("/amo/connect/", {"app": self.app.pk, "platform": "amocrm"}, HTTP_HOST="dev.example.com")
        self.assertTrue(resp["Location"].startswith("https://www.amocrm.ru/oauth?"))

    def test_connect_refuses_unknown_platform(self):
        self.client.force_login(self.other)
        resp = self.client.get("/amo/connect/", {"app": self.app.pk, "platform": "evil.example"},
                               HTTP_HOST="dev.example.com")
        self.assertEqual(resp.status_code, 404)

    def test_page_offers_both_platforms(self):
        self.client.force_login(self.other)
        page = self.client.get("/amo/", HTTP_HOST="dev.example.com")
        self.assertContains(page, 'value="amocrm"')
        self.assertContains(page, 'value="kommo"')

    def test_page_lists_apps_of_current_site_only(self):
        other_site = Site.objects.create(domain="other.example.com", name="other")
        App.objects.create(name="foreign", code="foreign", client_id="foreign-id", client_secret="s", site=other_site)
        self.client.force_login(self.other)
        page = self.client.get("/amo/", HTTP_HOST="dev.example.com")
        self.assertEqual([app.name for app in page.context["apps"]], ["separator"])

    def test_connect_refuses_app_of_another_site(self):
        other_site = Site.objects.create(domain="other.example.com", name="other")
        foreign = App.objects.create(name="foreign", code="foreign", client_id="foreign-id", client_secret="s",
                                     site=other_site)
        self.client.force_login(self.other)
        resp = self.client.get("/amo/connect/", {"app": foreign.pk}, HTTP_HOST="dev.example.com")
        self.assertEqual(resp.status_code, 404)

    def test_app_without_site_is_offered_on_every_site(self):
        common = App.objects.create(name="common", code="common", client_id="common-id", client_secret="s")
        Site.objects.create(domain="other.example.com", name="other")
        self.client.force_login(self.other)
        for host, names in (("dev.example.com", ["common", "separator"]), ("other.example.com", ["common"])):
            page = self.client.get("/amo/", HTTP_HOST=host)
            self.assertEqual([app.name for app in page.context["apps"]], names)
            resp = self.client.get("/amo/connect/", {"app": common.pk}, HTTP_HOST=host)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("client_id=common-id", resp["Location"])

    def test_app_without_site_is_served_from_default_site(self):
        default = Site.objects.create(domain="main.example.com", name="main")
        common = App.objects.create(name="common", code="common", client_id="common-id", client_secret="s")
        self.installation.app = common
        target = AmoChatTarget(None, SimpleNamespace(installation=self.installation))
        with override_settings(SITE_ID=default.pk):
            Site.objects.clear_cache()
            self.assertEqual(common.redirect_uri, "https://main.example.com/amo/oauth/common/")
            self.assertEqual((target.site_id, target.site_domain), (default.pk, "main.example.com"))
        Site.objects.clear_cache()

    def test_state_binds_owner(self):
        from django.core import signing
        self.oauth(state=signing.dumps(self.other.pk, salt="amo-connect"))
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, self.other)

    def test_forged_state_binds_nobody(self):
        from django.core import signing
        self.oauth(state=signing.dumps(self.other.pk, salt="other-salt"))
        self.installation.refresh_from_db()
        self.assertIsNone(self.installation.owner)

    def test_market_install_without_state_stays_unowned(self):
        resp = self.oauth()
        self.assertEqual(resp.status_code, 200)
        self.installation.refresh_from_db()
        self.assertIsNone(self.installation.owner)

    def test_logged_in_browser_without_state_binds_nobody(self):
        # Anyone can send a logged-in user to the redirect URI with their own authorization code.
        from separator.amo.models import AccountUser
        self.client.force_login(self.other)
        self.oauth()
        self.installation.refresh_from_db()
        self.assertIsNone(self.installation.owner)
        self.assertFalse(AccountUser.objects.exists())



class AmoWidgetConnectTests(AmoTestBase):
    """Linking from the widget iframe by email: no cookies inside the frame, email proves the address."""

    def setUp(self):
        super().setUp()
        Installation.objects.filter(pk=self.installation.pk).update(owner=None)
        from django.core.cache import cache
        cache.clear()

    def frame_token(self, user_id=501):
        now = int(time.time())
        token = jwt({"client_uuid": CLIENT_UUID, "account_id": 33397378, "user_id": user_id,
                     "iat": now, "nbf": now, "exp": now + 1800})
        resp = self.client.post("/amo/widget/session/", HTTP_X_AUTH_TOKEN=token)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["url"], "https://dev.example.com/amo/widget/connect/")
        return resp.json()["token"]

    def open_frame(self, user_id=501):
        return self.client.post("/amo/widget/connect/", {"token": self.frame_token(user_id)})

    def confirm(self, link):
        """The email link shows a page; its button POSTs the token."""
        from urllib.parse import parse_qs, urlparse
        self.assertEqual(self.client.get(link).status_code, 200)
        return self.client.post("/amo/confirm/", {"token": parse_qs(urlparse(link).query)["token"][0]})

    def request_link(self, email, user_id=501, phone="+77011234567"):
        with mock.patch("separator.users.tasks.send_allauth_email_task.delay") as send, self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post("/amo/widget/connect/", {
                "token": self.frame_token(user_id), "email": email, "phone": phone,
            })
        self.assertContains(resp, email)
        prefix, to, context = send.call_args.args
        self.assertEqual((prefix, to), ("amo/email/connect", email))
        return context["link"].replace("https://dev.example.com", "")

    def test_session_requires_widget_token(self):
        self.assertEqual(self.client.post("/amo/widget/session/").status_code, 401)

    def test_form_prefilled_from_amocrm_user(self):
        profile = {"name": "Анна", "email": "anna@example.com", "phone_number": "+77011234567"}
        with mock.patch("separator.amo.client.request", return_value=profile) as request:
            page = self.open_frame()
        self.assertContains(page, 'value="anna@example.com"')
        self.assertContains(page, 'value="+77011234567"')
        self.assertEqual(request.call_args.kwargs["params"], {"with": "phone_number"})

    def test_phone_is_required(self):
        for phone in ("", "123"):
            with mock.patch("separator.users.tasks.send_allauth_email_task.delay") as send, self.captureOnCommitCallbacks(execute=True):
                resp = self.client.post("/amo/widget/connect/", {
                    "token": self.frame_token(), "email": "new@example.com", "phone": phone,
                })
            self.assertEqual(resp.context["state"], "form")
            self.assertTrue(resp.context["error"])
            self.assertContains(resp, 'value="new@example.com"')
            send.assert_not_called()

    def test_local_phone_is_normalized(self):
        self.confirm(self.request_link("new@example.com", phone="87011234567"))
        self.assertEqual(str(User.objects.get(email="new@example.com").phone_number), "+77011234567")

    def test_confirmation_sets_phone(self):
        self.confirm(self.request_link("new@example.com"))
        self.assertEqual(str(User.objects.get(email="new@example.com").phone_number), "+77011234567")

    def test_confirmation_keeps_existing_phone(self):
        User.objects.filter(pk=self.user.pk).update(phone_number="+77017654321")
        self.confirm(self.request_link(self.user.email))
        self.user.refresh_from_db()
        self.assertEqual(str(self.user.phone_number), "+77017654321")

    def test_confirmation_skips_phone_of_another_user(self):
        User.objects.filter(pk=self.user.pk).update(phone_number="+77011234567")
        self.confirm(self.request_link("new@example.com"))
        self.assertIsNone(User.objects.get(email="new@example.com").phone_number)

    def test_forged_frame_token_is_rejected(self):
        self.assertEqual(self.client.post("/amo/widget/connect/", {"token": "x"}).status_code, 403)

    def test_new_email_creates_verified_user_links_and_logs_in(self):
        link = self.request_link("new@example.com")
        resp = self.confirm(link)
        self.assertRedirects(resp, "/amo/", fetch_redirect_response=False)
        user = User.objects.get(email="new@example.com")
        from allauth.account.models import EmailAddress
        self.assertTrue(EmailAddress.objects.get(user=user).verified)
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, user)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)

    def test_existing_email_reuses_account(self):
        link = self.request_link(self.user.email)
        self.confirm(link)
        self.assertEqual(User.objects.filter(email=self.user.email).count(), 1)
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, self.user)

    @needs_home
    def test_confirmation_of_market_install_makes_bitrix_lead(self):
        link = self.request_link(self.user.email)
        with mock.patch("separator.home.tasks.prepare_lead.delay") as lead:
            self.confirm(link)
        lead.assert_called_once_with(self.user.pk, "App installed: separator")

    @needs_home
    def test_confirmation_of_owned_account_makes_no_lead(self):
        Installation.objects.filter(pk=self.installation.pk).update(owner=self.user)
        User.objects.filter(pk=self.user.pk).update(phone_number="+77011234567")
        link = self.request_link(self.user.email)
        with mock.patch("separator.home.tasks.prepare_lead.delay") as lead:
            self.confirm(link)
        lead.assert_not_called()

    def test_confirmation_does_not_steal_owned_account(self):
        Installation.objects.filter(pk=self.installation.pk).update(owner=self.user)
        self.confirm(self.request_link("intruder@example.com"))
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, self.user)

    def test_confirmation_link_alone_links_nothing(self):
        # Mail scanners open links: GET only shows the page.
        page = self.client.get(self.request_link("new@example.com"))
        self.assertContains(page, "separator.amocrm.ru")
        self.assertFalse(User.objects.filter(email="new@example.com").exists())
        self.installation.refresh_from_db()
        self.assertIsNone(self.installation.owner)

    def test_same_address_gets_one_email_per_interval(self):
        self.request_link("new@example.com", user_id=501)
        with mock.patch("separator.users.tasks.send_allauth_email_task.delay") as send, self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post("/amo/widget/connect/", {
                "token": self.frame_token(502), "email": "new@example.com", "phone": "+77011234567",
            })
        self.assertEqual(resp.context["state"], "sent")
        send.assert_not_called()

    def test_daily_limit_of_installation(self):
        from separator.amo import views
        with mock.patch("separator.users.tasks.send_allauth_email_task.delay") as send, self.captureOnCommitCallbacks(execute=True):
            for n in range(views.MAIL_DAILY_LIMIT + 1):
                resp = self.client.post("/amo/widget/connect/", {
                    "token": self.frame_token(600 + n), "email": f"u{n}@example.com", "phone": "+77011234567",
                })
        self.assertEqual(send.call_count, views.MAIL_DAILY_LIMIT)
        self.assertEqual(resp.context["state"], "form")
        self.assertTrue(resp.context["error"])

    # --- sign-in with the separator.biz password -------------------------------------------------------------------
    def sign_in(self, password="pass-1234", user_id=501, email=None):
        # The sign-in form carries the amoCRM profile name and phone for the sign-up form.
        return self.client.post("/amo/widget/connect/", {
            "token": self.frame_token(user_id), "step": "password", "email": email or self.user.email,
            "password": password, "name": "Анна", "phone": "+77011234567",
        }, **self.client_ip())

    @staticmethod
    def client_ip():
        """allauth rate limits need the client IP from the trusted header that nginx/Cloudflare set."""
        from django.conf import settings
        header = settings.ALLAUTH_TRUSTED_CLIENT_IP_HEADER.upper().replace("-", "_")
        return {f"HTTP_{header}": "203.0.113.5"}

    def enable_totp(self):
        from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret
        secret = generate_totp_secret()
        TOTP.activate(self.user, secret)
        return secret

    def totp_code(self, secret):
        from allauth.mfa.totp.internal.auth import format_hotp_value, hotp_value
        return format_hotp_value(hotp_value(secret, int(time.time()) // 30))

    def set_password(self):
        self.user.set_password("pass-1234")
        self.user.save(update_fields=["password"])

    def test_frame_opens_with_sign_in_form(self):
        profile = {"name": "Анна", "email": "anna@example.com", "phone_number": "+77011234567"}
        with mock.patch("separator.amo.client.request", return_value=profile):
            page = self.open_frame()
        self.assertEqual(page.context["state"], "login")
        self.assertContains(page, 'name="password"')
        self.assertContains(page, 'value="anna@example.com"')
        self.assertContains(page, 'value="signup"')

    def test_sign_up_opens_email_form_prefilled(self):
        resp = self.client.post("/amo/widget/connect/", {
            "token": self.frame_token(), "step": "signup", "email": "anna@example.com", "phone": "+77011234567",
        })
        self.assertEqual(resp.context["state"], "form")
        self.assertContains(resp, 'value="anna@example.com"')
        self.assertContains(resp, 'value="+77011234567"')

    def test_password_sign_in_links_and_opens_settings(self):
        from separator.amo.models import AccountUser
        self.set_password()
        resp = self.sign_in()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["state"], "linked")
        self.assertEqual(AccountUser.objects.get(account=self.installation.account, amo_user_id=501).user, self.user)
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, self.user)

    def test_wrong_password_links_nothing(self):
        from separator.amo.models import AccountUser
        self.set_password()
        resp = self.sign_in(password="wrong")
        self.assertEqual(resp.context["state"], "login")
        self.assertTrue(resp.context["error"])
        self.assertFalse(AccountUser.objects.filter(amo_user_id=501).exists())

    def test_user_without_password_cannot_sign_in(self):
        from separator.amo.models import AccountUser
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])
        resp = self.sign_in(password="")
        self.assertEqual(resp.context["state"], "login")
        self.assertFalse(AccountUser.objects.filter(amo_user_id=501).exists())

    def test_password_sign_in_does_not_steal_owned_account(self):
        owner = User.objects.create(email="owner2@example.com")
        Installation.objects.filter(pk=self.installation.pk).update(owner=owner)
        self.set_password()
        self.sign_in()
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, owner)

    def test_two_factor_asks_code_before_linking(self):
        from separator.amo.models import AccountUser
        self.set_password()
        secret = self.enable_totp()
        resp = self.sign_in()
        self.assertEqual(resp.context["state"], "code")
        self.assertFalse(AccountUser.objects.filter(amo_user_id=501).exists())
        token, mfa = resp.context["token"], resp.context["mfa"]

        wrong = self.client.post("/amo/widget/connect/", {"token": token, "step": "code", "mfa": mfa, "code": "000000"},
                                 **self.client_ip())
        self.assertEqual(wrong.context["state"], "code")
        self.assertTrue(wrong.context["error"])
        self.assertFalse(AccountUser.objects.filter(amo_user_id=501).exists())

        resp = self.client.post("/amo/widget/connect/", {
            "token": wrong.context["token"], "step": "code", "mfa": mfa, "code": self.totp_code(secret),
            "name": "Анна", "phone": "+77011234567",
        }, **self.client_ip())
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["state"], "linked")
        self.assertEqual(AccountUser.objects.get(amo_user_id=501).user, self.user)

    def test_two_factor_step_token_is_bound_to_the_frame(self):
        self.set_password()
        secret = self.enable_totp()
        mfa = self.sign_in(user_id=501).context["mfa"]
        # Another amoCRM user cannot reuse the step token; a forged one is refused too.
        for token, step_token in ((self.frame_token(502), mfa), (self.frame_token(501), mfa + "x")):
            resp = self.client.post("/amo/widget/connect/", {
                "token": token, "step": "code", "mfa": step_token, "code": self.totp_code(secret),
            }, **self.client_ip())
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.context["state"], "expired")

    def test_sent_page_waits_for_confirmation(self):
        with mock.patch("separator.users.tasks.send_allauth_email_task.delay"), self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post("/amo/widget/connect/", {
                "token": self.frame_token(), "email": "new@example.com", "phone": "+77011234567",
            })
        self.assertEqual(resp.context["state"], "sent")
        self.assertContains(resp, "/amo/widget/linked/")

    def test_linked_reports_confirmation(self):
        token = self.frame_token()
        link = self.request_link("new@example.com")
        self.assertEqual(self.client.post("/amo/widget/linked/", {"token": token}).json(), {"linked": False})
        self.confirm(link)
        self.client.logout()
        self.assertEqual(self.client.post("/amo/widget/linked/", {"token": token}).json(), {"linked": True})
        # Another amoCRM user of the same account is not linked by it.
        other = self.frame_token(user_id=502)
        self.assertEqual(self.client.post("/amo/widget/linked/", {"token": other}).json(), {"linked": False})

    def test_linked_requires_frame_token(self):
        self.assertEqual(self.client.post("/amo/widget/linked/", {"token": "x"}).status_code, 403)
        self.assertEqual(self.client.get("/amo/widget/linked/", {"token": self.frame_token()}).status_code, 405)

    def test_frame_is_post_only(self):
        self.assertEqual(self.client.get("/amo/widget/connect/", {"token": self.frame_token()}).status_code, 405)

    def test_cabinet_login_is_post_with_frame_token(self):
        self.confirm(self.request_link("new@example.com"))
        self.client.logout()
        token = self.frame_token()
        self.assertEqual(self.client.get("/amo/login/", {"token": token}).status_code, 405)
        self.client.post("/amo/login/", {"token": "x" + token})
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.client.post("/amo/login/", {"token": self.frame_token(user_id=502)}).status_code, 404)

    def test_tampered_confirmation_is_rejected(self):
        link = self.request_link("new@example.com")
        self.client.post("/amo/confirm/", {"token": "x" + link.rsplit("token=", 1)[1]})
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

    def test_linked_user_opens_cabinet_without_password(self):
        self.confirm(self.request_link("new@example.com"))
        self.client.logout()
        page = self.open_frame()
        self.assertContains(page, "new@example.com")
        self.client.post("/amo/login/", {"token": page.context["token"]})
        self.assertEqual(int(self.client.session["_auth_user_id"]), User.objects.get(email="new@example.com").pk)

    def test_sign_out_unlinks_only_this_amo_user(self):
        from separator.amo.models import AccountUser
        self.confirm(self.request_link("new@example.com", user_id=501))
        self.confirm(self.request_link("other@example.com", user_id=502))
        self.client.logout()
        page = self.open_frame(user_id=501)
        self.assertContains(page, 'name="action" value="logout"')

        with mock.patch("separator.amo.client.request", return_value={}):
            resp = self.client.post("/amo/widget/connect/", {"token": page.context["token"], "action": "logout"})

        self.assertEqual(resp.context["state"], "login")
        self.assertFalse(AccountUser.objects.filter(amo_user_id=501).exists())
        self.assertTrue(AccountUser.objects.filter(amo_user_id=502).exists())
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, User.objects.get(email="new@example.com"))
        resp = self.client.post("/amo/login/", {"token": resp.context["token"]})
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_add_number_opens_waba_page(self):
        self.confirm(self.request_link("new@example.com"))
        self.client.logout()
        page = self.open_frame()
        self.assertContains(page, 'name="to" value="waba"')
        resp = self.client.post("/amo/login/", {"token": page.context["token"], "to": "waba"})
        self.assertRedirects(resp, "/waba/", fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), User.objects.get(email="new@example.com").pk)
        resp = self.client.post("/amo/login/", {"token": page.context["token"], "to": "https://evil.example.com/"})
        self.assertRedirects(resp, "/amo/", fetch_redirect_response=False)

    def test_other_amo_user_is_not_logged_in_as_linked_one(self):
        self.confirm(self.request_link("new@example.com", user_id=501))
        self.client.logout()
        page = self.open_frame(user_id=502)
        self.assertNotContains(page, "new@example.com")
        self.assertEqual(page.context["state"], "login")

    def linked_frame(self, email="new@example.com", user_id=501):
        self.confirm(self.request_link(email, user_id=user_id))
        return self.frame_token(user_id=user_id)

    def test_linked_user_sees_own_numbers_and_accounts(self):
        Phone.objects.filter(pk=self.phone.pk).update(owner=None)
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user)
        page = self.client.post("/amo/widget/connect/", {"token": token})
        self.assertEqual([p.phone for p in page.context["phones"]], ["+" + BUSINESS])
        self.assertEqual(list(page.context["accounts"]), [self.installation])

    def test_default_number_changed_from_frame(self):
        from separator.amo import numbers
        from separator.amo.models import Source

        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user)
        other_phone = Phone.objects.create(phone="+15550000002", phone_id="PID2", waba=self.waba, owner=user)
        with mock.patch("separator.amo.client.request", return_value={}):
            first = numbers.connect_chat(Phone.objects.get(pk=self.phone.pk).knot, self.installation)
            second = numbers.connect_chat(other_phone.knot, self.installation)
        page = self.client.post("/amo/widget/connect/", {"token": token, "tab": "messages"})
        self.assertEqual(page.context["default_source"], first)
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "tab": "messages", "action": "default_source", "default_source": second.pk,
        })
        self.assertIn("message", resp.context)
        self.assertEqual(list(Source.objects.filter(is_default=True)), [second])

    def test_connect_number_from_frame(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user, call_dest="disabled", calling="disabled")
        self.route.delete()
        with mock.patch("separator.waba.tasks.call_management") as manage:
            resp = self.client.post("/amo/widget/connect/", {
                "token": token, "action": "connect", "phone": self.phone.pk, "installation": self.installation.pk,
            })
        manage.assert_called_once_with(self.phone.pk)
        self.assertIn("message", resp.context)
        self.phone.refresh_from_db()
        self.assertEqual((self.phone.call_dest, self.phone.sip_status, self.phone.srtp_key_exchange_protocol),
                         ("amo", "disabled", "DTLS"))
        self.assertEqual(self.phone.amo_route.installation, self.installation)

    def test_disabled_disconnects_number_from_amo(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user)
        with mock.patch("separator.waba.tasks.call_management") as manage:
            resp = self.client.post("/amo/widget/connect/", {
                "token": token, "action": "connect", "phone": self.phone.pk, "installation": "",
            })
        manage.assert_not_called()
        self.assertIn("amoCRM", resp.context["message"])
        self.phone.refresh_from_db()
        # The number stays on the softphone of its owner.
        self.assertEqual((self.phone.call_dest, self.phone.calling), ("amo", "enabled"))
        self.assertFalse(Route.objects.filter(phone=self.phone).exists())

    def test_softphone_number_connects_without_meta(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user)
        self.route.delete()
        with mock.patch("separator.waba.tasks.call_management") as manage:
            self.client.post("/amo/widget/connect/", {
                "token": token, "action": "connect", "phone": self.phone.pk, "installation": self.installation.pk,
            })
        manage.assert_not_called()
        self.assertEqual(Route.objects.get(phone=self.phone).installation, self.installation)

    def test_disabled_leaves_pbx_number_alone(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user, call_dest="pbx", sip_status="enabled")
        self.route.delete()
        with mock.patch("separator.waba.tasks.call_management") as manage:
            self.client.post("/amo/widget/connect/", {
                "token": token, "action": "connect", "phone": self.phone.pk, "installation": "",
            })
        manage.assert_not_called()
        self.phone.refresh_from_db()
        self.assertEqual((self.phone.call_dest, self.phone.calling), ("pbx", "enabled"))

    def test_list_shows_subscription_end_and_selected_account(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        calls_date_end = timezone.now() + timedelta(days=30)
        Phone.objects.filter(pk=self.phone.pk).update(owner=user, calls_date_end=calls_date_end)
        page = self.client.post("/amo/widget/connect/", {"token": token, "tab": "calls"})
        self.assertContains(page, calls_date_end.strftime("%d.%m.%Y"))
        self.assertContains(page, f'<option value="{self.installation.pk}" selected>')

    def test_connect_failure_restores_number(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user, call_dest="ext", sip_status="enabled")
        self.route.delete()
        with mock.patch("separator.waba.tasks.call_management", side_effect=Exception("meta says no")):
            resp = self.client.post("/amo/widget/connect/", {
                "token": token, "action": "connect", "phone": self.phone.pk, "installation": self.installation.pk,
            })
        self.assertIn("meta says no", resp.context["error"])
        self.phone.refresh_from_db()
        self.assertEqual((self.phone.call_dest, self.phone.sip_status), ("ext", "enabled"))
        self.assertFalse(Route.objects.filter(phone=self.phone).exists())

    def test_cannot_connect_foreign_number_or_account(self):
        token = self.linked_frame()  # self.phone belongs to self.user, not to the linked user
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "action": "connect", "phone": self.phone.pk, "installation": self.installation.pk,
        })
        self.assertEqual(resp.status_code, 403)

        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user)
        foreign = Installation.objects.create(
            app=self.app, account=Account.objects.create(account_id=7, subdomain="x", domain="x.amocrm.ru"),
            owner=self.user,
        )
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "action": "connect", "phone": self.phone.pk, "installation": foreign.pk,
        })
        self.assertEqual(resp.status_code, 403)

    def test_number_settings_in_frame(self):
        token = self.linked_frame()
        user = User.objects.get(email="new@example.com")
        Phone.objects.filter(pk=self.phone.pk).update(owner=user)
        page = self.client.post("/amo/widget/connect/", {"token": token, "view": "phone", "phone": self.phone.pk})
        self.assertEqual(page.context["route"], self.route)
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "action": "settings", "phone": self.phone.pk, "routing": "responsible",
            "responsible_timeout": "20", "recording": "on",
        })
        self.assertIn("message", resp.context)
        self.route.refresh_from_db()
        self.assertEqual((self.route.routing, self.route.responsible_timeout), ("responsible", 20))
        self.assertEqual(self.route.unknown_number, "contact")

    def test_settings_of_foreign_number_refused(self):
        token = self.linked_frame()
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "action": "settings", "phone": self.phone.pk, "routing": "responsible",
        })
        self.assertEqual(resp.status_code, 403)
        self.route.refresh_from_db()
        self.assertEqual(self.route.routing, "all")


class AmoAccountInfoTests(AmoTestBase):
    """Scheduled token upkeep: get_account_info."""

    def account_response(self):
        return mock.Mock(status_code=200, content=b"{}", json=lambda: {"id": 33397378})

    def test_without_id_fans_out_to_active_installations_with_tokens(self):
        other = Account.objects.create(account_id=2, subdomain="b", domain="b.amocrm.ru")
        Installation.objects.create(app=self.app, account=other, refresh_token="r", active=False)
        third = Account.objects.create(account_id=3, subdomain="c", domain="c.amocrm.ru")
        Installation.objects.create(app=self.app, account=third)
        with mock.patch.object(tasks.get_account_info, "delay") as delay:
            tasks.get_account_info()
        self.assertEqual([c.args for c in delay.call_args_list], [(str(self.installation.pk),)])

    def test_expired_token_is_refreshed(self):
        Installation.objects.filter(pk=self.installation.pk).update(expires_at=timezone.now() - timedelta(hours=1))
        tokens = {"access_token": "new-access", "refresh_token": "new-refresh", "expires_in": 86400}
        with mock.patch("separator.amo.client._token_request", return_value=tokens) as refresh, \
                mock.patch("separator.amo.client.requests.request", return_value=self.account_response()) as api:
            result = tasks.get_account_info(str(self.installation.pk))
        self.assertEqual(result, {"status": "ok", "account_id": 33397378})
        self.assertEqual(refresh.call_args.args[1]["refresh_token"], "refresh")
        self.assertEqual(api.call_args.args[1], "https://separator.amocrm.ru/api/v4/account")
        self.assertEqual(api.call_args.kwargs["headers"]["Authorization"], "Bearer new-access")
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.refresh_token, "new-refresh")
        self.assertGreater(self.installation.expires_at, timezone.now() + timedelta(hours=23))

    def test_live_token_is_not_refreshed(self):
        with mock.patch("separator.amo.client._token_request") as refresh, \
                mock.patch("separator.amo.client.requests.request", return_value=self.account_response()):
            result = tasks.get_account_info(str(self.installation.pk))
        self.assertEqual(result["status"], "ok")
        refresh.assert_not_called()

    def test_dead_refresh_token_keeps_installation_active(self):
        Installation.objects.filter(pk=self.installation.pk).update(expires_at=timezone.now() - timedelta(hours=1))
        error = client.AmoError(400, {"hint": "Token has been revoked"})
        with mock.patch("separator.amo.client._token_request", side_effect=error):
            result = tasks.get_account_info(str(self.installation.pk))
        self.assertEqual(result["status"], "error")
        self.installation.refresh_from_db()
        self.assertTrue(self.installation.active)

    def test_unknown_or_inactive_installation_is_skipped(self):
        Installation.objects.filter(pk=self.installation.pk).update(active=False)
        with mock.patch("separator.amo.client.requests.request") as api:
            self.assertIsNone(tasks.get_account_info(str(self.installation.pk)))
        api.assert_not_called()

    def test_every_amo_task_uses_amo_queue(self):
        from celery import Task
        found = [obj for obj in vars(tasks).values() if isinstance(obj, Task) and obj.__module__ == tasks.__name__]
        self.assertTrue(found)
        self.assertEqual({task.name: task.queue for task in found}, {task.name: "amo" for task in found})
