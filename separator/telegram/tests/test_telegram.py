import json
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from django.utils.translation import gettext as _

from separator.knot.tests.testing import JPEG, RoutingTestCase, relative
from separator.telegram.models import Bot, BusinessConnection, Chat

TOKEN = "111:TOKEN"
SECRET = "bot-secret"
MANAGER_SECRET = "manager-secret"
CLIENT_ID = 5001
OWNER_ID = 7001
CONNECTION_ID = "BIZ1"
RIGHTS = {"can_reply": True, "can_read_messages": True}


class FakeRedis:
    def __init__(self):
        self.data = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def setex(self, key, ttl, value):
        self.data[key] = value.encode() if isinstance(value, str) else value

    def get(self, key):
        return self.data.get(key)

    def delete(self, *keys):
        """Number of keys deleted, as Redis answers."""
        return sum(self.data.pop(key, None) is not None for key in keys)

    def incr(self, key):
        self.data[key] = int(self.data.get(key) or 0) + 1
        return self.data[key]

    def expire(self, key, ttl):
        return key in self.data


def telegram_answer(url):
    """Bot API answers: (payload or bytes) for api.telegram.org URLs, None for others."""
    if "api.telegram.org/file/" in url:
        return JPEG
    if "api.telegram.org/bot" not in url:
        return None
    method = url.rsplit("/", 1)[-1]
    results = {
        "getMe": {"id": 111, "is_bot": True, "first_name": "Shop", "username": "shop_bot",
                  "can_connect_to_business": True},
        "getFile": {"file_id": "F1", "file_path": "photos/file_1.jpg"},
        "getUserProfilePhotos": {"total_count": 0, "photos": []},
        "getBusinessConnection": {"id": CONNECTION_ID, "user": {"id": OWNER_ID, "first_name": "Owner"},
                                  "user_chat_id": OWNER_ID, "date": 1700000000, "rights": RIGHTS,
                                  "is_enabled": True},
        "getWebhookInfo": {"url": ""},
        "getManagedBotToken": "222:MANAGED",
    }
    if method.startswith("send"):
        return {"message_id": 900}
    return results.get(method, True)


class TelegramTestCase(RoutingTestCase):
    update_id = 0

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        for target in ("separator.telegram.tasks.redis_client", "separator.telegram.manager.redis_client",
                       "separator.users.messenger_login.redis_client"):
            patch = mock.patch(target, self.redis)
            patch.start()
            self.addCleanup(patch.stop)
        original = self.http.answer

        def answer(method, url, payload, params=None):
            result = telegram_answer(url)
            if result is None:
                return original(method, url, payload, params)
            if isinstance(result, bytes):
                return self.http.response(url, content=result, content_type="image/jpeg")
            return self.http.response(url, {"ok": True, "result": result})

        self.http.answer = answer

    def build_world(self):
        super().build_world()
        from separator.bitrix.models import Connector, Line

        connector = Connector.objects.create(code="conn_telegram", service="telegram")
        self.app_instance.app.connectors.add(connector)
        self.connectors["telegram"] = connector
        self.lines["telegram"] = Line.objects.create(line_id="4", portal=self.portal, connector=connector,
                                                     name="line telegram")
        self.bot = Bot.objects.create(owner=self.user, token=TOKEN, bot_id=111, username="shop_bot",
                                      secret_token=SECRET)
        self.bot.knot.attach_line(self.lines["telegram"])

    # ---- driving ----------------------------------------------------------------
    def update(self, payload, update_id=None, secret=SECRET):
        from separator.telegram.tasks import process_update

        if update_id is None:
            TelegramTestCase.update_id += 1
            update_id = TelegramTestCase.update_id
        return self.run_tasks(lambda: process_update.run(secret, {"update_id": update_id, **payload}))

    def message(self, text="hi", chat_id=CLIENT_ID, **extra):
        return {"message_id": 10, "date": int(timezone.now().timestamp()),
                "chat": {"id": chat_id, "type": "private", "first_name": "Ivan", "username": "ivan"},
                "from": {"id": chat_id, "is_bot": False, "first_name": "Ivan", "username": "ivan"},
                "text": text, **extra}

    def business_message(self, text="hello", **extra):
        return self.message(text, business_connection_id=CONNECTION_ID, **extra)

    def connect_business(self, **data):
        return self.update({"business_connection": {
            "id": CONNECTION_ID, "user": {"id": OWNER_ID, "first_name": "Owner"}, "user_chat_id": OWNER_ID,
            "date": 1700000000, "rights": RIGHTS, "is_enabled": True, **data}})

    def file_downloads(self):
        return [c for c in self.http.calls if "api.telegram.org/file/" in c["url"]]

    def tg_calls(self, method):
        return [c for c in self.http.calls if c["url"].endswith(f"/{method}") and "api.telegram.org" in c["url"]]

    def chat(self, business=False):
        return Chat.objects.get(bot=self.bot, tg_chat_id=CLIENT_ID, business_connection__isnull=not business)


class InboundTests(TelegramTestCase):
    def test_private_message_goes_to_open_line(self):
        self.update({"message": self.message("hi")})

        [msg] = self.http.crm_messages()
        chat = self.chat()
        self.assertEqual(msg["chat"]["id"], CLIENT_ID)
        self.assertEqual(msg["user"]["id"], CLIENT_ID)
        self.assertEqual(msg["user"]["name"], "Ivan (@ivan)")
        self.assertEqual(msg["message"]["text"], "hi")
        self.assertIsNotNone(chat.last_incoming_at)

    def test_duplicate_update_is_skipped(self):
        self.update({"message": self.message("hi")}, update_id=500)
        self.update({"message": self.message("hi")}, update_id=500)

        self.assertEqual(len(self.http.crm_messages()), 1)

    def test_unknown_secret_is_ignored(self):
        self.assertEqual(self.update({"message": self.message()}, secret="nope"), "bot not found")
        self.assertEqual(self.http.crm_messages(), [])

    def test_photo_link_fetches_file_from_telegram(self):
        """The task only checks the file; the CRM gets it through the link from Telegram, on any node."""
        self.update({"message": self.message("", photo=[{"file_id": "F1", "file_size": 2000}])})

        [msg] = self.http.crm_messages()
        [file] = msg["message"]["files"]
        self.assertEqual(file["name"], "photo_10.jpg")
        self.assertIn("/media/temp/?", file["url"])
        self.assertTrue(self.tg_calls("getFile"))
        self.assertFalse(self.file_downloads())

        self.http.calls.clear()
        response = self.client.get(relative(file["url"]))

        self.assertEqual((response.status_code, b"".join(response.streaming_content)), (200, JPEG))
        self.assertEqual(response["Content-Type"], "image/jpeg")
        self.assertEqual([c["url"] for c in self.file_downloads()],
                         [f"https://api.telegram.org/file/bot{TOKEN}/photos/file_1.jpg"])

    def test_file_refused_by_telegram_becomes_notice(self):
        original = self.http.answer

        def answer(method, url, payload, params=None):
            if url.endswith("/getFile"):
                return self.http.response(url, {"ok": False, "error_code": 400,
                                                "description": "Bad Request: file is too big"}, status=400)
            return original(method, url, payload, params)

        self.http.answer = answer
        self.update({"message": self.message("", document={"file_id": "F3", "file_name": "doc.pdf"})})

        [msg] = self.http.crm_messages()
        self.assertIn("doc.pdf", msg["message"]["text"])
        self.assertFalse(msg["message"].get("files"))

    def test_avatar_is_a_link_to_telegram(self):
        original = self.http.answer

        def answer(method, url, payload, params=None):
            if url.endswith("/getUserProfilePhotos"):
                return self.http.response(url, {"ok": True, "result": {"total_count": 1, "photos": [
                    [{"file_id": "A1", "width": 160}, {"file_id": "A2", "width": 640}]]}})
            return original(method, url, payload, params)

        self.http.answer = answer
        self.update({"message": self.message("hi")})

        [msg] = self.http.crm_messages()
        url = msg["user"]["picture"]["url"]
        self.assertIn("/media/temp/?", url)
        self.assertFalse(self.file_downloads())
        response = self.client.get(relative(url))
        self.assertEqual(b"".join(response.streaming_content), JPEG)

    def test_too_large_file_becomes_notice(self):
        self.update({"message": self.message("", document={"file_id": "F2", "file_name": "big.zip",
                                                           "file_size": 30 * 1024 * 1024})})

        [msg] = self.http.crm_messages()
        self.assertIn("big.zip", msg["message"]["text"])
        self.assertFalse(self.tg_calls("getFile"))

    def test_expired_subscription_notifies_once_without_raising(self):
        self.expire(self.bot)
        self.update({"message": self.message("one")})
        self.update({"message": self.message("two")})

        [msg] = self.http.crm_messages()
        self.assertIn("[color=#ff0000]", msg["message"]["text"])

    def rich(self, *blocks):
        message = self.message(rich_message={"blocks": list(blocks)})
        del message["text"]
        return message

    def test_rich_message_heading_is_text(self):
        """The update received on production: a message with only rich_message and no text."""
        self.update({"message": self.rich(
            {"type": "heading", "text": "Бесплатная рассылка WhatsApp в Казахстане", "size": 2})})

        [msg] = self.http.crm_messages()
        self.assertEqual(msg["message"]["text"], "[B]Бесплатная рассылка WhatsApp в Казахстане[/B]")

    def test_rich_message_text_of_every_kind(self):
        self.update({"message": self.rich(
            {"type": "paragraph", "text": ["Hello ", {"type": "bold", "text": {"type": "italic", "text": "world"}},
                                           " ", {"type": "custom_emoji", "custom_emoji_id": "1",
                                                 "alternative_text": "🙂"},
                                           " ", {"type": "url", "text": "site", "url": "https://a.kz"}]},
            {"type": "list", "items": [
                {"label": "1.", "blocks": [{"type": "paragraph", "text": "one"}]},
                {"label": "2.", "has_checkbox": True, "is_checked": True,
                 "blocks": [{"type": "paragraph", "text": "two"}]}]},
            {"type": "blockquote", "blocks": [{"type": "paragraph", "text": "quoted"}], "credit": "Abai"},
            {"type": "table", "cells": [[{"text": "a", "align": "left", "valign": "top"},
                                         {"text": "b", "align": "left", "valign": "top"}]]},
            {"type": "details", "summary": "More", "blocks": [{"type": "pre", "text": "code"}]},
            {"type": "divider"},
            {"type": "mathematical_expression", "expression": "x^2"},
            {"type": "map", "location": {"latitude": 43.2, "longitude": 76.9}, "zoom": 10, "width": 1,
             "height": 1},
            {"type": "buttons", "buttons": [{"text": "Open", "url": "https://b.kz"}]},
            {"type": "anchor", "name": "top"},
            {"type": "future_block", "text": "ignored"})})

        [msg] = self.http.crm_messages()
        self.assertEqual(msg["message"]["text"], "\n".join([
            "Hello world 🙂 site (https://a.kz)", "1. one", "☑ two", "quoted", "— Abai", "a | b", "More",
            "code", "———", "x^2", "https://maps.google.com/?q=43.2,76.9", "Open (https://b.kz)"]))

    def test_rich_message_media_blocks_become_files(self):
        self.update({"message": self.rich(
            {"type": "photo", "photo": [{"file_id": "P0"}, {"file_id": "P1", "file_size": 100}],
             "caption": {"text": "Photo caption"}},
            {"type": "collage", "blocks": [
                {"type": "document", "document": {"file_id": "D1", "file_name": "price.pdf"}},
                {"type": "video", "video": {"file_id": "V1", "mime_type": "video/mp4"}}]})})

        [msg] = self.http.crm_messages()
        self.assertEqual(msg["message"]["text"], "Photo caption")
        self.assertEqual([f["name"] for f in msg["message"]["files"]],
                         ["photo_10_1.jpg", "price.pdf", "video_10_3.mp4"])
        self.assertEqual([c["json"]["file_id"] for c in self.tg_calls("getFile")], ["P1", "D1", "V1"])

    def test_paid_media_files_and_preview(self):
        self.update({"message": self.message("", paid_media={"star_count": 5, "paid_media": [
            {"type": "photo", "photo": [{"file_id": "P1"}]}]})})
        self.update({"message": self.message("look", paid_media={"star_count": 5, "paid_media": [
            {"type": "preview", "width": 10}]})})

        first, second = self.http.crm_messages()
        self.assertEqual([f["name"] for f in first["message"]["files"]], ["photo_10.jpg"])
        self.assertEqual(second["message"]["text"], f"look[BR][I]{_('Paid media')}: 5 ⭐[/I]")

    def test_other_content_types_are_text(self):
        cases = [
            ({"checklist": {"title": "Buy", "tasks": [{"id": 1, "text": "milk", "completion_date": 1700000000},
                                                      {"id": 2, "text": "bread"}]}},
             f"{_('Checklist')}: Buy\n☑ milk\n☐ bread"),
            ({"poll": {"question": "Color?", "options": [{"text": "red"}, {"text": "blue"}]}},
             f"{_('Poll')}: Color?\n• red\n• blue"),
            ({"game": {"title": "Chess", "description": "d", "photo": []}}, f"{_('Game')}: Chess"),
            ({"story": {"chat": {"id": 1, "type": "channel", "username": "shop"}, "id": 7}},
             f"[I]{_('Story')}[/I] https://t.me/shop/s/7"),
            ({"gift": {"gift": {"id": "g"}, "text": "Thanks"}}, f"[I]{_('Gift')}[/I]\nThanks"),
            ({"widget": {"html": "<b>x</b>"}}, f"[I]{_('Widget')}[/I]"),
        ]
        for extra, expected in cases:
            self.http.calls.clear()
            self.update({"message": self.message("", **extra)})
            [msg] = self.http.crm_messages()
            self.assertEqual(msg["message"]["text"], expected, extra)

    def test_hidden_links_are_shown(self):
        """Offsets count UTF-16 code units: the emoji before the links takes two."""
        text = "😀 Наш сайт и прайс, https://a.kz"
        self.update({"message": self.message(text, entities=[
            {"type": "text_link", "offset": 3, "length": 8, "url": "https://gulin.kz"},
            {"type": "bold", "offset": 3, "length": 3},
            {"type": "text_link", "offset": 14, "length": 5, "url": "https://gulin.kz/price"},
            {"type": "text_link", "offset": 21, "length": 12, "url": "https://a.kz"}])})
        self.update({"message": self.message("", photo=[{"file_id": "P1"}], caption="Каталог", caption_entities=[
            {"type": "text_link", "offset": 0, "length": 7, "url": "https://gulin.kz/catalog"}])})

        first, second = self.http.crm_messages()
        self.assertEqual(first["message"]["text"],
                         "😀 Наш сайт (https://gulin.kz) и прайс (https://gulin.kz/price), https://a.kz")
        self.assertEqual(second["message"]["text"], "Каталог (https://gulin.kz/catalog)")

    def test_poll_description_and_media(self):
        self.update({"message": self.message("", poll={
            "question": "Which?", "description": "Pick one", "options": [{"text": "A"}],
            "media": {"photo": [{"file_id": "P1"}, {"file_id": "P2"}]}})})

        [msg] = self.http.crm_messages()
        self.assertEqual(msg["message"]["text"], f"{_('Poll')}: Which?\nPick one\n• A")
        self.assertEqual([f["name"] for f in msg["message"]["files"]], ["photo_10.jpg"])
        self.assertEqual([c["json"]["file_id"] for c in self.tg_calls("getFile")], ["P2"])

    def test_live_location_updates_are_skipped(self):
        location = {"latitude": 43.2, "longitude": 76.9, "live_period": 900}
        self.update({"message": self.message("", location=location)})
        self.update({"edited_message": self.message("", location={**location, "latitude": 43.3},
                                                    edit_date=int(timezone.now().timestamp()))})

        [msg] = self.http.crm_messages()
        self.assertEqual(msg["message"]["text"], "https://maps.google.com/?q=43.2,76.9")

    def test_paid_photo_without_sizes_is_skipped(self):
        self.update({"message": self.message("look", paid_media={"star_count": 1, "paid_media": [
            {"type": "photo", "photo": []}]})})

        [msg] = self.http.crm_messages()
        self.assertEqual(msg["message"]["text"], "look")
        self.assertFalse(msg["message"].get("files"))

    def test_webhook_view_queues_update(self):
        response = self.run_tasks(lambda: self.client.post(
            "/api/telegram/", data=json.dumps({"update_id": 900, "message": self.message("via view")}),
            content_type="application/json", HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN=SECRET))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.http.crm_messages()[0]["message"]["text"], "via view")

    def test_webhook_view_requires_secret(self):
        response = self.client.post("/api/telegram/", data="{}", content_type="application/json")
        self.assertEqual(response.status_code, 403)


class BusinessTests(TelegramTestCase):
    def test_connection_is_stored_and_notified(self):
        self.connect_business()

        connection = BusinessConnection.objects.get(connection_id=CONNECTION_ID)
        self.assertTrue(connection.can("can_reply"))
        [msg] = self.http.crm_messages()
        self.assertIn("Owner", msg["message"]["text"])
        self.assertEqual(msg["user"]["id"], OWNER_ID)

    def test_business_message_with_unknown_connection_fetches_it(self):
        self.update({"business_message": self.business_message("hello")})

        self.assertTrue(self.tg_calls("getBusinessConnection"))
        [msg] = self.http.crm_messages()
        chat = self.chat(business=True)
        self.assertEqual(msg["chat"]["id"], CLIENT_ID)
        self.assertEqual(msg["user"]["name"], "Ivan (@ivan) via Owner")
        self.assertIsNotNone(chat.last_incoming_at)

    def test_owner_message_from_telegram_app_goes_as_outgoing(self):
        self.connect_business()
        self.update({"business_message": self.business_message("from phone", **{
            "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Owner"}})})

        msg = self.http.crm_messages()[-1]
        self.assertIn("from phone", msg["message"]["text"])
        self.assertEqual(msg["message"]["user_id"], 0)

    def test_own_bot_echo_is_skipped(self):
        self.connect_business()
        sent = len(self.http.crm_messages())
        result = self.update({"business_message": self.business_message("echo", **{
            "from": {"id": OWNER_ID, "is_bot": False, "first_name": "Owner"},
            "sender_business_bot": {"id": 111, "is_bot": True, "first_name": "Shop"}})})

        self.assertEqual(result, "own message")
        self.assertEqual(len(self.http.crm_messages()), sent)

    def test_deleted_messages_are_reported(self):
        self.update({"business_message": self.business_message("hello")})
        self.update({"deleted_business_messages": {
            "business_connection_id": CONNECTION_ID, "chat": {"id": CLIENT_ID, "type": "private"},
            "message_ids": [10, 11]}})

        self.assertIn(": 2", self.http.crm_messages()[-1]["message"]["text"])

    def test_disabled_connection_is_notified(self):
        self.connect_business()
        self.connect_business(is_enabled=False)

        notice = _("Telegram Business account %(name)s disconnected the bot @%(bot)s.") % {
            "name": "Owner", "bot": self.bot.username}
        self.assertIn(notice, self.http.crm_messages()[-1]["message"]["text"])
        self.assertFalse(BusinessConnection.objects.get().is_enabled)


class OutboundTests(TelegramTestCase):
    def operator(self, text, files=(), chat=str(CLIENT_ID)):
        return self.crm_message("telegram", text=text, chat=chat, files=files)

    def test_reply_to_private_chat(self):
        self.update({"message": self.message("hi")})
        self.operator("[b]Op:[/b][br]Hello & bye")

        [call] = self.tg_calls("sendMessage")
        self.assertEqual(call["json"]["chat_id"], CLIENT_ID)
        self.assertEqual(call["json"]["text"], "<b>Op:</b>\nHello &amp; bye")
        self.assertNotIn("business_connection_id", call["json"])
        self.assertTrue(self.http.bitrix("imconnector.send.status.delivery"))

    def test_reply_on_behalf_of_business_account(self):
        self.update({"business_message": self.business_message("hello")})
        self.operator("Answer")

        [call] = self.tg_calls("sendMessage")
        self.assertEqual(call["json"]["business_connection_id"], CONNECTION_ID)
        [read] = self.tg_calls("readBusinessMessage")
        self.assertEqual(read["json"]["message_id"], 10)

    def test_reply_goes_to_chat_where_client_wrote_last(self):
        self.update({"business_message": self.business_message("hello")})
        self.update({"message": self.message("hi")})
        self.assertEqual({m["chat"]["id"] for m in self.http.crm_messages()}, {CLIENT_ID})

        self.operator("to bot chat")
        [call] = self.tg_calls("sendMessage")
        self.assertNotIn("business_connection_id", call["json"])

        Chat.objects.filter(business_connection__isnull=True).update(
            last_incoming_at=timezone.now() - timezone.timedelta(hours=1))
        self.operator("to business chat")
        call = self.tg_calls("sendMessage")[-1]
        self.assertEqual(call["json"]["business_connection_id"], CONNECTION_ID)

    def test_old_chat_id_is_not_found(self):
        self.update({"message": self.message("hi")})
        result = self.operator("x", chat=f"tg-{self.chat().pk}")

        self.assertEqual(result["error"], _("Telegram chat not found."))
        self.assertFalse(self.tg_calls("sendMessage"))

    def test_file_reply_uploads_document(self):
        from separator.knot.tests.testing import crm_file

        self.update({"message": self.message("hi")})
        self.operator("", files=[crm_file("report.pdf", kind="file", mime="application/pdf")])

        [call] = self.tg_calls("sendDocument")
        self.assertIn("document", call["files"])

    def test_reply_window_closed(self):
        self.update({"business_message": self.business_message("hello")})
        Chat.objects.filter(business_connection__isnull=False).update(
            last_incoming_at=timezone.now() - timezone.timedelta(hours=25))
        before = len(self.http.crm_messages())
        result = self.operator("late")

        self.assertIn("error", result)
        self.assertFalse(self.tg_calls("sendMessage"))
        self.assertIn("24", self.http.crm_messages()[before]["message"]["text"])
        self.assertFalse(self.http.bitrix("imconnector.send.status.delivery"))

    def test_no_reply_right(self):
        self.update({"business_message": self.business_message("hello")})
        BusinessConnection.objects.update(rights={"can_reply": False})

        self.assertIn("error", self.operator("x"))
        self.assertFalse(self.tg_calls("sendMessage"))

    def test_expired_subscription_blocks_reply_without_raising(self):
        self.update({"message": self.message("hi")})
        self.expire(self.bot)

        self.assertIn("error", self.operator("x"))
        self.assertFalse(self.tg_calls("sendMessage"))

    def test_blocked_by_user_is_reported(self):
        self.update({"message": self.message("hi")})
        original = self.http.answer

        def blocked(method, url, payload, params=None):
            if url.endswith("/sendMessage"):
                return self.http.response(url, {"ok": False, "error_code": 403,
                                                 "description": "Forbidden: bot was blocked by the user"},
                                          status=403)
            return original(method, url, payload, params)

        self.http.answer = blocked
        result = self.operator("x")

        self.assertIn("blocked", result["error"])


class ConnectTests(TelegramTestCase):
    def test_connect_by_token_sets_webhook(self):
        from separator.telegram.services import connect_bot

        Bot.objects.all().delete()
        bot = connect_bot(self.user, f" {TOKEN} ", "separator.test")

        self.assertEqual(bot.username, "shop_bot")
        self.assertTrue(bot.can_connect_to_business)
        [call] = self.tg_calls("setWebhook")
        self.assertEqual(call["json"]["url"], "https://separator.test/api/telegram/")
        self.assertEqual(call["json"]["secret_token"], bot.secret_token)
        self.assertIn("business_message", call["json"]["allowed_updates"])
        self.assertIn("deleted_business_messages", call["json"]["allowed_updates"])
        self.assertTrue(bot.knot.pk)

    def test_reregister_rereads_secretary_mode(self):
        self.client.force_login(self.user)
        response = self.client.post(f"/telegram/{self.bot.bot_id}/", {"action": "reconnect"})

        self.assertEqual(response.status_code, 302)
        self.bot.refresh_from_db()
        self.assertTrue(self.bot.can_connect_to_business)
        self.assertTrue(self.tg_calls("getMe"))
        self.assertTrue(self.tg_calls("setWebhook"))

    def test_bot_of_another_user_is_refused(self):
        from separator.telegram.services import BotOwnedError, connect_bot
        from separator.users.models import User

        other = User.objects.create(email="other@example.com")
        with self.assertRaises(BotOwnedError):
            connect_bot(other, TOKEN, "separator.test")


MANAGER_TOKEN = "999:MANAGER"


@override_settings(ALLOWED_HOSTS=["*"])
class ManagedBotTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        from django.contrib.sites.models import Site

        from separator.telegram.models import ManagerBot

        self.manager = ManagerBot.objects.create(token=MANAGER_TOKEN, bot_id=999, username="manager_bot",
                                                 secret_token=MANAGER_SECRET)
        self.link_site(Site.objects.get(domain="separator.test"), self.manager)

    def link_site(self, site, manager):
        from separator.users.models import SiteProfile

        SiteProfile.objects.update_or_create(site=site, defaults={"owner": self.user, "telegram_manager_bot": manager})

    def other_site(self, manager):
        from django.contrib.sites.models import Site

        site = Site.objects.create(domain="other.test", name="other")
        self.link_site(site, manager)
        return site

    def sent_by(self, token):
        return [c["json"] for c in self.tg_calls("sendMessage") if f"/bot{token}/" in c["url"]]

    def start(self, nonce="", secret=MANAGER_SECRET):
        return self.update({"message": {"message_id": 1, "chat": {"id": 42, "type": "private"},
                                        "from": {"id": 42, "is_bot": False, "first_name": "U"},
                                        "text": f"/start {nonce}".strip()}}, secret=secret)

    def create_managed_bot(self, secret=MANAGER_SECRET):
        return self.update({"managed_bot": {"user": {"id": 42, "is_bot": False, "first_name": "U"},
                                            "bot": {"id": 222, "is_bot": True, "first_name": "New",
                                                    "username": "new_bot"}}}, secret=secret)

    def test_create_bot_without_token(self):
        from separator.telegram import manager

        link = manager.start_link(self.manager, self.user, "separator.test")
        nonce = link.rsplit("=", 1)[1]
        self.assertTrue(link.startswith("https://t.me/manager_bot?start="))

        self.start(nonce)
        button = self.sent_by(MANAGER_TOKEN)[-1]["reply_markup"]["keyboard"][0][0]
        self.assertIn("request_managed_bot", button)

        self.assertEqual(self.create_managed_bot(), "bot connected")
        [token_call] = self.tg_calls("getManagedBotToken")
        self.assertEqual(token_call["json"]["user_id"], 222)
        self.assertIn(f"/bot{MANAGER_TOKEN}/", token_call["url"])
        # getMe of the fake answers id 111: the managed token resolves to the existing fixture bot id.
        bot = Bot.objects.get(bot_id=111)
        self.assertTrue(bot.is_managed)
        self.assertEqual(bot.token, "222:MANAGED")
        self.assertIn("https://separator.test/telegram/", self.sent_by(MANAGER_TOKEN)[-1]["text"])

    def test_start_without_link_asks_to_open_account(self):
        self.assertEqual(self.start(), "no link")

    @staticmethod
    def site_manager(host):
        """Manager bot of the site with this host, as the pages see it."""
        from django.test import RequestFactory

        from separator.users import messenger_login

        return messenger_login.channels(RequestFactory().get("/", HTTP_HOST=host))["telegram"]

    def test_one_manager_bot_serves_several_sites(self):
        from separator.telegram import manager

        self.other_site(self.manager)
        self.assertEqual(self.site_manager("other.test:8000"), self.manager)
        self.assertEqual(self.site_manager("separator.test"), self.manager)

        link = manager.start_link(self.manager, self.user, "other.test")
        self.start(link.rsplit("=", 1)[1])
        self.assertEqual(self.create_managed_bot(), "bot connected")
        self.assertIn("https://other.test/telegram/", self.sent_by(MANAGER_TOKEN)[-1]["text"])

    def test_each_site_uses_its_manager_bot(self):
        from separator.telegram import manager
        from separator.telegram.models import ManagerBot

        second = ManagerBot.objects.create(token="888:SECOND", bot_id=888, username="second_bot",
                                           secret_token="second-secret")
        self.other_site(second)
        self.assertEqual(self.site_manager("other.test"), second)
        self.assertTrue(manager.start_link(second, self.user, "other.test").startswith("https://t.me/second_bot?"))

        self.assertEqual(self.start(secret="second-secret"), "no link")
        self.assertEqual(len(self.sent_by("888:SECOND")), 1)
        self.assertEqual(self.sent_by(MANAGER_TOKEN), [])

    def test_owner_waits_for_the_manager_bot_that_started(self):
        from separator.telegram import manager
        from separator.telegram.models import ManagerBot

        ManagerBot.objects.create(token="888:SECOND", bot_id=888, username="second_bot", secret_token="second-secret")
        self.start(manager.start_link(self.manager, self.user, "separator.test").rsplit("=", 1)[1])

        self.assertEqual(self.create_managed_bot(secret="second-secret"), "owner unknown")
        self.assertEqual(self.create_managed_bot(), "bot connected")

    def test_inactive_manager_bot_is_ignored(self):
        self.manager.is_active = False
        self.manager.save()

        self.assertIsNone(self.site_manager("separator.test"))
        self.assertEqual(self.start(), "bot not found")

    @override_settings(ALLOWED_HOSTS=["*"])
    def test_site_without_manager_bot_cannot_create(self):
        from django.contrib.sites.models import Site

        Site.objects.create(domain="other.test", name="other")
        self.client.force_login(self.user)

        response = self.client.get("/telegram/", HTTP_HOST="other.test")
        self.assertFalse(response.context["can_create"])
        response = self.client.post("/telegram/", {"action": "create"}, HTTP_HOST="other.test")
        self.assertEqual(response.status_code, 200)

        response = self.client.get("/telegram/", HTTP_HOST="separator.test")
        self.assertTrue(response.context["can_create"])
        response = self.client.post("/telegram/", {"action": "create"}, HTTP_HOST="separator.test")
        self.assertTrue(response.url.startswith("https://t.me/manager_bot?start="))


@override_settings(ALLOWED_HOSTS=["*"])
class ManagerBotAdminTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        from separator.users.models import User

        admin = User.objects.create_superuser(email="admin@example.com", password="x")
        self.client.force_login(admin)

    def post(self, url, data):
        return self.client.post(f"/admin/telegram/managerbot/{url}", data, HTTP_HOST="separator.test")

    def test_add_checks_token_and_sets_webhook(self):
        from separator.telegram.client import MANAGER_UPDATES
        from separator.telegram.models import ManagerBot

        response = self.post("add/", {"name": "Main", "new_token": "777:NEW", "is_active": "on"})

        self.assertEqual(response.status_code, 302)
        manager = ManagerBot.objects.get()
        self.assertEqual((manager.token, manager.bot_id, manager.username), ("777:NEW", 111, "shop_bot"))
        [call] = self.tg_calls("setWebhook")
        self.assertIn("/bot777:NEW/", call["url"])
        self.assertEqual(call["json"]["url"], "https://separator.test/api/telegram/")
        self.assertEqual(call["json"]["secret_token"], manager.secret_token)
        self.assertEqual(call["json"]["allowed_updates"], MANAGER_UPDATES)
        self.assertEqual(manager.webhook_url, "https://separator.test/api/telegram/")

    def test_rejected_token_is_a_form_error(self):
        from separator.telegram.client import TelegramError
        from separator.telegram.models import ManagerBot

        error = TelegramError("getMe", 401, "Unauthorized", 401)
        with mock.patch("separator.telegram.services.BotApi.call", side_effect=error):
            response = self.post("add/", {"name": "Main", "new_token": "bad", "is_active": "on"})

        self.assertEqual(response.status_code, 200)
        self.assertIn("new_token", response.context["adminform"].form.errors)
        self.assertFalse(ManagerBot.objects.exists())

    def test_token_is_required_on_add(self):
        response = self.post("add/", {"name": "Main", "is_active": "on"})

        self.assertIn("new_token", response.context["adminform"].form.errors)

    def test_empty_token_keeps_the_stored_one(self):
        from separator.telegram.models import ManagerBot

        manager = ManagerBot.objects.create(token="777:OLD", bot_id=777, username="old_bot")
        response = self.post(f"{manager.pk}/change/", {"name": "Renamed", "is_active": "on"})

        self.assertEqual(response.status_code, 302)
        manager.refresh_from_db()
        self.assertEqual((manager.name, manager.token, manager.bot_id), ("Renamed", "777:OLD", 777))
        self.assertFalse(self.tg_calls("getMe"))
        self.assertIn("/bot777:OLD/", self.tg_calls("setWebhook")[0]["url"])
