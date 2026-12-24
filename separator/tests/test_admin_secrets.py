"""Admin pages never carry tokens and secrets: write-only app secrets, masked API keys, redacted events."""

import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.forms.models import model_to_dict
from django.test import TestCase
from django.urls import reverse
from rest_framework.authtoken.models import Token, TokenProxy

from separator.amo.admin import AppForm as AmoAppForm
from separator.amo.models import App as AmoApp
from separator.bitbot.models import Connector, Provider
from separator.bitrix.events import redact_auth, redacted_event_content, save_event
from separator.bitrix.models import App as BitrixApp
from separator.bitrix.models import AppInstance, Bitrix, Credential, Events
from separator.olx.models import OlxApp, OlxUser
from separator.telegram.models import Bot, ManagerBot
from separator.voip.models import Extension
from separator.voip.models import Server as VoipServer
from separator.waba.models import App as WabaApp
from separator.waba.models import PartnerApp, Phone, Waba
from separator.waweb.admin import ServerForm as WawebServerForm
from separator.waweb.models import Server as WawebServer
from separator.waweb.models import Session

User = get_user_model()


def change_url(obj):
    return reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk])


def changelist_url(model):
    return reverse(f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist")


class AdminPagesHideSecretsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(email="admin@example.com", password="x")
        self.client.force_login(self.admin)

    def assertPageHides(self, url, *secrets):
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200, url)
        for secret in secrets:
            self.assertNotIn(secret, page.content.decode(), f"{secret} is shown on {url}")

    def test_app_secrets_are_not_rendered(self):
        bitrix_app = BitrixApp.objects.create(name="b24", client_id="local.1", client_secret="bitrix-client-secret")
        amo_app = AmoApp.objects.create(name="amo", code="amo", client_id="amo-cid", client_secret="amo-client-secret",
                                        chat_secret="amo-chat-secret")
        olx_app = OlxApp.objects.create(name="olx", owner=self.admin, client_domain="olx.kz", client_id="olx-cid",
                                        client_secret="olx-client-secret")
        waba_app = WabaApp.objects.create(name="wa", client_id="123", client_secret="waba-client-secret",
                                          access_token="waba-access-token", openai_api_key="openai-api-key")
        voip_server = VoipServer.objects.create(domain="voip.example.com", client_id="voip-cid",
                                                client_secret="voip-client-secret")
        waweb_server = WawebServer.objects.create(url="https://evo.example.com", api_key="evolution-api-key")

        self.assertPageHides(change_url(bitrix_app), "bitrix-client-secret")
        self.assertPageHides(change_url(amo_app), "amo-client-secret", "amo-chat-secret")
        self.assertPageHides(change_url(olx_app), "olx-client-secret")
        self.assertPageHides(change_url(waba_app), "waba-client-secret", "waba-access-token", "openai-api-key",
                             str(waba_app.verify_token))
        self.assertPageHides(changelist_url(WabaApp), str(waba_app.verify_token))
        self.assertPageHides(change_url(voip_server), "voip-client-secret")
        self.assertPageHides(change_url(waweb_server), "evolution-api-key")
        self.assertPageHides(changelist_url(WawebServer), "evolution-api-key")

    def test_tokens_written_by_code_are_not_rendered(self):
        portal = Bitrix.objects.create(domain="test.bitrix24.kz")
        bitrix_app = BitrixApp.objects.create(name="b24", client_id="local.1", client_secret="s")
        instance = AppInstance.objects.create(app=bitrix_app, portal=portal, auth_status="L",
                                              application_token="bitrix-application-token")
        credential = Credential.objects.create(app_instance=instance, access_token="bitrix-access-token",
                                               refresh_token="bitrix-refresh-token")
        olx_user = OlxUser.objects.create(olx_id="1", access_token="olx-access-token",
                                          refresh_token="olx-refresh-token")
        session = Session.objects.create(apikey="session-api-key")
        extension = Extension.objects.create(number=10001, password="extension-password")
        provider = Provider.objects.create(name="p", type="openai")
        connector = Connector.objects.create(provider=provider, key="connector-key")
        waba = Waba.objects.create(waba_id="w1", owner=self.admin, access_token="waba-business-token")
        phone = Phone.objects.create(phone_id="1", waba=waba, owner=self.admin, pin="481516",
                                     sip_user_password="sip-password")
        bot = Bot.objects.create(token="1:bot-token", bot_id=1, username="client_bot")
        manager_bot = ManagerBot.objects.create(token="2:manager-token", bot_id=2, username="manager_bot")
        partner_app = PartnerApp.objects.create(owner=self.admin, app=WabaApp.objects.create(name="wa", client_secret="s", access_token="t"), name="p",
                                                webhook_url="https://p.example.com", redirect_url="https://p.example.com")

        self.assertPageHides(change_url(instance), "bitrix-application-token")
        self.assertPageHides(change_url(portal), "bitrix-application-token")
        self.assertPageHides(change_url(credential), "bitrix-access-token", "bitrix-refresh-token")
        self.assertPageHides(change_url(olx_user), "olx-access-token", "olx-refresh-token")
        self.assertPageHides(change_url(session), "session-api-key")
        self.assertPageHides(change_url(extension), "extension-password")
        self.assertPageHides(change_url(connector), "connector-key")
        self.assertPageHides(change_url(provider), "connector-key")
        self.assertPageHides(change_url(phone), "481516", "sip-password")
        self.assertPageHides(change_url(waba), "waba-business-token", "481516", "sip-password")
        self.assertPageHides(change_url(self.admin), "481516", "sip-password", "session-api-key", "olx-access-token")
        self.assertPageHides(change_url(bot), "bot-token", bot.secret_token)
        self.assertPageHides(change_url(manager_bot), "manager-token", manager_bot.secret_token)
        self.assertPageHides(change_url(partner_app), str(partner_app.verify_token))

    def test_api_token_is_masked(self):
        token = Token.objects.create(user=self.admin)
        proxy = TokenProxy.objects.get(key=token.key)
        self.assertPageHides(changelist_url(TokenProxy), token.key)
        self.assertPageHides(change_url(proxy), token.key)
        self.assertPageHides(change_url(self.admin), token.key)
        page = self.client.get(changelist_url(TokenProxy))
        self.assertContains(page, f"{token.key[:4]}…")
        # Search by a known key still finds the token.
        page = self.client.get(changelist_url(TokenProxy), {"q": token.key})
        self.assertEqual(page.context["cl"].result_count, 1)

    def test_stored_event_tokens_are_masked(self):
        event = Events.objects.create(content=json.dumps({
            "event": "ONIMCONNECTORMESSAGEADD",
            "auth[access_token]": "event-access-token",
            "auth[refresh_token]": "event-refresh-token",
            "auth[application_token]": "event-application-token",
        }))
        self.assertPageHides(change_url(event), "event-access-token", "event-refresh-token", "event-application-token")
        self.assertContains(self.client.get(change_url(event)), "ONIMCONNECTORMESSAGEADD")


class WriteOnlySecretsTests(TestCase):
    def setUp(self):
        self.app = AmoApp.objects.create(name="amo", code="amo", client_id="cid", client_secret="old-secret",
                                         chat_secret="old-chat")

    def form_data(self, **changes):
        data = {k: v for k, v in model_to_dict(self.app).items() if v is not None}
        data.pop("client_secret")
        data.pop("chat_secret")
        data.update(changes)
        return data

    def test_empty_field_keeps_stored_secret(self):
        form = AmoAppForm(data=self.form_data(name="renamed"), instance=self.app)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.app.refresh_from_db()
        self.assertEqual(self.app.name, "renamed")
        self.assertEqual(self.app.client_secret, "old-secret")
        self.assertEqual(self.app.chat_secret, "old-chat")

    def test_new_value_replaces_secret(self):
        form = AmoAppForm(data=self.form_data(client_secret="new-secret"), instance=self.app)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.app.refresh_from_db()
        self.assertEqual(self.app.client_secret, "new-secret")
        self.assertEqual(self.app.chat_secret, "old-chat")

    def test_secret_is_required_on_create(self):
        form = AmoAppForm(data={"name": "n", "code": "n", "client_id": "new-cid", "service": "waba"})
        self.assertFalse(form.is_valid())
        self.assertIn("client_secret", form.errors)

    def test_waweb_server_check_uses_stored_key(self):
        server = WawebServer.objects.create(url="https://evo.example.com", api_key="stored-key")
        data = {k: v for k, v in model_to_dict(server).items() if v is not None}
        data.pop("api_key")
        response = mock.Mock(status_code=200)
        response.json.return_value = {}
        with mock.patch("separator.waweb.admin.requests.get", return_value=response) as get:
            form = WawebServerForm(data=data, instance=server)
            self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(get.call_args.kwargs["headers"], {"apikey": "stored-key"})


class SavedEventsTests(TestCase):
    def test_tokens_are_not_saved(self):
        save_event(None, None, {
            "event": "ONAPPINSTALL",
            "auth[access_token]": "a", "auth[refresh_token]": "r", "auth[application_token]": "t",
            "auth[member_id]": "member",
            "AUTH_ID": "auth-id", "REFRESH_ID": "refresh-id",
            "auth": {"access_token": "nested-a", "domain": "x.bitrix24.kz"},
        })
        content = json.loads(Events.objects.get().content)
        for key in ("auth[access_token]", "auth[refresh_token]", "auth[application_token]", "AUTH_ID", "REFRESH_ID"):
            self.assertEqual(content[key], "***")
        self.assertEqual(content["auth"], {"access_token": "***", "domain": "x.bitrix24.kz"})
        self.assertEqual(content["auth[member_id]"], "member")

    def test_query_dict_keeps_its_shape(self):
        from django.http import QueryDict

        data = QueryDict("AUTH_ID=secret&member_id=m&PLACEMENT=DEFAULT")
        self.assertEqual(redact_auth(data), {"AUTH_ID": "***", "member_id": ["m"], "PLACEMENT": ["DEFAULT"]})

    def test_non_json_content_is_masked(self):
        text = "auth[access_token]=abc&auth[member_id]=m"
        self.assertEqual(redacted_event_content(text), "auth[access_token]=***&auth[member_id]=m")
