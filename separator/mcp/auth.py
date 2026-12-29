"""Login of AI agents to the MCP server (server.py), by the MCP authorization specification 2026-07-28.

allauth.idp.oidc is the authorization server. An agent gets the address of the server, registers itself (Client ID
Metadata Document or dynamic registration, any agent) and opens a link where the user signs in and presses "Allow".
Our own bots have no browser: they log in with an ID and a secret (client credentials) made in the admin and act as
the owner of that client. A token opens only the address it was issued for.
"""

import ipaddress
import secrets
import socket
from datetime import timedelta
from urllib.parse import urlsplit

from allauth.core.internal.httpkit import add_query_params
from allauth.idp.oidc import app_settings, views
from allauth.idp.oidc.adapter import DefaultOIDCAdapter
from allauth.idp.oidc.internal.oauthlib.utils import respond_html_error
from allauth.idp.oidc.models import Client, Token
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.csp import CSP
from django.utils.decorators import method_decorator
from django.views.decorators.csp import csp_override
from oauthlib.oauth2.rfc6749.errors import InvalidRequestError


MCP_PATH = "/mcp"
SCOPES = settings.IDP_OIDC_DEFAULT_SCOPES
LOOPBACK = {"localhost", "127.0.0.1", "::1"}
AGENT_TOKENS = (Token.Type.ACCESS_TOKEN, Token.Type.REFRESH_TOKEN)
UNUSED_CLIENT_AGE = timedelta(days=30)


def base_url(request):
    """The site as agents see it: the proxy in front of Django ends TLS."""
    host = request.get_host()
    return f"{'http' if host.rsplit(':', 1)[0] in LOOPBACK else 'https'}://{host}"


def resource_url(request):
    """What a token of the MCP server is issued for."""
    return base_url(request) + MCP_PATH


class Adapter(DefaultOIDCAdapter):
    def get_issuer(self):
        return base_url(self.request)

    def generate_client_secret(self):
        """Only characters that stay as they are in a URL: an agent escapes the others in the Basic header (RFC 6749,
        2.3.1), and allauth does not read them back."""
        return secrets.token_urlsafe(48)

    def is_cimd_url_allowed(self, url):
        """Any agent may describe itself by a URL, but the server reads it only from the public internet."""
        try:
            addresses = {item[4][0] for item in socket.getaddrinfo(urlsplit(url).hostname, None)}
            return bool(addresses) and all(ipaddress.ip_address(address).is_global for address in addresses)
        except (OSError, ValueError):
            return False


def find_token(value):
    """The valid access token with this value, or None."""
    token = Token.objects.select_related("user", "client__owner").lookup(Token.Type.ACCESS_TOKEN, value)
    return token if token and token.is_valid() and token_user(token) else None


def token_user(token):
    """Whose rights the agent has: the user who allowed it, or the owner of the client (ID and secret)."""
    user = token.user or token.client.owner
    return user if user and user.is_active else None


# Discovery ----------------------------------------------------------------------------------------


def public_json(data, content_type="application/json"):
    response = JsonResponse(data, content_type=content_type)
    response["Access-Control-Allow-Origin"] = "*"
    return response


def protected_resource(request):
    """RFC 9728: where to get a token for the MCP server."""
    return public_json({
        "resource": resource_url(request),
        "authorization_servers": [base_url(request)],
        "scopes_supported": SCOPES,
        "bearer_methods_supported": ["header"],
    })


def authorization_server(request):
    """RFC 8414: only what this login supports, unlike the OpenID configuration of allauth."""
    base = base_url(request)
    return public_json({
        "issuer": base,
        "authorization_endpoint": base + reverse("idp:oidc:authorization"),
        "token_endpoint": base + reverse("idp:oidc:token"),
        "registration_endpoint": base + reverse("idp:oidc:client_registration"),
        "revocation_endpoint": base + reverse("idp:oidc:revoke"),
        "scopes_supported": SCOPES,
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
        "token_endpoint_auth_methods_supported": app_settings.AUTH_METHODS,
        "revocation_endpoint_auth_methods_supported": app_settings.AUTH_METHODS,
        "code_challenge_methods_supported": ["S256"],
        "client_id_metadata_document_supported": True,
        "authorization_response_iss_parameter_supported": True,
    })


# Pages of the user --------------------------------------------------------------------------------


def _redirect_host(uri):
    """Where the agent takes the answer: a host, "" for a program on the user's computer, None when not allowed."""
    try:
        parsed = urlsplit(uri)
        host = parsed.hostname
    except ValueError:
        return None
    if host in LOOPBACK or parsed.scheme not in ("", "http", "https"):
        return ""
    return host if parsed.scheme == "https" else None


# The site lets Bitrix24 and amoCRM frame its pages; the page where the user allows an agent is never framed.
@method_decorator(csp_override({**settings.SECURE_CSP, "frame-ancestors": [CSP.NONE]}), name="dispatch")
class AuthorizationView(views.AuthorizationView):
    """The page where the user allows an agent."""

    def dispatch(self, request, *args, **kwargs):
        # The address has no language prefix, so LocaleMiddleware takes the default language.
        translation.activate(translation.get_language_from_request(request))
        response = super().dispatch(request, *args, **kwargs)
        # allauth returns to the agent with a plain HttpResponse, HttpResponseRedirect stays on the site. RFC 9207: the
        # agent checks who answered.
        if response.status_code == 302 and not isinstance(response, HttpResponseRedirect):
            response["Location"] = add_query_params(response["Location"], {"iss": base_url(request)})
        return response

    def get(self, request, *args, **kwargs):
        if request.GET.get("response_type") != "code" or _redirect_host(request.GET.get("redirect_uri", "")) is None:
            return respond_html_error(request, error=InvalidRequestError())
        return super().get(request, *args, **kwargs)

    def _login_required(self, request):
        """allauth lets prompt=none through for OpenID Connect; without the "openid" scope nobody checks it later."""
        response = super()._login_required(request)
        if response is None and not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        return {
            **context,
            "redirect_host": _redirect_host(self._request_info["redirect_uri"]),
            "HIDE_LANGUAGE_SELECTOR": True,
        }

    def form_valid(self, form):
        _forget_unused()
        return super().form_valid(form)


def _forget_unused():
    """Agents register themselves, so what they left behind is cleaned up when the next one is allowed."""
    Token.objects.expired().delete()
    Client.objects.filter(
        data__dcr=True, token__isnull=True, created_at__lt=timezone.now() - UNUSED_CLIENT_AGE,
    ).delete()


def _agent_tokens(user):
    return Token.objects.valid().filter(user=user, type__in=AGENT_TOKENS)


def connected_agents(user):
    """Agents the user allowed, the last active first; bots with an ID and a secret are not among them."""
    connected = {}
    for token in _agent_tokens(user).select_related("client", "user").order_by("created_at"):
        if token.is_valid():  # not after a password change
            connected[token.client_id] = {"client": token.client, "last_active": token.created_at}
    return sorted(connected.values(), key=lambda agent: agent["last_active"], reverse=True)


@login_required
def agents(request):
    """Agents the user allowed; disconnecting one deletes its tokens."""
    if request.method == "POST":
        _agent_tokens(request.user).filter(client_id=request.POST.get("client_id")).delete()
        return redirect("agents")
    return render(request, "mcp/agents.html", {
        "agents": connected_agents(request.user), "mcp_url": resource_url(request),
    })
