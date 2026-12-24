"""webhook-buffer: the WSGI app that stores webhooks and the worker that forwards them.

Plain unittest without Django: CI runs these tests in a venv built only from
requirements/webhook-buffer.lock, as node.sh build does, and `manage.py test` runs them too.
They need Redis: WEBHOOK_BUFFER_TEST_REDIS_URL, default redis://127.0.0.1:6379/0; every test
uses its own streams and deletes them.
"""

import base64
import io
import json
import os
import shutil
import socketserver
import tempfile
import threading
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from wsgiref.util import setup_testing_defaults

import redis

from separator.webhook_buffer import config, worker, wsgi

REDIS_URL = os.environ.get("WEBHOOK_BUFFER_TEST_REDIS_URL", "redis://127.0.0.1:6379/0")


class Recorder(BaseHTTPRequestHandler):
    """Records every request on the server and answers with server.status."""

    def handle_any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.requests.append(
            {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
        )
        self.send_response(self.server.status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET = do_PUT = handle_any

    def log_message(self, *args):
        pass


class UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True


def serve(server):
    server.requests, server.status = [], 200
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class BufferTestCase(unittest.TestCase):
    def setUp(self):
        self.redis = redis.Redis.from_url(REDIS_URL, decode_responses=True, socket_connect_timeout=2)
        self.redis.ping()
        prefix = f"test:webhook-buffer:{uuid.uuid4().hex}"
        self.stream, self.dead = f"{prefix}:incoming", f"{prefix}:dead"
        self.addCleanup(self.redis.delete, self.stream, self.dead)
        self.addCleanup(self.redis.close)
        for name, value in {
            "STREAM": self.stream,
            "DEAD_STREAM": self.dead,
            "FORWARD_GROUP": "test-forwarders",
            "FORWARD_CONSUMER": "test-worker",
            "FORWARD_BLOCK_MS": 100,
            "FORWARD_PENDING_IDLE_MS": 60000,
            "FORWARD_MAX_RETRIES": 3,
            "FORWARD_TIMEOUT": 5.0,
            "FORWARD_UNIX_SOCKET": "",
        }.items():
            patcher = mock.patch.object(config, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for module in (wsgi, worker):
            patcher = mock.patch.object(module, "redis_client", self.redis)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(worker.logger, "disabled", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(worker.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def http_server(self):
        server = serve(ThreadingHTTPServer(("127.0.0.1", 0), Recorder))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patcher = mock.patch.object(config, "FORWARD_URL", f"http://127.0.0.1:{server.server_address[1]}")
        patcher.start()
        self.addCleanup(patcher.stop)
        return server

    def unix_server(self):
        directory = tempfile.mkdtemp(prefix="wb-")
        self.addCleanup(shutil.rmtree, directory, True)
        path = os.path.join(directory, "app.sock")
        server = serve(UnixHTTPServer(path, Recorder))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patcher = mock.patch.object(config, "FORWARD_UNIX_SOCKET", path)
        patcher.start()
        self.addCleanup(patcher.stop)
        return server

    def post(self, path="/api/waba/", query="app_id=1&x=a%20b", body=b'{"entry": [1]}', method="POST"):
        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": "application/json",
            "CONTENT_LENGTH": str(len(body)),
            "HTTP_X_HUB_SIGNATURE_256": "sha256=abc",
            "wsgi.input": io.BytesIO(body),
        }
        setup_testing_defaults(environ)
        result = {}

        def start_response(status, headers):
            result["status"] = status

        result["body"] = b"".join(wsgi.application(environ, start_response))
        return result

    def entries(self, stream=None):
        return self.redis.xrange(stream or self.stream)

    def read_one(self):
        worker.ensure_group()
        messages = worker.read_new_messages()
        self.assertEqual(len(messages), 1)
        (_, entries), = messages
        self.assertEqual(len(entries), 1)
        return entries[0]


class WsgiTests(BufferTestCase):
    def test_accepts_a_webhook_into_the_stream(self):
        result = self.post()
        self.assertEqual(result["status"], "202 Accepted")
        (_, data), = self.entries()
        self.assertEqual(data["method"], "POST")
        self.assertEqual(data["path"], "/api/waba/")
        self.assertEqual(data["query"], "app_id=1&x=a%20b")
        self.assertEqual(json.loads(data["query_params"]), [["app_id", "1"], ["x", "a b"]])
        self.assertEqual(base64.b64decode(data["body"]), b'{"entry": [1]}')
        self.assertEqual(data["retry_count"], "0")
        headers = json.loads(data["headers"])
        self.assertEqual(headers["X-Hub-Signature-256"], "sha256=abc")
        self.assertEqual(headers["Content-Type"], "application/json")

    def test_every_default_path_is_accepted(self):
        for path in sorted(config.PATHS):
            with self.subTest(path=path):
                self.assertEqual(self.post(path=path)["status"], "202 Accepted")
        self.assertEqual(len(self.entries()), len(config.PATHS))

    def test_other_methods_and_paths_are_not_stored(self):
        self.assertEqual(self.post(method="GET")["status"], "404 Not Found")
        self.assertEqual(self.post(path="/admin/")["status"], "404 Not Found")
        self.assertEqual(self.post(path="/api/waba")["status"], "404 Not Found")
        self.assertEqual(self.entries(), [])

    def test_redis_down_answers_503(self):
        down = redis.Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5)
        self.addCleanup(down.close)
        with mock.patch.object(wsgi, "redis_client", down):
            self.assertEqual(self.post()["status"], "503 Service Unavailable")


class ForwardTests(BufferTestCase):
    def assert_forwarded(self, server):
        self.post()
        message_id, data = self.read_one()
        worker.process_entry(message_id, data)
        (request,) = server.requests
        self.assertEqual(request["method"], "POST")
        self.assertEqual(request["path"], "/api/waba/?app_id=1&x=a%20b")
        self.assertEqual(request["body"], b'{"entry": [1]}')
        self.assertEqual(request["headers"]["X-Webhook-Buffered"], "1")
        self.assertEqual(request["headers"]["X-Hub-Signature-256"], "sha256=abc")
        self.assertEqual(request["headers"]["Content-Length"], str(len(b'{"entry": [1]}')))
        self.assertEqual(self.entries(), [], "a forwarded webhook is removed from the stream")
        self.assertEqual(self.redis.xpending(self.stream, config.FORWARD_GROUP)["pending"], 0)

    def test_forwards_over_http(self):
        self.assert_forwarded(self.http_server())

    def test_forwards_over_a_unix_socket(self):
        # Production forwards to gunicorn over its unix socket (WEBHOOK_FORWARD_UNIX_SOCKET).
        self.assert_forwarded(self.unix_server())

    def test_a_failed_forward_is_requeued(self):
        server = self.unix_server()
        server.status = 500
        self.post()
        message_id, data = self.read_one()
        worker.process_entry(message_id, data)
        (new_id, requeued), = self.entries()
        self.assertNotEqual(new_id, message_id)
        self.assertEqual(requeued["retry_count"], "1")
        self.assertEqual(requeued["body"], data["body"])
        self.sleep.assert_called_once_with(config.FORWARD_RETRY_DELAY)
        self.assertEqual(self.entries(self.dead), [])

    def test_the_last_retry_moves_the_webhook_to_the_dead_stream(self):
        server = self.unix_server()
        server.status = 503
        self.post()
        message_id, data = self.read_one()
        data["retry_count"] = str(config.FORWARD_MAX_RETRIES)
        worker.process_entry(message_id, data)
        self.assertEqual(self.entries(), [])
        (_, dead), = self.entries(self.dead)
        self.assertEqual(dead["retry_count"], str(config.FORWARD_MAX_RETRIES))
        self.assertIn("failed_at", dead)

    def test_an_unreachable_socket_is_a_failed_forward(self):
        with mock.patch.object(config, "FORWARD_UNIX_SOCKET", "/nonexistent/app.sock"):
            self.post()
            message_id, data = self.read_one()
            worker.process_entry(message_id, data)
        (_, requeued), = self.entries()
        self.assertEqual(requeued["retry_count"], "1")

    def test_ensure_group_is_idempotent(self):
        worker.ensure_group()
        worker.ensure_group()
        self.assertEqual(self.redis.xinfo_groups(self.stream)[0]["name"], config.FORWARD_GROUP)


class EndToEndTests(BufferTestCase):
    def test_a_stored_webhook_reaches_the_app_and_leaves_the_stream(self):
        server = self.unix_server()
        self.assertEqual(self.post(path="/api/bitrix/", query="", body=b"event=ONCRMLEADADD")["status"], "202 Accepted")
        worker.ensure_group()
        for _, entries in worker.read_new_messages():
            for message_id, data in entries:
                worker.process_entry(message_id, data)
        (request,) = server.requests
        self.assertEqual((request["path"], request["body"]), ("/api/bitrix/", b"event=ONCRMLEADADD"))
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.entries(self.dead), [])


if __name__ == "__main__":
    unittest.main()
