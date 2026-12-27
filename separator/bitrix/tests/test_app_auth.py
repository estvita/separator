"""Checking a Bitrix24 access token against our app installation.

The token is checked with app.info on the authorization server, never on the
portal named in the request: https://apidocs.bitrix24.ru/settings/app-installation/mass-market-apps/installation-callback.html
The answer must name our client_id, the member_id from the request and a finished
installation (install.installed, https://apidocs.bitrix24.ru/api-reference/common/system/app-info.html).
"""

from unittest import mock

from django.test import RequestFactory, TestCase, override_settings

from separator.bitrix import utils, views
from separator.bitrix.models import App, Bitrix

OAUTH_URL = "https://oauth.bitrix24.tech"
MEMBER_ID = "a223c6b3710f85df22e9377d6c4f7553"
DOMAIN = "walldecor.bitrix24.kz"


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def app_info(**install):
    return FakeResponse({
        "result": {
            "client_id": "app.1",
            "install": {
                "installed": True,
                "version": 1,
                "status": "L",
                "domain": DOMAIN,
                "client_endpoint": f"https://{DOMAIN}/rest/",
                "member_id": MEMBER_ID,
                **install,
            },
            "user_id": 1,
        },
    })


@override_settings(BITRIX_OAUTH_URL=OAUTH_URL)
class GetAppTests(TestCase):
    def setUp(self):
        self.app = App.objects.create(name="b24", client_id="app.1", client_secret="secret")

    def get_app(self, response, member_id=MEMBER_ID, **kwargs):
        with mock.patch.object(utils.requests, "get", return_value=response) as get:
            result = utils.get_app("token", member_id, **kwargs)
        return result, get

    def test_returns_app_and_installation_of_requested_portal(self):
        (app, install), get = self.get_app(app_info())

        self.assertEqual(app, self.app)
        self.assertEqual(install["domain"], DOMAIN)
        get.assert_called_once_with(f"{OAUTH_URL}/rest/app.info", params={"auth": "token"}, timeout=(5, 15))

    def test_rejects_token_of_another_portal(self):
        with self.assertRaises(utils.BitrixAuthError):
            self.get_app(app_info(member_id="another"))

    def test_rejects_missing_member_id_without_calling_bitrix(self):
        with mock.patch.object(utils.requests, "get") as get:
            with self.assertRaises(utils.BitrixAuthError):
                utils.get_app("token", "")
        get.assert_not_called()

    def test_rejects_unfinished_installation(self):
        with self.assertRaises(utils.BitrixAuthError):
            self.get_app(app_info(installed=False))

    def test_installation_page_accepts_unfinished_installation(self):
        (app, _install), _get = self.get_app(app_info(installed=False), require_installed=False)

        self.assertEqual(app, self.app)

    def test_rejects_token_of_another_app(self):
        response = app_info()
        response._payload["result"]["client_id"] = "app.other"
        with self.assertRaises(App.DoesNotExist):
            self.get_app(response)


class GetOwnerTests(TestCase):
    def test_new_portal_takes_domain_from_app_info_not_from_request(self):
        app = App.objects.create(name="b24", client_id="app.1", client_secret="secret")
        request = RequestFactory().post(
            "/?DOMAIN=attacker.example&PROTOCOL=1",
            {"AUTH_ID": "token", "member_id": MEMBER_ID},
        )
        install = app_info().json()["result"]["install"]
        b24_user = mock.Mock(owner_id=None)

        with mock.patch.object(views, "get_b24_user", return_value=b24_user) as get_b24_user, \
                mock.patch.object(views.bitrix_auth, "create_link", return_value="/link/"):
            views.get_owner(request, app, install)

        portal = Bitrix.objects.get(member_id=MEMBER_ID)
        self.assertEqual(portal.domain, DOMAIN)
        get_b24_user.assert_called_once_with(app, portal, "token", None)
