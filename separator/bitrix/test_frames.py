"""Who may show our pages in a frame: CSP frame-ancestors, https://developer.mozilla.org/docs/Web/HTTP/Headers/Content-Security-Policy/frame-ancestors"""

import re
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.http import HttpResponse, JsonResponse
from django.test import RequestFactory, TestCase

from separator.bitrix import frames, views
from separator.bitrix.models import App

MEMBER_ID = "a223c6b3710f85df22e9377d6c4f7553"


def frame_ancestors(response):
    policy = response.headers.get("Content-Security-Policy", "")
    for directive in policy.split(";"):
        name, _, value = directive.strip().partition(" ")
        if name == "frame-ancestors":
            return value.split()
    return None


class SitePolicyTests(TestCase):
    def test_pages_allow_cloud_portals_and_amo_without_x_frame_options(self):
        response = self.client.get("/accounts/login/")

        ancestors = frame_ancestors(response)
        self.assertIn("'self'", ancestors)
        self.assertIn("https://*.bitrix24.kz", ancestors)
        self.assertIn("https://*.kommo.com", ancestors)
        self.assertNotIn("*", ancestors)
        self.assertNotIn("X-Frame-Options", response.headers)

    def test_xss_policy_is_enforced_with_the_page_nonce(self):
        response = self.client.get("/accounts/login/")

        policy = response.headers["Content-Security-Policy"]
        nonce = re.search(r"'nonce-([^']+)'", policy).group(1)
        self.assertIn("'strict-dynamic'", policy)
        self.assertIn("object-src 'none'", policy)
        self.assertIn(f'nonce="{nonce}"', response.content.decode())
        self.assertNotIn("Content-Security-Policy-Report-Only", response.headers)


class OnPremisePortalTests(TestCase):
    def setUp(self):
        self.app = App.objects.create(name="b24", client_id="app.1", client_secret="secret")

    def open_app(self, domain, protocol="1", placement="OTHER"):
        install = {"member_id": MEMBER_ID, "domain": domain, "installed": True}
        with mock.patch.object(views, "get_app", return_value=(self.app, install)):
            return self.client.post(
                f"/app-settings/?DOMAIN=ignored.example&PROTOCOL={protocol}",
                {"AUTH_ID": "token", "member_id": MEMBER_ID, "PLACEMENT": placement},
            )

    def test_portal_from_app_info_may_frame_the_whole_session(self):
        response = self.open_app("crm.example.kz")
        self.assertIn("https://crm.example.kz", frame_ancestors(response))
        self.assertNotIn("https://ignored.example", frame_ancestors(response))

        response = self.client.get("/accounts/login/")
        self.assertIn("https://crm.example.kz", frame_ancestors(response))

    def test_another_session_does_not_see_the_portal(self):
        self.open_app("crm.example.kz")
        self.client.logout()
        self.client.cookies.clear()

        response = self.client.get("/accounts/login/")
        self.assertNotIn("https://crm.example.kz", frame_ancestors(response))

    def test_portal_survives_logout_inside_the_frame(self):
        user = get_user_model().objects.create_user(email="user@example.com", password="pw-123456!")
        self.open_app("crm.example.kz")
        self.client.force_login(user)

        response = self.client.post("/accounts/logout/")
        self.assertIn("https://crm.example.kz", frame_ancestors(response))
        response = self.client.get("/accounts/login/")
        self.assertIn("https://crm.example.kz", frame_ancestors(response))

    def test_portal_survives_autologin_as_another_user(self):
        previous = get_user_model().objects.create_user(email="previous@example.com", password="pw-123456!")
        owner = get_user_model().objects.create_user(email="owner@example.com", password="pw-123456!")
        self.client.force_login(previous)

        with mock.patch.object(views, "get_owner", return_value=(owner, None)):
            response = self.open_app("crm.example.kz", placement="DEFAULT")

        self.assertEqual(self.client.session["_auth_user_id"], str(owner.pk))
        self.assertIn("https://crm.example.kz", frame_ancestors(response))
        response = self.client.get("/accounts/login/")
        self.assertIn("https://crm.example.kz", frame_ancestors(response))

    def test_http_portal(self):
        response = self.open_app("192.168.0.10:8080", protocol="0")
        self.assertIn("http://192.168.0.10:8080", frame_ancestors(response))

    def test_keeps_last_portals_only(self):
        for number in range(frames.MAX_ORIGINS + 2):
            self.open_app(f"crm{number}.example.kz")

        stored = self.client.session[frames.SESSION_KEY]
        self.assertEqual(len(stored), frames.MAX_ORIGINS)
        self.assertEqual(stored[-1], f"https://crm{frames.MAX_ORIGINS + 1}.example.kz")

    def test_admin_keeps_the_portal_without_script_policy(self):
        self.open_app("crm.example.kz")

        response = self.client.get(f"/{settings.ADMIN_URL}login/")

        self.assertIn("https://crm.example.kz", frame_ancestors(response))
        self.assertNotIn("script-src", response.headers["Content-Security-Policy"])


class AllowPortalTests(TestCase):
    def run_middleware(self, install, response):
        request = RequestFactory().get("/")
        request.session = self.client.session
        frames.allow_portal(request, install)
        return frames.FrameAncestorsMiddleware(lambda _request: response)(request), request

    def test_rejects_malformed_domain(self):
        for domain in ("", "evil.example 'unsafe-inline'", "a.example;script-src *", "*.example.com"):
            with self.subTest(domain=domain):
                _response, request = self.run_middleware({"domain": domain}, HttpResponse())
                self.assertNotIn(frames.SESSION_KEY, request.session)

    def test_skips_non_html_responses(self):
        response, request = self.run_middleware({"domain": "crm.example.kz"}, JsonResponse({}))
        self.assertFalse(hasattr(response, "_csp_config"))
        self.assertNotIn(frames.SESSION_KEY, request.session)

