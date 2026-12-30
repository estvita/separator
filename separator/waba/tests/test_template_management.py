"""Templates created, edited and deleted from the site.

Requests and answers follow developers.facebook.com: "Template management", "Template components" and "Upload a file"
(Resumable Upload API).
"""

import json
from unittest import mock

import requests
from django.conf import settings
from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import translation
from django.utils.html import escape

from separator.users.models import User
from separator.waba import tasks as waba_tasks
from separator.waba.models import App, Phone, Template, Waba

JPEG = b"\xff\xd8\xff\xe0 image"
SAMPLE_LINK = "https://scontent.whatsapp.net/v/t61?token=1"
BODY = {"type": "BODY", "text": "Hi {{1}}", "example": {"body_text": [["Ann"]]}}


def image(*handle):
    return {"type": "HEADER", "format": "IMAGE", **({"example": {"header_handle": list(handle)}} if handle else {})}


class Meta:
    """Answers of the Graph API by (method, end of the address); every request is kept in calls."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def __call__(self, method):
        def send(url, **kwargs):
            self.calls.append((method, url, kwargs))
            status, body = next(
                (answer for (verb, end), answer in self.answers.items() if verb == method and url.endswith(end)),
                (404, {"error": {"message": f"no answer to {method} {url}"}}),
            )
            response = mock.Mock(status_code=status, content=json.dumps(body).encode(), text=json.dumps(body))
            response.json.return_value = body
            if status >= 400:
                response.raise_for_status.side_effect = requests.exceptions.HTTPError()
            return response
        return send

    def sent(self, method, end):
        return [kwargs for verb, url, kwargs in self.calls if verb == method and url.endswith(end)]


class TemplateEditorCase(TestCase):
    UPLOAD = {
        ("post", "/APP/uploads"): (200, {"id": "upload:S1"}),
        ("post", "/upload:S1"): (200, {"h": "4::NEW"}),
    }

    def setUp(self):
        self.user = User.objects.create(email="owner@example.com")
        app = App.objects.create(client_id="APP", client_secret="s", access_token="app-token")
        self.waba = Waba.objects.create(app=app, waba_id="WABA1", access_token="waba-token", owner=self.user)
        self.phone = Phone.objects.create(phone="+15550000001", phone_id="PID1", waba=self.waba, owner=self.user)
        self.client.force_login(self.user)

    def template(self, pk="T1", **fields):
        return Template.objects.create(**{"id": pk, "waba": self.waba, "name": "hello", "lang": "en", "category": "UTILITY",
                                          "status": "APPROVED", "components": [BODY], **fields})

    def meta(self, answers):
        """Meta with these answers instead of the network."""
        meta = Meta(answers)
        for method in ("get", "post", "delete"):
            patcher = mock.patch(f"separator.waba.utils.requests.{method}", side_effect=meta(method))
            patcher.start()
            self.addCleanup(patcher.stop)
        return meta

    def link(self, content=JPEG, error=None):
        """The file behind a public link."""
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.iter_content.return_value = [content]
        patcher = mock.patch("separator.waba.utils.request_media_url", return_value=response, side_effect=error)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def create_url(self):
        return reverse("waba-template-create", args=["PID1"])

    def edit_url(self, pk="T1"):
        return reverse("waba-template-edit", args=["PID1", pk])

    def submit(self, url, components, **fields):
        data = {"name": "hello", "language": "en", "category": "UTILITY", "components": json.dumps(components), **fields}
        return self.client.post(url, data)

    def assertSubmitted(self, response):
        self.assertRedirects(response, f"{reverse('phone-details', args=['PID1'])}?tab=templates",
                             fetch_redirect_response=False)

    def assertRefused(self, response, message, **values):
        """The page shows the message in its own language."""
        with translation.override(settings.LANGUAGE_CODE):
            self.assertContains(response, escape(translation.gettext(message) % values))


class CreateTemplateTests(TemplateEditorCase):
    CREATED = {("post", "/WABA1/message_templates"): (200, {"id": "T9", "status": "PENDING", "category": "MARKETING"})}

    def test_the_template_is_sent_and_saved_with_the_answer_of_meta(self):
        meta = self.meta(self.CREATED)
        self.assertSubmitted(self.submit(self.create_url(), [BODY]))
        (request,) = meta.sent("post", "/WABA1/message_templates")
        self.assertEqual(request["json"], {"name": "hello", "language": "en", "category": "UTILITY", "components": [BODY]})
        self.assertEqual(request["headers"]["Authorization"], "Bearer waba-token")
        template = Template.objects.get(id="T9")
        self.assertEqual((template.waba, template.name, template.lang, template.status, template.category),
                         (self.waba, "hello", "en", "PENDING", "MARKETING"))
        self.assertEqual(template.components, [BODY])

    def test_named_variables_are_declared(self):
        meta = self.meta(self.CREATED)
        self.submit(self.create_url(), [{"type": "BODY", "text": "Hi {{first_name}}", "example": {
            "body_text_named_params": [{"param_name": "first_name", "example": "Ann"}]}}])
        self.assertEqual(meta.sent("post", "/message_templates")[0]["json"]["parameter_format"], "NAMED")

    def test_variables_of_two_types_are_refused(self):
        meta = self.meta(self.CREATED)
        header = {"type": "HEADER", "format": "TEXT", "text": "Order {{number}}!"}
        for components in ([{"type": "BODY", "text": "Hi {{1}} and {{name}}!"}], [header, {"type": "BODY", "text": "Hi {{1}}!"}]):
            self.assertRefused(self.submit(self.create_url(), components),
                               "All variables of a template must be of one type: numbers like {{1}} or names like {{first_name}}.")
        self.assertEqual(meta.sent("post", "/message_templates"), [])

    def test_the_file_of_a_media_header_is_uploaded(self):
        meta = self.meta({**self.CREATED, **self.UPLOAD})
        # The browser names a wrong type: the content decides.
        file = SimpleUploadedFile("photo.bin", JPEG, content_type="application/octet-stream")
        self.assertSubmitted(self.submit(self.create_url(), [image(), BODY], header_file=file))
        self.assertEqual(meta.sent("post", "/APP/uploads")[0]["json"],
                         {"file_name": "sample.jpg", "file_length": len(JPEG), "file_type": "image/jpeg"})
        (upload,) = meta.sent("post", "/upload:S1")
        self.assertEqual((upload["data"], upload["headers"]),
                         (JPEG, {"Authorization": "OAuth waba-token", "file_offset": "0"}))
        self.assertEqual(meta.sent("post", "/message_templates")[0]["json"]["components"], [image("4::NEW"), BODY])

    def test_public_links_are_uploaded_in_carousel_cards_too(self):
        meta = self.meta({**self.CREATED, **self.UPLOAD})
        link = self.link()
        carousel = {"type": "CAROUSEL", "cards": [{"components": [image("https://site.example/1.jpg"), BODY]}]}
        self.assertSubmitted(self.submit(self.create_url(), [BODY, carousel]))
        link.assert_called_once_with("https://site.example/1.jpg", public_only=True)
        sent = meta.sent("post", "/message_templates")[0]["json"]["components"]
        self.assertEqual(sent[1]["cards"][0]["components"][0], image("4::NEW"))

    def test_an_unusable_sample_sends_nothing(self):
        meta = self.meta({**self.CREATED, **self.UPLOAD})
        pdf = SimpleUploadedFile("photo.jpg", b"%PDF-1.7", content_type="image/jpeg")
        message = "The sample file does not match the header type: %(types)s is needed."
        self.assertRefused(self.submit(self.create_url(), [image(), BODY], header_file=pdf), message, types="JPEG / PNG")
        large = SimpleUploadedFile("photo.jpg", JPEG + b"0" * 5 * 1024 * 1024)
        self.assertRefused(self.submit(self.create_url(), [image(), BODY], header_file=large), "The sample file is larger than %(size)s MB.", size=5)
        self.assertRefused(self.submit(self.create_url(), [image(), BODY]), "Add a sample file for the media header.")
        self.link(error=ValueError("Media URL must have a public address"))
        self.assertRefused(self.submit(self.create_url(), [image("https://10.0.0.1/1.jpg"), BODY]),
                           "The sample file cannot be loaded: %(error)s", error="Media URL must have a public address")
        self.assertEqual((meta.calls, Template.objects.count()), ([], 0))

    def test_the_refusal_of_meta_is_shown(self):
        self.meta({("post", "/message_templates"): (400, {"error": {
            "message": "Invalid parameter", "code": 100, "error_subcode": 2388024,
            "error_user_msg": "There is already English content for this template.",
        }})})
        response = self.submit(self.create_url(), [BODY])
        self.assertRefused(response, "There is already English content for this template.")
        self.assertContains(response, "Hi {{1}}")  # the text is not lost
        self.assertFalse(Template.objects.exists())

    def test_no_answer_of_meta(self):
        self.meta({})
        with mock.patch("separator.waba.utils.requests.post", side_effect=requests.ReadTimeout("token=secret")):
            response = self.submit(self.create_url(), [BODY])
        self.assertRefused(response, "Meta did not confirm the request. Check the template in WhatsApp Manager before "
                                     "sending it again.")
        self.assertNotContains(response, "token=secret")

    def test_invalid_fields(self):
        meta = self.meta(self.CREATED)
        for components in ("text", 5, {"type": "BODY"}, [5], [{"text": "no type"}], [{"type": "CAROUSEL", "cards": [1]}]):
            with self.subTest(components):
                self.assertRefused(self.submit(self.create_url(), components), "Provide a list of template components with a type for "
                                   "each component.")
        for fields in ({"name": "Hello"}, {"language": "xx"}, {"category": "OTHER"}, {"components": "{"}):
            with self.subTest(fields):
                self.assertEqual(self.client.post(self.create_url(), {
                    "name": "hello", "language": "en", "category": "UTILITY", "components": json.dumps([BODY]), **fields,
                }).status_code, 200)
        self.assertEqual(meta.calls, [])

    def test_an_account_without_an_app(self):
        Waba.objects.update(app=None)
        self.assertRefused(self.submit(self.create_url(), [BODY]), "No Meta app is connected to this account.")


class EditTemplateTests(TemplateEditorCase):
    def answers(self, components, **fields):
        row = {"id": "T1", "name": "hello", "language": "en", "category": "UTILITY", "status": "PENDING",
               "components": components, **fields}
        return {("post", "/T1"): (200, {"success": True}), ("get", "/T1"): (200, row), **self.UPLOAD}

    def test_all_components_are_replaced_and_the_status_is_read_back(self):
        self.template(default=True, availableInB24=False)
        new = [{"type": "BODY", "text": "New"}]
        meta = self.meta(self.answers(new))
        # The name, the language and the category of an approved template do not change, whatever the browser sends.
        self.assertSubmitted(self.submit(self.edit_url(), new, name="other", language="ru", category="MARKETING"))
        self.assertEqual(meta.sent("post", "/T1")[0]["json"], {"components": new})
        template = Template.objects.get()
        self.assertEqual((template.name, template.lang, template.category, template.status, template.components),
                         ("hello", "en", "UTILITY", "PENDING", new))
        self.assertEqual((template.default, template.availableInB24), (True, False))

    def test_a_rejected_template_may_change_the_category(self):
        self.template(status="REJECTED")
        meta = self.meta(self.answers([BODY]))
        self.submit(self.edit_url(), [BODY], category="MARKETING")
        self.assertEqual(meta.sent("post", "/T1")[0]["json"], {"components": [BODY], "category": "MARKETING"})

    def test_the_current_sample_stays(self):
        """Meta shows the sample by a temporary link: a fresh one is taken, and the file is uploaded again."""
        self.template(components=[image("https://scontent.whatsapp.net/old"), BODY])
        meta = self.meta(self.answers([image(SAMPLE_LINK), BODY]))
        link = self.link()
        for header in (image("https://scontent.whatsapp.net/old"), image()):
            with self.subTest(header):
                Template.objects.update(status="APPROVED", components=[image("https://scontent.whatsapp.net/old"), BODY])
                meta.calls.clear()
                link.reset_mock()
                self.assertSubmitted(self.submit(self.edit_url(), [header, BODY]))
                link.assert_called_once_with(SAMPLE_LINK, public_only=True)
                self.assertEqual(meta.sent("post", "/T1")[0]["json"]["components"], [image("4::NEW"), BODY])

    def test_another_format_needs_a_sample(self):
        self.template(components=[image(SAMPLE_LINK), BODY])
        meta = self.meta(self.answers([image(SAMPLE_LINK), BODY]))
        response = self.submit(self.edit_url(), [{"type": "HEADER", "format": "VIDEO"}, BODY])
        self.assertRefused(response, "Add a sample file for the media header.")
        self.assertEqual(meta.sent("post", "/T1"), [])

    def test_the_form_opens_with_the_current_version_of_meta(self):
        self.template()
        new = {"type": "BODY", "text": "Changed in WhatsApp Manager"}
        self.meta(self.answers([new], status="APPROVED"))
        page = self.client.get(self.edit_url())
        self.assertEqual(json.loads(page.context["form"]["components"].value()), [new])
        self.assertContains(page, "waba-template-editor.js")
        self.meta({("get", "/T1"): (400, {"error": {"message": "<b>No access</b>", "code": 200}})})
        page = self.client.get(self.edit_url())
        self.assertContains(page, "&lt;b&gt;No access&lt;/b&gt;")
        self.assertEqual(json.loads(page.context["form"]["components"].value()), [new])

    def test_the_type_of_variables_stays(self):
        message = "The type of variables of an existing template cannot be changed."
        meta = self.meta(self.answers([BODY]))
        self.template(components=[{"type": "BODY", "text": "Hi {{1}}!"}])
        self.assertRefused(self.submit(self.edit_url(), [{"type": "BODY", "text": "Hi {{name}}!"}]), message)
        self.assertEqual(meta.sent("post", "/T1"), [])
        self.assertSubmitted(self.submit(self.edit_url(), [{"type": "BODY", "text": "Hi {{1}}, {{2}}!"}]))

    def test_a_template_in_review_is_not_edited(self):
        self.template(status="PENDING")
        meta = self.meta(self.answers([BODY]))
        self.assertRefused(self.submit(self.edit_url(), [BODY]), "Only approved, rejected or paused templates can be edited.")
        self.assertEqual(meta.calls, [])

    def test_an_accepted_edit_is_kept_when_the_status_cannot_be_read(self):
        self.template()
        self.meta({("post", "/T1"): (200, {"success": True})})
        new = [{"type": "BODY", "text": "New"}]
        self.assertSubmitted(self.submit(self.edit_url(), new))
        template = Template.objects.get()
        self.assertEqual((template.status, template.components), ("PENDING", new))


class DeleteTemplateTests(TemplateEditorCase):
    def test_only_this_language_is_deleted(self):
        self.template()
        self.template("T2", lang="ru")
        meta = self.meta({("delete", "/WABA1/message_templates"): (200, {"success": True})})
        waba_tasks.delete_template("T1", self.user.id)
        (request,) = meta.sent("delete", "/message_templates")
        self.assertEqual(request["params"], {"hsm_id": "T1", "name": "hello"})
        self.assertEqual(list(Template.objects.values_list("id", flat=True)), ["T2"])

    def test_a_refusal_keeps_the_template(self):
        self.template()
        self.meta({("delete", "/message_templates"): (400, {"error": {"message": "Disabled template", "code": 100}})})
        with self.assertRaisesMessage(Exception, "Disabled template"):
            waba_tasks.delete_template("T1", self.user.id)
        self.assertTrue(Template.objects.exists())


class TemplatePagesTests(TemplateEditorCase):
    def test_links_to_the_editor(self):
        self.template()
        self.template("T2", name="waits", status="PENDING")
        page = self.client.get(f"{reverse('phone-details', args=['PID1'])}?tab=templates")
        self.assertContains(page, self.create_url())
        self.assertContains(page, self.edit_url())
        self.assertNotContains(page, self.edit_url("T2"))
        self.assertContains(self.client.get(reverse("broadcast-page")), f'data-create-url="{self.create_url()}"')

    def test_only_approved_templates_are_offered_for_a_broadcast(self):
        self.template()
        self.template("T2", name="waits", status="PENDING")
        self.assertNotContains(self.client.get(reverse("broadcast-page")), "waits")
        with mock.patch.object(waba_tasks.send_message, "delay") as delay:
            response = self.client.post(reverse("broadcast-page"), {
                "action": "send_message", "phone_id": self.phone.id, "template": "T2", "recipient_phone": "77010000001",
            })
        delay.assert_not_called()
        self.assertEqual([message.level_tag for message in get_messages(response.wsgi_request)], ["error"])

    def test_another_user_gets_nothing(self):
        self.template()
        other = User.objects.create(email="other@example.com")
        meta = self.meta({})
        self.client.force_login(other)
        for url in (self.create_url(), self.edit_url()):
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.submit(url, [BODY]).status_code, 404)
        # The number is theirs, the account with the templates is not.
        Phone.objects.update(owner=other)
        self.assertEqual(self.submit(self.create_url(), [BODY]).status_code, 404)
        self.assertEqual(meta.calls, [])

    def test_a_template_of_another_account(self):
        self.template("T3", waba=Waba.objects.create(waba_id="WABA2", access_token="t", owner=self.user))
        self.assertEqual(self.client.get(self.edit_url("T3")).status_code, 404)
