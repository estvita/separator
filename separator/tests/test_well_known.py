from datetime import datetime, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone


class SecurityTxtTests(TestCase):
    def test_fields_required_by_rfc_9116(self):
        response = self.client.get("/.well-known/security.txt")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        fields = dict(line.split(": ", 1) for line in response.content.decode().splitlines())
        self.assertEqual(fields["Contact"], "https://github.com/estvita/separator/issues/new")
        expires = datetime.fromisoformat(fields["Expires"])
        self.assertGreater(expires, timezone.now() + timedelta(days=30))
        self.assertLess(expires, timezone.now() + timedelta(days=365))


class ChangePasswordTests(TestCase):
    def test_leads_to_the_password_form(self):
        response = self.client.get("/.well-known/change-password")

        # The specification asks for a temporary redirect: 302, 303 or 307.
        self.assertRedirects(response, reverse("account_change_password"), 302, fetch_redirect_response=False)
