import json
import logging
from urllib.parse import parse_qs

import redis
from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.core import signing

from . import softphone

logger = logging.getLogger(__name__)

# The operator no longer exists or lost access: the page stops reconnecting. An operator without numbers stays
# connected (the page says so) until a number is routed to it.
CLOSE_NO_ACCESS = 4403


class SoftphoneConsumer(AsyncWebsocketConsumer):
    """One open softphone page: rings on incoming calls of its numbers, answers, dials and hangs up."""

    async def connect(self):
        ticket = (parse_qs(self.scope["query_string"].decode()).get("ticket") or [""])[0]
        try:
            key = softphone.read_ws_ticket(ticket)
        except (signing.BadSignature, KeyError, TypeError):
            await self.close()
            return
        self.operator = await database_sync_to_async(softphone.resolve)(key)
        if not self.operator:
            await self.close(code=CLOSE_NO_ACCESS)
            return
        self.groups_joined = [softphone.operator_group(self.operator.key)] + [
            softphone.phone_group(phone_id) for phone_id in sorted(self.operator.phone_ids)
        ]
        await self.join()
        await self.accept()
        lines = await database_sync_to_async(softphone.lines)(self.operator)
        await self.send(text_data=json.dumps({"type": "lines", "lines": lines}))
        for event in await database_sync_to_async(softphone.ringing_calls)(self.operator):
            await self.send(text_data=json.dumps(event))

    async def join(self):
        # A Redis failure must not drop the socket: the next ping joins again.
        try:
            for group in self.groups_joined:
                await self.channel_layer.group_add(group, self.channel_name)
            await softphone.touch_online(self.operator.key)
        except redis.ConnectionError as exc:
            logger.warning("softphone join failed for %s: %s", self.operator.key, exc)

    async def disconnect(self, close_code):
        for group in getattr(self, "groups_joined", []):
            await self.channel_layer.group_discard(group, self.channel_name)
        if getattr(self, "operator", None):
            await database_sync_to_async(softphone.watch_answered)(self.operator.key)

    async def receive(self, text_data=None, bytes_data=None):
        try:
            data = json.loads(text_data or "")
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        call_id = str(data.get("call_id") or "")
        if kind == "ping":
            # The operator's numbers changed: close, and the page reconnects with the new ones. Access lost
            # (integration removed): the page stops.
            operator = await database_sync_to_async(softphone.resolve)(self.operator.key)
            if not operator:
                await self.close(code=CLOSE_NO_ACCESS)
                return
            if operator.phone_ids != self.operator.phone_ids:
                await self.close()
                return
            # Re-join on every heartbeat: group membership can be lost while the socket stays open.
            await self.join()
            if call_id:
                await softphone.touch_call(call_id)
            await self.send(text_data=json.dumps({"type": "pong"}))
        elif kind == "dial_claim":
            # A CRM asked this operator to call a number: only the first open softphone calls.
            request_id = str(data.get("id") or "")
            to = "".join(ch for ch in str(data.get("to") or "") if ch.isdigit())[:20]
            if to and await softphone.claim_dial(request_id):
                await self.send(text_data=json.dumps({"type": "dial_start", "id": request_id, "to": to}))
        elif kind == "answer" and call_id and data.get("sdp"):
            result = await database_sync_to_async(softphone.answer)(self.operator, call_id, str(data["sdp"]))
            if result.get("type") == "accepted":
                await softphone.touch_call(call_id)
            await self.send(text_data=json.dumps(result))
        elif kind == "dial" and data.get("to") and data.get("sdp"):
            result = await database_sync_to_async(softphone.dial)(
                self.operator, str(data["to"])[:32], str(data["sdp"]), data.get("line"),
            )
            if result.get("type") == "dialing":
                await softphone.touch_call(result["call_id"])
            await self.send(text_data=json.dumps(result))
        elif kind == "client_error" and call_id:
            await database_sync_to_async(softphone.client_error)(
                self.operator, call_id, str(data.get("stage", ""))[:20], str(data.get("error", ""))[:200],
            )
        elif kind == "hangup" and call_id:
            result = await database_sync_to_async(softphone.hangup)(self.operator, call_id)
            await self.send(text_data=json.dumps(result))

    async def call_event(self, event):
        await self.send(text_data=json.dumps(event["message"]))
