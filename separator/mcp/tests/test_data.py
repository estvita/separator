from datetime import timedelta
from itertools import groupby
from unittest import mock

from django.contrib.auth.models import AnonymousUser, Permission
from django.contrib.sites.models import Site
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from separator.amo import client as amo_client
from separator.amo.models import Account, AccountUser, App, Installation, Route, Source
from separator.olx.models import OlxUser
from separator.users.models import User
from separator.waba.models import Phone, WebCall, WebCallRecording

from .. import server
from ..data import BUILT_SECTIONS, SECTION_DESCRIPTIONS, SECTION_NOTES, SECTIONS
from ..guestbook import GUESTBOOK_TOOLS
from ..tools import DESCRIPTION_LIMIT
from .testing import Agent

CLIENT_PHONE = "+77011234567"
WABA_NUMBER = "+15559517819"


class McpDescriptionTests(SimpleTestCase):
    """What an agent reads before its first call. With separator.home the billing tools and sections are checked too."""

    def test_an_agent_sees_every_description_whole(self):
        staff = User(email="staff@example.com", is_staff=True, is_superuser=True)
        for user in (AnonymousUser(), User(email="client@example.com"), staff):
            texts = {name: server.declaration(name, tool, user).description for name, tool in server.TOOLS.items()}
            for name, text in {**texts, "instructions": server.instructions(user, server.TOOLS)}.items():
                with self.subTest(name, staff=user.is_staff, anonymous=user.is_anonymous):
                    self.assertLessEqual(len(text), DESCRIPTION_LIMIT)

    def test_every_tool_is_described_in_the_same_order(self):
        """The rules are in the docstring of Tool."""
        user = User(email="client@example.com")
        for name, tool in server.TOOLS.items():
            with self.subTest(name):
                declared = server.declaration(name, tool, user)
                if name not in ("search", "fetch"):  # named by ChatGPT
                    self.assertRegex(name, r"^[a-z]+(_[a-z]+)+$")
                self.assertRegex(declared.title, r"^[^:]+: [^:]+$")
                self.assertEqual(declared.annotations.title, declared.title)
                first, second, *_, last = declared.description.split("\n")
                self.assertLessEqual(len(first), 130)
                self.assertRegex(first, r"\.$")
                if name not in GUESTBOOK_TOOLS:  # offered to nobody, it has a greeting instead
                    self.assertTrue(second.startswith("Use this "), second)
                if tool.annotations.get("destructiveHint"):
                    self.assertIn("get an explicit yes", declared.description)
                self.assertIn("\nReturns", declared.description)
                self.assertTrue(last.startswith("Errors: "), last)

    def test_the_tools_of_one_object_stand_together(self):
        objects = [tool.title.partition(":")[0] for tool in server.TOOLS.values()]
        self.assertEqual(len([name for name, _same in groupby(objects)]), len(set(objects)), objects)

    def test_every_section_is_described(self):
        names = {section.name for section in SECTIONS} | set(BUILT_SECTIONS)
        self.assertEqual(set(SECTION_DESCRIPTIONS), names)
        self.assertLessEqual(set(SECTION_NOTES), names)


class McpAmoTests(TestCase):
    """amoCRM data for the support agent: client_read sections, amo_call_list, amo_check."""

    def setUp(self):
        self.owner = User.objects.create(email="owner@example.com", phone_number=CLIENT_PHONE, phone_verified=True)
        self.other = User.objects.create(email="other@example.com", phone_number="+77017654321", phone_verified=True)
        self.app = App.objects.create(name="WhatsApp Cloud", code="whatsapp-cloud", client_id="cid",
                                      client_secret="secret", telephony=True, widget_code="separator")
        self.account = Account.objects.create(account_id=1, subdomain="client", domain="client.amocrm.ru")
        self.installation = Installation.objects.create(
            app=self.app, account=self.account, owner=self.owner, access_token="ACCESS-TOKEN",
            refresh_token="REFRESH-TOKEN", expires_at=timezone.now() + timedelta(hours=10), scope_id="scope-1",
        )
        foreign_account = Account.objects.create(account_id=2, subdomain="other", domain="other.amocrm.ru")
        self.foreign = Installation.objects.create(app=self.app, account=foreign_account, owner=self.other)
        AccountUser.objects.create(account=self.account, amo_user_id=501, user=self.owner)

        self.phone = Phone.objects.create(phone=WABA_NUMBER, phone_id="pid", owner=self.owner, call_dest="amo")
        self.route = Route.objects.create(phone=self.phone, installation=self.installation, routing="responsible")
        source = Source.objects.create(installation=self.installation, external_id="ext-1", source_id=11, name="WA")
        self.phone.knot.amo_source = source
        self.phone.knot.save()
        olx = OlxUser.objects.create(owner=self.owner, olx_id="olx-7", name="Shop")
        olx_source = Source.objects.create(installation=self.installation, external_id="ext-2", name="OLX")
        olx.knot.amo_source = olx_source
        olx.knot.save()
        Source.objects.create(installation=self.installation, external_id="ext-3", name="Spare")
        Source.objects.create(installation=self.foreign, external_id="ext-4", name="Foreign")

        self.staff = User.objects.create(email="staff@example.com", is_staff=True)
        self.grant("users.view_user", "amo.view_installation", "amo.view_accountuser", "amo.view_source",
                   "amo.view_route", "waba.view_webcall", "waba.view_phone")
        self.agent = Agent(self.staff)
        self.call = self.agent.call

    def grant(self, *perms):
        for perm in perms:
            app_label, codename = perm.split(".")
            self.staff.user_permissions.add(Permission.objects.get(content_type__app_label=app_label, codename=codename))

    def amo_sections(self):
        data, error = self.call("client_read", phone=CLIENT_PHONE,
                                sections=["amo_installations", "amo_users", "amo_sources", "amo_routes"])
        self.assertFalse(error, data)
        return data

    def test_sections_show_only_the_clients_amo_data(self):
        data = self.amo_sections()
        self.assertEqual(data["amo_installations"], [{
            "account": "client.amocrm.ru", "account_id": 1, "app": "WhatsApp Cloud", "service": self.app.service,
            "active": True, "expires_at": self.installation.expires_at.isoformat(), "chats": "scope-1",
        }])
        self.assertEqual([(row["account"], row["amo_user_id"]) for row in data["amo_users"]],
                         [("client.amocrm.ru", 501)])
        self.assertEqual(data["amo_routes"], [{
            "phone": WABA_NUMBER, "account": "client.amocrm.ru", "routing": "responsible",
            "responsible_timeout": 15, "recording": True, "unknown_number": "contact", "call_dest": "amo",
        }])

    def test_notes_explain_only_the_sections_of_the_answer(self):
        notes = self.amo_sections()["notes"]
        self.assertEqual(notes, {name: SECTION_NOTES[name] for name in ("amo_installations", "amo_sources", "amo_routes")})

        data, error = self.call("client_read", phone=CLIENT_PHONE)  # every section of the permissions
        self.assertFalse(error, data)
        self.assertLess(set(data["notes"]), set(data))
        self.assertEqual(set(data["notes"]), set(data) & set(SECTION_NOTES))
        self.assertNotIn("telegram_bots", data["notes"])

        data, error = self.call("client_read", phone=CLIENT_PHONE, sections=["amo_users"])
        self.assertEqual((error, data["notes"]), (False, {}))

    def test_source_channel_comes_from_the_knot(self):
        sources = {row["name"]: row for row in self.amo_sections()["amo_sources"]}
        self.assertEqual(set(sources), {"WA", "OLX", "Spare"})
        self.assertEqual((sources["WA"]["service"], sources["WA"]["channel"]), ("waba", WABA_NUMBER))
        self.assertEqual((sources["OLX"]["service"], sources["OLX"]["channel"]), ("olx", "Shop"))
        self.assertEqual((sources["Spare"]["service"], sources["Spare"]["channel"]), (None, None))

    def test_tokens_never_leave(self):
        text = str(self.amo_sections())
        self.assertNotIn("ACCESS-TOKEN", text)
        self.assertNotIn("REFRESH-TOKEN", text)

    def test_sections_and_tools_need_permissions(self):
        self.staff.user_permissions.clear()
        self.grant("users.view_user")
        for name, arguments in (("amo_call_list", {"phone": WABA_NUMBER}), ("softphone_call_list", {"phone": WABA_NUMBER}),
                                ("amo_check", {"account": "client.amocrm.ru"})):
            data, error = self.call(name, client_phone=CLIENT_PHONE, **arguments)
            self.assertEqual((error, data["error"]), (True, "invalid_arguments"), name)
        data, error = self.call("client_read", phone=CLIENT_PHONE, sections=["amo_installations"])
        self.assertTrue(error)

    def test_calls_of_the_clients_number(self):
        call = WebCall.objects.create(phone=self.phone, client="16315553601", status="completed", duration=42,
                                      operator=f"amo:{self.installation.pk}:501", finished=True)
        WebCallRecording.objects.create(call=call, data=b"webm")
        keys = [f"amo:{self.installation.pk}:501"]
        with mock.patch("separator.waba.softphone.online_operators", return_value=keys) as online:
            data, error = self.call("amo_call_list", client_phone=CLIENT_PHONE, phone=WABA_NUMBER)
        self.assertFalse(error, data)
        online.assert_called_once_with(f"amo:{self.installation.pk}:")
        self.assertEqual(data["widget_online"], [501])
        self.assertEqual(data["route"]["account"], "client.amocrm.ru")
        item = data["calls"][0]
        self.assertEqual(item["client"], "***3601")
        self.assertEqual((item["status"], item["duration"], item["finished"], item["recording"]),
                         ("completed", 42, True, True))
        self.assertNotIn("webm", str(data))

    def test_amo_calls_need_a_web_number(self):
        Phone.objects.filter(pk=self.phone.pk).update(call_dest="pbx")
        WebCall.objects.create(phone=self.phone, client="16315553601")
        data, error = self.call("amo_call_list", client_phone=CLIENT_PHONE, phone=WABA_NUMBER)
        self.assertFalse(error, data)
        self.assertEqual((data["call_dest"], data["widget_online"], data["calls"]), ("pbx", None, []))

    def test_softphone_calls_show_routes_and_online_operators(self):
        WebCall.objects.create(phone=self.phone, client="16315553601", operator=f"user:{self.owner.pk}")
        online = {f"user:{self.owner.pk}"}
        with mock.patch("separator.waba.softphone.online_operators", return_value=[]), \
                mock.patch("separator.waba.softphone.is_online", side_effect=online.__contains__):
            data, error = self.call("softphone_call_list", client_phone=CLIENT_PHONE, phone=WABA_NUMBER)
        self.assertFalse(error, data)
        self.assertEqual(data["online"], [f"user:{self.owner.pk}"])
        self.assertEqual(data["amo_route"]["account"], "client.amocrm.ru")
        self.assertIsNone(data["twenty_route"])
        self.assertTrue(data["web_recording"])
        self.assertEqual([item["operator"] for item in data["calls"]], [f"user:{self.owner.pk}"])

    def test_calls_of_a_foreign_number_are_refused(self):
        data, error = self.call("amo_call_list", client_phone="+77017654321", phone=WABA_NUMBER)
        self.assertTrue(error)
        self.assertEqual(data["error"], "phone_not_found")

    def test_status_reads_amo_api(self):
        def request(installation, method, path, **kwargs):
            self.assertEqual((installation.pk, method), (self.installation.pk, "GET"))
            if path == "/api/v4/sources":
                raise amo_client.AmoError(403, {"title": "Forbidden"})
            return {"path": path}

        with mock.patch("separator.amo.client.request", side_effect=request):
            data, error = self.call("amo_check", client_phone=CLIENT_PHONE,
                                    account="https://Client.amocrm.ru/leads/")
        self.assertFalse(error, data)
        item = data["installations"][0]
        self.assertEqual(item["account"], {"path": "/api/v4/account"})
        self.assertEqual(item["widget"], {"path": "/api/v4/widgets/separator"})
        self.assertEqual(item["sources"], {"error": "amo_api_error", "status": 403, "details": {"title": "Forbidden"}})

    def test_status_of_a_foreign_account_is_refused(self):
        with mock.patch("separator.amo.client.request") as request:
            data, error = self.call("amo_check", client_phone=CLIENT_PHONE, account="other.amocrm.ru")
        self.assertTrue(error)
        self.assertEqual(data["error"], "installation_not_found")
        request.assert_not_called()

    def test_status_skips_a_disconnected_app(self):
        Installation.objects.filter(pk=self.installation.pk).update(active=False)
        with mock.patch("separator.amo.client.request") as request:
            data, error = self.call("amo_check", client_phone=CLIENT_PHONE, account="client.amocrm.ru")
        self.assertFalse(error)
        self.assertEqual(data["installations"][0]["account"]["error"], "inactive")
        request.assert_not_called()


class McpTelegramTests(TestCase):
    """client_read by the Telegram id the client signs in with; Telegram sections."""

    def setUp(self):
        from separator.telegram.models import Account as TelegramAccount, Bot

        self.owner = User.objects.create(email=None, phone_number=CLIENT_PHONE, phone_verified=True)
        TelegramAccount.objects.create(user=self.owner, telegram_id=222698505, username="ivan", name="Ivan (@ivan)")
        Bot.objects.create(owner=self.owner, token="111:SECRET-TOKEN", bot_id=111, username="shop_bot")
        self.staff = User.objects.create(email="staff@example.com", is_staff=True)
        McpAmoTests.grant(self, "users.view_user", "telegram.view_account", "telegram.view_bot")
        self.agent = Agent(self.staff)
        self.call = self.agent.call

    def test_client_by_telegram_id(self):
        data, error = self.call("client_read", telegram_id=" 222698505 ",
                                sections=["user", "telegram_account", "telegram_bots"])

        self.assertFalse(error, data)
        self.assertEqual(data["user"]["phone_number"], CLIENT_PHONE)
        self.assertIsNone(data["user"]["email"])
        self.assertEqual(data["telegram_account"][0]["telegram_id"], 222698505)
        self.assertEqual(data["telegram_account"][0]["username"], "ivan")
        self.assertEqual(data["telegram_bots"][0]["username"], "shop_bot")
        self.assertNotIn("SECRET-TOKEN", str(data))

    def test_telegram_sections_also_by_phone(self):
        data, error = self.call("client_read", phone=CLIENT_PHONE, sections=["telegram_account"])
        self.assertFalse(error, data)
        self.assertEqual(data["telegram_account"][0]["telegram_id"], 222698505)

    def test_lookup_errors(self):
        # "²" passes str.isdigit() but not int(); 20 digits do not fit the bigint column.
        for value, code in (("12ab", "invalid_telegram_id"), (" ", "invalid_arguments"), ("²", "invalid_telegram_id"),
                            ("9" * 20, "invalid_telegram_id"), ("1", "telegram_not_found")):
            data, error = self.call("client_read", telegram_id=value)
            self.assertTrue(error)
            self.assertEqual(data["error"], code)

        self.owner.is_active = False
        self.owner.save()
        data, error = self.call("client_read", telegram_id="222698505")
        self.assertEqual(data["error"], "telegram_not_found")

    def test_exactly_one_key(self):
        for arguments in ({}, {"phone": CLIENT_PHONE, "telegram_id": "222698505"}):
            data, error = self.call("client_read", **arguments)
            self.assertTrue(error)
            self.assertEqual(data["error"], "invalid_arguments")

    def test_telegram_sections_need_permissions(self):
        self.staff.user_permissions.clear()
        McpAmoTests.grant(self, "users.view_user")
        data, error = self.call("client_read", telegram_id="222698505", sections=["telegram_account"])
        self.assertTrue(error)
        schema = self.agent.tools()["client_read"]["inputSchema"]
        self.assertIn("telegram_id", schema["properties"])
        self.assertNotIn("telegram_account", schema["properties"]["sections"]["items"]["enum"])


class McpPhoneVerificationTests(TestCase):
    """Lookup by phone gives out only a client who verified that phone."""

    def setUp(self):
        self.owner = User.objects.create(email="owner@example.com", phone_number=CLIENT_PHONE)
        self.staff = User.objects.create(email="staff@example.com", is_staff=True)
        McpAmoTests.grant(self, "users.view_user", "amo.view_installation")
        self.agent = Agent(self.staff)
        self.call = self.agent.call

    def test_unverified_phone_gives_only_the_error(self):
        data, error = self.call("client_read", phone=CLIENT_PHONE)
        self.assertTrue(error)
        self.assertEqual(set(data), {"error", "message"})
        self.assertEqual(data["error"], "phone_not_verified")
        self.assertNotIn("owner@example.com", str(data))

        data, error = self.call("amo_check", client_phone=CLIENT_PHONE, account="client.amocrm.ru")
        self.assertEqual(data["error"], "phone_not_verified")

    def test_verified_phone_gives_the_client(self):
        User.objects.filter(pk=self.owner.pk).update(phone_verified=True)
        data, error = self.call("client_read", phone=CLIENT_PHONE, sections=["user"])
        self.assertFalse(error, data)
        self.assertTrue(data["user"]["phone_verified"])

    def test_verified_client_wins_over_unverified_twin(self):
        User.objects.create(email="twin@example.com", phone_number=CLIENT_PHONE, phone_verified=True)
        data, error = self.call("client_read", phone=CLIENT_PHONE, sections=["user"])
        self.assertFalse(error, data)
        self.assertEqual(data["user"]["email"], "twin@example.com")


class McpChannelStateTests(TestCase):
    """The CRM of a channel and the state fields of the other sections."""

    def setUp(self):
        from separator.bitrix.models import Bitrix, Line
        from separator.telegram.models import Bot
        from separator.twenty.models import TwentyAccount
        from separator.waweb.models import Session

        self.owner = User.objects.create(email="owner@example.com")
        self.portal = Bitrix.objects.create(domain="client.bitrix24.kz", owner=self.owner, member_id="m1")
        self.twenty = TwentyAccount.objects.create(
            owner=self.owner, workspace_id="11111111-1111-1111-1111-111111111111", workspace_name="Shop",
            member_name="Ivan", ingest_url="https://crm.example.com/s/ingest", instance_url="https://crm.example.com",
        )
        self.twenty.issue_token()
        self.twenty.save()
        app = App.objects.create(name="WhatsApp Cloud", code="whatsapp-cloud", client_id="cid", client_secret="secret")
        account = Account.objects.create(account_id=1, subdomain="client", domain="client.amocrm.ru")
        installation = Installation.objects.create(app=app, account=account, owner=self.owner)
        source = Source.objects.create(installation=installation, external_id="ext-1", name="Site")

        phone = Phone.objects.create(phone=WABA_NUMBER, phone_id="pid", owner=self.owner)
        self.link(phone, line=Line.objects.create(portal=self.portal, line_id="7", name="Sales"))
        self.olx = OlxUser.objects.create(owner=self.owner, olx_id="olx-7", name="Shop")
        self.link(self.olx, amo_source=source)
        self.link(Bot.objects.create(owner=self.owner, token="111:T", bot_id=111, username="shop_bot"),
                  twenty_account=self.twenty)
        Session.objects.create(owner=self.owner, phone="77010000000")
        self.agent = Agent(self.owner)

    def link(self, channel, **crm):
        for field, value in crm.items():
            setattr(channel.knot, field, value)
        channel.knot.save()

    def sections(self, *names):
        data, error = self.agent.call("client_read", sections=list(names))
        self.assertFalse(error, data)
        return data

    def test_crm_of_every_channel(self):
        data = self.sections("waba_phones", "olx_accounts", "telegram_bots", "waweb_sessions")
        self.assertEqual(data["waba_phones"][0]["crm"], {
            "type": "bitrix", "portal": "https://client.bitrix24.kz", "line_id": "7", "line": "Sales",
        })
        self.assertIn("broadcasts_left", data["waba_phones"][0])
        self.assertEqual(data["olx_accounts"][0]["crm"], {"type": "amo", "account": "client.amocrm.ru", "source": "Site"})
        self.assertEqual(data["telegram_bots"][0]["crm"], {
            "type": "twenty", "workspace": "Shop", "instance_url": "https://crm.example.com", "member": "Ivan",
        })
        self.assertIsNone(data["waweb_sessions"][0]["crm"])

    def test_hitchhiker_marks_an_unpaid_number_of_a_signed_site(self):
        from separator.users.models import Message

        def marks():
            return {row["phone"]: row["hitchhiker"] for row in self.sections("waba_phones")["waba_phones"]}

        unpaid = Phone.objects.create(phone="+15559517809", phone_id="unpaid", owner=self.owner)
        self.link(unpaid, date_end=timezone.now() - timedelta(days=1))
        site = Site.objects.create(domain="free.example", name="free")
        self.owner.site = site
        self.owner.save(update_fields=["site"])
        self.assertEqual(marks(), {WABA_NUMBER: False, unpaid.phone: False})
        Message.objects.create(code="hitchhiker", message="free integration").sites.add(site)
        self.assertEqual(marks(), {WABA_NUMBER: False, unpaid.phone: True})

    def test_channels_take_the_same_number_of_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from separator.bitrix.models import Line

        from ..data import SECTIONS

        section = next(item for item in SECTIONS if item.name == "waba_phones")
        with CaptureQueriesContext(connection) as one:
            section.rows(self.owner)
        for number in range(3):
            phone = Phone.objects.create(phone=f"+1555951780{number}", phone_id=f"p{number}", owner=self.owner)
            self.link(phone, line=Line.objects.create(portal=self.portal, line_id=f"1{number}"))
        with CaptureQueriesContext(connection) as many:
            rows, _cut = section.rows(self.owner)
        self.assertEqual(len(rows), 4)
        self.assertEqual(len(many), len(one))

    def test_twenty_accounts_hold_no_token(self):
        data = self.sections("twenty_accounts")
        self.assertEqual(data["twenty_accounts"], [{
            "workspace": "Shop", "instance_url": "https://crm.example.com", "member": "Ivan", "active": True,
        }])
        self.assertNotIn(self.twenty.connection_token, str(data))

    def test_bitrix_app_status(self):
        from separator.bitrix.models import App as BitrixApp
        from separator.bitrix.models import AppInstance

        app = BitrixApp.objects.create(name="Chats", client_secret="secret")
        AppInstance.objects.create(app=app, portal=self.portal, status=401)
        self.assertEqual(self.sections("bitrix_apps")["bitrix_apps"], [
            {"portal": "https://client.bitrix24.kz", "app__name": "Chats", "status": 401},
        ])

    def test_olx_pushup_state(self):
        from separator.olx.models import OlxAdvert

        due = timezone.now() + timedelta(days=1)
        OlxAdvert.objects.create(olx_user=self.olx, advert_id=5, title="Chair", pushup_enabled=True,
                                 pushup_interval_days=3, next_pushup_at=due, last_pushup_error="400 no money")
        row = self.sections("olx_adverts")["olx_adverts"][0]
        self.assertEqual(
            {key: row[key] for key in row if "pushup" in key},
            {"pushup_enabled": True, "pushup_interval_days": 3, "next_pushup_at": due.isoformat(),
             "last_pushup_at": None, "last_pushup_error": "400 no money"},
        )

    def test_asterx_connection(self):
        from separator.asterx.models import Server

        online, offline = (Server.objects.create(owner=self.owner, name=name, setup_complete=True) for name in ("A", "B"))
        Server.objects.create(owner=self.owner, name="C")
        channels = {f"asterx:active_channel:{online.pk}": "channel"}
        with mock.patch("separator.asterx.views.Redis") as redis:
            redis.from_url.return_value.mget.side_effect = lambda keys: [channels.get(key) for key in keys]
            data = self.sections("asterx_servers")
        self.assertEqual({row["name"]: row["connection_status"] for row in data["asterx_servers"]},
                         {"A": "connected", "B": "disconnected", "C": "not_installed"})
