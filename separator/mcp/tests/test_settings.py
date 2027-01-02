"""Settings of the MCP server in the admin (separator/mcp/models.py, admin.py): which tools the agents of a site get."""

from importlib import import_module
from unittest import mock

from django.apps import apps
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Permission
from django.contrib.sites.models import Site
from django.test import TestCase, override_settings
from django.urls import reverse

from separator.users.models import User

from .. import server
from ..broadcasts import BROADCAST_INSTRUCTIONS
from ..models import Access, Settings
from ..tools import Tool
from .testing import Agent, make_token


TOOL = "phone_check"
CALL = {"phone": "+77000000001"}


class SettingsCase(TestCase):
    def setUp(self):
        self.site = Site.objects.create(domain="testserver", name="testserver")
        self.user = User.objects.create(email="client@example.com")
        self.staff = User.objects.create(email="staff@example.com", is_staff=True)
        public = Tool(lambda call, arguments: {"ok": True}, None, "Tells the site.", {}, title="Site: tell")
        patch = mock.patch.dict(server.TOOLS, tell_site=public)
        patch.start()
        self.addCleanup(patch.stop)

    def access(self, site=None, /, **tools):
        Settings.objects.update_or_create(site=site or self.site, defaults={"data": {"tools": tools}})


class ToolAccessTests(SettingsCase):
    def assertClosed(self, agent, name, **arguments):
        self.assertNotIn(name, agent.tools())
        data, error = agent.call(name, **arguments)
        self.assertEqual((error, data["error"]), (True, "tool_disabled"))

    def test_every_tool_is_on_without_settings(self):
        for data in (None, {}, {"tools": {}}):
            with self.subTest(data=data):
                if data is not None:
                    Settings.objects.update_or_create(site=self.site, defaults={"data": data})
                for agent in (Agent(), Agent(self.user), Agent(self.staff)):
                    self.assertEqual(set(agent.tools()), set(server.TOOLS))

    def test_off_is_off_for_everybody(self):
        self.access(**{TOOL: Access.OFF})
        for user in (self.user, self.staff):
            self.assertClosed(Agent(user), TOOL, **CALL)
        self.assertNotIn(TOOL, Agent().tools())
        self.assertIn("waba_check", Agent(self.user).tools())

    def test_staff_only(self):
        self.access(**{TOOL: Access.STAFF})
        self.assertIn(TOOL, Agent(self.staff).tools())
        self.assertNotEqual(Agent(self.staff).call(TOOL, **CALL)[0]["error"], "tool_disabled")
        self.assertClosed(Agent(self.user), TOOL, **CALL)
        self.assertNotIn(TOOL, Agent().tools())

    def test_a_closed_tool_stays_closed_under_its_new_name(self):
        self.access(get_phone_status=Access.OFF, create_template=Access.STAFF)
        import_module("separator.mcp.migrations.0003_tool_names").copy_access(apps, None)
        self.assertClosed(Agent(self.staff), "phone_check", **CALL)
        self.assertNotIn("template_create", Agent(self.user).tools())
        self.assertIn("template_create", Agent(self.staff).tools())
        # The previous release still reads the old names.
        self.assertEqual(Settings.objects.get(site=self.site).data["tools"]["get_phone_status"], Access.OFF)

    def test_an_unknown_value_closes_the_tool(self):
        self.access(**{TOOL: "everybody"})
        self.assertClosed(Agent(self.staff), TOOL, **CALL)

    def test_a_closed_tool_does_not_run(self):
        with mock.patch.dict(server.TOOLS, {TOOL: Tool(mock.Mock(), "waba.view_phone", "Text.", {}, title="Text")}):
            self.access(**{TOOL: Access.OFF})
            self.assertClosed(Agent(self.user), TOOL)
            server.TOOLS[TOOL].run.assert_not_called()

    def test_a_public_tool(self):
        self.assertEqual(Agent().call("tell_site"), ({"ok": True}, False))
        self.assertIn("tell_site", Agent().rpc("server/discover")["instructions"])
        for level in (Access.STAFF, Access.OFF):
            with self.subTest(level):
                self.access(tell_site=level)
                self.assertClosed(Agent(), "tell_site")
                self.assertNotIn("tell_site", Agent().rpc("server/discover")["instructions"])

    def test_no_setting_opens_a_tool_without_a_login(self):
        self.access(**{TOOL: Access.ON})
        self.assertEqual(Agent().post("tools/call", {"name": TOOL, "arguments": CALL}).status_code, 401)

    def test_the_order_of_a_broadcast_goes_with_its_tool(self):
        self.assertIn(BROADCAST_INSTRUCTIONS, Agent(self.user).rpc("server/discover")["instructions"])
        self.access(broadcast_launch=Access.STAFF)
        self.assertNotIn(BROADCAST_INSTRUCTIONS, Agent(self.user).rpc("server/discover")["instructions"])
        self.assertIn(BROADCAST_INSTRUCTIONS, Agent(self.staff).rpc("server/discover")["instructions"])


@override_settings(ALLOWED_HOSTS=["*"])
class SiteTests(SettingsCase):
    """Every site has its own settings: the site is the one whose address the agent was given."""

    def at(self, host, user=None):
        agent = Agent()
        agent.http.defaults["HTTP_HOST"] = host
        if user:
            client = Agent(user).client
            agent.http.credentials(HTTP_AUTHORIZATION=f"Bearer {make_token(user, client, f'https://{host}/mcp')}")
        return agent

    def test_a_tool_is_off_only_on_its_site(self):
        Site.objects.create(domain="second.example", name="second")
        self.access(**{TOOL: Access.OFF})
        for user in (None, self.user, self.staff):
            with self.subTest(user=user):
                self.assertNotIn(TOOL, self.at("testserver", user).tools())
                self.assertIn(TOOL, self.at("second.example", user).tools())
        self.assertEqual(self.at("testserver", self.user).call(TOOL, **CALL)[0]["error"], "tool_disabled")
        self.assertNotEqual(self.at("second.example", self.user).call(TOOL, **CALL)[0]["error"], "tool_disabled")

    def test_the_port_and_the_case_of_the_address_do_not_matter(self):
        self.access(**{TOOL: Access.OFF})
        for host in ("testserver:8000", "TestServer"):
            with self.subTest(host):
                self.assertNotIn(TOOL, self.at(host).tools())

    def test_another_address_has_the_settings_of_the_default_site(self):
        with self.settings(SITE_ID=self.site.pk):
            self.assertIn(TOOL, self.at("alias.example").tools())
            self.access(**{TOOL: Access.OFF})
            self.assertNotIn(TOOL, self.at("alias.example").tools())

    def test_a_site_without_settings_does_not_take_those_of_the_default_one(self):
        Site.objects.create(domain="second.example", name="second")
        with self.settings(SITE_ID=self.site.pk):
            self.access(**{TOOL: Access.OFF})
            self.assertIn(TOOL, self.at("second.example").tools())


class SettingsAdminTests(SettingsCase):
    def setUp(self):
        super().setUp()
        self.list_url = reverse("admin:mcp_settings_changelist")
        self.client.force_login(User.objects.create(email="admin@example.com", is_staff=True, is_superuser=True))

    def url(self, site=None):
        return reverse("admin:mcp_settings_change", args=[Settings.objects.get(site=site or self.site).pk])

    def open(self):
        self.assertContains(self.client.get(self.list_url), self.site.domain)
        page = self.client.get(self.url())
        self.assertContains(page, self.site.domain)
        return page.context["adminform"].form

    def save(self, **levels):
        response = self.client.post(self.url(), {**{name: Access.ON for name in server.TOOLS}, **levels})
        self.assertEqual(response.status_code, 302, response.content)
        return Settings.objects.get(site=self.site).data

    def test_shows_every_tool(self):
        form = self.open()
        self.assertCountEqual(form.fields, server.TOOLS)
        self.assertEqual({form.get_initial_for_field(form.fields[name], name) for name in form.fields}, {Access.ON})
        self.assertIn("waba.view_phone", form.fields[TOOL].help_text)

    def test_saves_only_the_closed_tools(self):
        self.open()
        self.assertEqual(self.save(**{TOOL: Access.OFF}), {"tools": {TOOL: Access.OFF}})
        self.assertEqual(self.open().initial[TOOL], Access.OFF)
        self.assertNotIn(TOOL, Agent(self.staff).tools())
        self.assertIn(TOOL, LogEntry.objects.latest("pk").get_change_message())
        self.assertEqual(self.save(), {"tools": {}})

    def test_keeps_what_the_form_does_not_know(self):
        Settings.objects.create(site=self.site, data={"tools": {"tool_of_another_release": Access.OFF}, "another_setting": 1})
        self.assertEqual(self.save(**{TOOL: Access.STAFF}), {
            "tools": {"tool_of_another_release": Access.OFF, TOOL: Access.STAFF}, "another_setting": 1,
        })

    def test_an_unknown_value_is_shown_as_it_works(self):
        self.access(**{TOOL: "everybody"})
        self.assertEqual(self.open().initial[TOOL], Access.OFF)

    def test_the_list_has_a_row_for_every_site(self):
        self.access(**{TOOL: Access.OFF})
        for count in (1, 2):
            if count == 2:
                Site.objects.create(domain="second.example", name="second")
            rows = self.client.get(self.list_url).context["cl"].queryset
            self.assertCountEqual([row.site for row in rows], Site.objects.all())
        self.assertEqual(self.open().initial[TOOL], Access.OFF)
        self.assertEqual(self.client.get(reverse("admin:mcp_settings_add")).status_code, 403)

    def test_saves_the_settings_of_one_site(self):
        second = Site.objects.create(domain="second.example", name="second")
        self.open()
        self.save(**{TOOL: Access.OFF})
        self.assertEqual(Settings.objects.get(site=second).data, {})

    def test_a_site_with_settings_can_be_deleted_in_the_admin(self):
        self.access(**{TOOL: Access.OFF})
        self.client.post(reverse("admin:sites_site_delete", args=[self.site.pk]), {"post": "yes"})
        self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())
        self.assertFalse(Settings.objects.filter(site_id=self.site.pk).exists())

    def test_needs_the_permission_to_change(self):
        self.open()
        self.client.force_login(self.staff)
        self.staff.user_permissions.set(Permission.objects.filter(codename="view_settings", content_type__app_label="mcp"))
        for url in (self.list_url, self.url()):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(self.url(), {TOOL: Access.OFF}).status_code, 403)
