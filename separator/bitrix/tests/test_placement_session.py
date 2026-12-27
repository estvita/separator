"""The signed session of an opened placement: actions are checked locally, by the token alone."""

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from separator.bitrix import frames, placement_session
from separator.bitrix.models import App, AppInstance, Bitrix
from separator.knot import jobs


class PlacementSessionTests(TestCase):
    def setUp(self):
        app = App.objects.create(name="b24", client_id="app.1", client_secret="secret")
        portal = Bitrix.objects.create(domain="crm.example.kz", member_id="member1")
        self.app_instance = AppInstance.objects.create(app=app, portal=portal, auth_status="L")
        self.user = get_user_model().objects.create_user(email="manager@example.com", password="pw-123456!")
        self.factory = RequestFactory()

    def opened(self, kind="billing", user=None, **ctx):
        request = self.factory.post("/placement/")
        frames.allow_portal(request, {"domain": "crm.example.kz"}, "1")
        return placement_session.issue(request, kind, self.app_instance, user, **ctx)

    def action(self, token=None, **post):
        if token is not None:
            post[placement_session.FIELD] = token
        return self.factory.post("/placement/", post)

    def test_action_gets_the_context_of_the_token(self):
        request = self.action(self.opened(user=self.user, deal=10, client=None), deal="999")

        app_instance, user, ctx = placement_session.load(request, "billing")

        self.assertEqual((app_instance, user, ctx), (self.app_instance, self.user, {"deal": 10, "client": None}))
        self.assertEqual(app_instance.portal.domain, "crm.example.kz")
        self.assertEqual(frames.allowed_origins(request), ["https://crm.example.kz"])

    def test_refused_tokens(self):
        token = self.opened(user=self.user, deal=10)
        inactive = self.opened(user=get_user_model().objects.create_user(email="gone@example.com", is_active=False))
        cases = {
            "missing": self.action(),
            "forged": self.action(token[:-2] + ("AA" if not token.endswith("AA") else "BB")),
            "another placement": self.action(self.opened(kind="connector")),
            "inactive user": self.action(inactive),
        }
        for name, request in cases.items():
            with self.subTest(name), self.assertRaises(placement_session.PlacementExpired):
                placement_session.load(request, "billing")

        with mock.patch.object(placement_session, "MAX_AGE", -1), self.assertRaises(placement_session.PlacementExpired):
            placement_session.load(self.action(token), "billing")

    def test_action_is_told_from_opening(self):
        self.assertFalse(placement_session.is_action(self.action(AUTH_ID="token", PLACEMENT="DEFAULT")))
        self.assertTrue(placement_session.is_action(self.action("token")))
        self.assertTrue(placement_session.is_action(self.action(AUTH_ID="token", action="send")))


class JobStateTests(TestCase):
    def test_job_state(self):
        key = jobs.new()
        self.assertEqual(self.client.get(f"/placement/job/{key}/").json(), {"state": "pending"})

        jobs.done(key)
        self.assertEqual(self.client.get(f"/placement/job/{key}/").json(), {"state": "ok"})

        jobs.done(key, "Limit reached")
        response = self.client.get(f"/placement/job/{key}/")
        self.assertEqual(response.json(), {"state": "error", "error": "Limit reached"})
        self.assertIn("no-cache", response.headers["Cache-Control"])
