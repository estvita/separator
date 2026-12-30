"""What the template tools of the MCP server do for the client (separator/mcp/channels.py)."""

from functools import partial
from unittest import mock

import requests
from django.contrib.admin.models import ADDITION, LogEntry
from django.test import TestCase

from separator.users.models import User
from separator.waba.models import App, Phone, Template, Waba

from ..channels import TEMPLATES_LIMIT
from .testing import Agent


GRAPH = "separator.waba.utils.requests.get"


class ChannelCase(TestCase):
    def setUp(self):
        self.user = User.objects.create(email="owner@example.com")
        app = App.objects.create(
            name="app", client_id="1", client_secret="secret", access_token="at", verify_token="vt",
        )
        self.waba = Waba.objects.create(waba_id="100", owner=self.user, app=app, access_token="WABA-TOKEN")
        self.phone = Phone.objects.create(phone="+77000000001", phone_id="PID", waba=self.waba, owner=self.user)
        self.agent = Agent(self.user)

    def ok(self, name, /, **arguments):
        data, error = self.agent.call(name, **arguments)
        self.assertFalse(error, data)
        return data

    def refused(self, code, name, /, **arguments):
        data, error = self.agent.call(name, **arguments)
        self.assertEqual((error, data.get("error")), (True, code), data)
        return data

    def template(self, pk="T1", name="sale", **fields):
        return Template.objects.create(id=pk, waba=self.waba, name=name, **{"lang": "ru", "status": "APPROVED", **fields})


class TemplateTests(ChannelCase):
    def test_a_template_shows_its_text_parameters_and_buttons(self):
        """Components as Meta returns them: developers.facebook.com, message templates, "Get templates"."""
        self.template(components=[
            {"type": "HEADER", "format": "IMAGE", "example": {"header_handle": ["https://scontent.example/x?token=1"]}},
            {"type": "BODY", "text": "Hi {{1}}, {{2}} off", "example": {"body_text": [["Ann", "20%"]]}},
            {"type": "BUTTONS", "buttons": [
                {"type": "URL", "text": "Shop", "url": "https://shop.example/{{1}}", "example": ["https://shop.example/a"]},
                {"type": "QUICK_REPLY", "text": "Stop"},
            ]},
        ])

        (row,) = self.ok("list_templates")["templates"]

        self.assertEqual(
            {key: row[key] for key in ("waba_id", "name", "lang", "category", "status")},
            {"waba_id": "100", "name": "sale", "lang": "ru", "category": "MARKETING", "status": "APPROVED"},
        )
        header, body, buttons = row["components"]
        self.assertEqual((header["type"], header["format"], header["text"]), ("HEADER", "IMAGE", None))
        self.assertEqual(body["text"], "Hi {{1}}, {{2}} off")
        self.assertEqual(body["params"], [{"name": "1", "example": "Ann"}, {"name": "2", "example": "20%"}])
        self.assertEqual([(b["type"], b["text"], b["dynamic"]) for b in buttons["buttons"]],
                         [("URL", "Shop", True), ("QUICK_REPLY", "Stop", False)])
        self.assertNotIn("scontent", str(row))
        self.assertEqual(row["variables"], ["1", "2", "button_1"])

    def test_named_parameters(self):
        self.template(components=[{"type": "BODY", "text": "Hi {{name}}", "example": {
            "body_text_named_params": [{"param_name": "name", "example": "Ann"}],
        }}])
        (row,) = self.ok("list_templates")["templates"]
        self.assertEqual(row["components"][0]["params"], [{"name": "name", "example": "Ann"}])

    def test_filters_and_the_limit(self):
        self.template("T1", "sale_summer")
        second = Waba.objects.create(waba_id="200", owner=self.user, access_token="t")
        Template.objects.create(id="T2", waba=second, name="sale_winter", lang="ru", status="APPROVED")
        names = lambda **arguments: [row["name"] for row in self.ok("list_templates", **arguments)["templates"]]  # noqa: E731
        self.assertEqual(names(), ["sale_summer", "sale_winter"])
        self.assertEqual(names(name="WINTER"), ["sale_winter"])
        self.assertEqual(names(waba_id="100"), ["sale_summer"])
        self.refused("waba_not_found", "list_templates", waba_id="300")
        Template.objects.bulk_create(
            Template(id=f"M{n}", waba=self.waba, name=f"many_{n:03d}", lang="ru", status="APPROVED")
            for n in range(TEMPLATES_LIMIT + 1)
        )
        data = self.ok("list_templates", name="many_")
        self.assertEqual((len(data["templates"]), data["truncated"]), (TEMPLATES_LIMIT, True))

    def meta(self, status=200, **body):
        response = mock.Mock(status_code=status, content=b"{}")
        response.json.return_value = body
        if status >= 400:
            response.raise_for_status.side_effect = requests.exceptions.HTTPError()
        return mock.patch(GRAPH, return_value=response)

    def test_sync_takes_the_templates_of_meta(self):
        self.template("T1", "gone")
        self.template("T2", "old")
        with self.meta(data=[
            {"id": "T2", "name": "old", "language": "ru", "category": "UTILITY", "status": "PAUSED", "components": []},
            {"id": "T3", "name": "new", "language": "ru", "category": "UTILITY", "status": "APPROVED", "components": []},
            {"id": "T4", "name": "draft", "language": "ru", "category": "UTILITY", "status": "PENDING", "components": []},
        ]) as request:
            data = self.ok("sync_templates", waba_id="100")

        self.assertEqual(data, {"waba_id": "100", "templates_in_meta": 3, "templates_saved": 2})
        self.assertIn("/100/message_templates", request.call_args.args[0])
        self.assertEqual(set(Template.objects.values_list("name", "status")), {("old", "PAUSED"), ("new", "APPROVED")})
        entry = LogEntry.objects.get()
        self.assertEqual((entry.user, entry.get_edited_object()), (self.user, self.waba))

    def test_a_refusal_of_meta_changes_nothing(self):
        self.template()
        error = {"message": "Invalid OAuth access token.", "code": 190}
        with self.meta(status=401, error=error):
            data = self.refused("meta_api_error", "sync_templates", waba_id="100")
        self.assertEqual(data["details"], {"error": error})
        self.assertEqual((Template.objects.count(), LogEntry.objects.count()), (1, 0))

    def test_an_account_without_an_app(self):
        Waba.objects.update(app=None)
        with self.meta() as request:
            self.refused("app_not_connected", "sync_templates", waba_id="100")
        request.assert_not_called()


class TemplateChangeTests(ChannelCase):
    """What Meta gets and answers: separator/waba/tests/test_template_management.py. Here is what the agent sees."""

    BODY = {"type": "BODY", "text": "Hi {{1}}", "example": {"body_text": [["Ann"]]}}
    IMAGE = {"type": "HEADER", "format": "IMAGE"}

    def meta(self, *replies):
        patcher = mock.patch("separator.waba.utils.call_api", side_effect=list(replies))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def create(self, call=None, **arguments):
        return (call or self.ok)("create_template", **{
            "waba_id": "100", "name": "sale", "language": "ru", "category": "UTILITY", "components": [self.BODY], **arguments,
        })

    def test_create(self):
        self.meta({"id": "T9", "status": "PENDING", "category": "UTILITY"})
        data = self.create()
        self.assertEqual({key: data[key] for key in ("template_id", "waba_id", "name", "lang", "category", "status")}, {
            "template_id": "T9", "waba_id": "100", "name": "sale", "lang": "ru", "category": "UTILITY", "status": "PENDING"})
        self.assertEqual((data["meta_components"], data["variables"]), ([self.BODY], ["1"]))
        entry = LogEntry.objects.get()
        self.assertEqual((entry.action_flag, entry.get_edited_object()), (ADDITION, Template.objects.get(id="T9")))

    def test_a_link_to_the_sample_is_uploaded(self):
        send = self.meta({"id": "T9", "status": "PENDING"})
        header = {**self.IMAGE, "example": {"header_handle": ["https://site.example/1.jpg"]}}
        file = mock.MagicMock()
        file.__enter__.return_value.iter_content.return_value = [b"\xff\xd8\xff"]
        with mock.patch("separator.waba.utils.request_media_url", return_value=file) as link, \
                mock.patch("separator.waba.utils.upload_file_handle", return_value="4::H"):
            data = self.create(components=[header, self.BODY])
        link.assert_called_once_with("https://site.example/1.jpg", public_only=True)
        self.assertEqual(send.call_args.kwargs["payload"]["components"][0]["example"], {"header_handle": ["4::H"]})
        self.assertNotIn("4::H", str(data))

    def test_refusals_change_nothing(self):
        send = self.meta(Exception({"error": {"message": "Invalid parameter", "code": 100, "error_user_msg": "Exists"}}))
        data = self.create(partial(self.refused, "meta_api_error"))
        self.assertEqual((data["message"], data["details"]["code"]), ("Exists", 100))
        send.reset_mock()
        self.create(partial(self.refused, "media_error"), components=[self.IMAGE, self.BODY])
        self.assertIn("language", self.create(partial(self.refused, "invalid_arguments"), language="xx")["fields"])
        self.create(partial(self.refused, "waba_not_found"), waba_id="300")
        self.template(status="PENDING")
        self.refused("invalid_arguments", "edit_template", template_id="T1", components=[self.BODY])
        self.refused("template_not_found", "edit_template", template_id="T7", components=[self.BODY])
        Waba.objects.update(app=None)
        self.create(partial(self.refused, "app_not_connected"))
        self.refused("app_not_connected", "delete_template", template_id="T1")
        send.assert_not_called()
        self.assertEqual((Template.objects.count(), LogEntry.objects.count()), (1, 0))

    def test_edit(self):
        self.template(category="UTILITY")
        new = {"type": "BODY", "text": "New"}
        send = self.meta({"success": True}, {"id": "T1", "name": "sale", "language": "ru", "category": "UTILITY",
                                             "status": "PENDING", "components": [new]})
        self.refused("invalid_arguments", "edit_template", template_id="T1", components=[new], category="MARKETING")
        data = self.ok("edit_template", template_id="T1", components=[new])
        self.assertEqual(send.call_args_list[0].kwargs["payload"], {"components": [new]})
        self.assertEqual((data["status"], data["meta_components"]), ("PENDING", [new]))

    def test_delete(self):
        self.template()
        self.meta({"success": True})
        self.assertEqual(self.ok("delete_template", template_id="T1"),
                         {"deleted": True, "waba_id": "100", "template_id": "T1"})
        self.assertFalse(Template.objects.exists())
        self.assertEqual(LogEntry.objects.get().get_edited_object(), self.waba)
        self.refused("template_not_found", "delete_template", template_id="T1")
