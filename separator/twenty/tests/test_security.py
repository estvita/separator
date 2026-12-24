from unittest.mock import Mock, patch

from django.contrib import admin
from django.test import RequestFactory, SimpleTestCase

from separator.twenty.media import get_attachment, validate_attachment_url
from separator.twenty.models import TwentyAccount


class AttachmentUrlTests(SimpleTestCase):
    def test_rejects_cross_origin_redirect_before_request(self):
        redirect = Mock(is_redirect=True, headers={"Location": "http://127.0.0.1/private"})
        with patch("separator.twenty.media.requests.get", return_value=redirect) as get:
            with self.assertRaises(ValueError):
                get_attachment("https://crm.example.com/file", "https://crm.example.com", timeout=5)
        get.assert_called_once()
        redirect.close.assert_called_once()

    def test_allows_same_origin_redirect(self):
        redirect = Mock(is_redirect=True, headers={"Location": "/file/2"})
        result = Mock(is_redirect=False)
        with patch("separator.twenty.media.requests.get", side_effect=[redirect, result]) as get:
            self.assertIs(get_attachment("https://crm.example.com/file", "https://crm.example.com", timeout=5), result)
        self.assertEqual(get.call_args_list[1].args[0], "https://crm.example.com/file/2")

    def test_rejects_same_host_with_different_port_or_credentials(self):
        for url in ("https://crm.example.com:8443/file", "https://user@crm.example.com/file"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_attachment_url(url, "https://crm.example.com")


class TwentyAdminSecretsTests(SimpleTestCase):
    def test_admin_form_never_contains_connection_token_or_digest(self):
        account = TwentyAccount(workspace_id="c61860d5-9378-4ac8-ae5e-5621da986ba8",
                                ingest_url="https://crm.example.com/webhooks/server/a/b")
        account.issue_token()
        request = RequestFactory().get("/admin/twenty/twentyaccount/")
        request.user = Mock(is_superuser=True, has_perm=Mock(return_value=True))
        form = admin.site._registry[TwentyAccount].get_form(request, account)(instance=account)
        self.assertNotIn("connection_token", form.fields)
        self.assertNotIn("token_digest", form.fields)
        self.assertNotIn("workspace_id", form.fields)
        self.assertNotIn("workspace_name", form.fields)
