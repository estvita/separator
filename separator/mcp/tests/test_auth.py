"""Login of AI agents to the MCP server (separator/mcp/auth.py), as the MCP authorization specification 2026-07-28 describes it."""

import base64
import hashlib
import json
import re
from datetime import timedelta
from html.parser import HTMLParser
from unittest import mock
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from allauth.idp.oidc.models import Client, Token
from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from separator.users.models import User

from .. import server
from .testing import RESOURCE, Agent


VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
CALLBACK = "https://agent.example/callback"
LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "mcp-auth"}}


class HiddenInputs(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.values = {}
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "input" and attrs.get("type") == "hidden":
            self.values[attrs["name"]] = attrs.get("value") or ""


# No proxy in tests: the client IP (the limits of the login) comes from REMOTE_ADDR.
@override_settings(ALLAUTH_TRUSTED_CLIENT_IP_HEADER=None, CACHES=LOCMEM)
class LoginCase(TestCase):
    def setUp(self):
        self.client.defaults["HTTP_ACCEPT_LANGUAGE"] = "en"
        cache.clear()
        self.user = User.objects.create(email="owner@example.com", name="Owner")
        self.client.force_login(self.user)
        self.urls = self.client.get("/.well-known/oauth-authorization-server").json()

    def register(self, *redirect_uris, name="Any agent", **data):
        response = self.client.post(self.path("registration_endpoint"), json.dumps({
            "client_name": name, "redirect_uris": redirect_uris or [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none", **data,
        }), content_type="application/json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["client_id"]

    def path(self, name):
        return self.urls[name].removeprefix("https://testserver")

    def open(self, client_id, browser=None, **params):
        """The link the agent shows to the user."""
        params = {
            "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "S1", "scope": "mcp",
            "code_challenge": CHALLENGE, "code_challenge_method": "S256", "resource": RESOURCE, **params,
        }
        query = urlencode({key: value for key, value in params.items() if value is not None})
        return (browser or self.client).get(f"{self.path('authorization_endpoint')}?{query}")

    def assertNoButton(self, page):
        """An error page: nothing to press, nothing sent to the agent."""
        self.assertNotIn("Location", page.headers)
        self.assertNotContains(page, 'value="grant"')
        self.assertTemplateUsed(page, "idp/oidc/error.html")

    def press(self, page, action="grant"):
        """The answer the agent gets when the user presses the button."""
        self.assertEqual(page.status_code, 200, page.content)
        data = {**HiddenInputs(page.content.decode()).values, "action": action}
        response = self.client.post(self.path("authorization_endpoint"), data)
        self.assertEqual(response.status_code, 302, response.content)
        url = urlsplit(response["Location"])
        return f"{url.scheme}://{url.netloc}{url.path}", {k: v[0] for k, v in parse_qs(url.query).items()}

    def token(self, **data):
        return self.client.post(self.path("token_endpoint"), data)

    def exchange(self, client_id, code, **data):
        return self.token(**{
            "grant_type": "authorization_code", "client_id": client_id, "code": code, "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER, "resource": RESOURCE, **data,
        })

    def login(self, client_id=None):
        client_id = client_id or self.register()
        _, answer = self.press(self.open(client_id))
        response = self.exchange(client_id, answer["code"])
        self.assertEqual(response.status_code, 200, response.content)
        return client_id, response.json()

    def status(self, access_token):
        return Agent(authorization=f"Bearer {access_token}").post("tools/list").status_code


class DiscoveryTests(LoginCase):
    def test_an_agent_finds_the_login_from_the_address_alone(self):
        refused = Agent().post("tools/call", {"name": "client_read", "arguments": {}})
        self.assertEqual(refused.status_code, 401)
        header = refused.headers["WWW-Authenticate"]
        self.assertIn('scope="mcp"', header)
        metadata = header.split('resource_metadata="')[1].split('"')[0]

        resource = self.client.get(metadata.removeprefix("https://testserver")).json()

        self.assertEqual(resource["resource"], RESOURCE)
        self.assertEqual(resource["authorization_servers"], [self.urls["issuer"]])
        self.assertEqual(self.client.get("/.well-known/oauth-protected-resource").json(), resource)
        self.assertEqual(self.urls["code_challenge_methods_supported"], ["S256"])
        self.assertTrue(self.urls["client_id_metadata_document_supported"])

    def test_catalogs_describe_the_server(self):
        card = self.client.get("/.well-known/mcp/server-card.json")
        self.assertEqual(card["Content-Type"], "application/mcp-server-card+json")
        self.assertEqual(card["Access-Control-Allow-Origin"], "*")
        (remote,) = card.json()["remotes"]
        self.assertEqual((remote["type"], remote["url"]), ("streamable-http", RESOURCE))
        reserved = self.client.get("/mcp/server-card", headers={"accept": "application/mcp-server-card+json"})
        self.assertEqual((reserved["Content-Type"], reserved.json()), (card["Content-Type"], card.json()))
        catalog = self.client.get("/.well-known/ai-catalog.json")
        self.assertEqual(catalog["Content-Type"], "application/ai-catalog+json")
        (entry,) = catalog.json()["entries"]
        self.assertEqual((entry["type"], entry["data"]), (card["Content-Type"], card.json()))

    def test_the_name_of_the_server_is_made_of_its_domain(self):
        with override_settings(ALLOWED_HOSTS=["shop.example.com"]):
            card = self.client.get("/.well-known/mcp/server-card.json", headers={"host": "shop.example.com"}).json()
        self.assertEqual((card["name"], card["version"]), ("com.example.shop/whatsapp-broadcast", server.VERSION))

    def test_every_page_takes_the_host_of_the_request(self):
        """The same code serves every domain of the installation."""
        with override_settings(ALLOWED_HOSTS=["dev.example"]):
            answer = self.client.get("/.well-known/oauth-protected-resource", headers={"host": "dev.example"}).json()
        self.assertEqual(answer["resource"], "https://dev.example/mcp")


class LoginTests(LoginCase):
    def test_register_allow_work_and_renew(self):
        client_id = self.register()
        address, answer = self.press(self.open(client_id))
        self.assertEqual(address, CALLBACK)
        self.assertEqual((answer["state"], answer["iss"]), ("S1", self.urls["issuer"]))

        tokens = self.exchange(client_id, answer["code"]).json()

        self.assertEqual(self.status(tokens["access_token"]), 200)
        data, error = Agent(authorization=f"Bearer {tokens['access_token']}").call("client_read", sections=["user"])
        self.assertEqual((error, data["user"]["email"]), (False, "owner@example.com"))

        renewed = self.token(grant_type="refresh_token", client_id=client_id, refresh_token=tokens["refresh_token"],
                             resource=RESOURCE).json()
        self.assertEqual(self.status(renewed["access_token"]), 200)
        again = self.token(grant_type="refresh_token", client_id=client_id, refresh_token=tokens["refresh_token"])
        self.assertEqual(again.status_code, 400)

    def test_a_program_on_the_users_computer_may_use_any_port(self):
        client_id = self.register("http://localhost/callback", "http://127.0.0.1/callback")
        for address in ("http://localhost:52034/callback", "http://127.0.0.1:52034/callback"):
            with self.subTest(address):
                page = self.open(client_id, redirect_uri=address)
                self.assertContains(page, "a program on your device")
                self.assertEqual(self.press(page)[0], address)

    def test_only_the_registered_address_gets_the_code(self):
        client_id = self.register()
        for address in ("https://evil.example/callback", CALLBACK + "/x", "https://agent.example.evil.example/callback",
                        "http://agent.example/callback", "javascript:alert(1)", ""):
            with self.subTest(address):
                self.assertNoButton(self.open(client_id, redirect_uri=address))

    def test_an_address_without_tls_is_refused_even_when_registered(self):
        address = "http://agent.example/callback"
        self.assertNoButton(self.open(self.register(address), redirect_uri=address))

    def test_the_code_needs_its_verifier_and_works_once(self):
        client_id = self.register()
        _, answer = self.press(self.open(client_id))
        self.assertEqual(self.exchange(client_id, answer["code"], code_verifier="x" * 64).status_code, 400)
        _, answer = self.press(self.open(client_id))
        self.assertEqual(self.exchange(self.register(), answer["code"]).status_code, 400)
        _, answer = self.press(self.open(client_id))
        self.assertEqual(self.exchange(client_id, answer["code"]).status_code, 200)
        self.assertEqual(self.exchange(client_id, answer["code"]).status_code, 400)

    def test_no_login_without_s256(self):
        client_id = self.register()
        for params in ({"code_challenge": None, "code_challenge_method": None},
                       {"code_challenge": VERIFIER, "code_challenge_method": "plain"}):
            with self.subTest(params):
                page = self.open(client_id, **params)
                location = page.headers.get("Location", "")
                self.assertNotIn("code=", location)
                self.assertTrue(page.status_code == 400 or "error=invalid_request" in location, page.status_code)

    def test_only_the_code_flow(self):
        client_id = self.register()
        for response_type in ("token", "id_token", "code token", "none", None):
            with self.subTest(response_type):
                self.assertNoButton(self.open(client_id, response_type=response_type))

    def test_cancel_tells_the_agent(self):
        address, answer = self.press(self.open(self.register()), action="cancel")
        self.assertEqual(address, CALLBACK)
        self.assertEqual((answer["error"], answer["iss"]), ("access_denied", self.urls["issuer"]))
        self.assertFalse(Token.objects.exists())

    def test_a_visitor_signs_in_first_and_comes_back(self):
        page = self.open(self.register(), browser=self.client_class())
        self.assertEqual(page.status_code, 302)
        login = urlsplit(page["Location"])
        self.assertEqual(login.path, settings.LOGIN_URL)
        target = parse_qs(login.query)["next"][0]
        self.assertEqual(urlsplit(target).path, self.path("authorization_endpoint"))
        self.assertEqual(parse_qs(urlsplit(target).query)["resource"], [RESOURCE])

    def test_an_agent_that_asks_for_no_login_page_gets_it_anyway(self):
        """prompt=none is of OpenID Connect, which this login does not offer."""
        client_id = self.register()
        for prompt in ("none", "none login", "none consent"):
            with self.subTest(prompt):
                page = self.open(client_id, browser=self.client_class(), prompt=prompt)
                self.assertEqual(page.status_code, 302)
                path = urlsplit(page["Location"]).path  # allauth may add the language prefix
                self.assertTrue(path.endswith(settings.LOGIN_URL), path)
        _, answer = self.press(self.open(client_id, prompt="none"))
        self.assertEqual(self.exchange(client_id, answer["code"]).status_code, 200)

    def test_a_token_without_the_address_of_the_server_opens_nothing(self):
        client_id = self.register()
        _, answer = self.press(self.open(client_id, resource="https://evil.example/mcp"))
        response = self.exchange(client_id, answer["code"], resource="https://evil.example/mcp")
        self.assertEqual(self.status(response.json()["access_token"]), 401)

    def test_agents_nobody_used_are_forgotten(self):
        old = self.register(name="Old")
        Client.objects.filter(pk=old).update(created_at=timezone.now() - timedelta(days=31))
        bot = Client.objects.create(name="Bot", created_at=timezone.now() - timedelta(days=31))
        used, _ = self.login()
        Client.objects.filter(pk=used).update(created_at=timezone.now() - timedelta(days=31))

        self.login()

        self.assertFalse(Client.objects.filter(pk=old).exists())
        self.assertEqual(Client.objects.filter(pk__in=(bot.pk, used)).count(), 2)


class ConsentPageTests(LoginCase):
    def test_the_page_names_the_agent_the_account_and_the_address(self):
        page = self.open(self.register(name="Agent & Co"))
        self.assertContains(page, "Agent &amp; Co")
        self.assertContains(page, "<strong>agent.example</strong>", html=True)
        self.assertContains(page, "owner@example.com")
        self.assertNotContains(page, "You are a staff member")

    def test_a_staff_user_is_warned(self):
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.assertContains(self.open(self.register()), "You are a staff member")

    def test_no_site_may_frame_the_page(self):
        page = self.open(self.register())
        self.assertIn("frame-ancestors 'none'", page["Content-Security-Policy"])

    def test_the_page_speaks_the_language_of_the_browser(self):
        self.client.defaults["HTTP_ACCEPT_LANGUAGE"] = "ru"
        self.assertContains(self.open(self.register()), "Разрешить")

    def test_the_button_needs_the_csrf_token(self):
        page = self.open(self.register())
        browser = self.client_class(enforce_csrf_checks=True)
        browser.force_login(self.user)
        data = {**HiddenInputs(page.content.decode()).values, "action": "grant"}
        data.pop("csrfmiddlewaretoken")
        self.assertEqual(browser.post(self.path("authorization_endpoint"), data).status_code, 403)


class ClientIdDocumentTests(LoginCase):
    """The agent names itself by the address of its description (CIMD)."""

    URL = "https://agent.example/client.json"

    def document(self, address):
        body = json.dumps({
            "client_id": self.URL, "client_name": "Documented agent", "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"], "token_endpoint_auth_method": "none",
        }).encode()
        response = mock.Mock(status_code=200, headers={})
        response.iter_content.side_effect = lambda **_: iter([body])
        return (
            mock.patch("allauth.idp.oidc.internal.cimd.requests.get", return_value=response),
            mock.patch("separator.mcp.auth.socket.getaddrinfo", return_value=[(2, 1, 6, "", (address, 443))]),
        )

    def test_any_agent_with_a_public_description(self):
        get, resolve = self.document("93.184.216.34")
        with get, resolve:
            page = self.open(self.URL)
            self.assertContains(page, "Documented agent")
            self.assertContains(page, self.URL)
            _, tokens = self.login(self.URL)
        self.assertEqual(self.status(tokens["access_token"]), 200)

    def test_the_server_reads_nothing_from_its_own_network(self):
        for address in ("127.0.0.1", "10.0.0.5", "169.254.169.254", "::1", "fd00::1", "100.64.0.1"):
            get, resolve = self.document(address)
            with self.subTest(address), get as request, resolve:
                self.assertNoButton(self.open(self.URL))
                request.assert_not_called()


class BotTests(LoginCase):
    """Our own bots log in with an ID and a secret, without a browser."""

    def setUp(self):
        super().setUp()
        self.bot_user = User.objects.create(email="bot@example.com", is_staff=True)
        self.bot_user.user_permissions.add(Permission.objects.get(codename="view_user", content_type__app_label="users"))
        self.bot = Client(name="Bot", scopes="mcp", grant_types="client_credentials", owner=self.bot_user)
        self.bot.set_secret("bot-secret")
        self.bot.save()

    def ask(self, secret="bot-secret", **data):
        credentials = base64.b64encode(f"{self.bot.pk}:{secret}".encode()).decode()
        return self.client_class().post(
            self.path("token_endpoint"), {"grant_type": "client_credentials", "resource": RESOURCE, **data},
            headers={"authorization": f"Basic {credentials}"},
        )

    def test_a_bot_has_the_rights_of_its_user(self):
        response = self.ask()
        self.assertEqual(response.status_code, 200, response.content)
        agent = Agent(authorization=f"Bearer {response.json()['access_token']}")
        with_a_client = {name for name, tool in agent.tools().items() if "telegram_id" in tool["inputSchema"]["properties"]}
        self.assertEqual(with_a_client, {"client_read"})
        with self.assertLogs("django", "INFO") as logs:
            agent.call("client_read", telegram_id="1")
        self.assertIn(f"user={self.bot_user.pk} agent='Bot'", "".join(logs.output))

        User.objects.filter(pk=self.bot_user.pk).update(is_active=False)
        self.assertEqual(agent.post("tools/list").status_code, 401)

    def test_a_wrong_secret_and_a_deleted_bot(self):
        self.assertEqual(self.ask(secret="wrong").status_code, 401)
        token = self.ask().json()["access_token"]
        self.bot.delete()
        self.assertEqual(self.status(token), 401)

    def test_an_agent_that_registered_itself_is_nobody(self):
        """Without a user who allowed it, a registered agent gets no data even if it obtains a token."""
        client = self.client_class().post(self.path("registration_endpoint"), json.dumps({
            "client_name": "x", "redirect_uris": [CALLBACK], "grant_types": ["client_credentials"],
            "token_endpoint_auth_method": "client_secret_post",
        }), content_type="application/json").json()
        response = self.client_class().post(self.path("token_endpoint"), {
            "grant_type": "client_credentials", "resource": RESOURCE,
            "client_id": client["client_id"], "client_secret": client["client_secret"],
        })
        self.assertEqual(self.status(response.json()["access_token"]), 401)

    def test_the_admin_makes_a_bot_and_shows_its_secret_once(self):
        admin = User.objects.create(email="admin@example.com", is_staff=True, is_superuser=True)
        self.client.force_login(admin)
        add = reverse("admin:allauth_idp_oidc_client_add")
        form = self.client.get(add).context["adminform"].form
        fields = {name: form[name].value() for name in form.fields if form[name].value() not in (None, False)}
        self.assertEqual((fields["grant_types"], fields["scopes"]), ("client_credentials", "mcp"))

        page = self.client.post(add, {**fields, "name": "New bot", "owner": self.bot_user.pk}, follow=True)
        self.bot = Client.objects.get(name="New bot")
        secret = re.search(r'type="text" value="([^"]+)"', page.content.decode())[1]
        # The mcp library escapes the secret in the header (RFC 6749, 2.3.1); allauth reads the header as it is.
        self.assertEqual(self.ask(secret=quote(secret, safe="")).status_code, 200)
        change = self.client.get(reverse("admin:allauth_idp_oidc_client_change", args=[self.bot.pk]))
        self.assertNotContains(change, secret)

    def test_the_admin_only_looks_at_logins_and_deletes_them(self):
        """An editable token would let an admin user log in to the server in the name of anybody."""
        value = self.ask().json()["access_token"]
        token = Token.objects.get(client=self.bot)
        self.client.force_login(User.objects.create(email="admin@example.com", is_staff=True, is_superuser=True))
        self.assertContains(self.client.get(reverse("admin:allauth_idp_oidc_token_changelist")), "Bot")
        self.assertEqual(self.client.get(reverse("admin:allauth_idp_oidc_token_add")).status_code, 403)
        change = reverse("admin:allauth_idp_oidc_token_change", args=[token.pk])
        self.assertEqual(self.client.get(change).status_code, 200)
        self.assertEqual(self.client.post(change, {"hash": "known"}).status_code, 403)
        self.assertEqual(self.status(value), 200)

        self.client.post(reverse("admin:allauth_idp_oidc_token_delete", args=[token.pk]), {"post": "yes"})
        self.assertEqual(self.status(value), 401)


class AgentsPageTests(LoginCase):
    def test_disconnecting_ends_the_access_at_once(self):
        client_id, tokens = self.login()
        other_id, other = self.login(self.register(name="Second"))
        page = self.client.get(reverse("agents"))
        self.assertContains(page, "Any agent")
        self.assertContains(page, RESOURCE)

        self.assertRedirects(self.client.post(reverse("agents"), {"client_id": client_id}), reverse("agents"))

        self.assertEqual(self.status(tokens["access_token"]), 401)
        response = self.token(grant_type="refresh_token", client_id=client_id, refresh_token=tokens["refresh_token"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.status(other["access_token"]), 200)
        self.assertNotContains(self.client.get(reverse("agents")), "Any agent")

    def test_nobody_disconnects_the_agent_of_another_user(self):
        client_id, tokens = self.login()
        stranger = self.client_class()
        stranger.force_login(User.objects.create(email="stranger@example.com"))
        self.assertNotContains(stranger.get(reverse("agents")), "Any agent")
        stranger.post(reverse("agents"), {"client_id": client_id})
        self.assertEqual(self.status(tokens["access_token"]), 200)

    def test_a_new_password_disconnects_the_agents(self):
        _, tokens = self.login()
        self.user.set_password("new-password-1")
        self.user.save()
        self.client.force_login(self.user)
        self.assertEqual(self.status(tokens["access_token"]), 401)
        self.assertNotContains(self.client.get(reverse("agents")), "Any agent")

    def test_get_client_lists_the_same_agents(self):
        client_id, tokens = self.login()
        self.login(self.register(name="Second"))
        stranger = Agent(User.objects.create(email="stranger@example.com"), name="Stranger")
        agent = Agent(authorization=f"Bearer {tokens['access_token']}")

        data, error = agent.call("client_read", sections=["ai_agents"])
        self.assertFalse(error, data)
        self.assertEqual([row["name"] for row in data["ai_agents"]], ["Second", "Any agent"])
        self.assertEqual({key for row in data["ai_agents"] for key in row}, {"name", "last_login"})
        data, _ = stranger.call("client_read", sections=["ai_agents"])
        self.assertEqual([row["name"] for row in data["ai_agents"]], ["Stranger"])

        self.client.post(reverse("agents"), {"client_id": Client.objects.get(name="Second").pk})
        data, _ = agent.call("client_read", sections=["ai_agents"])
        self.assertEqual([row["name"] for row in data["ai_agents"]], ["Any agent"])

    def test_the_page_needs_a_login(self):
        self.assertEqual(self.client_class().get(reverse("agents")).status_code, 302)
