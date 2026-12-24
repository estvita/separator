"""Browser softphone for WhatsApp numbers routed to a CRM (call_dest amo or twenty, Phone.SOFTPHONE_DESTS): the page
/waba/phone/ answers and places calls.

Operators. Anyone who may open the softphone is an operator `<kind>:<id>`. Kind `user` is a separator user and serves
the numbers they own. Other kinds are registered by the modules that bring people in (`register_operators`), e.g. a
CRM: `twenty:<account id>` serves the numbers routed to its Twenty workspace. An operator's numbers are resolved again
on every connection, so a number taken away stops ringing at the next connect.

CRM routes. call_dest names the CRM whose members answer the number; the CRM module registers a CrmRoute that keeps
which of its accounts the number goes to (`register_crm_route`). A number goes to one CRM at a time.

Incoming: Meta's `connect` webhook rings every open softphone of the number; the first operator to answer takes the
call, the others see it taken. Outgoing: the operator sends an SDP offer, Meta's `connect` (BUSINESS_INITIATED) brings
the answer. Signaling is calling.py; media is WebRTC in the browser.

Subscribers (CRMs) learn about calls through the signals `call_ringing` and `call_ended` (sender WebCall, call=...).
`call_ended` is sent once per call, after the recording upload or the fallback countdown.
"""

import logging
import uuid
from datetime import timedelta
from urllib.parse import urlencode

import redis
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.dispatch import Signal
from django.urls import reverse
from django.utils import timezone
from redis import asyncio as aioredis
from redis.asyncio.retry import Retry as AsyncRetry
from redis.backoff import NoBackoff
from redis.retry import Retry

from . import calling
from .models import Phone, WebCall, WebCallRecording

logger = logging.getLogger("django")

# sender=WebCall, call, operators: an incoming call rings for these operator keys first, or (None) for everyone.
call_ringing = Signal()
call_ended = Signal()  # sender=WebCall, call: the call is over and its recording (if any) is stored

DIAL_TIMEOUT = timedelta(minutes=2)  # an unanswered outgoing call no longer blocks the operator after this
RECORDING_WAIT = 120  # seconds an answered call waits for the softphone recording before call_ended
RECORDING_KEEP = timedelta(days=2)
LOST_NOTE = "Call ended: connection to the softphone was lost"

TICKET_SALT = "waba-phone-ticket"
TICKET_MAX_AGE = 600  # the link a CRM hands out opens the page within this time
SESSION_SALT = "waba-phone-session"
SESSION_MAX_AGE = 12 * 3600  # the page keeps working this long without a new link
WS_SALT = "waba-phone-ws"
WS_MAX_AGE = 120
RECORDING_SALT = "waba-phone-recording"
RECORDING_LINK_MAX_AGE = 24 * 3600


# --- Operators ---------------------------------------------------------------------------------------------------

class Operator:
    """Who uses the softphone: `key` is <kind>:<id>; `phone_ids` the numbers it serves; `frame_origins` the sites
    that may show the page in a frame."""

    def __init__(self, key, name="", phone_ids=(), frame_origins=()):
        self.key = key
        self.name = name
        self.phone_ids = set(phone_ids)
        self.frame_origins = list(frame_origins)


_resolvers = {}


def register_operators(kind, resolver):
    """resolver(id: str) -> Operator or None (unknown or no longer allowed)."""
    _resolvers[kind] = resolver


def _user_operator(user_id):
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if not user:
        return None
    phones = Phone.objects.filter(owner=user, call_dest__in=Phone.SOFTPHONE_DESTS).values_list("pk", flat=True)
    return Operator(f"user:{user.pk}", user.name or user.get_full_name() or user.email, phones)


register_operators("user", _user_operator)


# --- CRM routes --------------------------------------------------------------------------------------------------

class CrmRoute:
    """Which account of a CRM answers the calls of a number with call_dest == kind.

    Values are account ids as strings.
    """

    kind = ""

    def accounts(self, user, phone):
        """[(value, label)] the user may route the number to; the number's current account is always included."""
        raise NotImplementedError

    def current(self, phone):
        """Value of the account the number goes to, or ""."""
        raise NotImplementedError

    def account(self, user, value):
        """The user's account with this value, or None."""
        raise NotImplementedError

    def connect(self, phone, account):
        raise NotImplementedError

    def disconnect(self, phone):
        """Remove the number's route, if any."""
        raise NotImplementedError


_crm_routes = {}


def register_crm_route(route):
    _crm_routes[route.kind] = route


def crm_route(kind):
    return _crm_routes.get(kind)


def disconnect_other_crms(phone, kind):
    """The number now goes to the CRM `kind`: routes of the other CRMs are removed."""
    for other, route in _crm_routes.items():
        if other != kind:
            route.disconnect(phone)

_ring_first = []


def register_ring_first(hook):
    """hook(call) -> (operator keys, seconds) or None: these operators ring alone for that long, then everyone.
    The first hook with an answer wins."""
    _ring_first.append(hook)


def _first_operators(record):
    for hook in _ring_first:
        try:
            result = hook(record)
        except Exception as error:
            logger.warning("softphone: ring-first hook %s failed for call %s: %s", hook, record.pk, error)
            continue
        if result and result[0]:
            return result
    return None


def resolve(key):
    kind, _, operator_id = str(key or "").partition(":")
    resolver = _resolvers.get(kind)
    return resolver(operator_id) if resolver and operator_id else None


def make_ticket(operator_key):
    """One link to the softphone for an operator, valid TICKET_MAX_AGE; the page swaps it for a session."""
    return signing.dumps({"o": operator_key}, salt=TICKET_SALT)


def page_url(host, operator_key):
    return f"https://{host}{reverse('waba-phone')}?{urlencode({'t': make_ticket(operator_key)})}"


def read_ticket(ticket):
    return signing.loads(ticket, salt=TICKET_SALT, max_age=TICKET_MAX_AGE)["o"]


def make_session(operator_key):
    return signing.dumps({"o": operator_key}, salt=SESSION_SALT)


def read_session(token):
    return signing.loads(token, salt=SESSION_SALT, max_age=SESSION_MAX_AGE)["o"]


def make_ws_ticket(operator_key):
    return signing.dumps({"o": operator_key}, salt=WS_SALT)


def read_ws_ticket(ticket):
    return signing.loads(ticket, salt=WS_SALT, max_age=WS_MAX_AGE)["o"]


# --- Groups and presence -----------------------------------------------------------------------------------------

def phone_group(phone_id):
    return f"waba_phone_{phone_id}"


def operator_group(operator_key):
    return "waba_phone_op_" + "".join(ch if ch.isalnum() else "-" for ch in operator_key)


def _push(group, message):
    """Undelivered events are lost: a call nobody sees rings out on Meta's side."""
    layer = get_channel_layer()
    if layer is None:
        logger.warning("softphone: no channel layer, event dropped: %s", message.get("type"))
        return
    async_to_sync(layer.group_send)(group, {"type": "call.event", "message": message})


def push_phone(phone_id, message):
    _push(phone_group(phone_id), message)


def push_operator(operator_key, message):
    _push(operator_group(operator_key), message)


CALL_TTL = 30
_redis = None
_aredis = None


def _redis_kwargs():
    # HAProxy drops idle connections: reconnect once instead of failing the command.
    return {"socket_timeout": 5, "socket_connect_timeout": 5, "retry_on_error": [redis.ConnectionError]}


def _sync_redis():
    global _redis
    if _redis is None:
        _redis = redis.Redis.from_url(settings.ASTERX_REDIS_URL, retry=Retry(NoBackoff(), 1), **_redis_kwargs())
    return _redis


def _async_redis():
    global _aredis
    if _aredis is None:
        _aredis = aioredis.Redis.from_url(
            settings.ASTERX_REDIS_URL, retry=AsyncRetry(NoBackoff(), 1), **_redis_kwargs()
        )
    return _aredis


ONLINE_TTL = 60


def _online_key(operator_key):
    return f"waba:phone:online:{operator_key}"


async def touch_online(operator_key):
    """The operator has a softphone open (sent on connect and every ping)."""
    await _async_redis().set(_online_key(operator_key), 1, ex=ONLINE_TTL)


def is_online(operator_key):
    try:
        return bool(_sync_redis().exists(_online_key(operator_key)))
    except redis.RedisError:
        return False


def online_operators(prefix):
    """Operator keys starting with prefix that have a softphone open now; None when Redis is unavailable."""
    try:
        keys = _sync_redis().scan_iter(match=_online_key(prefix) + "*", count=500)
        start = len(_online_key(""))
        return sorted(key.decode()[start:] for key in keys)
    except redis.RedisError:
        return None


DIAL_REQUEST_TTL = 30  # an open softphone takes a dial request within this time, or it is dropped


def _dial_key(request_id):
    return f"waba:phone:dial:{request_id}"


def request_dial(operator_key, to):
    """A CRM asks the operator's open softphone to call `to` (digits). False when no softphone is open.

    Every open softphone of the operator gets the request; the first to claim it (claim_dial) calls.
    """
    if not is_online(operator_key):
        return False
    request_id = uuid.uuid4().hex
    push_operator(operator_key, {"type": "dial_request", "id": request_id, "to": to})
    return True


async def claim_dial(request_id):
    """True for the one softphone that takes the dial request."""
    if not request_id:
        return False
    try:
        return bool(await _async_redis().set(_dial_key(request_id), 1, nx=True, ex=DIAL_REQUEST_TTL))
    except redis.RedisError:
        return True


def _call_key(call_id):
    return f"waba:phone:call_alive:{call_id}"


async def touch_call(call_id):
    """The softphone that holds the call is still open (sent with every ping)."""
    await _async_redis().set(_call_key(call_id), 1, ex=CALL_TTL)


def call_alive(call_id):
    try:
        return bool(_sync_redis().exists(_call_key(call_id)))
    except redis.RedisError:
        return True


# --- Events for the page -----------------------------------------------------------------------------------------

def lines(operator):
    """Numbers the operator answers and calls from."""
    phones = Phone.objects.filter(pk__in=operator.phone_ids, call_dest__in=Phone.SOFTPHONE_DESTS).order_by("phone")
    return [{"id": phone.pk, "phone": calling.e164(phone.phone), "record": phone.web_recording} for phone in phones]


def incoming_event(record):
    return {
        "type": "incoming",
        "call_id": str(record.pk),
        "phone": calling.e164(record.client),
        "name": record.client_name,
        "line": record.phone.phone,
        "line_id": record.phone_id,
        "sdp": record.offer,
        "record": record.phone.web_recording,
    }


def ringing_calls(operator):
    """Calls still ringing for a softphone that connects now (opened from the incoming call notification)."""
    since = timezone.now() - timedelta(minutes=2)
    records = WebCall.objects.select_related("phone").filter(
        phone_id__in=operator.phone_ids, phone__call_dest__in=Phone.SOFTPHONE_DESTS,
        direction=WebCall.Direction.INBOUND, status=WebCall.Status.RINGING, ended_at__isnull=True,
        created_at__gte=since,
    ).exclude(offer="")
    return [incoming_event(record) for record in records]


# --- Webhook -----------------------------------------------------------------------------------------------------

def process_calls(waba, value):
    """`calls` webhook change of a WABA whose number has a softphone call_dest. Returns a short status for the task
    result."""
    metadata = value.get("metadata") or {}
    phone = (
        Phone.objects.select_related("waba", "waba__app")
        .filter(phone_id=metadata.get("phone_number_id"), waba=waba)
        .first()
    )
    if not phone or phone.call_dest not in Phone.SOFTPHONE_DESTS:
        return {"status": "skipped", "reason": "phone is not routed to the softphone"}

    results = []
    for call in value.get("calls") or []:
        event = call.get("event")
        if event == "connect" and call.get("direction") == "BUSINESS_INITIATED":
            results.append(_outbound_connect(call))
        elif event == "connect":
            results.append(_connect(phone, call, value.get("contacts") or []))
        elif event == "terminate":
            results.append(_terminate(call))
    for status in value.get("statuses") or []:
        if status.get("type") == "call":
            results.append(_outbound_status(status))
    return {"status": "ok", "calls": results}


def _connect(phone, call, contacts):
    from . import tasks

    client, name = calling.caller(call, contacts)
    record, created = WebCall.objects.get_or_create(
        wa_call_id=call["id"], defaults={"phone": phone, "client": client, "client_name": name},
    )
    if not created:
        return {"call": record.wa_call_id, "status": "duplicate"}

    if phone.calls_expired():
        calling.action(phone, record.wa_call_id, "reject")
        WebCall.objects.filter(pk=record.pk).update(
            status=WebCall.Status.REJECTED, note=calling.EXPIRED_NOTE, ended_at=timezone.now()
        )
        tasks.finish_web_call.delay(str(record.pk))
        return {"call": record.wa_call_id, "status": "subscription ended"}

    record.offer = calling.offer(call)
    WebCall.objects.filter(pk=record.pk).update(offer=record.offer)
    first = _first_operators(record)
    if first:
        operators, seconds = first
        for key in operators:
            push_operator(key, incoming_event(record))
        _send(call_ringing, record, operators=list(operators))
        tasks.ring_web_call_all.apply_async((str(record.pk),), countdown=seconds)
        return {"call": record.wa_call_id, "status": "ringing first", "operators": list(operators)}
    push_phone(phone.pk, incoming_event(record))
    _send(call_ringing, record, operators=None)
    return {"call": record.wa_call_id, "status": "ringing"}


def ring_all(call_id):
    """The operators who rang first did not answer in time: ring everyone."""
    record = WebCall.objects.select_related("phone").filter(pk=call_id).first()
    if not record or record.status != WebCall.Status.RINGING or record.ended_at:
        return {"status": "skipped", "call_status": record.status if record else None}
    push_phone(record.phone_id, incoming_event(record))
    _send(call_ringing, record, operators=None)
    return {"status": "ringing all"}


def _terminate(call):
    from . import tasks

    record = WebCall.objects.filter(wa_call_id=call.get("id")).first()
    if not record:
        return {"call": call.get("id"), "status": "unknown call"}
    answered = record.answered_at is not None
    updates = {"ended_at": timezone.now(), "duration": int(call.get("duration") or 0), "offer": ""}
    if record.status not in (WebCall.Status.REJECTED, WebCall.Status.FAILED):
        updates["status"] = WebCall.Status.COMPLETED if answered else WebCall.Status.MISSED
    WebCall.objects.filter(pk=record.pk).update(**updates)
    push_phone(record.phone_id, {"type": "ended", "call_id": str(record.pk)})
    # An answered call waits for the softphone recording, unless it is already uploaded or recording is off.
    wait = answered and record.phone.web_recording and not WebCallRecording.objects.filter(call=record).exists()
    tasks.finish_web_call.apply_async((str(record.pk),), countdown=RECORDING_WAIT if wait else 0)
    return {"call": record.wa_call_id, "status": updates.get("status", record.status)}


def _outbound_record(call_id=None, wa_call_id=None):
    calls = WebCall.objects.filter(direction=WebCall.Direction.OUTBOUND)
    record = calls.filter(wa_call_id=wa_call_id).first() if wa_call_id else None
    if not record and call_id:
        try:
            record = calls.filter(pk=call_id).first()
        except (ValueError, ValidationError):
            record = None
    return record


def _outbound_connect(call):
    """Meta's SDP answer for our outgoing call: only the calling operator's softphones need it."""
    record = _outbound_record(call.get("biz_opaque_callback_data"), call.get("id"))
    if not record:
        return {"call": call.get("id"), "status": "unknown outgoing call"}
    if not record.wa_call_id:
        WebCall.objects.filter(pk=record.pk, wa_call_id__isnull=True).update(wa_call_id=call.get("id"))
    if record.operator:
        push_operator(record.operator, {"type": "remote_answer", "call_id": str(record.pk), "sdp": calling.offer(call)})
    return {"call": call.get("id"), "status": "outgoing connect"}


def _outbound_status(status):
    """RINGING / ACCEPTED / REJECTED of our outgoing call."""
    record = _outbound_record(wa_call_id=status.get("id"))
    if not record or record.ended_at:
        return {"call": status.get("id"), "status": "unknown or ended call"}
    state = str(status.get("status") or "").upper()
    call_id = str(record.pk)
    event = None
    if state == "RINGING":
        event = {"type": "ringing", "call_id": call_id}
    elif state == "ACCEPTED":
        WebCall.objects.filter(pk=record.pk, answered_at__isnull=True).update(
            status=WebCall.Status.ANSWERED, answered_at=timezone.now()
        )
        event = {"type": "accepted", "call_id": call_id}
    elif state == "REJECTED":
        WebCall.objects.filter(pk=record.pk).update(status=WebCall.Status.REJECTED, note=calling.REJECTED_NOTE)
        event = {"type": "ended", "call_id": call_id, "reason": "rejected"}
    if event and record.operator:
        push_operator(record.operator, event)
    return {"call": record.wa_call_id, "status": state.lower() or "unknown status"}


# --- Softphone actions -------------------------------------------------------------------------------------------

def answer(operator, call_id, sdp):
    """The operator answered with its SDP answer. Returns the event for that softphone."""
    taken = WebCall.objects.filter(
        pk=call_id, phone_id__in=operator.phone_ids, phone__call_dest__in=Phone.SOFTPHONE_DESTS,
        status=WebCall.Status.RINGING,
    ).update(status=WebCall.Status.ANSWERING, operator=operator.key, operator_name=operator.name[:255])
    if not taken:
        return {"type": "taken", "call_id": call_id}

    record = WebCall.objects.select_related("phone__waba__app").get(pk=call_id)
    # The reply to a late answer (above) has no operator: that is how a softphone tells the two apart.
    push_phone(record.phone_id, {"type": "taken", "call_id": call_id, "operator": operator.key})
    try:
        calling.action(record.phone, record.wa_call_id, "pre_accept", sdp)
        calling.action(record.phone, record.wa_call_id, "accept", sdp)
    except Exception as error:
        logger.warning("softphone: accept failed for %s: %s", record.wa_call_id, error)
        WebCall.objects.filter(pk=call_id).update(status=WebCall.Status.FAILED, note=str(error)[:255])
        return {"type": "failed", "call_id": call_id}
    WebCall.objects.filter(pk=call_id).update(status=WebCall.Status.ANSWERED, answered_at=timezone.now(), offer="")
    return {"type": "accepted", "call_id": call_id}


def _busy(operator):
    active = WebCall.objects.filter(operator=operator.key, ended_at__isnull=True)
    return (
        active.filter(status=WebCall.Status.ANSWERED).exists()
        or active.filter(
            status__in=(WebCall.Status.RINGING, WebCall.Status.ANSWERING),
            created_at__gte=timezone.now() - DIAL_TIMEOUT,
        ).exists()
    )


def _dial_failed(record, note, error, message=""):
    from . import tasks

    WebCall.objects.filter(pk=record.pk).update(status=WebCall.Status.FAILED, note=note[:255], ended_at=timezone.now())
    tasks.finish_web_call.delay(str(record.pk))
    result = {"type": "dial_failed", "call_id": str(record.pk), "error": error}
    if message:
        result["message"] = message[:200]
    return result


def dial(operator, to, sdp, phone_pk=None):
    """The operator calls a WhatsApp user with its SDP offer. Returns the event for that softphone."""
    available = {line["id"] for line in lines(operator)}
    if phone_pk in (None, "") and len(available) == 1:
        phone_pk = next(iter(available))
    try:
        phone_pk = int(phone_pk)
    except (TypeError, ValueError):
        phone_pk = None
    if phone_pk not in available:
        return {"type": "dial_failed", "error": "line"}
    client = "".join(ch for ch in str(to or "") if ch.isdigit())
    if not client:
        return {"type": "dial_failed", "error": "number"}
    if _busy(operator):
        return {"type": "dial_failed", "error": "busy"}

    phone = Phone.objects.select_related("waba__app").get(pk=phone_pk)
    record = WebCall.objects.create(
        phone=phone, direction=WebCall.Direction.OUTBOUND, client=client,
        operator=operator.key, operator_name=operator.name[:255],
    )
    if phone.calls_expired():
        return _dial_failed(record, calling.EXPIRED_NOTE, "expired")
    try:
        wa_call_id = calling.connect(phone, client, sdp, str(record.pk))
    except Exception as error:
        error_type, note, message = calling.dial_error(error)
        logger.warning("softphone: outgoing call to %s failed: %s", client, message)
        return _dial_failed(record, note, error_type, message)
    # The connect webhook may have stored the id already.
    WebCall.objects.filter(pk=record.pk, wa_call_id__isnull=True).update(wa_call_id=wa_call_id)
    return {"type": "dialing", "call_id": str(record.pk)}


def hangup(operator, call_id):
    """The operator hung up an answered call or cancelled their outgoing one.
    Declining a ringing incoming call only silences that softphone."""
    record = (
        WebCall.objects.select_related("phone__waba__app")
        .filter(pk=call_id, operator=operator.key)
        .first()
    )
    outgoing = record and record.direction == WebCall.Direction.OUTBOUND
    if not record or record.ended_at or not record.wa_call_id or not (record.answered_at or outgoing):
        return {"type": "ended", "call_id": call_id}
    try:
        calling.action(record.phone, record.wa_call_id, "terminate")
    except Exception as error:
        logger.warning("softphone: terminate failed for %s: %s", record.wa_call_id, error)
    return {"type": "ended", "call_id": call_id}


def client_error(operator, call_id, stage, error):
    """The softphone could not answer or call: keep the reason on the call."""
    WebCall.objects.filter(pk=call_id, operator=operator.key).update(note=f"softphone {stage}: {error}"[:255])


def watch_answered(operator_key):
    """A softphone socket closed: re-check the operator's active calls once the alive mark could have expired."""
    from . import tasks

    for call_id in WebCall.objects.filter(
        operator=operator_key, status=WebCall.Status.ANSWERED, ended_at__isnull=True
    ).values_list("pk", flat=True):
        tasks.check_web_call_alive.apply_async((str(call_id),), countdown=CALL_TTL + 5)


def drop_if_lost(call_id):
    """Terminate an answered call no softphone holds any more (page closed or reloaded mid-call)."""
    record = WebCall.objects.select_related("phone__waba__app").filter(
        pk=call_id, status=WebCall.Status.ANSWERED, ended_at__isnull=True
    ).first()
    if not record or call_alive(call_id):
        return {"status": "alive or ended"}
    try:
        calling.action(record.phone, record.wa_call_id, "terminate")
    except Exception as error:
        logger.warning("softphone: terminate of lost call %s failed: %s", record.wa_call_id, error)
    ended = timezone.now()
    duration = int((ended - record.answered_at).total_seconds()) if record.answered_at else 0
    # Meta may not send the terminate webhook for such calls: close the record here.
    WebCall.objects.filter(pk=call_id, ended_at__isnull=True).update(
        status=WebCall.Status.COMPLETED, ended_at=ended, duration=duration, note=LOST_NOTE, offer=""
    )
    return {"status": "terminated"}


# --- Recording and the end of a call -----------------------------------------------------------------------------

def save_recording(record, data):
    """Store the remuxed recording of an answered call; recordings older than RECORDING_KEEP go."""
    WebCallRecording.objects.filter(created_at__lt=timezone.now() - RECORDING_KEEP).delete()
    WebCallRecording.objects.update_or_create(call=record, defaults={"data": data})


def recording_url(record, host):
    """Link for subscribers to fetch the recording, served by any node; None without a recording or host."""
    if not host or not WebCallRecording.objects.filter(call=record).exists():
        return None
    token = signing.dumps({"c": str(record.pk)}, salt=RECORDING_SALT)
    host = host.replace("http://", "").replace("https://", "").strip("/")
    return f"https://{host}{reverse('waba-phone-recording')}?{urlencode({'t': token})}"


def read_recording_token(token):
    return signing.loads(token, salt=RECORDING_SALT, max_age=RECORDING_LINK_MAX_AGE)["c"]


def finish(call_id):
    """Announce the end of the call once: after the recording upload or the fallback countdown."""
    if not WebCall.objects.filter(pk=call_id, finished=False, ended_at__isnull=False).update(finished=True):
        return {"status": "already finished or still going"}
    record = WebCall.objects.select_related("phone").get(pk=call_id)
    _send(call_ended, record)
    return {"status": "finished", "call_status": record.status}


def operator_kind_id(operator_key, kind):
    """The id part of an operator key of this kind, or None: operator_kind_id("amo:x:5", "amo") -> "x:5"."""
    prefix = f"{kind}:"
    return operator_key[len(prefix):] if operator_key and operator_key.startswith(prefix) else None


def _send(signal, record, **kwargs):
    # A subscriber's failure must not break the call: log it and go on.
    for receiver, response in signal.send_robust(sender=WebCall, call=record, **kwargs):
        if isinstance(response, Exception):
            logger.warning("softphone: %s failed for call %s: %s", receiver, record.pk, response)
