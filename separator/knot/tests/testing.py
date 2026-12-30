"""Routing test kit: a ready CRM + channels world and fake external services.

All outgoing HTTP (Meta Graph, Bitrix REST, Evolution, OLX, file hosts) goes to FakeHttp,
which answers like the real services and records every request. Celery runs eagerly.

    class MyTests(RoutingTestCase):
        def test_x(self):
            self.waba_message(text("hi"))
            self.assertEqual(self.http.crm_messages()[0]["message"]["text"], "hi")
"""

import base64
import json
import uuid
from unittest import mock
from urllib.parse import urlsplit

import requests
from django.contrib.sites.models import Site
from django.test import TestCase

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 2000
PDF = b"%PDF-1.4\n" + b"0" * 2000
CLIENT = "77011112233"
CLIENT_BSUID = "KZ.13491208655302741918"
WABA_PHONE_ID = "PID1"
SESSION_UUID = "33333333-3333-3333-3333-333333333333"
FILE_HOST = "https://files.example.com"
B24_DOMAIN = "test.bitrix24.kz"


class FakeHttp:
    """Answers external services and records requests as dicts: method, url, json, data, params, files."""

    def __init__(self):
        self.calls = []
        # imopenlines.dialog.get answer for chat placements: "connector|line|client|session"
        self.dialog_entity = "conn_waba|1|77011112233|1"
        self.olx_messages = [
            {"id": 101, "uuid": "msg-101", "thread_id": 55, "thread_uuid": "thread-55", "type": "received",
             "text": "olx question", "is_read": False, "created_at": "2026-11-30 10:00:00", "attachments": []},
            {"id": 102, "uuid": "msg-102", "thread_id": 55, "thread_uuid": "thread-55", "type": "sent",
             "text": "olx answer", "is_read": True, "created_at": "2026-11-30 10:01:00", "attachments": []},
        ]
        self.olx_threads = [{"id": 55, "uuid": "thread-55", "advert_id": 7, "interlocutor_id": 9, "total_count": 2,
                             "unread_count": 1, "created_at": "2026-11-30 10:00:00", "is_favourite": False}]

    # ---- recorded traffic --------------------------------------------------
    def to(self, fragment, method=None):
        return [c for c in self.calls if fragment in c["url"] and (not method or c["method"] == method)]

    def bitrix(self, rest_method):
        return [c.get("json") or {} for c in self.to(f"/rest/{rest_method}")]

    def crm_messages(self):
        """Messages delivered to Bitrix open lines (imconnector.send.messages)."""
        return [m for payload in self.bitrix("imconnector.send.messages") for m in payload.get("MESSAGES", [])]

    def whatsapp_messages(self):
        """Payloads sent to Meta /messages and /marketing_messages."""
        return [c["json"] for c in self.calls if c["method"] == "POST" and "graph.facebook.com" in c["url"]
                and c["url"].endswith(("/messages", "/marketing_messages"))]

    def media_uploads(self):
        return [c for c in self.calls if c["method"] == "POST" and c["url"].endswith("/media")]

    # ---- fake services -----------------------------------------------------
    @staticmethod
    def response(url, payload=None, *, status=200, content=None, content_type="application/json"):
        resp = requests.models.Response()
        resp.status_code = status
        resp.url = url
        resp._content = content if content is not None else json.dumps(payload if payload is not None else {}).encode()
        resp._content_consumed = True
        resp.encoding = "utf-8"
        resp.headers["Content-Type"] = content_type
        resp.headers["Content-Length"] = str(len(resp._content))
        return resp

    def request(self, session, method, url, params=None, data=None, headers=None, files=None, json=None, **kwargs):
        method = method.upper()
        call = {"method": method, "url": url, "headers": dict(headers or {})}
        if params:
            call["params"] = params
        if json is not None:
            call["json"] = json
        if data is not None and isinstance(data, (dict, str)):
            call["data"] = data
        if files:
            call["files"] = files
        self.calls.append(call)
        return self.answer(method, url, json, params or {})

    def answer(self, method, url, payload, params=None):
        if url.startswith(FILE_HOST) or "/download/" in url or "lookaside" in url:
            if url.endswith(".pdf"):
                return self.response(url, content=PDF, content_type="application/pdf")
            return self.response(url, content=JPEG, content_type="image/jpeg")
        if "graph.facebook.com" in url or "api.facebook.com" in url:
            if url.endswith(("/messages", "/marketing_messages")):
                return self.response(url, {"messaging_product": "whatsapp", "messages": [{"id": "wamid.OUT"}]})
            if url.endswith("/media"):
                return self.response(url, {"id": "MEDIA_UP"})
            if url.endswith(("/block_users", "/thread_control")):
                return self.response(url, {"success": True})
            return self.response(url, {"url": "https://lookaside.fbsbx.com/media", "mime_type": "image/jpeg"})
        if "/v1/audio/transcriptions" in url:
            return self.response(url, {"text": "voice transcript", "usage": {"total_tokens": 12}})
        if url.endswith("/rest/profile"):
            return self.response(url, {"result": {"ID": "1", "ADMIN": True}})
        if "/rest/" in url:
            if url.endswith("imopenlines.dialog.get"):
                dialog_id = (payload or {}).get("DIALOG_ID")
                return self.response(url, {"result": {"entity_type": "LINES", "dialog_id": dialog_id,
                                                      "entity_id": self.dialog_entity}})
            if url.endswith("imconnector.send.messages"):
                return self.response(url, {"result": {"SUCCESS": True, "DATA": {"RESULT": [
                    {"SUCCESS": True, "session": {"CHAT_ID": 1}}]}}})
            return self.response(url, {"result": True})
        if "evolution.example" in url:
            if "getBase64FromMediaMessage" in url:
                return self.response(url, {"base64": base64.b64encode(JPEG).decode(), "fileName": "photo.jpg",
                                           "mimetype": "image/jpeg"}, status=201)
            if "fetchProfilePictureUrl" in url:
                return self.response(url, {"profilePictureUrl": None})
            return self.response(url, {"key": {"id": "EVO_OUT", "remoteJid": f"{CLIENT}@s.whatsapp.net"}}, status=201)
        if "olx.kz" in url:
            # Shapes follow test/partner_api.yaml (OLX Partner API).
            if "/attachments/" in url:
                return self.response(url, content=JPEG, content_type="application/octet-stream")
            if "/messages" in url and method == "POST":
                return self.response(url, {"data": {"id": 501, "uuid": "msg-501", "thread_id": 55,
                                                    "thread_uuid": "thread-55", "type": "sent"}})
            if "/messages" in url:
                return self.response(url, {"data": self.olx_messages})
            if "/threads" in url:
                offset = int((params or {}).get("offset", 0))
                limit = int((params or {}).get("limit", 10))
                return self.response(url, {"data": self.olx_threads[offset:offset + limit]})
            return self.response(url, {"data": {"id": 9, "name": "Buyer", "url": "https://olx.kz/ad/7", "title": "Ad"}})
        return self.response(url, {})


class RoutingTestCase(TestCase):
    """Bitrix portal with one open line per channel: WABA phone, WhatsApp Web session, OLX account."""

    def setUp(self):
        from config.celery_app import app as celery_app

        self._celery = (celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates)
        celery_app.conf.task_always_eager = True
        celery_app.conf.task_eager_propagates = True
        self.addCleanup(self._restore_celery, celery_app)

        self.http = FakeHttp()
        patches = [
            mock.patch("requests.sessions.Session.request", lambda s, *a, **k: self.http.request(s, *a, **k)),
            mock.patch("separator.waba.utils.validate_media_url", lambda url, public_only=False: None),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.build_world()

    def _restore_celery(self, celery_app):
        celery_app.conf.task_always_eager, celery_app.conf.task_eager_propagates = self._celery

    def build_world(self):
        from separator.bitrix.models import App, AppInstance, Bitrix, Connector, Credential, Line
        from separator.bitrix.models import User as B24User
        from separator.olx.models import OlxApp, OlxUser
        from separator.users.models import User
        from separator.waba.models import App as MetaApp, Phone, Waba
        from separator.waweb.models import Server, Session

        site, _ = Site.objects.update_or_create(id=1, defaults={"domain": "separator.test", "name": "separator"})
        self.user = User.objects.create(email="owner@example.com")
        self.portal = Bitrix.objects.create(domain=B24_DOMAIN, member_id="member1")
        b24_user = B24User.objects.create(owner=self.user, bitrix=self.portal, admin=True, active=True, user_id=1)
        self.connectors = {s: Connector.objects.create(code=f"conn_{s}", service=s) for s in ("waba", "waweb", "olx")}
        app = App.objects.create(name="b24", client_id="b24", client_secret="secret", site=site)
        app.connectors.set(self.connectors.values())
        self.app_instance = AppInstance.objects.create(
            app=app, portal=self.portal, auth_status="L", application_token="app-token", fileAsUrl=True,
        )
        Credential.objects.create(app_instance=self.app_instance, user=b24_user, access_token="at", refresh_token="rt")
        self.lines = {
            service: Line.objects.create(line_id=str(i), portal=self.portal, connector=self.connectors[service],
                                         name=f"line {service}")
            for i, service in enumerate(("waba", "waweb", "olx"), 1)
        }

        meta_app = MetaApp.objects.create(client_id="meta-app", client_secret="meta-secret", access_token="meta",
                                          skip_type="")
        self.waba = Waba.objects.create(waba_id="WABA1", access_token="waba-token", app=meta_app, owner=self.user)
        self.phone = Phone.objects.create(phone_id=WABA_PHONE_ID, phone="+77000000001", waba=self.waba,
                                          owner=self.user, file_proxy=False)
        server = Server.objects.create(url="http://evolution.example", api_key="evo-key")
        self.session = Session.objects.create(session=SESSION_UUID, server=server, phone="77000000002",
                                              status="open", owner=self.user)
        olx_app = OlxApp(name="olx", owner=self.user, client_domain="olx.kz", client_id="c", client_secret="s")
        olx_app.save()
        self.olx = OlxUser.objects.create(olx_id="OLX1", olxapp=olx_app, owner=self.user, access_token="olx",
                                          name="Shop")
        for channel, service in ((self.phone, "waba"), (self.session, "waweb"), (self.olx, "olx")):
            channel.knot.attach_line(self.lines[service])
        # A thread stored before OLX thread UUIDs: its CRM chat is "55-OLX1-9".
        from separator.olx.models import OlxThread

        self.olx_thread = OlxThread.objects.create(olx_user=self.olx, thread_id=55)

    # ---- driving the system ------------------------------------------------
    def run_tasks(self, fn):
        with self.captureOnCommitCallbacks(execute=True):
            return fn()

    def waba_event(self, value, field="messages"):
        """Meta webhook for the WABA phone."""
        from separator.waba.utils import event_processing

        value = {"messaging_product": "whatsapp",
                 "metadata": {"phone_number_id": WABA_PHONE_ID, "display_phone_number": "77000000001"}, **value}
        body = {"object": "whatsapp_business_account",
                "entry": [{"id": self.waba.waba_id, "changes": [{"field": field, "value": value}]}]}
        return self.run_tasks(lambda: event_processing.run(
            raw_body=json.dumps(body), signature=None, app_id="meta-app", host="separator.test"))

    def waba_message(self, message, field="messages", phone_hidden=False):
        """Incoming message as Meta sends it; phone_hidden=True: user with a username, only BSUID is known."""
        message = {"from": CLIENT, "from_user_id": CLIENT_BSUID, "id": f"wamid.IN{uuid.uuid4().hex[:8]}",
                   "timestamp": "1700000000", **message}
        contact = {"profile": {"name": "Client"}, "wa_id": CLIENT, "user_id": CLIENT_BSUID}
        if phone_hidden:
            message.pop("from")
            contact.pop("wa_id")
            contact["profile"]["username"] = "client_username"
        return self.waba_event({"contacts": [contact], "messages": [message]}, field)

    def waba_status(self, status, phone_hidden=False, **extra):
        item = {"id": "wamid.OUT", "status": status, "timestamp": "1700000000", "recipient_id": CLIENT,
                "recipient_user_id": CLIENT_BSUID, **extra}
        if phone_hidden:
            item.pop("recipient_id")
        return self.waba_event({"statuses": [item]})

    def crm_message(self, service, text="", files=(), chat=None):
        """Operator message from the Bitrix open line of the channel."""
        from separator.bitrix.utils import event_processor

        data = {
            "event": "ONIMCONNECTORMESSAGEADD",
            "auth[application_token]": "app-token", "auth[user_id]": "5", "auth[domain]": B24_DOMAIN,
            "data[CONNECTOR]": self.connectors[service].code, "data[LINE]": self.lines[service].line_id,
            "data[MESSAGES][0][im][message_id]": "77", "data[MESSAGES][0][im][chat_id]": "88",
            "data[MESSAGES][0][chat][id]": chat or {"waba": CLIENT, "waweb": f"{CLIENT}@s.whatsapp.net",
                                                    "olx": "55-OLX1-9"}[service],
            "data[MESSAGES][0][message][text]": text,
        }
        for i, file in enumerate(files):
            for key, value in file.items():
                data[f"data[MESSAGES][0][message][files][{i}][{key}]"] = value
        return self.run_tasks(lambda: event_processor.run(data))

    def crm_sms(self, body, service="waba", sender="77000000001"):
        from separator.bitrix.utils import sms_processor

        return self.run_tasks(lambda: sms_processor.run({
            "auth[application_token]": "app-token", "auth[user_id]": "5", "message_id": "sms-1",
            "code": f"separator.test_{sender}", "message_to": CLIENT, "message_body": body}, service))

    def waweb_message(self, message_type, message, from_me=False, remote=f"{CLIENT}@s.whatsapp.net", **key):
        from separator.waweb.tasks import event_processor

        return self.run_tasks(lambda: event_processor.run({
            "instance": SESSION_UUID, "event": "messages.upsert", "sender": "77000000002@s.whatsapp.net",
            "data": {"key": {"id": f"EV{uuid.uuid4().hex[:10]}", "fromMe": from_me, "remoteJid": remote, **key},
                     "pushName": "Client", "messageType": message_type, "message": message}}))

    def olx_poll(self):
        from separator.olx.tasks import get_threads

        return self.run_tasks(lambda: get_threads.run(self.olx.olx_id))

    def expire(self, channel):
        from django.utils import timezone

        knot = type(channel).objects.get(pk=channel.pk).knot
        knot.date_end = timezone.now() - timezone.timedelta(days=1)
        knot.save()


# ---- payload builders --------------------------------------------------------
def relative(url):
    """Path and query of a link given to a CRM, for the test client."""
    parts = urlsplit(url)
    return f"{parts.path}?{parts.query}"


def text(body):
    return {"type": "text", "text": {"body": body}}


def media(kind, mime, **extra):
    return {"type": kind, kind: {"id": f"MEDIA_{kind}", "url": "https://lookaside.fbsbx.com/media", "mime_type": mime,
                                 **extra}}


def crm_file(name, kind="image", mime="image/jpeg"):
    link = f"https://{B24_DOMAIN}/download/{name}"
    return {"name": name, "link": link, "downloadLink": link, "type": kind, "mime": mime, "size": "2004",
            "sizef": "2 KB"}
