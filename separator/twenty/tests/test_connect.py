import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.urls import reverse

from separator.twenty.models import TwentyAccount
from separator.waba.models import Phone

WORKSPACE = "c61860d5-9378-4ac8-ae5e-5621da986ba8"
PORTAL = "https://crm.example.com"
RECEIVER = f"{PORTAL}/webhooks/server/registration/resolver"
CALLBACK = f"{PORTAL}/auth/apps/callback?state=twenty-state"
WORKSPACE_NAME = "Acme Sales"


class ConnectionFlowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(email="owner@example.com", password="test-password")
        self.client.force_login(self.user)

    def _start(self, **extra):
        return self.client.post(reverse("twenty-connect-start"), data=json.dumps({
            "workspace_id": WORKSPACE,
            "callback_url": CALLBACK,
            "ingest_url": RECEIVER,
            "app_token": "twenty-app-token",
            **extra,
        }), content_type="application/json")

    @patch("separator.twenty.connect._origin", return_value=PORTAL)
    def test_app_token_verified_connection_delivers_key_once(self, _origin):
        def remote(method, url, **kwargs):
            self.assertEqual(url, f"{PORTAL}/s/separator/setup")
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer twenty-app-token")
            self.assertEqual(kwargs["json"], {"verify": True})
            return {"workspaceId": WORKSPACE, "workspaceName": WORKSPACE_NAME, "routeUrl": RECEIVER}

        with patch("separator.twenty.connect._request", side_effect=remote):
            start = self._start()
        self.assertEqual(start.status_code, 200)
        self.assertEqual(urlsplit(start.json()["authorization_url"]).scheme, "https")
        self.assertNotIn("twenty-app-token", json.dumps(cache.get(
            "twenty-connect:" + urlsplit(start.json()["authorization_url"]).path.rstrip("/").rsplit("/", 1)[1])))
        path = urlsplit(start.json()["authorization_url"]).path
        self.assertEqual(self.client.get(path).status_code, 200)
        authorize = self.client.post(path)
        self.assertEqual(authorize.status_code, 302)
        self.assertTrue(authorize["Location"].startswith(f"{PORTAL}/auth/apps/callback?"))
        self.assertEqual(parse_qs(urlsplit(authorize["Location"]).query)["state"], ["twenty-state"])
        self.assertRedirects(self.client.post(path), reverse("twenty-accounts"), fetch_redirect_response=False)
        code = parse_qs(urlsplit(authorize["Location"]).query)["code"][0]
        grant = {"code": code, "workspace_id": WORKSPACE}
        redeemed = self.client.post(reverse("twenty-connect-redeem"), data=json.dumps(grant),
                                    content_type="application/json")
        self.assertEqual(redeemed.status_code, 200)
        account = TwentyAccount.objects.get(workspace_id=WORKSPACE)
        self.assertEqual(account.instance_url, PORTAL)
        self.assertEqual(account.workspace_name, WORKSPACE_NAME)
        self.assertEqual(str(account), WORKSPACE_NAME)
        self.assertEqual(account.connection_token, redeemed.json()["access_token"])
        self.assertFalse(account.active)
        with connection.cursor() as cursor:
            cursor.execute('SELECT "connection_token" FROM "twenty_twentyaccount" WHERE "id" = %s', [account.pk])
            self.assertNotIn(account.connection_token, cursor.fetchone()[0])
        repeated = self.client.post(reverse("twenty-connect-redeem"), data=json.dumps(grant),
                                    content_type="application/json")
        self.assertEqual(repeated.status_code, 403)
        activated = self.client.post(reverse("twenty-connect-activate"), data=json.dumps({"member_name": "Jane Doe"}),
                                     content_type="application/json",
                                     HTTP_AUTHORIZATION=f'Bearer {account.connection_token}')
        self.assertEqual(activated.status_code, 200)
        account.refresh_from_db()
        self.assertTrue(account.active)
        self.assertEqual(str(account), f"{WORKSPACE_NAME} — Jane Doe")
        disconnected = self.client.post(reverse("twenty-connect-disconnect"),
                                        HTTP_AUTHORIZATION=f'Bearer {account.connection_token}')
        self.assertEqual(disconnected.status_code, 200)
        account.refresh_from_db()
        self.assertFalse(account.active)

    @patch("separator.twenty.connect._origin", return_value=PORTAL)
    def test_start_rejected_when_twenty_does_not_confirm_workspace(self, _origin):
        for reply in ({"workspaceId": "00000000-0000-0000-0000-000000000000",
                       "workspaceName": WORKSPACE_NAME, "routeUrl": RECEIVER},
                      {"workspaceId": WORKSPACE, "workspaceName": WORKSPACE_NAME,
                       "routeUrl": f"{PORTAL}/webhooks/server/other"},
                      {"workspaceId": WORKSPACE, "routeUrl": RECEIVER}):
            with patch("separator.twenty.connect._request", return_value=reply):
                self.assertEqual(self._start().status_code, 403)
        self.assertEqual(self._start(app_token="").status_code, 400)
        self.assertFalse(TwentyAccount.objects.exists())

    def _connect(self, **extra):
        with patch("separator.twenty.connect._request", return_value={
            "workspaceId": WORKSPACE, "workspaceName": WORKSPACE_NAME, "routeUrl": RECEIVER,
        }):
            start = self._start(**extra)
        authorize = self.client.post(urlsplit(start.json()["authorization_url"]).path)
        code = parse_qs(urlsplit(authorize["Location"]).query)["code"][0]
        redeemed = self.client.post(reverse("twenty-connect-redeem"),
                                    data=json.dumps({"code": code, "workspace_id": WORKSPACE}),
                                    content_type="application/json")
        self.assertEqual(redeemed.status_code, 200)
        return redeemed.json()

    def _activate(self, token):
        return self.client.post(reverse("twenty-connect-activate"), HTTP_AUTHORIZATION=f"Bearer {token}")

    @patch("separator.twenty.connect._origin", return_value=PORTAL)
    def test_each_member_gets_own_connection(self, _origin):
        first = self._connect()
        self.assertEqual(self._activate(first["access_token"]).status_code, 200)
        second = self._connect()
        self.assertEqual(self._activate(second["access_token"]).status_code, 200)

        # Twenty refuses one externalAccountId for two members, so every connection has its own account and token.
        self.assertNotEqual(first["account_id"], second["account_id"])
        self.assertNotEqual(first["access_token"], second["access_token"])
        self.assertEqual(TwentyAccount.objects.filter(workspace_id=WORKSPACE, active=True).count(), 2)

        disconnected = self.client.post(reverse("twenty-connect-disconnect"),
                                        HTTP_AUTHORIZATION=f"Bearer {second['access_token']}")
        self.assertEqual(disconnected.status_code, 200)
        self.assertTrue(TwentyAccount.objects.get(pk=first["account_id"]).active)
        self.assertFalse(TwentyAccount.objects.get(pk=second["account_id"]).active)

    @patch("separator.twenty.connect._origin", return_value=PORTAL)
    def test_reconnecting_keeps_account_and_rotates_token(self, _origin):
        account = TwentyAccount.objects.create(owner=self.user, workspace_id=WORKSPACE,
                                               workspace_name="Old name", instance_url=PORTAL,
                                               ingest_url=RECEIVER)
        old_token = account.issue_token()
        account.save()
        knot = Phone.objects.create(phone_id="twenty-reconnect", phone="+77000000003", owner=self.user).knot
        knot.twenty_account = account
        knot.save(update_fields=["twenty_account"])

        result = self._connect(reconnecting_account_id=str(account.pk))

        self.assertEqual(result["account_id"], account.pk)
        self.assertNotEqual(result["access_token"], old_token)
        self.assertEqual(self._activate(old_token).status_code, 401)
        self.assertEqual(self._activate(result["access_token"]).status_code, 200)
        account.refresh_from_db()
        self.assertEqual(account.workspace_name, WORKSPACE_NAME)
        self.assertTrue(account.active)
        knot.refresh_from_db()
        self.assertEqual(knot.twenty_account_id, account.pk)

    @patch("separator.twenty.connect._origin", return_value=PORTAL)
    def test_reconnecting_ignores_account_of_another_owner(self, _origin):
        other = get_user_model().objects.create_user(email="other@example.com", password="test-password")
        foreign = TwentyAccount.objects.create(owner=other, workspace_id="00000000-0000-4000-8000-000000000003",
                                               ingest_url=RECEIVER, active=False)

        result = self._connect(reconnecting_account_id=foreign.pk)

        self.assertNotEqual(result["account_id"], foreign.pk)
        self.assertEqual(TwentyAccount.objects.get(pk=result["account_id"]).owner_id, self.user.pk)
        foreign.refresh_from_db()
        self.assertFalse(foreign.connection_token)

    def test_invalid_start_does_not_create_connection(self):
        response = self._start(callback_url="http://127.0.0.1/auth/apps/callback",
                               ingest_url="http://127.0.0.1/webhooks/server/resolver")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(TwentyAccount.objects.exists())

    def test_other_separator_user_cannot_claim_workspace(self):
        account = TwentyAccount.objects.create(owner=self.user, workspace_id=WORKSPACE, ingest_url=RECEIVER)
        other = get_user_model().objects.create_user(email="other@example.com", password="test-password")
        self.client.force_login(other)
        cache.set("twenty-connect:ticket", {
            "callback_url": CALLBACK, "ingest_url": RECEIVER,
            "workspace_id": WORKSPACE, "portal_url": PORTAL,
        })
        response = self.client.post(reverse("twenty-connect-authorize", args=["ticket"]))
        self.assertRedirects(response, reverse("twenty-accounts"), fetch_redirect_response=False)
        self.assertEqual([m.level_tag for m in get_messages(response.wsgi_request)], ["error"])
        account.refresh_from_db()
        self.assertEqual(account.owner_id, self.user.pk)
        self.assertFalse(account.connection_token)

    def test_accounts_page_has_one_channel_list_for_multiple_workspaces(self):
        first = TwentyAccount.objects.create(owner=self.user, workspace_id=WORKSPACE,
                                             workspace_name=WORKSPACE_NAME, ingest_url=RECEIVER,
                                             instance_url=PORTAL, active=True)
        second = TwentyAccount.objects.create(owner=self.user,
                                              workspace_id="00000000-0000-4000-8000-000000000002",
                                              workspace_name="Support", ingest_url="https://other.example.com/webhooks/server/a/b",
                                              instance_url="https://other.example.com", active=True)
        linked = Phone.objects.create(phone_id="twenty-linked", phone="+77000000001", owner=self.user).knot
        linked.twenty_account = first
        linked.save(update_fields=["twenty_account"])
        free = Phone.objects.create(phone_id="twenty-free", phone="+77000000002", owner=self.user).knot

        response = self.client.get(reverse("twenty-accounts"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<table class="table table-bordered">', count=1)
        self.assertContains(response, f'name="knot_id" value="{linked.pk}"', count=1)
        self.assertContains(response, f'name="knot_id" value="{free.pk}"', count=1)
        # The linked channel preselects its workspace; both rows offer both workspaces for calls.
        self.assertContains(response, f'<option value="{first.pk}" selected>', count=1)
        self.assertContains(response, f'<option value="{first.pk}">', count=1)
        self.assertContains(response, f'<option value="{second.pk}">', count=2)
        self.assertContains(response, WORKSPACE_NAME)
        self.assertNotContains(response, WORKSPACE)

    def test_existing_workspace_without_name_shows_url_once(self):
        TwentyAccount.objects.create(owner=self.user, workspace_id=WORKSPACE,
                                     ingest_url=RECEIVER, instance_url=PORTAL)

        response = self.client.get(reverse("twenty-accounts"))

        self.assertContains(response, f"<li>{PORTAL}</li>")
        self.assertNotContains(response, WORKSPACE)
