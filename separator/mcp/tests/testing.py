"""An AI agent for the tests of the MCP server: a token of its user and requests to /mcp."""

import json
import secrets
from datetime import timedelta

from allauth.idp.oidc.models import Client, Token
from django.utils import timezone
from rest_framework.test import APIClient

from ..server import PROTOCOL_VERSIONS


URL = "/mcp"
RESOURCE = f"https://testserver{URL}"
META = {
    "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSIONS[0],
    "io.modelcontextprotocol/clientCapabilities": {},
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
}


def make_token(user, client, resource=RESOURCE):
    """The value of a new access token, as the login gives it to an agent."""
    value = secrets.token_urlsafe(32)
    token = Token(
        type=Token.Type.ACCESS_TOKEN, client=client, user=user, expires_at=timezone.now() + timedelta(hours=1),
    )
    token.set_value(value)
    token.set_scopes(["mcp"])
    token.set_resources([resource])
    token.set_user_auth_hash()
    token.save()
    return value


class Agent:
    """The agent the user allowed; without a user it sends the given Authorization header, or none."""

    def __init__(self, user=None, authorization=None, name="Test agent"):
        self.http = APIClient()
        self.http.defaults["HTTP_ACCEPT"] = "application/json, text/event-stream"
        if user:
            self.client = Client.objects.create(name=name, scopes="mcp")
            self.key = make_token(user, self.client)
            authorization = f"Bearer {self.key}"
        if authorization:
            self.http.credentials(HTTP_AUTHORIZATION=authorization)

    def post(self, method, params=None, msg_id=1, url=URL, **headers):
        params = {**(params or {}), "_meta": META}
        sent = {"HTTP_MCP_PROTOCOL_VERSION": PROTOCOL_VERSIONS[0], "HTTP_MCP_METHOD": method}
        if method == "tools/call":
            sent["HTTP_MCP_NAME"] = params["name"]
        body = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}
        return self.http.post(url, body, format="json", **{**sent, **headers})

    def rpc(self, method, params=None):
        response = self.post(method, params)
        assert response.status_code == 200, (response.status_code, response.content)
        return response.json()["result"]

    def call(self, name, /, **arguments):
        """(the answer of the tool, whether it is an error)"""
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"], result
        return result["structuredContent"], result["isError"]

    def tools(self):
        return {tool["name"]: tool for tool in self.rpc("tools/list")["tools"]}
