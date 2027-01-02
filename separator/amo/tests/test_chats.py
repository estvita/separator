"""Chat messages of WhatsApp numbers and OLX accounts through the amoCRM Chats API.

Formats follow the amoCRM Chats API docs (chat-api-reference, chat-webhooks): requests signed with
Content-MD5 + X-Signature (HMAC-SHA1 of METHOD/MD5/Content-Type/Date/path), new_message payloads with
sender (incoming) or sender+receiver (outgoing), source.external_id, v2 hook with message.conversation.client_id.
"""

import hashlib
import hmac
import json
import time
from datetime import timedelta
from unittest import mock

from django.contrib.sites.models import Site
from django.test import TestCase
from django.utils import timezone

from separator.amo import chats, client, numbers, tasks
from separator.amo.models import Account, AccountUser, App, Installation, Source
from separator.amo.target import AmoChatTarget
from separator.knot import crm as knot_crm
from separator.olx.models import OlxApp, OlxUser
from separator.users.models import Message, User
from separator.waba.models import App as WabaApp
from separator.waba.models import Phone, Waba

SECRET = "app-secret"
CHAT_SECRET = "chat-secret"
OLX_CHAT_SECRET = "olx-chat-secret"
WABA_CLIENT_UUID = "11111111-1111-1111-1111-111111111111"
OLX_CLIENT_UUID = "22222222-2222-2222-2222-222222222222"
CLIENT = "77011112233"


def jwt(claims, secret):
    import base64

    def enc(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    head, body = enc({"alg": "HS256", "typ": "JWT"}), enc(claims)
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def hook(scope_external_id, text="hello", client_id=CLIENT, msg_id="amo-msg-1", **message):
    """Chats API v2 message hook (chat-webhooks)."""
    return {
        "account_id": "amojo-account",
        "time": 1700000000,
        "message": {
            "receiver": {"id": "rcv", "phone": f"+{CLIENT}", "email": "", "client_id": client_id},
            "sender": {"id": "amo-user-uuid"},
            "conversation": {"id": "amo-conv", "client_id": client_id},
            "source": {"external_id": scope_external_id},
            "timestamp": 1700000000,
            "msec_timestamp": 1700000000000,
            "message": {"id": msg_id, "type": "text", "text": text, **message},
        },
    }


class ChatsBase(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="owner@example.com")
        site = Site.objects.create(domain="dev.example.com", name="dev")
        self.account = Account.objects.create(account_id=1, subdomain="acme", domain="acme.amocrm.ru", amojo_id="amojo-account")
        self.waba_app = App.objects.create(
            name="WhatsApp Cloud", code="wa", client_id=WABA_CLIENT_UUID, client_secret=SECRET, site=site,
            telephony=True, service="waba", chat_channel_id="chan-wa", chat_channel_code="amo.ext.wa",
            chat_secret=CHAT_SECRET, chat_bot_id="bot-uuid",
        )
        self.olx_app = App.objects.create(
            name="OLX", code="olx", client_id=OLX_CLIENT_UUID, client_secret=SECRET, site=site,
            service="olx", chat_channel_id="chan-olx", chat_channel_code="amo.ext.olx", chat_secret=OLX_CHAT_SECRET,
        )
        self.wa_inst = Installation.objects.create(
            app=self.waba_app, account=self.account, owner=self.user, access_token="a", refresh_token="r",
            expires_at=timezone.now() + timedelta(hours=5), scope_id="chan-wa_amojo-account",
        )
        self.olx_inst = Installation.objects.create(
            app=self.olx_app, account=self.account, owner=self.user, access_token="a", refresh_token="r",
            expires_at=timezone.now() + timedelta(hours=5), scope_id="chan-olx_amojo-account",
        )
        waba_app = WabaApp.objects.create(client_id="meta", client_secret="s", access_token="t")
        waba = Waba.objects.create(app=waba_app, waba_id="WABA1", access_token="t", owner=self.user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba, owner=self.user)
        olx_app = OlxApp(name="olx", owner=self.user, client_domain="olx.kz", client_id="c", client_secret="s")
        olx_app.save()
        self.olx = OlxUser.objects.create(olx_id="OLX1", olxapp=olx_app, owner=self.user, access_token="t", name="Shop")
        # amoCRM REST calls (sources API) and amojo requests are faked.
        self.rest = mock.patch("separator.amo.client.request",
                               return_value={"_embedded": {"sources": [{"id": 9001}]}}).start()
        self.amojo = mock.patch("separator.amo.chats.request", return_value={}).start()
        self.addCleanup(mock.patch.stopall)

    def amojo_calls(self):
        return [(c.args[2], c.args[3], c.args[4] if len(c.args) > 4 else None) for c in self.amojo.call_args_list]


class SigningTests(TestCase):
    def test_signature_follows_docs(self):
        body = b'{"a":1}'
        md5, signature = chats.sign(CHAT_SECRET, "post", "/v2/origin/custom/scope", body, "Mon, 03 Oct 2020 15:11:21 +0000")
        self.assertEqual(md5, hashlib.md5(body).hexdigest())
        expected = hmac.new(
            CHAT_SECRET.encode(),
            "\n".join(["POST", md5, "application/json", "Mon, 03 Oct 2020 15:11:21 +0000",
                       "/v2/origin/custom/scope"]).encode(),
            hashlib.sha1,
        ).hexdigest()
        self.assertEqual(signature, expected)

    def test_webhook_signature_is_hmac_of_body(self):
        app = App(chat_secret=CHAT_SECRET)
        body = b'{"x":1}'
        good = hmac.new(CHAT_SECRET.encode(), body, hashlib.sha1).hexdigest()
        self.assertTrue(chats.verify_webhook(app, body, good))
        self.assertFalse(chats.verify_webhook(app, body, "0" * 40))

    def test_amojo_host_by_account_domain(self):
        self.assertEqual(chats.amojo_host("acme.amocrm.ru"), "https://amojo.amocrm.ru")
        self.assertEqual(chats.amojo_host("acme.kommo.com"), "https://amojo.kommo.com")


class ConnectTests(ChatsBase):
    def test_connect_waba_creates_source_and_target(self):
        source = numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.assertEqual(source.source_id, 9001)
        method, path = self.rest.call_args.args[1:3]
        item = self.rest.call_args.kwargs["json"][0]
        self.assertEqual((method, path), ("POST", "/api/v4/sources"))
        self.assertEqual(item, {"name": "+15550000001", "external_id": source.external_id, "origin_code": "amo.ext.wa"})
        self.phone.knot.refresh_from_db()
        self.assertTrue(self.phone.knot.crm_connected)
        self.assertIsInstance(knot_crm.target(self.phone.knot), AmoChatTarget)

    def test_app_of_other_service_is_refused(self):
        with self.assertRaises(ValueError):
            numbers.connect_chat(self.phone.knot, self.olx_inst)

    def test_channel_on_bitrix_line_is_refused(self):
        from separator.bitrix.models import Line
        line = Line.objects.create(line_id=1, name="L")
        self.phone.knot.attach_line(line)
        with self.assertRaises(ValueError):
            numbers.connect_chat(self.phone.knot, self.wa_inst)

    def test_disconnect_removes_source(self):
        source = numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.rest.reset_mock()
        self.assertTrue(numbers.disconnect_chat(self.phone.knot))
        self.assertEqual(self.rest.call_args.args[1:3], ("DELETE", f"/api/v4/sources/{source.source_id}"))
        self.assertFalse(Source.objects.exists())
        self.phone.knot.refresh_from_db()
        self.assertIsNone(knot_crm.target(self.phone.knot))

    def test_source_code_is_unique_per_connection(self):
        """Knot ids repeat across our servers sharing one amoCRM account: the source code must not be the knot id."""
        first = numbers.connect_chat(self.phone.knot, self.wa_inst)
        numbers.disconnect_chat(self.phone.knot)
        second = numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.assertNotIn(str(self.phone.knot.pk), first.external_id)
        self.assertNotEqual(first.external_id, second.external_id)

    def test_repeated_connect_keeps_source(self):
        source = numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.rest.reset_mock()
        self.assertEqual(numbers.connect_chat(self.phone.knot, self.wa_inst).pk, source.pk)
        self.rest.assert_not_called()

    def test_deleting_installation_removes_its_sources_in_amo(self):
        source = numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.rest.reset_mock()
        self.wa_inst.delete()
        self.rest.assert_called_once_with(mock.ANY, "DELETE", f"/api/v4/sources/{source.source_id}")

    def test_inactive_installation_is_not_called(self):
        numbers.connect_chat(self.phone.knot, self.wa_inst)
        Installation.objects.filter(pk=self.wa_inst.pk).update(active=False, access_token=None)
        self.rest.reset_mock()
        Installation.objects.get(pk=self.wa_inst.pk).delete()
        self.rest.assert_not_called()

    def test_amo_error_does_not_block_deletion(self):
        numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.rest.side_effect = client.AmoError(404, "not found")
        self.assertTrue(numbers.disconnect_chat(self.phone.knot))
        self.assertFalse(Source.objects.exists())

    def test_no_target_without_chat_channel(self):
        numbers.connect_chat(self.phone.knot, self.wa_inst)
        App.objects.filter(pk=self.waba_app.pk).update(chat_channel_id="")
        self.phone.knot.refresh_from_db()
        self.assertIsNone(knot_crm.target(self.phone.knot))

    def test_olx_polling_starts_when_connected_to_amo(self):
        with mock.patch.object(OlxUser, "add_shedule_task") as schedule:
            numbers.connect_chat(self.olx.knot, self.olx_inst)
        schedule.assert_called_once()


class OutgoingToAmoTests(ChatsBase):
    def setUp(self):
        super().setUp()
        numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.phone.knot.refresh_from_db()
        self.crm = knot_crm.target(self.phone.knot)

    def sent_payload(self, index=0):
        method, path, body = self.amojo_calls()[index]
        self.assertEqual((method, path), ("POST", "/v2/origin/custom/chan-wa_amojo-account"))
        self.assertEqual(body["event_type"], "new_message")
        return body["payload"]

    def test_incoming_client_message(self):
        self.crm.send_message(CLIENT, "[b]Hi[/b]", sync=True, message_id="wamid.1", pushName="Alice")
        payload = self.sent_payload()
        self.assertEqual(payload["msgid"], "wamid.1")
        self.assertEqual(payload["conversation_id"], CLIENT)
        self.assertEqual(payload["sender"], {"id": CLIENT, "name": "Alice", "profile": {"phone": f"+{CLIENT}"}})
        self.assertNotIn("receiver", payload)
        self.assertFalse(payload["silent"])
        self.assertEqual(payload["source"], {"external_id": self.phone.knot.amo_source.external_id})
        self.assertEqual(payload["message"], {"type": "text", "text": "Hi"})

    def test_echo_is_silent_outgoing_message_of_the_bot(self):
        self.crm.send_message(CLIENT, "sent from phone", sync=True, manager_id=0)
        payload = self.sent_payload()
        self.assertTrue(payload["silent"])
        self.assertEqual(payload["receiver"]["id"], CLIENT)
        self.assertEqual(payload["sender"], {"id": "wa-bot", "name": "WhatsApp Cloud", "ref_id": "bot-uuid"})

    def test_chat_notice_is_bot_message_with_ref_id(self):
        """chat-api-reference: an outgoing message of the integration bot carries sender.ref_id = the bot ID
        from the channel registration; without it amojo answers 400 "exactly one origin user must be provided"."""
        with mock.patch("separator.amo.tasks.send_chat_messages.delay") as delay:
            self.crm.chat_notice(CLIENT, "WhatsApp Call permission changed: reject")
        payload = delay.call_args.args[1][0]
        self.assertTrue(payload["silent"])
        self.assertEqual(payload["sender"]["ref_id"], "bot-uuid")
        self.assertEqual(payload["receiver"]["id"], CLIENT)
        self.assertEqual(payload["message"], {"type": "text", "text": "WhatsApp Call permission changed: reject"})

    def test_attachment_becomes_media_message(self):
        with mock.patch("separator.amo.target.file_size", return_value=2048):
            self.crm.send_message(CLIENT, "", sync=True, attachments=[{"url": "https://f/x.jpg", "name": "x.jpg"}])
        message = self.sent_payload()["message"]
        self.assertEqual(message, {"type": "picture", "text": "", "media": "https://f/x.jpg", "file_name": "x.jpg",
                                   "file_size": 2048})

    def test_olx_thread_is_its_own_conversation(self):
        numbers.connect_chat(self.olx.knot, self.olx_inst)
        self.olx.knot.refresh_from_db()
        knot_crm.target(self.olx.knot).send_message(None, "question", sync=True, pushName="Buyer",
                                                    chat_id="thread-55", user_id="buyer-7", message_id="m1")
        method, path, body = self.amojo_calls()[-1]
        self.assertEqual((method, path), ("POST", "/v2/origin/custom/chan-olx_amojo-account"))
        payload = body["payload"]
        self.assertEqual(payload["conversation_id"], "thread-55")
        self.assertEqual(payload["sender"]["id"], "buyer-7")

    def test_rejected_message_is_reported_not_raised(self):
        from separator.amo.client import AmoError
        self.amojo.side_effect = AmoError(400, "bad")
        result = self.crm.send_message(CLIENT, "x", sync=True)
        self.assertIn("error", result)


class HookTests(ChatsBase):
    def setUp(self):
        super().setUp()
        self.source = numbers.connect_chat(self.phone.knot, self.wa_inst)

    def post_hook(self, data, secret=CHAT_SECRET):
        body = json.dumps(data).encode()
        sig = hmac.new(secret.encode(), body, hashlib.sha1).hexdigest()
        return self.client.post("/api/amo/", body, content_type="application/json", HTTP_X_SIGNATURE=sig)

    def test_hook_goes_to_installation_of_signing_channel(self):
        data = hook(self.source.external_id)
        with mock.patch("separator.amo.tasks.process_chat_hook.delay") as delay:
            wa = self.post_hook(data)
            olx = self.post_hook(data, OLX_CHAT_SECRET)
        self.assertEqual((wa.status_code, olx.status_code), (200, 200))
        self.assertEqual([c.args[0] for c in delay.call_args_list], ["chan-wa_amojo-account", "chan-olx_amojo-account"])

    def test_bad_signature_rejected(self):
        with mock.patch("separator.amo.tasks.process_chat_hook.delay") as delay:
            resp = self.post_hook(hook(self.source.external_id), "wrong-secret")
        self.assertEqual(resp.status_code, 403)
        delay.assert_not_called()

    def test_unknown_account_rejected(self):
        data = {**hook(self.source.external_id), "account_id": "other-account"}
        with mock.patch("separator.amo.tasks.process_chat_hook.delay") as delay:
            resp = self.post_hook(data)
        self.assertEqual(resp.status_code, 403)
        delay.assert_not_called()

    def test_manager_message_goes_to_channel_and_is_marked_delivered(self):
        with mock.patch("separator.knot.channels.send_from_crm", return_value={"messages": [{}]}) as send:
            tasks.process_chat_hook("chan-wa_amojo-account", hook(self.source.external_id, text="Hello client"))
        knot, crm, msg = send.call_args.args[1:4]
        self.assertEqual(knot, self.phone.knot)
        self.assertEqual((msg["client"], msg["text"], msg["files"]), (CLIENT, "Hello client", []))
        self.assertEqual(self.amojo_calls()[-1][:2], ("POST", "/v2/origin/custom/chan-wa_amojo-account/amo-msg-1/delivery_status"))
        self.assertEqual(self.amojo_calls()[-1][2]["delivery_status"], 1)

    def test_write_first_chat_goes_to_receiver_phone_and_links_on_reply(self):
        """"Write first" (chat-webhooks): no conversation.client_id, receiver.phone is the number the manager
        picked; the client's reply is imported with conversation_ref_id = conversation.id (chat-api-reference)."""
        data = hook(self.source.external_id, text="Hello first")
        del data["message"]["conversation"]["client_id"]
        data["message"]["receiver"] = {"id": "rcv", "phone": f"+{CLIENT}"}
        with mock.patch("separator.knot.channels.send_from_crm", return_value={"messages": [{}]}) as send:
            tasks.process_chat_hook("chan-wa_amojo-account", data)
        self.assertEqual((send.call_args.args[3]["client"], send.call_args.args[3]["text"]), (CLIENT, "Hello first"))

        crm = knot_crm.target(self.phone.knot)
        crm.send_message(CLIENT, "reply", sync=True, message_id="wamid.r1")
        crm.send_message(CLIENT, "again", sync=True, message_id="wamid.r2")
        imports = [body["payload"] for _m, path, body in self.amojo_calls() if path == "/v2/origin/custom/chan-wa_amojo-account"]
        self.assertEqual(imports[0]["conversation_id"], CLIENT)
        self.assertEqual(imports[0]["conversation_ref_id"], "amo-conv")
        self.assertNotIn("conversation_ref_id", imports[1])

    def test_hook_without_any_client_is_skipped(self):
        data = hook(self.source.external_id)
        del data["message"]["conversation"]["client_id"]
        data["message"]["receiver"] = {"id": "rcv"}
        with mock.patch("separator.knot.channels.send_from_crm") as send:
            self.assertEqual(tasks.process_chat_hook("chan-wa_amojo-account", data)["status"], "skipped")
        send.assert_not_called()

    def test_file_from_manager(self):
        data = hook(self.source.external_id, text="", type="picture", media="https://amo/f.png", file_name="f.png",
                    file_size=10)
        with mock.patch("separator.knot.channels.send_from_crm", return_value={}) as send:
            tasks.process_chat_hook("chan-wa_amojo-account", data)
        files = send.call_args.args[3]["files"]
        self.assertEqual((files[0]["link"], files[0]["name"], files[0]["mime"]), ("https://amo/f.png", "f.png", "image/png"))

    def test_failed_send_marks_error(self):
        with mock.patch("separator.knot.channels.send_from_crm", return_value={"error": "window closed"}):
            tasks.process_chat_hook("chan-wa_amojo-account", hook(self.source.external_id))
        status = self.amojo_calls()[-1][2]
        self.assertEqual((status["delivery_status"], status["error_code"]), (-1, 905))

    def test_expired_subscription_notifies_manager_without_sending(self):
        self.phone.knot.date_end = timezone.now() - timedelta(days=1)
        self.phone.knot.save(update_fields=["date_end"])
        with mock.patch("separator.knot.channels.send_from_crm") as send:
            result = tasks.process_chat_hook("chan-wa_amojo-account", hook(self.source.external_id))
        send.assert_not_called()
        self.assertEqual(result, {"status": "subscription ended"})
        notices = [c for c in self.amojo_calls() if c[1] == "/v2/origin/custom/chan-wa_amojo-account"]
        self.assertTrue(notices[-1][2]["payload"]["silent"])
        self.assertIn("«WhatsApp Cloud»", notices[-1][2]["payload"]["message"]["text"])
        status = [c for c in self.amojo_calls() if c[1].endswith("/delivery_status")][-1][2]
        self.assertIn("«WhatsApp Cloud»", status["error"])

    def test_hitchhiker_sends_signed_text_and_refuses_files(self):
        self.user.site = self.waba_app.site
        self.user.save(update_fields=["site"])
        Message.objects.create(code="hitchhiker", message="free integration").sites.add(self.user.site)
        self.phone.knot.date_end = timezone.now() - timedelta(days=1)
        self.phone.knot.save(update_fields=["date_end"])
        with mock.patch("separator.waba.utils.call_api", return_value={"messages": [{"id": "wamid.1"}]}) as call_api:
            tasks.process_chat_hook("chan-wa_amojo-account", hook(self.source.external_id, text="Hello"))
            self.assertEqual(call_api.call_args.kwargs["payload"]["text"], {"body": "Hello\n\nfree integration", "preview_url": False})
            self.assertEqual(self.amojo_calls()[-1][2]["delivery_status"], 1)

            call_api.reset_mock()
            tasks.process_chat_hook("chan-wa_amojo-account", hook(
                self.source.external_id, text="", type="picture", media="https://amo/f.png", file_name="f.png"))
            call_api.assert_not_called()
        status = self.amojo_calls()[-1][2]
        self.assertEqual(status["delivery_status"], -1)
        self.assertIn("files are not sent", status["error"])


class ChannelPageTests(ChatsBase):
    def test_owner_connects_and_disconnects_messages(self):
        self.client.force_login(self.user)
        resp = self.client.post(f"/amo/channel/{self.olx.knot.pk}/", {"installation": self.olx_inst.pk, "next": "/olx/"})
        self.assertRedirects(resp, "/olx/", fetch_redirect_response=False)
        self.olx.knot.refresh_from_db()
        self.assertEqual(self.olx.knot.amo_source.installation, self.olx_inst)
        self.client.post(f"/amo/channel/{self.olx.knot.pk}/", {"installation": "", "next": "/olx/"})
        self.olx.knot.refresh_from_db()
        self.assertIsNone(self.olx.knot.amo_source)

    def test_other_user_cannot_connect(self):
        other = User.objects.create(email="other@example.com")
        self.client.force_login(other)
        self.client.post(f"/amo/channel/{self.olx.knot.pk}/", {"installation": self.olx_inst.pk})
        self.olx.knot.refresh_from_db()
        self.assertIsNone(self.olx.knot.amo_source)

    def test_app_of_other_service_not_offered(self):
        self.client.force_login(self.user)
        resp = self.client.post(f"/amo/channel/{self.olx.knot.pk}/", {"installation": self.wa_inst.pk})
        self.assertEqual(resp.status_code, 404)


class WidgetTests(ChatsBase):
    def frame(self, app, user_id=501):
        AccountUser.objects.get_or_create(account=self.account, amo_user_id=user_id, defaults={"user": self.user})
        now = int(time.time())
        token = jwt({"client_uuid": app.client_id, "account_id": 1, "user_id": user_id,
                     "iat": now, "nbf": now, "exp": now + 1800}, SECRET)
        return self.client.post("/amo/widget/session/", HTTP_X_AUTH_TOKEN=token).json()["token"]

    def test_waba_app_connects_messages_of_a_number(self):
        token = self.frame(self.waba_app)
        page = self.client.post("/amo/widget/connect/", {"token": token})
        self.assertEqual(list(page.context["chat_accounts"]), [self.wa_inst])
        self.client.post("/amo/widget/connect/", {
            "token": token, "action": "connect", "phone": self.phone.pk, "chat_installation": self.wa_inst.pk,
        })
        self.phone.knot.refresh_from_db()
        self.assertEqual(self.phone.knot.amo_source.installation, self.wa_inst)
        self.assertEqual(self.phone.call_dest, "disabled")  # no calls field posted: calls untouched

    def test_olx_app_lists_olx_accounts_and_connects(self):
        token = self.frame(self.olx_app)
        page = self.client.post("/amo/widget/connect/", {"token": token})
        self.assertEqual([a.olx_user.olx_id for a in page.context["olx_accounts"]], ["OLX1"])
        self.client.post("/amo/widget/connect/", {
            "token": token, "action": "chat", "account": self.olx.knot.pk, "chat_installation": self.olx_inst.pk,
        })
        self.olx.knot.refresh_from_db()
        self.assertEqual(self.olx.knot.amo_source.installation, self.olx_inst)

    def test_foreign_olx_account_refused(self):
        token = self.frame(self.olx_app)
        other = User.objects.create(email="x@example.com")
        OlxUser.objects.filter(pk=self.olx.pk).update(owner=other)
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "action": "chat", "account": self.olx.knot.pk, "chat_installation": self.olx_inst.pk,
        })
        self.assertEqual(resp.status_code, 403)


class WidgetTabsTests(WidgetTests):
    def setUp(self):
        super().setUp()
        waba = self.phone.waba
        self.app_phone = Phone.objects.create(phone="+15550000002", phone_id="PID2", waba=waba, owner=self.user,
                                              type="app")

    def test_messages_tab_lists_all_numbers_calls_tab_only_cloud(self):
        token = self.frame(self.waba_app)
        messages = self.client.post("/amo/widget/connect/", {"token": token})
        self.assertEqual(messages.context["tab"], "messages")
        self.assertEqual({p.phone for p in messages.context["all_phones"]}, {"+15550000001", "+15550000002"})
        self.assertContains(messages, 'id="chat-%d"' % self.app_phone.pk)
        calls = self.client.post("/amo/widget/connect/", {"token": token, "tab": "calls"})
        self.assertEqual(calls.context["tab"], "calls")
        self.assertContains(calls, 'id="call-%d"' % self.phone.pk)
        self.assertNotContains(calls, 'id="call-%d"' % self.app_phone.pk)

    def test_app_number_connects_messages_but_not_calls(self):
        token = self.frame(self.waba_app)
        self.client.post("/amo/widget/connect/", {
            "token": token, "action": "connect", "phone": self.app_phone.pk, "chat_installation": self.wa_inst.pk,
        })
        self.app_phone.knot.refresh_from_db()
        self.assertEqual(self.app_phone.knot.amo_source.installation, self.wa_inst)
        resp = self.client.post("/amo/widget/connect/", {
            "token": token, "action": "connect", "phone": self.app_phone.pk, "installation": self.wa_inst.pk,
        })
        self.assertEqual(resp.status_code, 403)


class DefaultNumberTests(ChatsBase):
    """Manager messages through an amoCRM source of no number (amoCRM's own source of the channel) go out from the
    account's default number: the first connected one, changeable by the number owner."""

    def setUp(self):
        super().setUp()
        self.phone2 = Phone.objects.create(phone="+15550000002", phone_id="PID2", waba=self.phone.waba,
                                           owner=self.user)
        self.first = numbers.connect_chat(self.phone.knot, self.wa_inst)
        self.second = numbers.connect_chat(self.phone2.knot, self.wa_inst)

    def defaults(self):
        return list(Source.objects.filter(installation=self.wa_inst, is_default=True).values_list("pk", flat=True))

    def test_first_connected_number_is_default(self):
        self.assertEqual(self.defaults(), [self.first.pk])

    def test_disconnecting_default_passes_it_to_earliest_number(self):
        numbers.disconnect_chat(self.phone.knot)
        self.assertEqual(self.defaults(), [self.second.pk])

    def test_set_default_keeps_one(self):
        numbers.set_default_source(self.second)
        self.assertEqual(self.defaults(), [self.second.pk])

    def test_message_through_foreign_source_goes_from_default_number(self):
        numbers.set_default_source(self.second)
        with mock.patch("separator.knot.channels.send_from_crm", return_value={"messages": [{}]}) as send:
            tasks.process_chat_hook("chan-wa_amojo-account", hook("separator"))
        self.assertEqual(send.call_args.args[1], self.phone2.knot)

    def test_message_through_own_source_keeps_its_number(self):
        with mock.patch("separator.knot.channels.send_from_crm", return_value={"messages": [{}]}) as send:
            tasks.process_chat_hook("chan-wa_amojo-account", hook(self.second.external_id))
        self.assertEqual(send.call_args.args[1], self.phone2.knot)

    def test_no_number_reports_error_to_amo(self):
        numbers.disconnect_chat(self.phone.knot)
        numbers.disconnect_chat(self.phone2.knot)
        self.amojo.reset_mock()
        with mock.patch("separator.knot.channels.send_from_crm") as send:
            result = tasks.process_chat_hook("chan-wa_amojo-account", hook("separator"))
        send.assert_not_called()
        self.assertEqual(result["status"], "skipped")
        method, path, body = self.amojo_calls()[-1]
        self.assertEqual(path, "/v2/origin/custom/chan-wa_amojo-account/amo-msg-1/delivery_status")
        self.assertEqual((body["delivery_status"], body["error_code"]), (-1, 905))
        self.assertIn("«WhatsApp Cloud»", body["error"])

    def test_owner_changes_default_on_site(self):
        self.client.force_login(self.user)
        resp = self.client.post(f"/amo/{self.wa_inst.pk}/", {"default_source": self.second.pk})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(self.defaults(), [self.second.pk])

    def test_other_user_cannot_change_default(self):
        other = User.objects.create(email="other@example.com")
        Installation.objects.filter(pk=self.wa_inst.pk).update(owner=other)
        self.client.force_login(other)
        self.client.post(f"/amo/{self.wa_inst.pk}/", {"default_source": self.second.pk})
        self.assertEqual(self.defaults(), [self.first.pk])
