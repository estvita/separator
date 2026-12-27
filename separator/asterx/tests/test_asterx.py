from unittest import mock

import requests
from django.contrib.sites.models import Site
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from separator.asterx.models import Server, Settings
from separator.asterx import utils
from separator.asterx.utils import portal_access_token
from separator.bitrix import crest
from separator.bitrix.models import App, AppInstance, Bitrix, Credential
from separator.bitrix.models import User as B24User


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)
        self.headers = {}

    def json(self):
        return self._payload


AUTHORIZATION_ERROR = FakeResponse(401, {"error": "authorization_error", "error_description": "Unable to authorize user"})
EXPIRED_TOKEN = FakeResponse(401, {"error": "expired_token", "error_description": "The access token provided has expired."})


def profile(admin=True):
    return FakeResponse(200, {"result": {"ID": "1", "ADMIN": admin}})


class FakeBitrix:
    """Bitrix24 REST `profile` answers by access token; OAuth refresh issues `<refresh token>-new`."""

    def __init__(self, profiles):
        self.profiles = profiles
        self.refreshed = []

    def post(self, url, json=None, data=None, **kwargs):
        if url.endswith("/oauth/token/"):
            self.refreshed.append(data["refresh_token"])
            return FakeResponse(200, {
                "access_token": f"{data['refresh_token']}-new",
                "refresh_token": f"{data['refresh_token']}-next",
            })
        assert url.endswith("/rest/profile"), url
        answer = self.profiles[json["auth"]]
        if isinstance(answer, Exception):
            raise answer
        return answer


class AsterxTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        quiet = mock.patch.object(utils.logger, "warning")
        quiet.start()
        self.addCleanup(quiet.stop)
        site, _ = Site.objects.update_or_create(id=1, defaults={"domain": "separator.test", "name": "separator"})
        self.portal = Bitrix.objects.create(domain="thoth.bitrix24.kz", member_id="member1")
        app = App.objects.create(name="asterx", client_id="asterx", client_secret="secret", site=site)
        self.instance = AppInstance.objects.create(app=app, portal=self.portal, auth_status="L")

    def user(self, name, admin=True, active=True, instance=None):
        b24_user = B24User.objects.create(bitrix=self.portal, user_id=B24User.objects.count() + 1,
                                          admin=admin, active=active)
        Credential.objects.create(app_instance=instance or self.instance, user=b24_user,
                                  access_token=name, refresh_token=f"{name}-rt")
        return b24_user

    def bitrix(self, **profiles):
        fake = FakeBitrix(profiles)
        patcher = mock.patch.object(crest.requests, "post", side_effect=fake.post)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake


class PortalAccessTokenTests(AsterxTestCase):
    def test_skips_users_who_are_not_admins(self):
        self.user("employee", admin=False)
        self.user("admin")
        self.bitrix(employee=profile(admin=False), admin=profile())

        self.assertEqual(portal_access_token(self.instance), "admin")

    def test_dismissed_admin_is_deactivated_and_next_admin_used(self):
        dismissed = self.user("dismissed")
        self.user("admin")
        self.bitrix(dismissed=AUTHORIZATION_ERROR, admin=profile())

        self.assertEqual(portal_access_token(self.instance), "admin")
        dismissed.refresh_from_db()
        self.assertFalse(dismissed.active)

    def test_admin_without_rights_loses_admin_flag(self):
        demoted = self.user("demoted")
        self.user("admin")
        self.bitrix(demoted=profile(admin=False), admin=profile())

        self.assertEqual(portal_access_token(self.instance), "admin")
        demoted.refresh_from_db()
        self.assertFalse(demoted.admin)
        self.assertTrue(demoted.active)

    def test_candidates_go_by_pk(self):
        self.user("first")
        self.user("second")
        self.bitrix(first=profile(), second=profile())

        self.assertEqual(portal_access_token(self.instance), "first")

    def test_inactive_admin_and_admin_of_another_instance_are_skipped(self):
        other = AppInstance.objects.create(app=self.instance.app, portal=self.portal, auth_status="L")
        self.user("inactive", active=False)
        self.user("other", instance=other)
        self.bitrix()

        self.assertIsNone(portal_access_token(self.instance))

    def test_expired_token_is_refreshed_by_the_check(self):
        self.user("admin")
        fake = self.bitrix(admin=EXPIRED_TOKEN, **{"admin-rt-new": profile()})

        self.assertEqual(portal_access_token(self.instance), "admin-rt-new")
        self.assertEqual(fake.refreshed, ["admin-rt"])

    def test_refresh_issues_a_new_token_before_the_check(self):
        self.user("admin")
        fake = self.bitrix(**{"admin-rt-new": profile()})

        self.assertEqual(portal_access_token(self.instance, refresh=True), "admin-rt-new")
        self.assertEqual(fake.refreshed, ["admin-rt"])

    def test_refreshed_token_of_dismissed_admin_is_not_returned(self):
        dismissed = self.user("dismissed")
        self.user("admin")
        self.bitrix(**{"dismissed-rt-new": AUTHORIZATION_ERROR, "admin-rt-new": profile()})

        self.assertEqual(portal_access_token(self.instance, refresh=True), "admin-rt-new")
        dismissed.refresh_from_db()
        self.assertFalse(dismissed.active)

    def test_unreachable_bitrix_returns_the_token_unchecked(self):
        self.user("admin")
        self.bitrix(admin=requests.exceptions.ConnectionError("down"))

        self.assertEqual(portal_access_token(self.instance), "admin")

    def test_no_working_admin_returns_none(self):
        self.user("dismissed")
        self.bitrix(dismissed=AUTHORIZATION_ERROR)

        self.assertIsNone(portal_access_token(self.instance))


class RefreshTokenApiTests(AsterxTestCase):
    url = "/api/asterx/refresh_token/"

    def setUp(self):
        super().setUp()
        self.server = Server.objects.create(settings=Settings.objects.create(app_instance=self.instance))
        self.client = APIClient()

    def refresh(self, member_id="member1"):
        return self.client.post(self.url, {"server_id": str(self.server.id), "member_id": member_id}, format="json")

    def test_returns_refreshed_token_of_working_admin(self):
        self.user("employee", admin=False)
        self.user("dismissed")
        self.user("admin")
        self.bitrix(**{"dismissed-rt-new": AUTHORIZATION_ERROR, "admin-rt-new": profile()})

        response = self.refresh()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"access_token": "admin-rt-new"})

    def test_without_working_admin_answers_as_before(self):
        self.user("employee", admin=False)
        self.bitrix()

        response = self.refresh()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_portal_of_another_server_gets_no_token(self):
        Bitrix.objects.create(domain="other.bitrix24.kz", member_id="member2")
        self.user("admin")
        fake = self.bitrix(**{"admin-rt-new": profile()})

        response = self.refresh(member_id="member2")

        self.assertEqual(response.json(), {"status": "ok"})
        self.assertEqual(fake.refreshed, [])
