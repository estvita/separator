"""Calls tab of the WABA phone page: "To Bitrix24" goes to the telephony of a portal picked under the destination.

The portal is one of the user's portals (active Bitrix24 administrator) with our WABA app installed; the number
needs no open line there. The number is added to the portal's telephony with voximplant.sip.add (Bitrix24 REST
docs: returns ID and REG_ID of the SIP line) and removed with voximplant.sip.delete (CONFIG_ID = that ID). Meta
calling settings are applied before it; when Bitrix24 refuses, the number and Meta get their previous settings back.
Pages render in settings.LANGUAGE_CODE, so texts are compared through site_text().
"""

from unittest import mock

from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import translation

from separator.bitrix import tasks as bitrix_tasks
from separator.bitrix.models import AppInstance, Bitrix, CallRoute
from separator.bitrix.models import User as B24User
from separator.knot.tests.testing import RoutingTestCase


def sip_added(voximplant_id, reg_id):
    return lambda *args, **kwargs: {"result": {"ID": voximplant_id, "REG_ID": reg_id}}


class WabaCallsToBitrixTests(RoutingTestCase):
    def setUp(self):
        super().setUp()
        from separator.voip.models import Extension, Server

        server = Server.objects.create(domain="voip.example", sip_port=5061, client_id="voip", client_secret="s")
        self.waba.app.sip_server = server
        self.waba.app.save(update_fields=["sip_server"])
        extension = Extension.objects.create(owner=self.user, server=server, number=10001, password="pw")
        self.phone.sip_extensions = extension
        self.phone.save(update_fields=["sip_extensions"])
        self.client.force_login(self.user)
        self.url = f"/waba/phone/{self.phone.phone_id}/"

    def other_portal(self, admin=True):
        portal = Bitrix.objects.create(domain="second.bitrix24.kz", member_id="member2")
        if admin:
            B24User.objects.create(owner=self.user, bitrix=portal, admin=True, active=True, user_id=1)
        return AppInstance.objects.create(app=self.app_instance.app, portal=portal, auth_status="L",
                                          application_token="t2")

    def post(self, call_dest="b24", sip_add=None, **data):
        with mock.patch("separator.waba.tasks.call_management") as manage, \
                mock.patch("separator.bitrix.tasks.call_method", side_effect=sip_add) as call_method, \
                mock.patch.object(bitrix_tasks.call_api, "delay") as api_delay:
            response = self.client.post(self.url, {"action": "update_calling", "call_dest": call_dest, **data},
                                        follow=True)
        self.phone.refresh_from_db()
        return response, manage, call_method, api_delay

    def post_b24(self, app_instance, sip_add=None):
        return self.post("b24", sip_add, crm_account_b24=str(app_instance.pk))

    def route(self, app_instance=None, voximplant_id=5, reg_id=6):
        self.phone.call_dest = "b24"
        self.phone.calling = "enabled"
        self.phone.save(update_fields=["call_dest", "calling"])
        return CallRoute.objects.create(phone=self.phone, app_instance=app_instance or self.app_instance,
                                        voximplant_id=voximplant_id, voximplant_reg_id=reg_id)

    def drop_line(self):
        self.phone.knot.line = None
        self.phone.knot.save(update_fields=["line"])

    @staticmethod
    def site_text(message):
        """The message as an unprefixed page renders it: in settings.LANGUAGE_CODE."""
        with translation.override(settings.LANGUAGE_CODE):
            return translation.gettext(message)

    @staticmethod
    def errors(response):
        return [str(m) for m in response.context["messages"] if m.level_tag == "error"]

    # --- the page ---------------------------------------------------------------------------------------
    def test_portals_offered_without_line(self):
        self.drop_line()
        page = self.client.get(self.url, {"tab": "calls"})
        self.assertContains(page, '<option value="b24" >')
        self.assertContains(page, f'<option value="{self.app_instance.pk}" >{self.portal.domain}</option>')

    def test_option_disabled_without_administered_portals(self):
        B24User.objects.filter(owner=self.user).update(admin=False)
        page = self.client.get(self.url, {"tab": "calls"})
        self.assertContains(page, '<option value="b24"  disabled>')

    # --- connecting -------------------------------------------------------------------------------------
    def test_registered_on_the_portal_without_line(self):
        self.drop_line()
        response, manage, call_method, _delay = self.post_b24(self.app_instance, sip_added(7, 8))
        self.assertEqual(self.errors(response), [])
        manage.assert_called_once_with(self.phone.pk)
        app_instance, method, payload = call_method.call_args.args
        self.assertEqual((app_instance, method), (self.app_instance, "voximplant.sip.add"))
        self.assertTrue(payload["SERVER"].startswith("voip.example"))
        self.assertEqual(payload["LOGIN"], 10001)
        self.assertEqual((self.phone.call_dest, self.phone.calling), ("b24", "enabled"))
        route = CallRoute.objects.get(phone=self.phone)
        self.assertEqual((route.app_instance, route.voximplant_id, route.voximplant_reg_id), (self.app_instance, 7, 8))

    def softphone_number(self):
        """The number left by "To amoCRM": browser WebRTC, so DTLS-SRTP and no SIP."""
        self.phone.call_dest, self.phone.calling = "amo", "enabled"
        self.phone.sip_status, self.phone.srtp_key_exchange_protocol = "disabled", "DTLS"
        self.phone.save(update_fields=["call_dest", "calling", "sip_status", "srtp_key_exchange_protocol"])

    def test_after_the_softphone_meta_gets_sdes(self):
        self.softphone_number()
        sent = []
        with mock.patch("separator.waba.tasks.utils.call_api",
                        side_effect=lambda **kw: sent.append(kw["payload"]) if kw.get("method") == "post"
                        else {"calling": {"sip": {"servers": [{"hostname": "voip.example", "port": 5061,
                                                                "sip_user_password": "pw"}]}}}), \
                mock.patch("separator.bitrix.tasks.call_method", side_effect=sip_added(7, 8)), \
                mock.patch.object(bitrix_tasks.call_api, "delay"):
            response = self.client.post(self.url, {"action": "update_calling", "call_dest": "b24",
                                                   "crm_account_b24": str(self.app_instance.pk)}, follow=True)
        self.assertEqual(self.errors(response), [])
        calling = sent[0]["calling"]
        self.assertEqual((calling["srtp_key_exchange_protocol"], calling["sip"]["status"]), ("SDES", "enabled"))
        self.phone.refresh_from_db()
        self.assertEqual((self.phone.call_dest, self.phone.srtp_key_exchange_protocol), ("b24", "SDES"))

    def test_bitrix_refusal_after_the_softphone_restores_dtls(self):
        self.softphone_number()
        response, manage, _call_method, _delay = self.post_b24(self.app_instance, RuntimeError("no telephony"))
        self.assertIn("no telephony", self.errors(response))
        self.assertEqual((self.phone.call_dest, self.phone.sip_status, self.phone.srtp_key_exchange_protocol),
                         ("amo", "disabled", "DTLS"))

    def test_portal_is_required(self):
        response, manage, call_method, _delay = self.post("b24")
        self.assertEqual(self.errors(response), [self.site_text("Select the Bitrix24 portal")])
        manage.assert_not_called()
        call_method.assert_not_called()
        self.assertEqual(self.phone.call_dest, "disabled")

    def test_portal_the_user_does_not_administer_is_refused(self):
        foreign = self.other_portal(admin=False)
        response, manage, call_method, _delay = self.post_b24(foreign)
        self.assertEqual(self.errors(response), [self.site_text("Select the Bitrix24 portal")])
        manage.assert_not_called()
        call_method.assert_not_called()
        self.assertFalse(CallRoute.objects.exists())

    def test_bitrix_refusal_restores_number_and_meta(self):
        response, manage, _call_method, _delay = self.post_b24(
            self.app_instance, RuntimeError("voximplant scope is missing")
        )
        self.assertIn("voximplant scope is missing", self.errors(response))
        self.assertEqual(manage.call_count, 2)  # enable, then put the previous settings back
        self.assertEqual((self.phone.call_dest, self.phone.calling), ("disabled", "disabled"))
        self.assertFalse(CallRoute.objects.exists())

    def test_changing_the_portal_deletes_the_old_sip_line(self):
        self.route(voximplant_id=5, reg_id=6)
        second = self.other_portal()
        response, _manage, call_method, api_delay = self.post_b24(second, sip_added(7, 8))
        self.assertEqual(self.errors(response), [])
        self.assertEqual(call_method.call_args.args[:2], (second, "voximplant.sip.add"))
        api_delay.assert_called_once_with(self.app_instance.pk, "voximplant.sip.delete", {"CONFIG_ID": 5})
        route = CallRoute.objects.get(phone=self.phone)
        self.assertEqual((route.app_instance, route.voximplant_id, route.voximplant_reg_id), (second, 7, 8))

    def test_saving_again_replaces_the_sip_line_on_the_same_portal(self):
        self.route(voximplant_id=5, reg_id=6)
        response, _manage, call_method, api_delay = self.post_b24(self.app_instance, sip_added(7, 8))
        self.assertEqual(self.errors(response), [])
        self.assertEqual(call_method.call_args.args[:2], (self.app_instance, "voximplant.sip.add"))
        api_delay.assert_called_once_with(self.app_instance.pk, "voximplant.sip.delete", {"CONFIG_ID": 5})
        self.assertEqual(CallRoute.objects.get(phone=self.phone).voximplant_id, 7)

    def test_current_portal_the_user_no_longer_administers_is_kept(self):
        foreign = self.other_portal(admin=False)
        self.route(foreign, voximplant_id=5, reg_id=6)
        page = self.client.get(self.url, {"tab": "calls"})
        self.assertContains(page, f'<option value="{foreign.pk}" selected>{foreign.portal.domain}</option>')
        response, _manage, call_method, _delay = self.post_b24(foreign, sip_added(7, 8))
        self.assertEqual(self.errors(response), [])
        self.assertEqual(call_method.call_args.args[:2], (foreign, "voximplant.sip.add"))

    def test_failed_change_keeps_the_previous_portal(self):
        self.route(voximplant_id=5, reg_id=6)
        second = self.other_portal()
        response, _manage, _call_method, api_delay = self.post_b24(second, RuntimeError("no telephony"))
        self.assertIn("no telephony", self.errors(response))
        api_delay.assert_not_called()
        route = CallRoute.objects.get(phone=self.phone)
        self.assertEqual((route.app_instance, route.voximplant_id), (self.app_instance, 5))
        self.assertEqual(self.phone.call_dest, "b24")

    def test_other_destination_deletes_the_sip_line(self):
        self.route(voximplant_id=5, reg_id=6)
        response, _manage, _call_method, api_delay = self.post("disabled")
        self.assertEqual(self.errors(response), [])
        api_delay.assert_called_once_with(self.app_instance.pk, "voximplant.sip.delete", {"CONFIG_ID": 5})
        self.assertFalse(CallRoute.objects.exists())


class CallRouteMigrationTests(TransactionTestCase):
    """bitrix 0050: numbers with call_dest b24 get the portal of their open line, with the SIP line IDs they had."""

    before = [("bitrix", "0049_appinstance_portal_app_id"), ("waba", "0045_broadcast_recipient_sending"),
              ("knot", "0005_broadcast_limit")]
    after = [("bitrix", "0050_callroute")]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def tearDown(self):
        executor = MigrationExecutor(connection)
        self.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_routes_from_lines(self):
        old = self.migrate(self.before)
        Bitrix = old.get_model("bitrix", "Bitrix")
        App = old.get_model("bitrix", "App")
        AppInstance = old.get_model("bitrix", "AppInstance")
        Connector = old.get_model("bitrix", "Connector")
        Line = old.get_model("bitrix", "Line")
        Phone = old.get_model("waba", "Phone")
        Knot = old.get_model("knot", "Knot")

        portal = Bitrix.objects.create(domain="m.bitrix24.kz", member_id="mm")
        connector = Connector.objects.create(code="waba_conn", service="waba")
        app = App.objects.create(name="b24", client_id="b24", client_secret="s")
        app.connectors.add(connector)
        instance = AppInstance.objects.create(app=app, portal=portal, auth_status="L")
        line = Line.objects.create(line_id="1", portal=portal, connector=connector)
        routed = Phone.objects.create(phone_id="p1", call_dest="b24", voximplant_id=5, voximplant_reg_id=6)
        Knot.objects.create(waba_phone=routed, line=line)
        Knot.objects.create(waba_phone=Phone.objects.create(phone_id="p2", call_dest="b24"))  # no line
        other_line = Line.objects.create(line_id="2", portal=portal, connector=connector)
        Knot.objects.create(waba_phone=Phone.objects.create(phone_id="p3", call_dest="ext", voximplant_id=9),
                            line=other_line)

        new = self.migrate(self.after)
        routes = list(new.get_model("bitrix", "CallRoute").objects.values_list(
            "phone__phone_id", "app_instance_id", "voximplant_id", "voximplant_reg_id"))
        self.assertEqual(routes, [("p1", instance.pk, 5, 6)])
