"""What every tool of the MCP server (server.py) is made of: its declaration, the call it gets and its refusal."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.contrib.admin.models import CHANGE, LogEntry


# Claude Code shows the model only this many characters of the server's instructions and of a tool that loads upfront
# (https://code.claude.com/docs/en/mcp, "For MCP server authors").
DESCRIPTION_LIMIT = 4096

READS = {"readOnlyHint": True}
READS_OUTSIDE = {"readOnlyHint": True, "openWorldHint": True}


def writes(*, destructive, idempotent, outside=False):
    """outside: the change reaches another service (Meta, a CRM)."""
    return {
        "readOnlyHint": False, "destructiveHint": destructive, "idempotentHint": idempotent, "openWorldHint": outside,
    }


class Refused(Exception):
    """The tool changes nothing and answers with an error."""

    def __init__(self, error, message, **details):
        super().__init__(error)
        self.payload = {"error": error, "message": message, **details}


@dataclass(frozen=True)
class Call:
    """user: whose rights the agent has. owner: the client the call is about, the user when the agent is a client's.
    A public tool has neither, it gets the HTTP request: its domain says which site is asked about."""

    user: Any
    agent: str
    owner: Any
    request: Any = None

    def owned(self, queryset, owner="owner"):
        """The rows of the client; no agent gets past this filter."""
        return queryset.filter(**{owner: self.owner})


@dataclass(frozen=True)
class Tool:
    """run(call, arguments) returns the answer or raises Refused.

    The name is <object>_<action>, so the tools of one object stand together: template_list, template_create. Only search
    and fetch are named as ChatGPT requires. title: the same for people, "Templates: create".
    The parts of a description, each from a new line (test_data.py checks the first and the last two):
    1. what the tool does, in one sentence; the admin shows it too;
    2. "Use this ...": when to call it, which similar tool to take instead, what to know before;
    3. for a tool that changes data: what to show the user before the call, and that it needs an explicit yes;
    4. "Returns ...";
    5. "Errors: ...".

    permission: the Django permission that lets a staff user's agent work with any client (any_client()). None: a public
    tool, it works without a login and shows only what everybody may see; the only public tools that change data are those
    of the guestbook (guestbook.py).
    client_key: the argument that names this client by phone, besides telegram_id. Our bots fill it in by code and hide
    a tool without it.
    description and properties may be functions of the user."""

    run: Callable
    permission: str | None
    description: str | Callable
    properties: dict | Callable
    required: tuple = ()
    annotations: dict = field(default_factory=lambda: READS)
    client_key: str = "client_phone"
    title: str = field(kw_only=True)

    @property
    def read_only(self):
        return self.annotations["readOnlyHint"]

    @property
    def public(self):
        return self.permission is None


# Tools of other apps, each app adds its own in AppConfig.ready(); server.py reads them after that.
ADDED_TOOLS = {}


def any_client(user, permission):
    """True: a staff user with the Django permission (admin groups); the agent names the client in every call.
    False: the tool works only with the user's own account, and nothing in it names a client."""
    return permission is not None and user.is_staff and (
        user.has_perm(permission) or user.has_perm(permission.replace(".view_", ".change_"))
    )


def audit(call, name, obj, arguments, flag=CHANGE):
    """Keep the change in the admin history of the object: which agent, for which client, with what arguments."""
    LogEntry.objects.log_actions(
        call.user.pk, [obj], flag,
        f"MCP {name} by {call.agent} for client {call.owner.pk}: {json.dumps(arguments, ensure_ascii=False)}",
        single_object=True,
    )


def string(description, *, max_length=100, blank=False, **extra):
    schema = {"type": "string", "description": description, "maxLength": max_length, **extra}
    return schema if blank else {"pattern": r"\S", **schema}
