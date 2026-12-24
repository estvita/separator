"""Stand-in for the Meta Graph API on the dev server: counts the WhatsApp messages each recipient would get.

Point one Celery worker at it with FACEBOOK_API_URL and send a broadcast: every POST to
/{version}/{phone_id}/messages or /marketing_messages is answered with a fresh wamid and recorded.
The report shows recipients that got more than one message. Other requests get an empty JSON object.

    python scripts/meta_stub.py --port 9999 --log /tmp/meta_stub.jsonl
    # stop the dev worker that consumes waba_bulk, then:
    FACEBOOK_API_URL=http://127.0.0.1:9999 celery -A config.celery_app worker -Q waba_bulk -c 3 -l INFO
    curl -s 127.0.0.1:9999/_stub/report

Failures, set while the stub runs (POST /_stub/config with a JSON body; GET /_stub/config shows them):
    {"delay": 65, "delay_count": 1}  the next N sends are answered after `delay` seconds: Meta accepted the
                                     message, the worker times out after 60 s and retries
    {"status": 500, "status_count": 3}  the next N sends fail with this HTTP status, the message is not accepted
POST /_stub/reset clears the record and the failures.

Run against the dev server only: the stub accepts any token and sends nothing anywhere.
"""

import argparse
import itertools
import json
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SEND_SUFFIXES = ("/messages", "/marketing_messages")


class State:
    def __init__(self, log_path):
        self.lock = threading.Lock()
        self.log_path = log_path
        self.ids = itertools.count(1)
        self.reset()

    def reset(self):
        with self.lock:
            self.sends = []
            self.config = {"delay": 0, "delay_count": 0, "status": 0, "status_count": 0}

    def take(self, key):
        """The value of a failure for this send, if any sends are left for it."""
        with self.lock:
            if self.config[f"{key}_count"] > 0:
                self.config[f"{key}_count"] -= 1
                return self.config[key]
        return 0

    def record(self, item):
        with self.lock:
            self.sends.append(item)
            if self.log_path:
                with open(self.log_path, "a", encoding="utf-8") as log:
                    log.write(json.dumps(item, ensure_ascii=False) + "\n")

    def report(self):
        with self.lock:
            accepted = [item for item in self.sends if item["accepted"]]
            per_recipient = Counter(item["to"] for item in accepted)
            return {
                "requests": len(self.sends),
                "accepted": len(accepted),
                "recipients": len(per_recipient),
                "duplicates": {to: count for to, count in sorted(per_recipient.items()) if count > 1},
                "config": dict(self.config),
            }


class Handler(BaseHTTPRequestHandler):
    state: State

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    def do_GET(self):
        if self.path == "/_stub/report":
            return self.reply(200, self.state.report())
        if self.path == "/_stub/config":
            return self.reply(200, self.state.config)
        return self.reply(200, {})

    def do_DELETE(self):
        return self.reply(200, {"success": True})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        payload = self.body()
        if path == "/_stub/reset":
            self.state.reset()
            return self.reply(200, {"reset": True})
        if path == "/_stub/config":
            with self.state.lock:
                self.state.config.update({key: int(value) for key, value in payload.items()
                                          if key in self.state.config})
            return self.reply(200, self.state.config)
        if not path.endswith(SEND_SUFFIXES):
            return self.reply(200, {})

        status = self.state.take("status")
        delay = 0 if status else self.state.take("delay")
        wamid = None if status else f"wamid.stub.{next(self.state.ids)}"
        self.state.record({
            "time": time.strftime("%H:%M:%S"), "path": path, "to": payload.get("to"),
            "template": (payload.get("template") or {}).get("name"), "accepted": not status,
            "delay": delay, "wamid": wamid,
        })
        if status:
            return self.reply(status, {"error": {"message": "stub failure", "code": 1, "type": "OAuthException"}})
        if delay:
            time.sleep(delay)
        try:
            self.reply(200, {
                "messaging_product": "whatsapp",
                "contacts": [{"input": payload.get("to"), "wa_id": payload.get("to")}],
                "messages": [{"id": wamid}],
            })
        except (BrokenPipeError, ConnectionResetError):
            pass  # the worker gave up waiting: the message still counts as accepted, as at Meta


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=9999)
    parser.add_argument("--log", help="append every send as a JSON line to this file")
    args = parser.parse_args()
    Handler.state = State(args.log)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Meta stub on http://127.0.0.1:{args.port}, report: /_stub/report")
    server.serve_forever()


if __name__ == "__main__":
    main()
