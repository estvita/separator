"""WhatsApp Calling API signaling shared by the CRMs that answer calls in the browser (amoCRM widget, Twenty softphone).

Meta sends the `calls` webhook: `connect` carries the caller's SDP offer, `terminate` the status and duration;
`statuses` of type `call` report our outgoing calls (RINGING / ACCEPTED / REJECTED). The CRM module keeps its own call
records and decides who answers; this module only talks to the Graph API.
"""

from .utils import call_api

# Meta errors on an outgoing call request: code -> (softphone error, call log text)
DIAL_ERRORS = {
    138006: ("permission", "WhatsApp: the client has not allowed calls from the business"),
    138037: ("limit", "WhatsApp: call limit exceeded"),
}
EXPIRED_NOTE = "Call declined: the separator subscription for this number has expired"
REJECTED_NOTE = "WhatsApp: the client declined the call"


def action(phone, wa_call_id, name, sdp=None):
    """pre_accept / accept (with our SDP answer), reject or terminate a call of the number."""
    payload = {"messaging_product": "whatsapp", "call_id": wa_call_id, "action": name}
    if sdp:
        payload["session"] = {"sdp_type": "answer", "sdp": sdp}
    return call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/calls", method="post", payload=payload)


def connect(phone, to, sdp, callback_data):
    """Start an outgoing call with the browser's SDP offer. Returns Meta's call id; raises what call_api raises."""
    response = call_api(waba=phone.waba, endpoint=f"{phone.phone_id}/calls", method="post", payload={
        "messaging_product": "whatsapp",
        "to": to,
        "action": "connect",
        "session": {"sdp_type": "offer", "sdp": sdp},
        "biz_opaque_callback_data": callback_data,
    })
    return response["calls"][0]["id"]


def meta_error(error):
    """(code, message) from the Exception(resp.json()) raised by call_api."""
    data = error.args[0] if error.args and isinstance(error.args[0], dict) else {}
    details = data.get("error") if isinstance(data.get("error"), dict) else {}
    return details.get("code"), details.get("error_user_msg") or details.get("message") or str(error)


def dial_error(error):
    """(softphone error, call log text, Meta message) for a failed outgoing call request."""
    code, message = meta_error(error)
    error_type, note = DIAL_ERRORS.get(code, ("meta", f"WhatsApp: call failed: {message}"))
    return error_type, note, message


def caller(call, contacts):
    """(WhatsApp user phone or BSUID, profile name) of an incoming call."""
    contact = contacts[0] if contacts else {}
    client = contact.get("wa_id") or call.get("from") or contact.get("user_id") or call.get("from_user_id") or ""
    return client, (contact.get("profile") or {}).get("name", "")


def offer(call):
    return (call.get("session") or {}).get("sdp", "")


def e164(client):
    digits = "".join(ch for ch in str(client or "") if ch.isdigit())
    return f"+{digits}" if digits else str(client or "")
