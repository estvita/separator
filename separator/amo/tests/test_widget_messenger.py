"""Sign-in from the widget iframe with a messenger code, as on the site login page, without cookies."""

from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from separator.amo.models import AccountUser, Installation
from separator.telegram.tests.test_telegram import FakeRedis
from separator.users import messenger_login
from separator.users.models import SiteProfile, User

from . import test_calls
from .test_calls import AmoTestBase

SENDER = "77011234567"


# The ways to sign in come from the site profile of the request host: the frame opens on the App site.
@override_settings(ALLOWED_HOSTS=["*"])
class WidgetMessengerTests(AmoTestBase):
    # Helpers of the email and password tests (a module reference: an imported test class would run here again).
    frame_token = test_calls.AmoWidgetConnectTests.frame_token
    client_ip = staticmethod(test_calls.AmoWidgetConnectTests.client_ip)
    enable_totp = test_calls.AmoWidgetConnectTests.enable_totp

    def setUp(self):
        super().setUp()
        Installation.objects.filter(pk=self.installation.pk).update(owner=None)
        cache.clear()
        self.redis = FakeRedis()
        patch = mock.patch("separator.users.messenger_login.redis_client", self.redis)
        patch.start()
        self.addCleanup(patch.stop)
        SiteProfile.objects.create(site=self.app.site, owner=self.user, whatsapp_phone=self.phone)
        mock.patch("separator.amo.client.request", return_value={}).start()

    def post(self, data, user_id=501):
        return self.client.post("/amo/widget/connect/", {"token": self.frame_token(user_id), **data},
                                HTTP_HOST="dev.example.com", **self.client_ip())

    def open_code_page(self, user_id=501):
        page = self.post({"step": "messenger", "channel": "whatsapp"}, user_id)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["state"], "messenger")
        self.assertEqual([way["channel"] for way in page.context["ways"]], ["whatsapp"])
        return page

    def answer(self, page):
        """The messenger side: the code login_<nonce> came from SENDER, who got the 6-digit answer."""
        nonce = page.context["code"].removeprefix(messenger_login.CODE_PREFIX)
        return messenger_login.confirm(nonce, messenger_login.load(nonce), "whatsapp", phone=SENDER, name="Анна")

    def submit(self, page, otp, user_id=501):
        return self.post({"step": "otp", "login": page.context["frame"]["otp"]["login"], "otp": otp}, user_id)

    def test_frame_opens_with_the_ways_of_the_site(self):
        page = self.post({})
        self.assertEqual(page.context["state"], "choose")
        self.assertContains(page, 'name="channel" value="whatsapp"')
        self.assertNotContains(page, 'value="telegram"')
        self.assertContains(page, 'name="step" value="email"')

    def test_email_button_opens_password_form(self):
        page = self.post({"step": "email", "email": "anna@example.com"})
        self.assertEqual(page.context["state"], "login")
        self.assertContains(page, 'name="password"')

    def test_sign_up_offers_the_ways_of_the_site(self):
        page = self.post({"step": "signup", "email": "anna@example.com"})
        self.assertEqual(page.context["state"], "signup")
        self.assertContains(page, 'name="channel" value="whatsapp"')
        self.assertContains(page, 'name="step" value="signup_email"')
        form = self.post({"step": "signup_email", "email": "anna@example.com"})
        self.assertEqual(form.context["state"], "form")
        self.assertContains(form, 'name="phone"')

    def test_messenger_of_no_site_channel_is_refused(self):
        self.assertEqual(self.post({"step": "messenger", "channel": "telegram"}).status_code, 403)

    # Sign-up is closed by default (DJANGO_ACCOUNT_ALLOW_REGISTRATION); the dev .env opens it, CI does not.
    @override_settings(ACCOUNT_ALLOW_REGISTRATION=True)
    def test_new_whatsapp_user_signs_up_and_links(self):
        page = self.open_code_page()
        resp = self.submit(page, self.answer(page))
        self.assertEqual(resp.context["state"], "linked")
        user = User.objects.get(phone_number=f"+{SENDER}")
        self.assertTrue(user.phone_verified)
        self.assertEqual(AccountUser.objects.get(amo_user_id=501).user, user)
        self.installation.refresh_from_db()
        self.assertEqual(self.installation.owner, user)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_verified_phone_signs_in_its_account(self):
        User.objects.filter(pk=self.user.pk).update(phone_number=f"+{SENDER}", phone_verified=True)
        page = self.open_code_page()
        resp = self.submit(page, self.answer(page))
        self.assertEqual(resp.context["state"], "linked")
        self.assertEqual(AccountUser.objects.get(amo_user_id=501).user, self.user)
        self.assertEqual(User.objects.count(), 1)

    def test_wrong_code_links_nothing(self):
        page = self.open_code_page()
        otp = self.answer(page)
        resp = self.submit(page, "111111" if otp == "000000" else "000000")
        self.assertEqual(resp.context["state"], "messenger")
        self.assertTrue(resp.context["error"])
        self.assertEqual(resp.context["code"], page.context["code"])
        self.assertFalse(AccountUser.objects.exists())

    def test_code_is_bound_to_the_frame(self):
        page = self.open_code_page(user_id=501)
        otp = self.answer(page)
        resp = self.submit(page, otp, user_id=502)
        self.assertEqual(resp.context["state"], "messenger")
        self.assertNotEqual(resp.context["code"], page.context["code"])
        self.assertFalse(AccountUser.objects.exists())

    def test_phone_of_unverified_account_goes_back_with_the_reason(self):
        User.objects.filter(pk=self.user.pk).update(phone_number=f"+{SENDER}")
        page = self.open_code_page()
        resp = self.submit(page, self.answer(page))
        self.assertEqual(resp.context["state"], "choose")
        self.assertTrue(resp.context["error"])
        self.assertFalse(AccountUser.objects.exists())

    def test_two_factor_asks_code_before_linking(self):
        User.objects.filter(pk=self.user.pk).update(phone_number=f"+{SENDER}", phone_verified=True)
        self.enable_totp()
        page = self.open_code_page()
        resp = self.submit(page, self.answer(page))
        self.assertEqual(resp.context["state"], "code")
        self.assertFalse(AccountUser.objects.exists())
