"""Installing the app: the protocol of the portal's REST.

The installation page binds ONAPPINSTALL over the protocol Bitrix24 opened it with (PROTOCOL: 1 is https); the errors
of event.bind: https://apidocs.bitrix24.ru/api-reference/events/event-bind.html
For an app without an interface Bitrix24 binds ONAPPINSTALL itself; the event carries auth[client_endpoint], the REST
address of the portal: https://apidocs.bitrix24.ru/api-reference/common/events/on-app-install.html
"""

from unittest import mock

import requests
from django.test import TestCase

from separator.bitrix import utils, views
from separator.bitrix.models import App, AppInstance, Bitrix

MEMBER_ID = "a223c6b3710f85df22e9377d6c4f7553"
DOMAIN = "crm.example.kz"
INSTALL = {"member_id": MEMBER_ID, "domain": DOMAIN, "installed": True}
PROFILE = b'{"result": {"ID": "3", "ADMIN": true}}'


def answer(url, status=200, body=b'{"result": true}'):
    response = requests.Response()
    response.status_code, response.url, response._content = status, url, body
    return response


class InstallTestCase(TestCase):
    def setUp(self):
        self.app = App.objects.create(name="b24", client_id="app.1", client_secret="secret", site_id=1)

    def portal(self):
        return Bitrix.objects.filter(member_id=MEMBER_ID).values_list("domain", "protocol").first()


class InstallPageTests(InstallTestCase):
    def install(self, protocol, **post):
        with mock.patch.object(views, "get_app", return_value=(self.app, INSTALL)), \
                mock.patch.object(views.requests, "post", **post) as sent:
            response = self.client.post(
                f"/app-install/?DOMAIN=ignored.example&PROTOCOL={protocol}",
                {"AUTH_ID": "token", "member_id": MEMBER_ID},
            )
        self.url = sent.call_args.args[0]
        return response

    def test_new_portal_gets_the_protocol_it_answered_over(self):
        for protocol, scheme in (("0", "http"), ("1", "https")):
            with self.subTest(protocol=protocol):
                Bitrix.objects.all().delete()
                url = f"{scheme}://{DOMAIN}/rest/event.bind"
                self.assertEqual(self.install(protocol, return_value=answer(url)).status_code, 200)
                self.assertEqual(self.url, url)
                self.assertEqual(self.portal(), (DOMAIN, scheme))

    def test_reinstall_corrects_the_protocol(self):
        Bitrix.objects.create(member_id=MEMBER_ID, domain=DOMAIN)
        self.install("0", return_value=answer(f"http://{DOMAIN}/rest/event.bind"))
        self.assertEqual(self.portal(), (DOMAIN, "http"))

    def test_handler_bound_earlier_also_proves_the_protocol(self):
        Bitrix.objects.create(member_id=MEMBER_ID, domain=DOMAIN)
        self.install("0", return_value=answer(
            f"http://{DOMAIN}/rest/event.bind", 400,
            b'{"error": "ERROR_CORE", "error_description": "Unable to set event handler: Handler already binded"}',
        ))
        self.assertEqual(self.portal(), (DOMAIN, "http"))

    def test_redirect_to_https_saves_https(self):
        self.install("0", return_value=answer(f"https://{DOMAIN}/rest/event.bind"))
        self.assertEqual(self.portal(), (DOMAIN, "https"))

    def test_failed_installation_changes_nothing(self):
        Bitrix.objects.create(member_id=MEMBER_ID, domain=DOMAIN)
        self.install("0", side_effect=requests.ConnectionError("refused"))
        self.install("0", return_value=answer(f"http://{DOMAIN}/rest/event.bind", 401, b'{"error": "NO_AUTH_FOUND"}'))
        self.assertEqual(self.portal(), (DOMAIN, "https"))


class InstallEventTests(InstallTestCase):
    def event(self, endpoint=f"https://{DOMAIN}/rest/", profile=None, run=utils.event_processor.run, **call_api):
        data = {
            "event": "ONAPPINSTALL", "auth[access_token]": "at", "auth[refresh_token]": "rt", "auth[status]": "F",
            "auth[application_token]": "app-token", "auth[member_id]": MEMBER_ID, "auth[user_id]": "3",
        }
        if endpoint:
            data["auth[client_endpoint]"] = endpoint
        profile = profile or [answer("", body=PROFILE)]
        with mock.patch.object(utils, "get_app", return_value=(self.app, INSTALL)), \
                mock.patch.object(utils.requests, "post", side_effect=profile) as post, \
                mock.patch.object(utils.bitrix_tasks, "call_api", **call_api) as self.call_api:
            result = run(data)
        self.profile_url = post.call_args_list[0].args[0]
        return result

    def test_new_portal_takes_the_protocol_of_the_event(self):
        for endpoint, scheme in ((f"http://{DOMAIN}/rest/", "http"), (f"https://{DOMAIN}/rest/", "https"), (None, "https")):
            with self.subTest(endpoint=endpoint):
                Bitrix.objects.all().delete()
                self.event(endpoint)
                self.assertEqual(self.portal(), (DOMAIN, scheme))
                self.assertEqual(self.profile_url, f"{scheme}://{DOMAIN}/rest/profile")
                self.assertEqual(AppInstance.objects.get().credentials.count(), 1)

    def test_event_keeps_the_protocol_saved_by_the_installation_page(self):
        Bitrix.objects.create(member_id=MEMBER_ID, domain=DOMAIN, protocol="https")
        self.event(f"http://{DOMAIN}/rest/")
        self.assertEqual(self.portal(), (DOMAIN, "https"))

    def test_network_failure_is_retried(self):
        result = self.event(
            profile=[requests.Timeout("timed out"), answer("", 502, b"<html>"), answer("", body=PROFILE)],
            run=lambda data: utils.event_processor.apply(args=[data]),
        )
        self.assertEqual(result.state, "SUCCESS", result.result)
        self.assertEqual(AppInstance.objects.get().credentials.count(), 1)

    def test_refusal_of_the_portal_stops_the_installation_with_its_reason(self):
        refusal = b'{"error": "NO_AUTH_FOUND", "error_description": "Wrong authorization data"}'
        with self.assertRaisesMessage(utils.BitrixAuthError, "profile: 401 NO_AUTH_FOUND Wrong authorization data"):
            self.event(profile=[answer("", 401, refusal)])
        self.call_api.assert_not_called()

    def test_user_without_administrator_rights_is_named_as_the_reason(self):
        with self.assertRaisesMessage(Exception, "events_bind: event.get: No active users for portal"), \
                self.captureOnCommitCallbacks(execute=True):
            self.event(
                profile=[answer("", body=b'{"result": {"ID": "3", "ADMIN": false}}')],
                return_value="No active users for portal",
            )
