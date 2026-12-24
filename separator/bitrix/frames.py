"""Which sites may show our pages in a frame (CSP frame-ancestors).

Bitrix24 opens the application in an iframe, and the user then walks the whole cabinet inside it, so the policy is
site-wide. SECURE_CSP allows the cloud Bitrix24 zones and amoCRM/Kommo; an on-premise portal runs on its own domain,
so its origin is added for the session that came from it. The origin comes from app.info (get_app), never from the
request, and only for that session: listing every portal in the header would publish the client list.
"""

import re

from django.conf import settings
from django.contrib.auth.signals import user_logged_out
from django.dispatch import receiver
from django.utils.csp import CSP

SESSION_KEY = "frame_ancestors"
MAX_ORIGINS = 5
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*(:\d{1,5})?$")


def allow_portal(request, install, protocol=None):
    """Let the portal of an app.info installation frame our pages for this session."""
    domain = str(install.get("domain") or "").strip().lower()
    if not _HOST.match(domain):
        return
    scheme = "http" if protocol == "0" else "https"
    allow_origins(request, [f"{scheme}://{domain}"])


def allowed_origins(request):
    """Origins allow_portal() added in this request: a placement token carries them to the page's later actions."""
    return list(getattr(request, "_frame_ancestors", []))


def allow_origins(request, origins):
    request._frame_ancestors = [*getattr(request, "_frame_ancestors", []), *origins]


@receiver(user_logged_out)
def keep_after_logout(sender, request, **kwargs):
    """logout() flushes the session; the user stays in the portal frame, so its origins move to the new session."""
    session = getattr(request, "session", None) if request is not None else None
    stored = session.get(SESSION_KEY, []) if session is not None else []
    if stored:
        request._frame_ancestors = [*stored, *getattr(request, "_frame_ancestors", [])]


def _origins(request):
    session = getattr(request, "session", None)
    stored = list(session.get(SESSION_KEY, [])) if session is not None else []
    added = getattr(request, "_frame_ancestors", [])
    if added:
        # Stored at the end of the request, so logout()/login() inside the view does not drop it.
        merged = [origin for origin in stored if origin not in added] + added
        stored = merged[-MAX_ORIGINS:]
        session[SESSION_KEY] = stored
    return stored


class FrameAncestorsMiddleware:
    """Add the session's portal origins to SECURE_CSP frame-ancestors. Goes after ContentSecurityPolicyMiddleware
    and SessionMiddleware in MIDDLEWARE."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        # Only pages are framed; reading the session on API responses would only add Vary: Cookie.
        if not response.get("Content-Type", "").startswith("text/html"):
            return response
        origins = _origins(request)
        if origins and not hasattr(response, "_csp_config"):
            policy = dict(settings.SECURE_CSP)
            ancestors = list(policy.get("frame-ancestors", [CSP.SELF]))
            policy["frame-ancestors"] = ancestors + [origin for origin in origins if origin not in ancestors]
            response._csp_config = policy
        return response
