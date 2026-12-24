import re
from unittest import mock

from django.contrib.sites.models import Site
from django.test import Client, override_settings

from separator.telegram.models import Account, ManagerBot
from separator.users import messenger_login
from separator.users.models import SiteProfile, User

from .test_telegram import MANAGER_SECRET, MANAGER_TOKEN, TelegramTestCase

HOST = "separator.test"
TG_ID = 4242
PHONE = "77071234567"


# No proxy in tests: the client IP (the limit of new codes) comes from REMOTE_ADDR.
@override_settings(ALLOWED_HOSTS=["*"], ACCOUNT_ALLOW_REGISTRATION=True, ALLAUTH_TRUSTED_CLIENT_IP_HEADER=None)
class TelegramLoginTests(TelegramTestCase):
    def setUp(self):
        super().setUp()
        self.manager = ManagerBot.objects.create(token=MANAGER_TOKEN, bot_id=999, username="manager_bot",
                                                 secret_token=MANAGER_SECRET)
        SiteProfile.objects.create(site=Site.objects.get(domain=HOST), owner=self.user,
                                   telegram_manager_bot=self.manager)

    # ---- driving ----------------------------------------------------------------
    @staticmethod
    def telegram_url(response):
        return next(way["url"] for way in response.context["ways"] if way["channel"] == "telegram")

    def open_page(self, client=None, url="/accounts/messenger/"):
        response = (client or self.client).get(url, HTTP_HOST=HOST)
        self.assertEqual(response.status_code, 200)
        link = self.telegram_url(response)
        self.assertTrue(link.startswith("https://t.me/manager_bot?start=login_"))
        return link.rsplit("=", 1)[1].removeprefix("login_")

    def tg_user(self, tg_id=TG_ID):
        return {"id": tg_id, "is_bot": False, "first_name": "Ivan", "last_name": "Petrov", "username": "ivan",
                "language_code": "ru"}

    def bot_start(self, nonce, tg_id=TG_ID):
        return self.update({"message": {"message_id": 1, "chat": {"id": tg_id, "type": "private"},
                                        "from": self.tg_user(tg_id), "text": f"/start login_{nonce}"}},
                           secret=MANAGER_SECRET)

    def bot_contact(self, tg_id=TG_ID, contact_user_id=TG_ID, phone=PHONE):
        return self.update({"message": {"message_id": 2, "chat": {"id": tg_id, "type": "private"},
                                        "from": self.tg_user(tg_id),
                                        "contact": {"phone_number": phone, "first_name": "Ivan",
                                                    "user_id": contact_user_id}}},
                           secret=MANAGER_SECRET)

    def bot_replies(self):
        return [c["json"] for c in self.tg_calls("sendMessage") if f"/bot{MANAGER_TOKEN}/" in c["url"]]

    def bot_code(self, tg_id=TG_ID):
        """The 6-digit code of the last bot answer in the chat of this Telegram user."""
        text = [reply for reply in self.bot_replies() if reply["chat_id"] == tg_id][-1]["text"]
        return re.search(r"\b\d{6}\b", text).group()

    def poll(self, client=None):
        """The page again: the code to send it shows."""
        response = (client or self.client).get("/accounts/messenger/", HTTP_HOST=HOST)
        self.assertEqual(response.status_code, 200)
        return {"code": response.context["code"], "sent_to": response.context["sent_to"]}

    def submit(self, code, client=None):
        """The 6-digit code entered on the page: done with a redirect, or the page again with an error."""
        response = (client or self.client).post("/accounts/messenger/", {"otp": code}, HTTP_HOST=HOST)
        if response.status_code == 302:
            return {"state": "done", "redirect": response.url}
        return {"state": "error", "error": response.context["error"], "code": response.context["code"]}

    def signed_in_user_id(self, client=None):
        return (client or self.client).session.get("_auth_user_id")

    # ---- sign-up and sign-in ------------------------------------------------------
    def test_new_user_signs_up_with_the_phone_from_telegram(self):
        nonce = self.open_page()

        self.assertEqual(self.bot_start(nonce), "contact requested")
        button = self.bot_replies()[-1]["reply_markup"]["keyboard"][0][0]
        self.assertTrue(button["request_contact"])
        self.assertEqual(self.poll(), {"code": f"login_{nonce}", "sent_to": None})

        self.assertEqual(self.bot_contact(), "code sent")
        reply = self.bot_replies()[-1]
        self.assertEqual(reply["reply_markup"], {"remove_keyboard": True})
        self.assertIn(HOST, reply["text"])
        self.assertEqual(self.poll()["sent_to"], "Telegram")
        result = self.submit(self.bot_code())

        self.assertEqual(result["state"], "done")
        user = User.objects.get(telegram_account__telegram_id=TG_ID)
        self.assertIsNone(user.email)
        self.assertEqual(str(user.phone_number), f"+{PHONE}")
        self.assertTrue(user.phone_verified)
        self.assertEqual(user.name, "Ivan Petrov (@ivan)")
        self.assertEqual(user.site.domain, HOST)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.telegram_account.username, "ivan")
        self.assertEqual(user.telegram_account.name, "Ivan Petrov (@ivan)")
        self.assertEqual(self.signed_in_user_id(), str(user.pk))
        self.assertEqual(str(user), f"+{PHONE}")

    def test_code_sent_by_hand_works_like_the_link(self):
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        response = self.client.get("/accounts/messenger/", HTTP_HOST=HOST)
        code = response.context["code"]
        self.assertContains(response, code)
        self.assertTrue(self.telegram_url(response).endswith(f"?start={code}"))

        result = self.update({"message": {"message_id": 1, "chat": {"id": TG_ID, "type": "private"},
                                          "from": self.tg_user(), "text": f" {code} "}}, secret=MANAGER_SECRET)
        self.assertEqual(result, "code sent")
        self.assertEqual(self.submit(self.bot_code())["state"], "done")

    def test_malformed_code_by_hand_is_not_looked_up(self):
        result = self.update({"message": {"message_id": 1, "chat": {"id": TG_ID, "type": "private"},
                                          "from": self.tg_user(), "text": "login_short"}}, secret=MANAGER_SECRET)
        self.assertEqual(result, "login expired")

    def test_known_account_gets_the_code_without_the_phone_step(self):
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.open_page()

        self.assertEqual(self.bot_start(nonce), "code sent")
        self.assertEqual(self.submit(self.bot_code())["state"], "done")

        self.assertEqual(self.signed_in_user_id(), str(self.user.pk))
        self.assertEqual(User.objects.count(), 1)

    def test_next_url_is_kept(self):
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.open_page(url="/accounts/messenger/?next=/telegram/")
        self.bot_start(nonce)

        self.assertEqual(self.submit(self.bot_code())["redirect"], "/telegram/")

    def test_foreign_contact_is_refused(self):
        nonce = self.open_page()
        self.bot_start(nonce)

        self.assertEqual(self.bot_contact(contact_user_id=999), "foreign contact")
        self.assertEqual(self.submit("123456")["state"], "error")
        self.assertEqual(self.bot_contact(), "code sent")

    def test_phone_of_another_user_stops_the_signup(self):
        self.user.phone_number = f"+{PHONE}"
        self.user.save()
        nonce = self.open_page()
        self.bot_start(nonce)
        self.bot_contact()

        self.assertEqual(self.submit(self.bot_code())["redirect"], "/accounts/login/")
        self.assertIsNone(self.signed_in_user_id())
        self.assertFalse(Account.objects.exists())
        self.assertEqual(User.objects.count(), 1)

    @override_settings(ACCOUNT_ALLOW_REGISTRATION=False)
    def test_closed_signup_creates_no_user(self):
        nonce = self.open_page()
        self.bot_start(nonce)
        self.bot_contact()

        self.assertEqual(self.submit(self.bot_code())["redirect"], "/accounts/login/")
        self.assertIsNone(self.signed_in_user_id())
        self.assertEqual(User.objects.count(), 1)

    def test_inactive_user_is_not_signed_in(self):
        self.user.is_active = False
        self.user.save()
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.open_page()
        self.bot_start(nonce)

        self.assertEqual(self.submit(self.bot_code())["redirect"], "/accounts/login/")
        self.assertIsNone(self.signed_in_user_id())

    # ---- the 6-digit code -----------------------------------------------------------
    def test_code_sent_by_someone_else_does_not_sign_in_this_browser(self):
        """The browser shows its login_ code to a victim, the victim sends it from Telegram: the 6-digit code goes
        to the victim's chat, and guessing it drops the nonce."""
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.open_page()
        self.assertEqual(self.bot_start(nonce), "code sent")
        self.assertEqual(self.bot_replies()[-1]["chat_id"], TG_ID)
        code = self.bot_code()
        wrong = "111111" if code == "000000" else "000000"

        for _attempt in range(messenger_login.MAX_ATTEMPTS):
            result = self.submit(wrong)
            self.assertEqual(result["state"], "error")
        self.assertIsNone(self.signed_in_user_id())
        self.assertNotEqual(result["code"], f"login_{nonce}")
        self.assertEqual(self.submit(code)["state"], "error")
        self.assertIsNone(self.signed_in_user_id())

    def test_code_before_the_messenger_answers(self):
        nonce = self.open_page()
        result = self.submit("123456")

        self.assertEqual(result["state"], "error")
        self.assertEqual(result["code"], f"login_{nonce}")

    def test_repeat_gets_the_same_code(self):
        nonce = self.open_page()
        self.bot_start(nonce)
        self.bot_contact()
        code = self.bot_code()

        # A retried task or a second tap: the same code, the nonce stays with this account.
        self.assertEqual(self.bot_contact(), "code sent")
        self.assertEqual(self.bot_start(nonce), "code sent")
        self.assertEqual(self.bot_code(), code)
        self.assertEqual(self.bot_start(nonce, tg_id=5555), "login expired")
        self.assertEqual(self.submit(code)["state"], "done")

    def test_two_requests_with_the_code_sign_up_once(self):
        nonce = self.open_page()
        self.bot_start(nonce)
        self.bot_contact()
        code = self.bot_code()
        real_delete = self.redis.delete

        # Another request of this session finished the nonce between reading and deleting it.
        with mock.patch.object(self.redis, "delete", side_effect=lambda *keys: real_delete(*keys) and 0):
            result = self.submit(code)
        self.assertEqual(result["state"], "error")
        self.assertFalse(User.objects.filter(phone_number=f"+{PHONE}").exists())

    def test_nonce_of_another_session_does_not_sign_in(self):
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.open_page()
        self.bot_start(nonce)
        other = Client()

        self.assertNotEqual(self.poll(other)["code"], f"login_{nonce}")
        self.assertEqual(self.submit(self.bot_code(), client=other)["state"], "error")
        self.assertIsNone(self.signed_in_user_id(other))
        self.assertEqual(self.submit(self.bot_code())["state"], "done")

    def test_nonce_is_used_once(self):
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.open_page()
        self.bot_start(nonce)
        self.submit(self.bot_code())
        self.client.logout()

        self.assertNotEqual(self.poll()["code"], f"login_{nonce}")
        self.assertEqual(self.bot_start(nonce), "login expired")

    def test_unknown_nonce_in_the_bot(self):
        self.assertEqual(self.bot_start("unknown"), "login expired")
        self.assertEqual(self.bot_contact(), "login expired")

    def test_nonce_of_another_manager_bot_is_refused(self):
        ManagerBot.objects.create(token="888:SECOND", bot_id=888, username="second_bot", secret_token="second")
        nonce = self.open_page()
        result = self.update({"message": {"message_id": 1, "chat": {"id": TG_ID, "type": "private"},
                                          "from": self.tg_user(), "text": f"/start login_{nonce}"}},
                             secret="second")
        self.assertEqual(result, "login expired")

    def test_bot_answers_in_the_language_of_the_user(self):
        from django.conf import settings

        from separator.telegram.login import _language

        for language, _name in settings.LANGUAGES:
            self.assertEqual(_language({"language_code": language.split("-")[0]}), language)
        self.assertEqual(_language({"language_code": "xx"}), settings.LANGUAGE_CODE)
        self.assertEqual(_language({}), settings.LANGUAGE_CODE)

    # ---- pages ----------------------------------------------------------------------
    def test_login_page_offers_telegram_only_with_a_manager_bot(self):
        self.assertContains(self.client.get("/accounts/login/", HTTP_HOST=HOST), "/accounts/messenger/?channel=telegram")

        Site.objects.create(domain="other.test", name="other")
        self.assertNotContains(self.client.get("/accounts/login/", HTTP_HOST="other.test"), "/accounts/messenger/")
        self.assertEqual(self.client.get("/accounts/messenger/", HTTP_HOST="other.test").status_code, 404)

    def test_signed_in_user_is_sent_on(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/accounts/messenger/", HTTP_HOST=HOST).status_code, 302)

    # ---- linking --------------------------------------------------------------------
    def link(self):
        self.client.force_login(self.user)
        response = self.client.post("/accounts/telegram/link/", HTTP_HOST=HOST)
        self.assertEqual(response.url, "/accounts/messenger/?channel=telegram")
        return self.poll()["code"].removeprefix("login_")

    def test_link_and_unlink(self):
        nonce = self.link()
        self.assertEqual(self.bot_start(nonce), "code sent")
        result = self.submit(self.bot_code())

        self.assertEqual(result["redirect"], "/users/~update/")
        self.assertEqual(self.user.telegram_account.telegram_id, TG_ID)
        self.assertContains(self.client.get("/users/~update/", HTTP_HOST=HOST), "/accounts/telegram/unlink/")

        self.client.post("/accounts/telegram/unlink/", HTTP_HOST=HOST)
        self.assertFalse(Account.objects.exists())

    def test_telegram_of_another_user_is_not_linked(self):
        other = User.objects.create(email="other@example.com")
        Account.objects.create(user=other, telegram_id=TG_ID)
        nonce = self.link()
        self.bot_start(nonce)
        self.submit(self.bot_code())

        self.assertEqual(Account.objects.get(telegram_id=TG_ID).user, other)

    def test_user_without_email_cannot_unlink(self):
        user = User.objects.create(email=None, phone_number=f"+{PHONE}")
        Account.objects.create(user=user, telegram_id=TG_ID)
        self.client.force_login(user)

        self.client.post("/accounts/telegram/unlink/", HTTP_HOST=HOST)
        self.assertTrue(Account.objects.filter(user=user).exists())

    # ---- users without email ------------------------------------------------------
    def test_user_without_email(self):
        first = User.objects.create(email="")
        second = User.objects.create(phone_number=f"+{PHONE}")
        self.assertIsNone(first.email)
        self.assertIsNone(second.email)
        self.assertEqual(str(first), f"user {first.pk}")

        admin = User.objects.create_superuser(email="admin@example.com", password="x")
        self.client.force_login(admin)
        response = self.client.get(f"/admin/users/user/{second.pk}/change/", HTTP_HOST=HOST)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["adminform"].form.fields["email"].required)

    # ---- phone verification --------------------------------------------------------
    def verify(self):
        self.client.force_login(self.user)
        response = self.client.post("/accounts/messenger/verify/", {"channel": "telegram"}, HTTP_HOST=HOST)
        self.assertEqual(response.url, "/accounts/messenger/?channel=telegram")
        page = self.client.get("/accounts/messenger/", HTTP_HOST=HOST)
        self.assertEqual(page.context["purpose"], "verify")
        return page.context["code"].removeprefix("login_")

    def test_verify_the_same_phone(self):
        self.user.phone_number = f"+{PHONE}"
        self.user.save()
        Account.objects.create(user=self.user, telegram_id=TG_ID)
        nonce = self.verify()

        # The contact is asked for even when Telegram is linked already.
        self.assertEqual(self.bot_start(nonce), "contact requested")
        self.assertEqual(self.bot_contact(), "code sent")
        self.assertEqual(self.submit(self.bot_code())["redirect"], "/users/~update/")

        self.user.refresh_from_db()
        self.assertTrue(self.user.phone_verified)
        self.assertEqual(str(self.user.phone_number), f"+{PHONE}")

    def test_verify_replaces_the_phone_and_links_telegram(self):
        self.user.phone_number = "+77010000000"
        self.user.save()
        nonce = self.verify()
        self.bot_start(nonce)
        self.bot_contact()
        self.submit(self.bot_code())

        self.user.refresh_from_db()
        self.assertTrue(self.user.phone_verified)
        self.assertEqual(str(self.user.phone_number), f"+{PHONE}")
        self.assertEqual(self.user.telegram_account.telegram_id, TG_ID)

    def test_phone_verified_by_another_user_is_refused(self):
        User.objects.create(email="other@example.com", phone_number=f"+{PHONE}", phone_verified=True)
        nonce = self.verify()
        self.bot_start(nonce)
        self.bot_contact()
        self.submit(self.bot_code())

        self.user.refresh_from_db()
        self.assertFalse(self.user.phone_verified)
        self.assertFalse(Account.objects.filter(user=self.user).exists())

    def test_verify_refuses_a_foreign_contact(self):
        nonce = self.verify()
        self.bot_start(nonce)
        self.assertEqual(self.bot_contact(contact_user_id=999), "foreign contact")

    def test_changing_the_phone_drops_the_verification(self):
        self.user.phone_number = f"+{PHONE}"
        self.user.phone_verified = True
        self.user.save()
        self.client.force_login(self.user)

        self.client.post("/users/~update/", {"name": "Owner", "phone_number": f"+{PHONE}"}, HTTP_HOST=HOST)
        self.user.refresh_from_db()
        self.assertTrue(self.user.phone_verified)

        self.client.post("/users/~update/", {"name": "Owner", "phone_number": "+77010000000"}, HTTP_HOST=HOST)
        self.user.refresh_from_db()
        self.assertFalse(self.user.phone_verified)

    def test_unverified_phone_message_on_pages(self):
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/telegram/", HTTP_HOST=HOST), "/users/~update/")
        profile = self.client.get("/users/~update/", HTTP_HOST=HOST)
        self.assertFalse(profile.context["PHONE_UNVERIFIED"])
        self.assertContains(profile, "/accounts/messenger/verify/")
        # The code page is the verification itself.
        self.client.post("/accounts/messenger/verify/", HTTP_HOST=HOST)
        self.assertFalse(self.client.get("/accounts/messenger/", HTTP_HOST=HOST).context["PHONE_UNVERIFIED"])

        self.user.phone_verified = True
        self.user.save()
        self.assertFalse(self.client.get("/telegram/", HTTP_HOST=HOST).context["PHONE_UNVERIFIED"])
        self.assertNotContains(self.client.get("/users/~update/", HTTP_HOST=HOST), "/accounts/messenger/verify/")

        admin = User.objects.create_superuser(email="admin@example.com", password="x")
        self.client.force_login(admin)
        self.assertFalse(self.client.get("/telegram/", HTTP_HOST=HOST).context["PHONE_UNVERIFIED"])

    def test_no_phone_message_on_a_site_without_messengers(self):
        Site.objects.create(domain="other.test", name="other")
        self.client.force_login(self.user)

        self.assertFalse(self.client.get("/telegram/", HTTP_HOST="other.test").context["PHONE_UNVERIFIED"])
