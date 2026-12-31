"""The admin pages of WABA accounts."""

import re

from django.test import TestCase
from django.urls import reverse

from separator.users.models import User
from separator.waba.models import App, Phone, Template, Waba


class WabaAdminTests(TestCase):
    def test_the_owner_of_an_account_with_templates_is_changed(self):
        admin = User.objects.create(email="admin@example.com", is_staff=True, is_superuser=True)
        owner = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="APP", client_secret="s", access_token="t")
        waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token")
        Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=waba)
        for pk in ("T1", "T2"):
            Template.objects.create(id=pk, waba=waba, name=pk, lang="en", status="APPROVED", default=pk == "T1")
        self.client.force_login(admin)
        url = reverse("admin:waba_waba_change", args=[waba.pk])

        # The rows go back as the page has them: a key that is not on the page is not sent.
        page = self.client.get(url).content.decode()
        data = {"app": app.pk, "waba_id": "WABA1", "dataset": 0, "owner": owner.pk, "subscribed": "on"}
        for tag in re.findall(r"<input[^>]*>", page):
            field = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
            if re.match(r"(phones|templates)-(?!__prefix__)", field.get("name", "")) and (
                field["type"] != "checkbox" or " checked" in tag
            ):
                data[field["name"]] = field.get("value", "on")
        self.assertRedirects(self.client.post(url, data), reverse("admin:waba_waba_changelist"),
                             fetch_redirect_response=False)

        waba.refresh_from_db()
        self.assertEqual((waba.owner, waba.access_token), (owner, "waba-token"))
        self.assertEqual(list(waba.templates.order_by("id").values_list("id", "default")), [("T1", True), ("T2", False)])
