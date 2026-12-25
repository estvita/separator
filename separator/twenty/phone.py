"""WhatsApp calls in Twenty: members of a workspace answer numbers with call_dest twenty in the softphone /waba/phone/.

- Operators `twenty:<account id>`: every active connection of a workspace that a number routes its calls to
  (TwentyCallRoute). separator.waba.softphone resolves them through register_operators.
- The app asks for a softphone link with the member's connection token (TwentyPhoneTicketView), and asks the
  member's open softphone to call a number clicked in Twenty (TwentyPhoneDialView).
- A ringing call and the end of a call reach the app through the same push as messages: `calls: [...]`; the app
  notifies the members and writes Twenty's call, call participant, call target and call recording records.
"""

import uuid
from datetime import timezone as dt_timezone
from urllib.parse import urlsplit

from django.dispatch import receiver
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from separator.waba import calling, softphone
from separator.waba.models import Phone, WebCall

from .models import TwentyAccount, TwentyCallRoute
from .tasks import push_messages
from .views import _account

# separator WebCall status -> Twenty call status
TWENTY_STATUS = {
    WebCall.Status.RINGING: "RINGING",
    WebCall.Status.ANSWERING: "IN_PROGRESS",
    WebCall.Status.ANSWERED: "IN_PROGRESS",
    WebCall.Status.COMPLETED: "ANSWERED",
    WebCall.Status.MISSED: "NO_ANSWER",
    WebCall.Status.REJECTED: "BUSY",
    WebCall.Status.FAILED: "FAILED",
}


def workspace_accounts(account):
    return TwentyAccount.objects.filter(
        active=True, workspace_id=account.workspace_id, instance_url=account.instance_url
    )


def frame_origins(account):
    """The Twenty server and its workspace subdomains (a multi-workspace server opens <workspace>.<host>).

    A server on api.<domain> opens its workspaces on <workspace>.<domain> (Twenty Cloud: api.twenty.com and
    <workspace>.twenty.com), so <domain> subdomains are allowed too."""
    parsed = urlsplit(account.instance_url or account.ingest_url)
    if not parsed.hostname:
        return []
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if parsed.scheme != "https":
        return [origin]
    origins = [origin, f"https://*.{parsed.netloc}"]
    if parsed.netloc.startswith("api.") and parsed.netloc.count(".") >= 2:
        origins.append(f"https://*.{parsed.netloc.removeprefix('api.')}")
    return origins


def workspace_phone_ids(account):
    return set(TwentyCallRoute.objects.filter(
        account__workspace_id=account.workspace_id, account__instance_url=account.instance_url,
        phone__call_dest="twenty",
    ).values_list("phone_id", flat=True))


def _operator(account_id):
    try:
        account = TwentyAccount.objects.filter(pk=int(account_id), active=True).first()
    except (TypeError, ValueError):
        return None
    if not account:
        return None
    return softphone.Operator(
        f"twenty:{account.pk}", account.member_name or str(account), workspace_phone_ids(account),
        frame_origins(account),
    )


softphone.register_operators("twenty", _operator)


# --- Push to the app ---------------------------------------------------------------------------------------------

def _iso(value):
    return value.astimezone(dt_timezone.utc).isoformat() if value else None


def _operator_info(record):
    kind, _sep, operator_id = record.operator.partition(":")
    if kind != "twenty":
        return {"name": record.operator_name} if record.operator else None
    account = TwentyAccount.objects.filter(pk=operator_id).first() if operator_id.isdigit() else None
    return {
        "name": record.operator_name,
        "member_id": str(account.member_id) if account and account.member_id else None,
    }


def call_payload(record, kind, recording=None):
    return {
        "type": kind,
        "external_id": str(record.pk),
        "direction": "OUTBOUND" if record.direction == WebCall.Direction.OUTBOUND else "INBOUND",
        "status": TWENTY_STATUS.get(record.status, "FAILED"),
        "client": calling.e164(record.client),
        "client_name": record.client_name,
        "line": record.phone.phone,
        "started_at": _iso(record.created_at),
        "answered_at": _iso(record.answered_at),
        "ended_at": _iso(record.ended_at),
        "duration": record.duration,
        "note": record.note,
        "operator": _operator_info(record),
        "recording": recording,
    }


def _push(route, record, call):
    knot = getattr(record.phone, "knot", None)
    payload = {
        "knot": knot.pk if knot else None,
        "handle": record.phone.phone,
        "name": knot.label if knot else record.phone.phone,
        "phones": True,
        "service": "waba",
        "messages": [],
        "calls": [call],
    }
    return push_messages.delay(route.account_id, payload)


def _route(record):
    return TwentyCallRoute.objects.select_related("account__owner__site").filter(
        phone_id=record.phone_id, account__active=True
    ).first()


@receiver(softphone.call_ringing, sender=WebCall)
def notify_ringing(sender, call, operators=None, **kwargs):
    # operators: the call rings only for them first (e.g. the amoCRM responsible user); Twenty hears it with everyone.
    if operators is not None and not any(key.startswith("twenty:") for key in operators):
        return
    route = _route(call)
    if route:
        _push(route, call, call_payload(call, "ringing"))


@receiver(softphone.call_ended, sender=WebCall)
def log_call(sender, call, **kwargs):
    route = _route(call)
    if not route:
        return
    site = route.account.owner.site
    _push(route, call, call_payload(call, "ended", softphone.recording_url(call, site.domain if site else None)))


# --- The app asks for a softphone link ---------------------------------------------------------------------------

class TwentyPhoneTicketView(APIView):
    """A softphone link for the member who owns the bearer connection token."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        account = _account(request)
        if not account:
            return Response({"error": "Invalid bearer token"}, status=401)
        data = request.data if isinstance(request.data, dict) else {}
        member_id = str(data.get("member_id") or "")
        if member_id:
            try:
                member_id = uuid.UUID(member_id)
            except ValueError:
                return Response({"error": "Invalid member_id"}, status=400)
            if account.member_id != member_id:
                account.member_id = member_id
                account.save(update_fields=["member_id"])
        return Response({
            "url": softphone.page_url(request.get_host(), f"twenty:{account.pk}"),
            "lines": len(workspace_phone_ids(account)),
        })


class TwentyPhoneDialView(APIView):
    """The member clicked a number in Twenty: their open softphone calls it.

    Body: {"to": "<phone>"}. Answer: {"status": "sent"} or {"status": "offline"} (no softphone open).
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        account = _account(request)
        if not account:
            return Response({"error": "Invalid bearer token"}, status=401)
        data = request.data if isinstance(request.data, dict) else {}
        to = "".join(ch for ch in str(data.get("to") or "") if ch.isdigit())
        if not 5 <= len(to) <= 20:
            return Response({"error": "Invalid phone number"}, status=400)
        sent = softphone.request_dial(f"twenty:{account.pk}", to)
        return Response({"status": "sent" if sent else "offline"})


# --- Number settings: which workspace answers the calls ----------------------------------------------------------

class TwentyCrmRoute(softphone.CrmRoute):
    """Number page: which Twenty workspace answers a number with call_dest twenty."""

    kind = "twenty"

    def _accounts(self, user):
        accounts = TwentyAccount.objects.filter(active=True)
        return accounts if user.is_superuser else accounts.filter(owner=user)

    def accounts(self, user, phone):
        accounts = self._accounts(user)
        route = TwentyCallRoute.objects.filter(phone=phone).first()
        if route:
            accounts = accounts | TwentyAccount.objects.filter(pk=route.account_id)
        return [(str(account.pk), str(account))
                for account in accounts.distinct().order_by("workspace_name", "member_name")]

    def current(self, phone):
        route = TwentyCallRoute.objects.filter(phone=phone).first()
        return str(route.account_id) if route else ""

    def account(self, user, value):
        return self._accounts(user).filter(pk=value).first() if value.isdigit() else None

    def connect(self, phone, account):
        TwentyCallRoute.objects.update_or_create(phone=phone, defaults={"account": account})

    def disconnect(self, phone):
        TwentyCallRoute.objects.filter(phone=phone).delete()


softphone.register_crm_route(TwentyCrmRoute())


PHONE_FIELDS = ("call_dest", "calling", "sip_status", "srtp_key_exchange_protocol")


def connect_phone(phone, account):
    """Send the number's calls to the softphone of the account's Twenty workspace (call_dest twenty); routes of other
    CRMs are removed.

    A number not yet on the browser softphone is switched to it (Graph API calling with DTLS): Meta settings are
    applied synchronously; on failure the number and its route are restored and the error raised.
    """
    from separator.waba import tasks as waba_tasks

    old_route = TwentyCallRoute.objects.filter(phone=phone).first()
    old_account_id = old_route.account_id if old_route else None
    route, _created = TwentyCallRoute.objects.update_or_create(phone=phone, defaults={"account": account})
    if phone.call_dest in Phone.SOFTPHONE_DESTS:
        # Meta already sends the calls to the softphone: only the CRM changes.
        if phone.call_dest != "twenty":
            phone.call_dest = "twenty"
            phone.save(update_fields=["call_dest"])
        softphone.disconnect_other_crms(phone, "twenty")
        return route

    previous = {field: getattr(phone, field) for field in PHONE_FIELDS}
    phone.call_dest = "twenty"
    phone.calling = "enabled"
    phone.sip_status = "disabled"
    # Browser WebRTC accepts only DTLS-SRTP; SDES offers are rejected.
    phone.srtp_key_exchange_protocol = "DTLS"
    phone.save(update_fields=list(PHONE_FIELDS))
    try:
        waba_tasks.call_management(phone.id)
    except Exception:
        for field, value in previous.items():
            setattr(phone, field, value)
        phone.save(update_fields=list(PHONE_FIELDS))
        if old_route:
            TwentyCallRoute.objects.filter(pk=route.pk).update(account_id=old_account_id)
        else:
            route.delete()
        raise
    softphone.disconnect_other_crms(phone, "twenty")
    return route
