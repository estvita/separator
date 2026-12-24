"""Disconnect button on the WABA phone page: the line leaves the number, the connector is switched off in Bitrix."""

from unittest import mock

from separator.knot.tests.testing import RoutingTestCase


class WabaUnlinkLineTests(RoutingTestCase):
    def setUp(self):
        super().setUp()
        self.phone.knot.attach_line(self.lines["waba"])
        self.client.force_login(self.user)
        self.url = f"/waba/phone/{self.phone.phone_id}/"

    def test_button_shown_only_with_line(self):
        self.assertContains(self.client.get(self.url, {"tab": "crm"}), 'value="unlink_line"')
        self.phone.knot.line = None
        self.phone.knot.save(update_fields=["line"])
        self.assertNotContains(self.client.get(self.url, {"tab": "crm"}), 'value="unlink_line"')

    def test_unlink_detaches_and_deactivates_connector(self):
        with mock.patch("separator.bitrix.tasks.call_api") as call_api:
            response = self.client.post(self.url, {"action": "unlink_line"})
        self.assertEqual(response.status_code, 302)
        self.phone.knot.refresh_from_db()
        self.assertIsNone(self.phone.knot.line_id)
        call_api.assert_called_once_with(
            self.app_instance.id, "imconnector.activate", {"CONNECTOR": "conn_waba", "LINE": "1", "ACTIVE": 0},
        )

    def test_bitrix_error_does_not_block_unlink(self):
        with mock.patch("separator.bitrix.tasks.call_api", side_effect=RuntimeError("down")):
            self.client.post(self.url, {"action": "unlink_line"})
        self.phone.knot.refresh_from_db()
        self.assertIsNone(self.phone.knot.line_id)
