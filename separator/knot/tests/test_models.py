from datetime import timedelta
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from separator.bitrix.models import Bitrix, Connector, Line
from separator.olx.models import OlxUser
from separator.users.models import User
from separator.waba.models import Phone
from separator.waweb.models import Session

from separator.knot.models import Knot


def make_line(portal, line_id="1", service="waba"):
    connector, _ = Connector.objects.get_or_create(code=f"test_{service}", defaults={"service": service})
    return Line.objects.create(line_id=line_id, portal=portal, connector=connector)


class KnotModelTests(TestCase):
    def setUp(self):
        self.portal = Bitrix.objects.create(domain="test.bitrix24.kz", member_id="m1")

    def test_channel_creation_creates_knot(self):
        phone = Phone.objects.create(phone_id="p1", phone="+77000000001")
        session = Session.objects.create(phone="77000000002")
        olx_user = OlxUser.objects.create(olx_id="o1")
        self.assertEqual(Knot.objects.get(waba_phone=phone).channel, phone)
        self.assertEqual(Knot.objects.get(waweb_session=session).channel, session)
        self.assertEqual(Knot.objects.get(olx_user=olx_user).channel, olx_user)
        self.assertIsNone(phone.knot.line)
        self.assertIsNone(phone.knot.date_end)

    def test_knot_requires_exactly_one_channel(self):
        phone = Phone.objects.create(phone_id="p1")
        session = Session.objects.create()
        Knot.objects.filter(waba_phone=phone).delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Knot.objects.create(waba_phone=phone, waweb_session=Session.objects.create())
        with self.assertRaises(IntegrityError), transaction.atomic():
            Knot.objects.create()
        self.assertTrue(Knot.objects.filter(waweb_session=session).exists())

    def test_line_belongs_to_one_knot(self):
        line = make_line(self.portal)
        first = Phone.objects.create(phone_id="p1").knot
        second = Phone.objects.create(phone_id="p2").knot
        first.attach_line(line)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Knot.objects.filter(pk=second.pk).update(line=line)

    def test_attach_line_moves_line(self):
        line = make_line(self.portal)
        first = Phone.objects.create(phone_id="p1").knot
        second = Phone.objects.create(phone_id="p2").knot
        first.attach_line(line)
        second.attach_line(line)
        first.refresh_from_db()
        self.assertIsNone(first.line_id)
        self.assertEqual(second.line_id, line.id)
        self.assertEqual(line.knot, second)

    def test_channel_delete_cascades_line_delete_detaches(self):
        line = make_line(self.portal)
        phone = Phone.objects.create(phone_id="p1")
        phone.knot.attach_line(line)
        line.delete()
        phone.knot.refresh_from_db()
        self.assertIsNone(phone.knot.line_id)
        phone.delete()
        self.assertFalse(Knot.objects.exists())

    def test_is_expired(self):
        knot = Phone.objects.create(phone_id="p1").knot
        self.assertFalse(knot.is_expired())
        knot.date_end = timezone.now() - timedelta(minutes=1)
        self.assertTrue(knot.is_expired())
        knot.date_end = timezone.now() + timedelta(days=1)
        self.assertFalse(knot.is_expired())


class KnotLookupTests(TestCase):
    def setUp(self):
        self.portal = Bitrix.objects.create(domain="test.bitrix24.kz", member_id="m1")
        self.owner = User.objects.create(email="owner@example.com")

    def test_free_lines_exclude_lines_busy_for_the_service(self):
        from separator.bitrix import utils as bitrix_utils
        from separator.bitrix.models import User as B24User

        B24User.objects.create(owner=self.owner, bitrix=self.portal, admin=True, active=True, user_id=1)
        waba = Connector.objects.create(code="test_waba", service="waba")
        waweb = Connector.objects.create(code="test_waweb", service="waweb")
        Phone.objects.create(phone_id="p1").knot.attach_line(bitrix_utils.line_for(self.portal, "1", waba))
        Session.objects.create().knot.attach_line(bitrix_utils.line_for(self.portal, "2", waweb))
        request = SimpleNamespace(user=self.owner)
        _, _, lines = bitrix_utils.get_instances(request, "waba")
        self.assertEqual([(line.line_id, line.connector_id) for line in lines], [("2", None)])

    def test_expired_phone_does_not_send(self):
        from separator.waba.utils import send_message_from_phone
        from separator.waba.models import Waba

        phone = Phone.objects.create(phone_id="p1", waba=Waba.objects.create(waba_id="w1", access_token="t"))
        phone.knot.date_end = timezone.now() - timedelta(days=1)
        phone.knot.save()
        result = send_message_from_phone(phone, {"to": "77000000000"})
        self.assertEqual(result, {"error": True, "message": f"phone {phone} tariff expired"})

    def test_olx_schedule_created_when_line_attached(self):
        olx_user = OlxUser.objects.create(olx_id="o1")
        self.assertFalse(PeriodicTask.objects.filter(name="Pull threads o1").exists())
        olx_user.knot.attach_line(make_line(self.portal, "3", "olx"))
        self.assertTrue(PeriodicTask.objects.filter(name="Pull threads o1").exists())

    def test_olx_task_reactivated_on_date_end_extension(self):
        olx_user = OlxUser.objects.create(olx_id="o1")
        olx_user.knot.attach_line(make_line(self.portal, "3", "olx"))
        PeriodicTask.objects.filter(name="Pull threads o1").update(enabled=False)
        knot = Knot.objects.get(olx_user=olx_user)
        knot.date_end = timezone.now() + timedelta(days=30)
        knot.save()
        self.assertTrue(PeriodicTask.objects.get(name="Pull threads o1").enabled)


@skipUnless("separator.home" in settings.INSTALLED_APPS, "home is not installed")
class KnotBillingTests(TestCase):
    def test_first_date_end_queues_onboarding(self):
        from separator.home.models import InvoiceConnectionType

        phone = Phone.objects.create(phone_id="p1", calling="enabled")
        with mock.patch("separator.home.signals._queue_new_connection") as queue:
            phone.knot.date_end = timezone.now() + timedelta(days=7)
            phone.knot.save(update_fields=["date_end"])
        queued = {call.args[:2] for call in queue.call_args_list}
        self.assertEqual(queued, {(InvoiceConnectionType.KNOT, phone.knot.pk)})

    def test_first_calls_date_end_queues_calls_onboarding(self):
        from separator.home.models import InvoiceConnectionType

        phone = Phone.objects.create(phone_id="p1", calling="enabled", call_dest="ext")
        with mock.patch("separator.home.signals._queue_new_connection") as queue:
            phone.calls_date_end = timezone.now() + timedelta(days=7)
            phone.save(update_fields=["calls_date_end"])
            phone.calls_date_end += timedelta(days=7)
            phone.save(update_fields=["calls_date_end"])
        queued = [call.args[:2] for call in queue.call_args_list]
        self.assertEqual(queued, [(InvoiceConnectionType.WABA_CALLS, phone.pk)])

    def test_paid_invoice_extends_phone_calls_for_any_destination(self):
        from separator.home.invoices import connection_date_end
        from separator.home.models import InvoiceConnectionType
        from separator.home.signals import _extend_connection

        for call_dest in ("ext", "b24", "pbx", "amo"):
            phone = Phone.objects.create(phone_id=f"calls-{call_dest}", call_dest=call_dest)
            paid_at = timezone.now()
            renew_until = paid_at + timedelta(days=30)
            line = SimpleNamespace(
                connection_type=InvoiceConnectionType.WABA_CALLS, connection_id=phone.pk, renew_until=renew_until,
                period_count=30, period_unit="day",
            )
            with transaction.atomic():
                _extend_connection(line, paid_at, "default")
            phone.refresh_from_db()
            phone.knot.refresh_from_db()
            self.assertEqual(phone.calls_date_end, renew_until)
            self.assertIsNone(phone.knot.date_end)
            self.assertEqual(connection_date_end(phone, InvoiceConnectionType.WABA_CALLS), renew_until)

    def test_olx_and_waweb_first_date_end_queue_onboarding(self):
        from separator.home.models import InvoiceConnectionType

        olx_user = OlxUser.objects.create(olx_id="o1")
        session = Session.objects.create()
        with mock.patch("separator.home.signals._queue_new_connection") as queue:
            for knot in (olx_user.knot, session.knot):
                knot.date_end = timezone.now() + timedelta(days=7)
                knot.save()
            knot.date_end = timezone.now() + timedelta(days=14)
            knot.save()
        queued = [call.args[:2] for call in queue.call_args_list]
        self.assertEqual(
            queued,
            [(InvoiceConnectionType.KNOT, olx_user.knot.pk), (InvoiceConnectionType.KNOT, session.knot.pk)],
        )

    def test_paid_invoice_extends_knot(self):
        from separator.home.models import InvoiceConnectionType
        from separator.home.signals import _extend_connection

        phone = Phone.objects.create(phone_id="p1")
        paid_at = timezone.now()
        renew_until = paid_at + timedelta(days=30)
        line = SimpleNamespace(
            connection_type=InvoiceConnectionType.KNOT, connection_id=phone.knot.pk, renew_until=renew_until,
            period_count=30, period_unit="day",
        )
        with transaction.atomic():
            _extend_connection(line, paid_at, "default")
        phone.knot.refresh_from_db()
        self.assertEqual(phone.knot.date_end, renew_until)

    def test_payment_after_the_knot_expired_renews_from_the_payment(self):
        from django.contrib.sites.models import Site

        from separator.home.invoices import _advance
        from separator.home.models import Invoice, InvoiceConnectionType, InvoiceLine, InvoiceScheduler
        from separator.home.signals import _extend_connection

        phone = Phone.objects.create(phone_id="p1")
        expired_at = timezone.now() - timedelta(days=3)
        Knot.objects.filter(pk=phone.knot.pk).update(date_end=expired_at)
        site = Site.objects.create(domain="billing.test", name="billing")
        owner = User.objects.create(email="owner@example.com", site=site)
        scheduler = InvoiceScheduler.objects.create(site=site, owner=owner)
        invoice = Invoice.objects.create(site=site, scheduler=scheduler, total=1000, currency="KZT")
        line = InvoiceLine.objects.create(
            invoice=invoice, connection_type=InvoiceConnectionType.KNOT, connection_id=str(phone.knot.pk),
            price=1000, currency="KZT", period_count=1, period_unit="month", coefficient=1, amount=1000,
            renew_until=_advance(expired_at, 1, "month"),
        )
        paid_at = timezone.now()

        with transaction.atomic():
            _extend_connection(line, paid_at, "default")

        renew_until = _advance(paid_at, 1, "month")
        phone.knot.refresh_from_db()
        line.refresh_from_db()
        self.assertEqual(phone.knot.date_end, renew_until)
        self.assertEqual(line.renew_until, renew_until)

    def test_connection_date_end_reads_knot(self):
        from separator.home.invoices import connection_date_end
        from separator.home.models import InvoiceConnectionType

        session = Session.objects.create()
        session.knot.date_end = timezone.now()
        session.knot.save()
        self.assertEqual(connection_date_end(session.knot, InvoiceConnectionType.KNOT), session.knot.date_end)

    def test_knot_billed_by_channel_tariff_and_owner(self):
        from separator.home.invoices import connection_service_code, expiring_connections, owned_connections
        from separator.home.models import InvoiceConnectionType

        owner = User.objects.create(email="b@example.com")
        olx_user = OlxUser.objects.create(olx_id="o2", owner=owner)
        olx_user.knot.date_end = timezone.now() + timedelta(days=2)
        olx_user.knot.save()
        knot = olx_user.knot
        self.assertEqual(knot.owner, owner)
        self.assertEqual(connection_service_code(knot, InvoiceConnectionType.KNOT), "olx")
        self.assertEqual(list(owned_connections(InvoiceConnectionType.KNOT, owner=owner)), [knot])
        today = timezone.localdate()
        found = [
            item for item in expiring_connections(owner.site_id, owner.pk, today, today + timedelta(days=5))
            if item[0] == InvoiceConnectionType.KNOT
        ]
        self.assertEqual(found, [(InvoiceConnectionType.KNOT, knot.pk, "olx")])


class KnotDataMigrationTests(TransactionTestCase):
    before = [("knot", "0001_initial"), ("waba", "0039_skip"), ("olx", "0007_upd"), ("waweb", "0008_encrypt_data")]
    after = [("knot", "0002_fill"), ("waba", "0040_knot"), ("olx", "0008_knot"), ("waweb", "0009_knot")]

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def tearDown(self):
        self.migrate(executor_leaf_nodes())
        super().tearDown()

    def test_forward_and_backward(self):
        old = self.migrate(self.before)
        Bitrix = old.get_model("bitrix", "Bitrix")
        Line = old.get_model("bitrix", "Line")
        Phone = old.get_model("waba", "Phone")
        OlxUser = old.get_model("olx", "OlxUser")
        Session = old.get_model("waweb", "Session")
        portal = Bitrix.objects.create(domain="m.bitrix24.kz", member_id="mm")
        shared = Line.objects.create(line_id="1", portal=portal)
        own = Line.objects.create(line_id="2", portal=portal)
        end = timezone.now() + timedelta(days=5)
        p1 = Phone.objects.create(phone_id="p1", line=shared, date_end=end)
        p2 = Phone.objects.create(phone_id="p2", line=shared)
        olx_user = OlxUser.objects.create(olx_id="o1", line=own, date_end=end)
        session = Session.objects.create(phone="1")

        new = self.migrate(self.after)
        Knot = new.get_model("knot", "Knot")
        self.assertEqual(Knot.objects.count(), 4)
        k1 = Knot.objects.get(waba_phone_id=p1.id)
        self.assertEqual((k1.line_id, k1.date_end), (shared.id, end))
        self.assertIsNone(Knot.objects.get(waba_phone_id=p2.id).line_id)
        k_olx = Knot.objects.get(olx_user_id=olx_user.id)
        self.assertEqual((k_olx.line_id, k_olx.date_end), (own.id, end))
        self.assertIsNone(Knot.objects.get(waweb_session_id=session.id).line_id)

        old = self.migrate(self.before)
        Phone = old.get_model("waba", "Phone")
        OlxUser = old.get_model("olx", "OlxUser")
        self.assertEqual(
            (Phone.objects.get(id=p1.id).line_id, Phone.objects.get(id=p1.id).date_end), (shared.id, end)
        )
        self.assertIsNone(Phone.objects.get(id=p2.id).line_id)
        self.assertEqual(OlxUser.objects.get(id=olx_user.id).line_id, own.id)
        self.assertFalse(old.get_model("knot", "Knot").objects.exists())


def executor_leaf_nodes():
    executor = MigrationExecutor(connection)
    return executor.loader.graph.leaf_nodes()


class KnotRoutingTests(TestCase):
    def setUp(self):
        from separator.bitrix.models import App, AppInstance

        self.portal = Bitrix.objects.create(domain="r.bitrix24.kz", member_id="r1")
        self.line = make_line(self.portal, "11", "waba")
        self.app = App.objects.create(name="app", client_secret="s")
        self.app.connectors.add(self.line.connector)
        self.app_instance = AppInstance.objects.create(
            app=self.app, portal=self.portal, auth_status="L", application_token="tok"
        )
        self.phone = Phone.objects.create(phone_id="p1", phone="+77000000001")

    def test_target_requires_line_and_app_instance(self):
        from separator.knot import crm

        self.assertIsNone(crm.target(self.phone.knot))
        self.phone.knot.attach_line(self.line)
        target = crm.target(self.phone.knot)
        self.assertEqual(target.app_instance, self.app_instance)
        self.assertEqual((target.connector_code, target.line_id), (self.line.connector.code, "11"))

    def test_send_message_goes_to_line(self):
        from separator.knot import crm

        self.phone.knot.attach_line(self.line)
        with mock.patch("separator.bitrix.tasks.send_messages") as send_messages:
            crm.target(self.phone.knot).send_message("77001112233", "hi", pushName="A")
        send_messages.delay.assert_called_once_with(
            self.app_instance.id, "77001112233", "hi", self.line.connector.code, "11", pushName="A"
        )

    def test_dispatch_by_channel(self):
        from separator.knot import channels

        crm = mock.Mock()
        msg = {"client": "1-o1-2", "text": "t", "files": []}
        with mock.patch("separator.waba.outbound.send_from_crm", return_value="sent") as send_waba:
            self.assertEqual(channels.send_from_crm(None, self.phone.knot, crm, msg), "sent")
        send_waba.assert_called_once_with(None, self.phone, crm, msg)

        olx_user = OlxUser.objects.create(olx_id="o1")
        with mock.patch("separator.olx.tasks.send_message", side_effect=ValueError("boom")):
            with self.assertRaises(ValueError):
                channels.send_from_crm(None, olx_user.knot, crm, msg)
        crm.send_error.assert_called_once()

    def test_bitrix_event_routed_through_knot(self):
        from separator.bitrix.utils import event_processor

        self.phone.knot.attach_line(self.line)
        data = {
            "event": "ONIMCONNECTORMESSAGEADD",
            "auth[application_token]": "tok",
            "auth[user_id]": "5",
            "data[CONNECTOR]": self.line.connector.code,
            "data[LINE]": "11",
            "data[MESSAGES][0][im][message_id]": "m1",
            "data[MESSAGES][0][im][chat_id]": "c1",
            "data[MESSAGES][0][chat][id]": "77001112233",
            "data[MESSAGES][0][message][text]": "[b]Op:[/b] [br]template+3",
        }
        with mock.patch("separator.knot.channels.send_from_crm", return_value={"messages": []}) as send, \
                mock.patch("separator.bitrix.utils.send_delivery_status") as delivered:
            event_processor.run(data)
        _, knot, target, msg = send.call_args.args
        self.assertEqual(knot, self.phone.knot)
        self.assertEqual(target.app_instance, self.app_instance)
        self.assertEqual(msg["client"], "77001112233")
        self.assertEqual(msg["shortcode_text"], "template+3")
        self.assertEqual(msg["crm_user_id"], "5")
        delivered.assert_called_once_with(self.app_instance.id, self.line.connector.code, "11", "c1", "m1")

    def test_bitrix_event_without_channel_reports_error(self):
        from separator.bitrix.utils import event_processor

        data = {
            "event": "ONIMCONNECTORMESSAGEADD",
            "auth[application_token]": "tok",
            "data[CONNECTOR]": self.line.connector.code,
            "data[LINE]": "11",
            "data[MESSAGES][0][chat][id]": "77001112233",
        }
        with mock.patch("separator.bitrix.utils.send_error_to_openline") as send_error:
            self.assertEqual(event_processor.run(data), "Channel not found for Bitrix line")
        send_error.assert_called_once()

    def test_waba_text_from_crm(self):
        from separator.waba import outbound

        crm = mock.Mock(file_as_url=True, portal=None)
        msg = {
            "client": "77001112233", "chat_id": "c1", "text": "hello", "raw_text": "hello",
            "shortcode_text": "hello", "files": [], "crm_user_id": "5",
        }
        with mock.patch("separator.waba.utils.send_message_from_phone", return_value={"messages": [{"id": "w"}]}) as send:
            outbound.send_from_crm(None, self.phone, crm, msg)
        payload = send.call_args.args[1]
        self.assertEqual(payload["text"], {"body": "hello"})
        self.assertEqual(payload["to"], "77001112233")

    def test_waba_non_retryable_error_goes_to_crm(self):
        from separator.waba import outbound

        crm = mock.Mock(file_as_url=True, portal=None, site_domain=None)
        msg = {
            "client": "77001112233", "chat_id": "c1", "text": "", "raw_text": "",
            "shortcode_text": "", "files": [], "crm_user_id": "5",
        }
        error = {"error": True, "message": "phone tariff expired"}
        with mock.patch("separator.waba.utils.send_message_from_phone", return_value=error):
            outbound.send_from_crm(None, self.phone, crm, msg)
        crm.send_error.assert_called_once()


class ChannelDetailPageTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="u@example.com", phone_number="+77001234567")
        self.client.force_login(self.user)

    def test_waweb_session_page_shows_expiry_and_links_line(self):
        session = Session.objects.create(owner=self.user, phone="77000000001")
        session.knot.date_end = timezone.now() + timedelta(days=3)
        session.knot.save()
        response = self.client.get(f"/waweb/session/{session.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, session.knot.date_end.strftime("%Y-%m-%d"))
        with mock.patch("separator.knot.lines.connect") as connect:
            response = self.client.post(f"/waweb/session/{session.pk}/", {"action": "link_line", "line_id": "create__1"})
        self.assertEqual(response.status_code, 302)
        connect.assert_called_once()

    def test_olx_account_page_shows_expiry(self):
        olx_user = OlxUser.objects.create(owner=self.user, olx_id="o9")
        olx_user.knot.date_end = timezone.now() + timedelta(days=3)
        olx_user.knot.save()
        response = self.client.get(f"/olx/{olx_user.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, olx_user.knot.date_end.strftime("%Y-%m-%d"))

    def test_foreign_session_is_hidden(self):
        other = User.objects.create(email="o@example.com")
        session = Session.objects.create(owner=other, phone="77000000002")
        self.assertEqual(self.client.get(f"/waweb/session/{session.pk}/").status_code, 404)
