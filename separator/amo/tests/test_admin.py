from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from separator.amo.client import AmoError
from separator.amo.models import Account, App, Installation

User = get_user_model()


class ApiConsoleTests(TestCase):
    """amoCRM API console in the admin: one request with the installation's credentials, nothing stored."""

    def setUp(self):
        self.admin = User.objects.create_superuser(email="admin@example.com", password="x")
        self.app = App.objects.create(name="wa", code="wa", client_id="cid", client_secret="s",
                                      chat_channel_id="chan-1", chat_secret="secret")
        account = Account.objects.create(account_id=33397378, subdomain="separator", domain="separator.amocrm.ru",
                                         amojo_id="amojo-1")
        self.installation = Installation.objects.create(
            app=self.app, account=account, access_token="a", refresh_token="r", scope_id="scope-1",
            expires_at=timezone.now() + timedelta(hours=1),
        )
        self.url = reverse("admin:amo_installation_api")
        self.client.force_login(self.admin)

    def send(self, **data):
        form = {"installation": self.installation.pk, "api": "rest", "method": "GET", "path": "/api/v4/sources",
                "params": "", "body": ""}
        form.update(data)
        return self.client.post(self.url, form)

    def test_rest_request_shows_answer(self):
        with mock.patch("separator.amo.client.request", return_value={"_embedded": {"sources": [{"id": 7}]}}) as call:
            page = self.send(params='{"limit": 250}')
        call.assert_called_once_with(self.installation, "GET", "/api/v4/sources", json=None, params={"limit": 250})
        self.assertEqual(page.context["status"], 200)
        self.assertContains(page, "&quot;id&quot;: 7")

    def test_error_of_amocrm_is_shown(self):
        with mock.patch("separator.amo.client.request", side_effect=AmoError(400, {"detail": "bad"})):
            page = self.send(method="DELETE", path="/api/v4/sources/1")
        self.assertEqual(page.context["status"], 400)
        self.assertContains(page, "bad")

    def test_chats_request_fills_placeholders_and_query(self):
        with mock.patch("separator.amo.chats.request", return_value={}) as call:
            self.send(api="chats", method="POST", path="/v2/origin/custom/{channel_id}/connect",
                      params='{"a": "1"}', body='{"account_id": "x"}')
        call.assert_called_once_with(self.app, "separator.amocrm.ru", "POST",
                                     "/v2/origin/custom/chan-1/connect?a=1", {"account_id": "x"})

    def test_invalid_json_is_refused_without_request(self):
        with mock.patch("separator.amo.client.request") as call:
            page = self.send(body="{oops")
        call.assert_not_called()
        self.assertIsNone(page.context["status"])
        self.assertTrue(page.context["form"].errors["body"])

    def test_staff_without_superuser_is_refused(self):
        staff = User.objects.create_user(email="staff@example.com", password="x", is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(self.url).status_code, 403)

    def test_change_page_links_console_with_installation(self):
        page = self.client.get(reverse("admin:amo_installation_change", args=[self.installation.pk]))
        self.assertContains(page, f"{self.url}?installation={self.installation.pk}")
        console = self.client.get(f"{self.url}?installation={self.installation.pk}")
        self.assertEqual(console.status_code, 200)
