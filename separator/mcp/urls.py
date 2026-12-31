"""Addresses of the MCP server and of the login of AI agents, without a language prefix. The page "AI agents" is in
config/urls.py with the other pages of the user."""

from allauth.idp.oidc import views as oidc_views
from django.urls import include, path

from . import auth, server


# allauth finds its views by these names; its other pages (device codes, OpenID) are not served.
oidc_patterns = [
    path("identity/o/authorize", auth.AuthorizationView.as_view(), name="authorization"),
    path("identity/o/api/token", oidc_views.token, name="token"),
    path("identity/o/api/revoke", oidc_views.revoke, name="revoke"),
    path("identity/o/api/clients", oidc_views.client_registration, name="client_registration"),
]

urlpatterns = [
    # "mcp" is the address of the server; "mcp/" is the one agents used before the OAuth login.
    path("mcp", server.serve, name="mcp"),
    path("mcp/", server.serve),
    path(".well-known/ai-catalog.json", server.catalog),
    path(".well-known/mcp/server-card.json", server.server_card),
    path("mcp/server-card", server.server_card),  # the address the standard reserves for the card
    path(".well-known/oauth-protected-resource", auth.protected_resource),
    path(".well-known/oauth-protected-resource/mcp", auth.protected_resource),
    path(".well-known/oauth-authorization-server", auth.authorization_server),
    path("", include(([path("", include((oidc_patterns, "oidc")))], "idp"))),
]
