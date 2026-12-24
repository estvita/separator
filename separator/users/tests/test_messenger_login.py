import re
from unittest import mock

from django.contrib.sites.models import Site
from django.test import override_settings

from separator.knot.tests.testing import CLIENT, CLIENT_BSUID, RoutingTestCase, text
from separator.telegram.models import ManagerBot
from separator.telegram.tests.test_telegram import FakeRedis
from separator.users import messenger_login
from separator.users.models import SiteProfile, User

HOST = "separator.test"
CODE_RE = re.compile(r"\b\d{6}\b")


# No proxy in tests: the client IP (the limit of new codes) comes from REMOTE_ADDR.
@override_settings(ALLOWED_HOSTS=["*"], ACCOUNT_ALLOW_REGISTRATION=True, ALLAUTH_TRUSTED_CLIENT_IP_HEADER=None)
class WhatsAppLoginTests(RoutingTestCase):
    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        patch = mock.patch("separator.users.messenger_login.redis_client", self.redis)
        patch.start()
        self.addCleanup(patch.stop)
        self.profile = SiteProfile.objects.create(site=Site.objects.get(domain=HOST), owner=self.user,
                                                  whatsapp_phone=self.phone)

    # ---- driving ----------------------------------------------------------------
    def open_page(self, url="/accounts/messenger/?channel=whatsapp"):
        response = self.client.get(url, HTTP_HOST=HOST)
        self.assertEqual(response.status_code, 200)
        way = response.context["ways"][0]
        self.assertEqual(way["channel"], "whatsapp")
        code = response.context["code"]
        self.assertEqual(way["url"], f"https://wa.me/77000000001?text={code}")
        return code

    def poll(self):
        """The page again: the code to send it shows."""
        response = self.client.get("/accounts/messenger/", HTTP_HOST=HOST)
        self.assertEqual(response.status_code, 200)
        return {"code": response.context["code"]}

    def submit(self, code):
        """The 6-digit code entered on the page: done with a redirect, or the page again with an error."""
        response = self.client.post("/accounts/messenger/", {"otp": code}, HTTP_HOST=HOST)
        if response.status_code == 302:
            return {"state": "done", "redirect": response.url}
        return {"state": "error", "error": response.context["error"], "code": response.context["code"]}

    def replies(self):
        return [m for m in self.http.whatsapp_messages() if m.get("type") == "text"]

    def wa_code(self):
        """The 6-digit code of the last WhatsApp answer, or None."""
        match = CODE_RE.search(self.replies()[-1]["text"]["body"])
        return match.group() if match else None

    def signed_in_user_id(self):
        return self.client.session.get("_auth_user_id")

    # ---- sign-up and sign-in ------------------------------------------------------
    def test_new_user_signs_up_with_the_whatsapp_number(self):
        code = self.open_page()

        self.assertEqual(self.waba_message(text(f" {code} ")), "login code")
        self.assertEqual(self.http.crm_messages(), [])
        self.assertEqual([r["to"] for r in self.replies()], [CLIENT])
        self.assertIn(HOST, self.replies()[-1]["text"]["body"])
        result = self.submit(self.wa_code())

        self.assertEqual(result["state"], "done")
        user = User.objects.get(phone_number=f"+{CLIENT}")
        self.assertIsNone(user.email)
        self.assertTrue(user.phone_verified)
        self.assertEqual(user.name, "Client")
        self.assertEqual(user.site.domain, HOST)
        self.assertFalse(user.has_usable_password())
        self.assertEqual(self.signed_in_user_id(), str(user.pk))

    def test_signup_page_links_to_the_code_page(self):
        response = self.client.get("/accounts/signup/", HTTP_HOST=HOST)
        self.assertContains(response, "/accounts/messenger/?channel=whatsapp")

    def test_verified_phone_signs_in(self):
        self.user.phone_number = f"+{CLIENT}"
        self.user.phone_verified = True
        self.user.save()
        code = self.open_page()
        self.waba_message(text(code))

        self.assertEqual(self.submit(self.wa_code())["state"], "done")
        self.assertEqual(self.signed_in_user_id(), str(self.user.pk))
        self.assertEqual(User.objects.count(), 1)

    def test_code_goes_only_to_the_number_that_sent_login(self):
        """A victim talked into sending this browser's login_ code, or a forged webhook with the victim's number:
        the 6-digit code reaches only that WhatsApp number, and the browser is not signed in without it."""
        self.user.phone_number = f"+{CLIENT}"
        self.user.phone_verified = True
        self.user.save()
        code = self.open_page()
        self.waba_message(text(code))

        self.assertEqual([r["to"] for r in self.replies()], [CLIENT])
        self.assertEqual(self.poll()["code"], code)  # the page only asks for the 6-digit code
        wrong = "111111" if self.wa_code() == "000000" else "000000"
        self.assertEqual(self.submit(wrong)["state"], "error")
        self.assertIsNone(self.signed_in_user_id())

    def test_unverified_phone_does_not_sign_in(self):
        self.user.phone_number = f"+{CLIENT}"
        self.user.save()
        code = self.open_page()
        self.waba_message(text(code))

        self.assertEqual(self.submit(self.wa_code())["redirect"], "/accounts/login/")
        self.assertIsNone(self.signed_in_user_id())
        self.assertEqual(User.objects.count(), 1)

    @override_settings(ACCOUNT_ALLOW_REGISTRATION=False)
    def test_closed_signup_creates_no_user(self):
        code = self.open_page()
        self.waba_message(text(code))

        self.assertEqual(self.submit(self.wa_code())["redirect"], "/accounts/login/")
        self.assertEqual(User.objects.count(), 1)

    def test_code_is_used_once(self):
        code = self.open_page()
        self.waba_message(text(code))
        self.waba_message(text(code))  # Meta delivers the webhook again: the same 6-digit code
        self.assertEqual(len({r["text"]["body"] for r in self.replies()}), 1)
        self.submit(self.wa_code())
        self.client.logout()

        self.assertNotEqual(self.poll()["code"], code)
        self.waba_message(text(code))
        self.assertIsNone(self.wa_code())  # "the code has expired"
        self.assertEqual(self.http.crm_messages(), [])

    def test_code_of_another_site_is_refused(self):
        other = Site.objects.create(domain="other.test", name="other")
        nonce = "x" * 22
        messenger_login._save(nonce, {"state": "pending", "site_id": other.pk, "domain": other.domain,
                                      "user_id": None, "purpose": "login", "next": "", "language": "en"})

        self.assertEqual(self.waba_message(text(f"login_{nonce}")), "login code")
        self.assertEqual(messenger_login.load(nonce)["state"], "pending")
        self.assertIsNone(self.wa_code())

    def test_hidden_number_gets_an_answer_but_no_code(self):
        code = self.open_page()

        self.assertEqual(self.waba_message(text(code), phone_hidden=True), "login code")
        reply = self.replies()[-1]
        self.assertEqual(reply["recipient"], CLIENT_BSUID)
        self.assertNotIn("to", reply)
        self.assertIsNone(self.wa_code())
        self.assertEqual(messenger_login.load(code.removeprefix("login_"))["state"], "pending")

    def test_link_code_from_whatsapp_is_refused(self):
        self.profile.telegram_manager_bot = ManagerBot.objects.create(token="999:M", bot_id=999,
                                                                      username="manager_bot")
        self.profile.save()
        self.client.force_login(self.user)
        response = self.client.post("/accounts/telegram/link/", HTTP_HOST=HOST)
        code = self.client.get(response.url, HTTP_HOST=HOST).context["code"]

        self.waba_message(text(code))
        self.assertIsNone(self.wa_code())
        self.assertEqual(messenger_login.load(code.removeprefix("login_"))["state"], "pending")

    # ---- interception -------------------------------------------------------------
    def test_other_messages_go_to_the_crm(self):
        self.waba_message(text("hello"))
        self.assertEqual(self.http.crm_messages()[0]["message"]["text"], "hello")
        self.assertEqual(self.replies(), [])

    def test_code_to_a_number_of_no_site_goes_to_the_crm(self):
        code = self.open_page()
        self.profile.whatsapp_phone = None
        self.profile.save()

        self.waba_message(text(code))
        self.assertEqual(self.http.crm_messages()[0]["message"]["text"], code)
        self.assertEqual(self.replies(), [])

    def test_code_works_on_an_expired_number_without_crm(self):
        code = self.open_page()
        self.expire(self.phone)
        self.phone.knot.line = None
        self.phone.knot.save()

        self.assertEqual(self.waba_message(text(code)), "login code")
        self.assertEqual(self.submit(self.wa_code())["state"], "done")

    # ---- phone verification --------------------------------------------------------
    def verify(self):
        self.client.force_login(self.user)
        response = self.client.post("/accounts/messenger/verify/", {"channel": "whatsapp"}, HTTP_HOST=HOST)
        self.assertEqual(response.url, "/accounts/messenger/?channel=whatsapp")
        page = self.client.get(response.url, HTTP_HOST=HOST)
        self.assertEqual(page.context["purpose"], "verify")
        return page.context["code"]

    def test_verify_replaces_the_phone(self):
        self.user.phone_number = "+77010000000"
        self.user.save()
        self.waba_message(text(self.verify()))

        self.assertEqual(self.submit(self.wa_code())["redirect"], "/users/~update/")
        self.user.refresh_from_db()
        self.assertTrue(self.user.phone_verified)
        self.assertEqual(str(self.user.phone_number), f"+{CLIENT}")

    def test_phone_verified_by_another_user_is_refused(self):
        User.objects.create(email="other@example.com", phone_number=f"+{CLIENT}", phone_verified=True)
        self.waba_message(text(self.verify()))
        self.submit(self.wa_code())

        self.user.refresh_from_db()
        self.assertFalse(self.user.phone_verified)

    def test_too_many_wrong_codes_end_the_verification(self):
        self.waba_message(text(self.verify()))
        for _attempt in range(messenger_login.MAX_ATTEMPTS - 1):
            self.assertEqual(self.submit("1234567")["state"], "error")

        # The last attempt drops the nonce: back to the profile, where "Verify" starts again.
        self.assertEqual(self.submit("1234567")["redirect"], "/users/~update/")
        self.user.refresh_from_db()
        self.assertFalse(self.user.phone_verified)

    # ---- pages ----------------------------------------------------------------------
    def test_buttons_follow_the_channels_of_the_site(self):
        self.assertContains(self.client.get("/accounts/login/", HTTP_HOST=HOST), "?channel=whatsapp")
        self.assertNotContains(self.client.get("/accounts/login/", HTTP_HOST=HOST), "?channel=telegram")
        self.assertContains(self.client.get("/accounts/signup/", HTTP_HOST=HOST), "?channel=whatsapp")
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/users/~update/", HTTP_HOST=HOST), 'form="verify-phone"')

    def test_one_code_for_both_messengers(self):
        self.profile.telegram_manager_bot = ManagerBot.objects.create(token="999:M", bot_id=999,
                                                                      username="manager_bot")
        self.profile.save()
        response = self.client.get("/accounts/messenger/?channel=whatsapp", HTTP_HOST=HOST)
        code = response.context["code"]

        # ?channel shows only that messenger; the other one is a link to the same page.
        self.assertEqual([w["channel"] for w in response.context["ways"]], ["whatsapp"])
        self.assertEqual([o["label"] for o in response.context["others"]], ["Telegram"])
        self.assertIn("channel=telegram", response.context["others"][0]["url"])
        response = self.client.get("/accounts/messenger/?channel=telegram", HTTP_HOST=HOST)
        self.assertEqual([w["channel"] for w in response.context["ways"]], ["telegram"])
        self.assertEqual(response.context["ways"][0]["url"], f"https://t.me/manager_bot?start={code}")
        # Not answered yet: the same code in both messengers.
        self.assertEqual(response.context["code"], code)

    def test_new_codes_are_limited_per_ip(self):
        """allauth rate limits skip GET: the code page counts the codes it makes itself."""
        with mock.patch.object(messenger_login, "START_LIMIT", 2):
            first = self.open_page()
            self.assertEqual(self.open_page(), first)  # the code of the session is not a new one
            self.client.cookies.clear()  # another browser
            self.assertNotEqual(self.open_page(), first)
            self.client.cookies.clear()
            response = self.client.get("/accounts/messenger/", HTTP_HOST=HOST)

        self.assertEqual(response.url, "/accounts/login/")

    def test_site_without_channels(self):
        self.profile.whatsapp_phone = None
        self.profile.save()
        self.assertEqual(self.client.get("/accounts/messenger/", HTTP_HOST=HOST).status_code, 404)
        self.assertNotContains(self.client.get("/accounts/login/", HTTP_HOST=HOST), "/accounts/messenger/")
