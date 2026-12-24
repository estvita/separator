"""amoCRM REST client for an Installation: OAuth token exchange/refresh and API calls."""

from datetime import timedelta

import requests
from django.db import transaction
from django.utils import timezone

from .models import Installation

TIMEOUT = (10, 30)
REFRESH_MARGIN = timedelta(minutes=5)


class AmoError(Exception):
    def __init__(self, status, body):
        super().__init__(f"amoCRM {status}: {body}")
        self.status = status
        self.body = body


def _raise_for(resp):
    if resp.status_code >= 400:
        try:
            body = resp.json()
        except ValueError:
            body = resp.text
        raise AmoError(resp.status_code, body)


def _token_request(domain, payload):
    resp = requests.post(f"https://{domain}/oauth2/access_token", json=payload, timeout=TIMEOUT)
    _raise_for(resp)
    return resp.json()


def _store_tokens(installation, data):
    installation.access_token = data["access_token"]
    installation.refresh_token = data["refresh_token"]
    installation.expires_at = timezone.now() + timedelta(seconds=int(data.get("expires_in") or 86400))
    installation.active = True
    installation.save(update_fields=["access_token", "refresh_token", "expires_at", "active"])


def exchange_code(app, domain, code):
    """Authorization code -> token response (access_token, refresh_token, expires_in)."""
    return _token_request(domain, {
        "client_id": app.client_id,
        "client_secret": app.client_secret,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": app.redirect_uri,
    })


def get_account(domain, access_token):
    resp = requests.get(
        f"https://{domain}/api/v4/account",
        params={"with": "amojo_id"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=TIMEOUT,
    )
    _raise_for(resp)
    return resp.json()


def refresh(installation, force=False):
    """Refresh tokens under a row lock: the refresh token is single-use, so only one worker may spend it."""
    with transaction.atomic():
        locked = Installation.objects.select_for_update().select_related("app", "account").get(pk=installation.pk)
        if not force and locked.expires_at and locked.expires_at - REFRESH_MARGIN > timezone.now():
            return locked
        app = locked.app
        data = _token_request(locked.account.domain, {
            "client_id": app.client_id,
            "client_secret": app.client_secret,
            "grant_type": "refresh_token",
            "refresh_token": locked.refresh_token,
            "redirect_uri": app.redirect_uri,
        })
        _store_tokens(locked, data)
        return locked


def _send(installation, method, url, **kwargs):
    """Authorized request to an absolute amoCRM URL (account API or file storage), refreshing the token once on 401."""
    if not installation.expires_at or installation.expires_at - REFRESH_MARGIN <= timezone.now():
        installation = refresh(installation)
    for attempt in range(2):
        resp = requests.request(
            method,
            url,
            headers={"Authorization": f"Bearer {installation.access_token}"},
            timeout=TIMEOUT,
            **kwargs,
        )
        if resp.status_code == 401 and attempt == 0:
            installation = refresh(installation, force=True)
            continue
        _raise_for(resp)
        return resp.json() if resp.content else {}


def request(installation, method, path, *, json=None, params=None):
    return _send(installation, method, f"https://{installation.account.domain}{path}", json=json, params=params)


def upload_file(installation, name, data, content_type):
    """Put a file into the account's file storage (Files API: upload session, parts by next_url);
    returns the file model with _links.download.href."""
    if not data:
        raise ValueError("empty file")
    drive = request(installation, "GET", "/api/v4/account", params={"with": "drive_url"})["drive_url"]
    session = _send(installation, "POST", f"{drive}/v1.0/sessions", json={
        "file_name": name, "file_size": len(data), "content_type": content_type,
    })
    url, part = session["upload_url"], int(session["max_part_size"])
    for offset in range(0, len(data), part):
        result = _send(installation, "POST", url, data=data[offset:offset + part])
        url = result.get("next_url")
    return result


def notify_call(installation, phone_number, users=None):
    """Incoming call card for the account users (all users when users is empty)."""
    item = {"type": "phone_call", "phone_number": phone_number}
    if users:
        item["users"] = users
    return request(installation, "POST", "/api/v2/events/", json={"add": [item]})


def configure_widget(installation, widget_code):
    """Save the widget settings (POST /api/v4/widgets/{code}, widgets-api). Until they are saved amoCRM keeps the
    widget "not_configured" and loads its script only in the settings window, not on the working pages."""
    return request(installation, "POST", f"/api/v4/widgets/{widget_code}", json={"note": ""})


def log_call(installation, calls):
    """Add calls to the amoCRM call log; each item follows POST /api/v4/calls."""
    return request(installation, "POST", "/api/v4/calls", json=calls)


def find_contact(installation, phone):
    """First contact found by phone (GET /api/v4/contacts?query=), or None."""
    data = request(installation, "GET", "/api/v4/contacts", params={"query": phone, "limit": 1})
    contacts = (data.get("_embedded") or {}).get("contacts") or []
    return contacts[0] if contacts else None


def create_contact(installation, phone, name=""):
    data = request(installation, "POST", "/api/v4/contacts", json=[{
        "name": name or phone,
        "custom_fields_values": [{"field_code": "PHONE", "values": [{"value": phone, "enum_code": "WORK"}]}],
    }])
    return ((data.get("_embedded") or {}).get("contacts") or [{}])[0]


def add_unsorted_sip(installation, items):
    """Incoming call leads in Unsorted; each item follows POST /api/v4/leads/unsorted/sip."""
    return request(installation, "POST", "/api/v4/leads/unsorted/sip", json=items)


def is_entity_not_found(error):
    """POST /api/v4/calls answers 400 'Entity not found' when no contact or company has the phone."""
    body = error.body if isinstance(error, AmoError) else None
    return isinstance(body, dict) and any(
        item.get("title") == "Entity not found" for item in body.get("errors") or []
    )
