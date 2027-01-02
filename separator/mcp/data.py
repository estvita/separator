"""client_read of the MCP server: data by sections, each with the Django permission that opens it for any client."""

import datetime
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist

from separator.waba.broadcasts import messages_left

from .tools import READS, Refused, Tool, any_client


SECTION_LIMIT = 100
CLIENT_PERMISSION = "users.view_user"  # opens client_read for any client
TELEGRAM_ID_RE = re.compile(r"[0-9]{1,19}")
MAX_BIGINT = 2**63 - 1


LOOKUP_ERRORS = {
    "invalid_phone": "Invalid phone number. Use international format, e.g. +77001234567.",
    "not_found": "No client with this phone number.",
    "ambiguous": "Several clients share this phone number. Request rejected.",
    "phone_not_verified": (
        "The client has not verified this phone number, so the client's data is not given out. Ask the client to "
        "verify the number in the profile, or look the client up by telegram_id."
    ),
    "invalid_telegram_id": "Invalid Telegram id: digits only, e.g. 222698505.",
    "telegram_not_found": "No client signs in with this Telegram id.",
}


def _lookup_refused(code):
    return Refused(code, LOOKUP_ERRORS[code])


def find_owner(phone_key, keys):
    """The client a staff user's agent names: keys holds the passed ones of phone_key and telegram_id."""
    if len(keys) != 1:
        raise Refused("invalid_arguments", f"Pass exactly one of {phone_key} and telegram_id")
    (key, value), = keys.items()
    return find_owner_by_telegram_id(value) if key == "telegram_id" else find_owner_by_phone(value)


def masked(keys):
    """The keys for the log: only the last digits."""
    return ",".join(f"{key}=***{digits(value)[-4:]}" for key, value in keys.items())


def digits(value):
    return "".join(ch for ch in str(value) if ch.isdigit())


def find_owner_by_phone(phone):
    """Return the only active user who verified this phone, across all sites.

    Users with the same phone who did not verify it do not count; when nobody verified it, the client is not given
    out (phone_not_verified)."""
    from phonenumber_field.phonenumber import to_python

    raw = phone.strip()
    if raw and not raw.startswith("+"):
        raw = "+" + digits(raw)
    number = to_python(raw)
    if not number or not number.is_valid():
        raise _lookup_refused("invalid_phone")
    users = get_user_model().objects.filter(phone_number=number.as_e164, is_active=True)
    owners = list(users.filter(phone_verified=True).select_related("site")[:2])
    if len(owners) > 1:
        raise _lookup_refused("ambiguous")
    if owners:
        return owners[0]
    raise _lookup_refused("phone_not_verified" if users.exists() else "not_found")


def find_owner_by_telegram_id(telegram_id):
    """Return the active user who signs in with this Telegram account (separator.telegram.login)."""
    raw = telegram_id.strip()
    # ASCII digits that fit telegram.Account.telegram_id (bigint): str.isdigit() also passes "²", which int() refuses.
    if not TELEGRAM_ID_RE.fullmatch(raw) or int(raw) > MAX_BIGINT:
        raise _lookup_refused("invalid_telegram_id")
    account = (
        apps.get_model("telegram.Account").objects
        .filter(telegram_id=int(raw), user__is_active=True).select_related("user__site").first()
    )
    if not account:
        raise _lookup_refused("telegram_not_found")
    return account.user


def portal_url(portal):
    return f"{portal.protocol}://{portal.domain}" if portal else None


def plain_value(obj, path):
    for name in path.split("__"):
        if name == "self":
            continue
        if obj is None:
            return None
        try:
            obj = getattr(obj, name)
        except ObjectDoesNotExist:  # missing reverse one-to-one, e.g. a source with no knot
            return None
    if isinstance(obj, (datetime.datetime, datetime.date, datetime.time)):
        return obj.isoformat()
    if isinstance(obj, (Decimal, uuid.UUID)):
        return str(obj)
    if obj is not None and type(obj).__name__ == "PhoneNumber":
        return obj.as_e164
    if obj is not None and type(obj).__name__ == "Bitrix":
        return portal_url(obj)
    return obj


@dataclass
class Section:
    """One block of client data: model, path to the owner and public fields only. Staff need its view permission."""

    name: str
    model: str
    owner: str
    fields: tuple
    order: tuple = ("pk",)
    related: tuple = ()
    more: Callable | None = None  # (objects, owner) -> fields to add to every row, counted for all rows at once

    @property
    def permission(self):
        return "{}.view_{}".format(*self.model.lower().split("."))

    def rows(self, owner):
        model = apps.get_model(self.model)
        value = {"pk": owner.pk, "site": owner.site_id}.get(self.owner, owner)
        queryset = model.objects.filter(**{self.owner: value})
        fields = [item if isinstance(item, tuple) else (item, item) for item in self.fields]
        related = self.related or tuple({path.rsplit("__", 1)[0] for _, path in fields if "__" in path})
        if related:
            queryset = queryset.select_related(*related)
        objects = list(queryset.order_by(*self.order)[:SECTION_LIMIT + 1])
        data = [{key: plain_value(obj, path) for key, path in fields} for obj in objects[:SECTION_LIMIT]]
        if self.more:
            data = [row | added for row, added in zip(data, self.more(objects[:SECTION_LIMIT], owner), strict=True)]
        return data, len(objects) > SECTION_LIMIT


CRM_RELATED = ("knot__line__portal", "knot__amo_source__installation__account", "knot__twenty_account")


def _crm(channel):
    """The CRM the messages of a channel go to, by its knot; None when there is no CRM."""
    knot = getattr(channel, "knot", None)
    if knot is None:
        return None
    if knot.line:
        return {
            "type": "bitrix", "portal": portal_url(knot.line.portal), "line_id": knot.line.line_id, "line": knot.line.name,
        }
    if knot.amo_source:
        return {
            "type": "amo", "account": knot.amo_source.installation.account.domain, "source": knot.amo_source.name,
        }
    if knot.twenty_account:
        account = knot.twenty_account
        return {
            "type": "twenty", "workspace": account.workspace_name, "instance_url": account.instance_url,
            "member": account.member_name,
        }
    return None


def _channel_crm(channels, owner):
    return [{"crm": _crm(channel)} for channel in channels]


def _phone_state(phones, owner):
    left = messages_left(phones, owner.site_id)
    unpaid = [phone for phone in phones if phone.knot.is_expired()]
    # The signature belongs to the owner's site: one query for all the numbers.
    signed = bool(unpaid and unpaid[0].knot.hitchhiker_text())
    return [{"broadcasts_left": left[phone.id], "hitchhiker": signed and phone in unpaid, "crm": _crm(phone)}
            for phone in phones]


def _asterx_connection(servers, owner):
    from separator.asterx.views import attach_connection_statuses

    attach_connection_statuses(servers)
    return [{"connection_status": server.connection_status} for server in servers]


SECTIONS = [
    Section("user", "users.User", "pk",
            ("name", "first_name", "last_name", "email", "phone_number", "phone_verified", "site__domain",
             "date_joined", ("site_broadcast_limit", "site__profile__broadcast_limit"))),
    Section("emails", "account.EmailAddress", "user", ("email", "verified", "primary")),
    Section("waba_accounts", "waba.Waba", "owner", ("waba_id", "subscribed")),
    Section("waba_phones", "waba.Phone", "owner",
            ("phone", "type", "waba__waba_id", ("date_end", "knot__date_end"), "calling", "call_dest",
             "calls_date_end", "web_recording", "sms_service", ("voip_extension", "sip_extensions__number"),
             ("broadcast_limit", "knot__broadcast_limit")),
            related=("waba", "sip_extensions", *CRM_RELATED), more=_phone_state),
    Section("voip_extensions", "voip.Extension", "owner", ("number", ("server", "server__domain")),
            order=("number",)),
    Section("waba_templates", "waba.Template", "waba__owner",
            ("waba__waba_id", "name", "lang", "category", "status"), order=("name", "lang")),
    Section("waba_broadcasts", "waba.TemplateBroadcast", "owner",
            (("id", "pk"), "name", "template__name", "phone__phone", "status", "recipients_count", "delivered_count", "free",
             "scheduled_at", "created_at"), order=("-created_at",)),
    Section("waba_interactives", "waba.Interactive", "owner", ("name", "type", "hashtag", "portal")),
    Section("waba_partner_apps", "waba.PartnerApp", "owner", ("name", "active", "created_at")),
    Section("waweb_sessions", "waweb.Session", "owner",
            ("phone", "status", ("date_end", "knot__date_end"), ("portal", "knot__line__portal")),
            related=CRM_RELATED, more=_channel_crm),
    Section("olx_accounts", "olx.OlxUser", "owner",
            ("olx_id", "name", "email", "phone", "status", ("date_end", "knot__date_end")),
            related=CRM_RELATED, more=_channel_crm),
    Section("olx_adverts", "olx.OlxAdvert", "olx_user__owner",
            ("olx_user__olx_id", "advert_id", "title", "status", "url", "pushup_enabled", "pushup_interval_days",
             "next_pushup_at", "last_pushup_at", "last_pushup_error"), order=("-pk",)),
    Section("bitbot_connectors", "bitbot.Connector", "owner", ("provider__name", "provider__type")),
    Section("bitbot_chatbots", "bitbot.ChatBot", "owner",
            ("name", "bot_id", "bot_type", "date_end", ("portal", "app_instance__portal")), related=("app_instance__portal",)),
    Section("bitbot_commands", "bitbot.Command", "bot__owner",
            ("bot__name", "command", "common", "hidden", "extranet")),
    Section("bitbot_command_langs", "bitbot.CommandLang", "command__bot__owner",
            ("command__bot__name", "command__command", "language", "title", "params")),
    Section("asterx_servers", "asterx.Server", "owner",
            ("name", "date_end", "setup_complete", "version", "system", ("portal", "settings__app_instance__portal")),
            related=("settings__app_instance__portal",), more=_asterx_connection),
    Section("asterx_settings", "asterx.Settings", "app_instance__portal__owner",
            (("portal", "app_instance__portal"), "default_user_id", "show_card", "crm_create", "vm_send", "smart_route",
             "timeout", "client_first", "all_statuses"), related=("app_instance__portal",)),
    Section("asterx_contexts", "asterx.Context", "server__owner", ("server__name", "context", "endpoint", "type")),
    Section("bitrix_portals", "bitrix.Bitrix", "owner", (("portal", "self"), "license", "license_expired"), order=("domain",)),
    Section("bitrix_apps", "bitrix.AppInstance", "portal__owner", ("portal", "app__name", "status")),
    Section("bitrix_users", "bitrix.User", "owner", (("portal", "bitrix"), "user_id", "admin", "active")),
    Section("bitrix_lines", "bitrix.Line", "portal__owner", ("portal", "line_id", "name", "connector__name")),
    Section("bitrix_features", "bitrix.FeatureGrant", "portal__owner",
            ("portal", "feature__name", "feature__code", "date_end")),
    Section("amo_installations", "amo.Installation", "owner",
            (("account", "account__domain"), ("account_id", "account__account_id"), ("app", "app__name"),
             ("service", "app__service"), "active", "expires_at", ("chats", "scope_id")),
            order=("account__domain", "app__name")),
    Section("amo_users", "amo.AccountUser", "user",
            (("account", "account__domain"), "amo_user_id", "created_at"), order=("account__domain", "amo_user_id")),
    Section("amo_sources", "amo.Source", "installation__owner",
            (("account", "installation__account__domain"), "name", "source_id", "is_default",
             ("service", "knot__service"), ("channel", "knot__label"), ("date_end", "knot__date_end")),
            order=("installation__account__domain", "name")),
    Section("amo_routes", "amo.Route", "installation__owner",
            (("phone", "phone__phone"), ("account", "installation__account__domain"), "routing",
             "responsible_timeout", ("recording", "phone__web_recording"), "unknown_number", ("call_dest", "phone__call_dest")),
            order=("phone__phone",)),
    Section("twenty_accounts", "twenty.TwentyAccount", "owner",
            (("workspace", "workspace_name"), "instance_url", ("member", "member_name"), "active"),
            order=("workspace_name", "pk")),
    Section("twenty_call_routes", "twenty.TwentyCallRoute", "phone__owner",
            (("phone", "phone__phone"), ("call_dest", "phone__call_dest"), ("workspace", "account__workspace_name"),
             ("instance_url", "account__instance_url"), ("member", "account__member_name"),
             ("account_active", "account__active"), "created_at"),
            order=("phone__phone",)),
    Section("bitrix_call_routes", "bitrix.CallRoute", "phone__owner",
            (("phone", "phone__phone"), ("call_dest", "phone__call_dest"), ("portal", "app_instance__portal__domain"),
             ("app", "app_instance__app__name"), "voximplant_id", "voximplant_reg_id", "created_at"),
            order=("phone__phone",)),
    Section("telegram_account", "telegram.Account", "user", ("telegram_id", "username", "name", "created")),
    Section("telegram_bots", "telegram.Bot", "owner",
            ("username", "bot_id", "is_active", "is_managed", "can_connect_to_business", ("date_end", "knot__date_end"),
             ("portal", "knot__line__portal"), "created"),
            order=("username",), related=CRM_RELATED, more=_channel_crm),
]


def _ai_agents(owner):
    from .auth import connected_agents

    return [
        {"name": agent["client"].name or agent["client"].pk, "last_login": agent["last_active"].isoformat()}
        for agent in connected_agents(owner)
    ]


# Sections that need more than a query: the permission a staff user needs and the builder, called with the owner.
BUILT_SECTIONS = {
    "ai_agents": ("allauth_idp_oidc.view_token", _ai_agents),
}


CRM_NOTE = (
    "crm: the CRM the channel's messages go to (null: none): type bitrix (portal, line_id and line: the open line), amo "
    "(account, source: the lead source) or twenty (workspace, instance_url, member)"
)


# One line per section for the description of client_read: enough to choose the sections. Claude Code cuts a description of a
# tool that loads upfront at DESCRIPTION_LIMIT characters (tools.py).
SECTION_DESCRIPTIONS = {
    "user": "profile: name, email, phone, phone_verified, site",
    "emails": "email addresses, verified or not",
    "ai_agents": "AI agents connected to this MCP server",
    "waba_accounts": "WhatsApp Business accounts (waba_id)",
    "waba_phones": "WhatsApp Cloud API numbers: type, paid periods, where calls go, broadcasts_left, CRM",
    "voip_extensions": "SIP extensions: number, server",
    "waba_templates": "WhatsApp templates: name, lang, category, status (with the text: template_list)",
    "waba_broadcasts": "template broadcasts: id, status, recipients, delivered",
    "waba_interactives": "interactive WhatsApp messages: name, type, hashtag, portal",
    "waba_partner_apps": "partner apps for WhatsApp onboarding",
    "waweb_sessions": "WhatsApp Web numbers: status, end date, CRM",
    "olx_accounts": "OLX accounts: status, end date, CRM",
    "olx_adverts": "OLX adverts and their automatic push-ups",
    "bitbot_connectors": "AI providers of BitBot",
    "bitbot_chatbots": "BitBot chat bots: type, end date, portal",
    "bitbot_commands": "commands of BitBot chat bots",
    "bitbot_command_langs": "titles of BitBot commands by language",
    "asterx_servers": "AsterX PBX servers: version, end date, connection now",
    "asterx_settings": "AsterX call handling settings by portal",
    "asterx_contexts": "AsterX dial contexts and their include/exclude rules",
    "bitrix_portals": "Bitrix24 portals: address, license",
    "bitrix_apps": "apps installed on the Bitrix24 portals (live state: bitrix_check)",
    "bitrix_users": "Bitrix24 users linked to the client",
    "bitrix_lines": "Bitrix24 open lines: portal, line id, name, connector",
    "bitrix_features": "paid features of the Bitrix24 portals, end dates",
    "amo_installations": "amoCRM accounts with our apps (live state: amo_check)",
    "amo_users": "amoCRM users linked to the client",
    "amo_sources": "amoCRM lead sources and the channels that write to them",
    "amo_routes": "WhatsApp numbers whose calls ring in the amoCRM widget",
    "twenty_accounts": "connections to Twenty workspaces",
    "twenty_call_routes": "WhatsApp numbers whose calls a Twenty workspace answers",
    "bitrix_call_routes": "WhatsApp numbers whose calls go to Bitrix24 telephony, their SIP lines",
    "telegram_account": "Telegram account the client signs in with",
    "telegram_bots": "Telegram bots connected as a channel: state, end date, CRM",
}


# What the fields of a section mean: the answer carries it in `notes`, only for the sections it holds.
SECTION_NOTES = {
    "user": (
        "phone_verified: the client confirmed the phone. site_broadcast_limit: default free broadcast messages per month "
        "for a number of the site; 0 = unlimited"
    ),
    "ai_agents": (
        "As on the page /users/agents/ of the profile, where the client disconnects them. name: the agent's own words. "
        "last_login: a working agent renews its login about every hour. A missing agent is not connected: it was never "
        "allowed, was disconnected, was not used for 90 days or lost its login with a new password; the client connects "
        "it again. Bots that log in with an ID and a secret are not listed"
    ),
    "waba_phones": (
        "type: cloud (Cloud API; WhatsApp calls can be routed to CRM, PBX or SIP) or app "
        "(Coexistence: the number also works in the WhatsApp Business app; calls work only in the WhatsApp app "
        "and cannot be connected to CRM, PBX or SIP, whatever calling and call_dest say). "
        "date_end is the messaging subscription; calls_date_end is the paid period of calls "
        "for any call_dest. "
        "hitchhiker: date_end has passed, but the number keeps working for free in text mode: texts from the CRM reach "
        "the client with our signature, texts of clients reach the CRM; files in both directions, templates and "
        "interactive messages from the CRM are not delivered until the tariff is renewed. With date_end passed and "
        "hitchhiker false no messages pass between WhatsApp and the CRM. "
        "When call_dest is ext or b24, calls are routed to voip_extension; with b24 the extension "
        "is a SIP line of the portal in bitrix_call_routes. call_dest amo or "
        "twenty: calls ring in the browser softphone (/waba/phone/ and the amoCRM widget or the Twenty app; see "
        "softphone_call_list); "
        "web_recording: the softphone records answered calls. "
        "broadcasts_left: how many broadcast messages the number may still send this calendar month (null: no limit); "
        "name it before the user prepares a broadcast. "
        "broadcast_limit: free broadcast messages per calendar month while date_end has passed "
        "(null = site_broadcast_limit of the user section, 0 = unlimited); with a paid date_end broadcasts have no limit. "
        + CRM_NOTE + "; calls go by call_dest, not by crm"
    ),
    "waba_broadcasts": (
        "id: for broadcast_read and broadcast_cancel. free: sent within the free limit with an unpaid number, without "
        "delivery tracking (delivered_count stays 0)"
    ),
    "waweb_sessions": CRM_NOTE,
    "olx_accounts": CRM_NOTE,
    "olx_adverts": (
        "Automatic push-ups, paid from the OLX account, run only with pushup_enabled, pushup_interval_days above 0 and a "
        "date_end of the OLX account that has not passed. last_pushup_at: the latest successful one; last_pushup_error: "
        "OLX's answer to the latest attempt, empty after a success"
    ),
    "asterx_servers": (
        "connection_status now: connected, disconnected (our module on the PBX has no connection to us) or not_installed "
        "(setup is not complete)"
    ),
    "bitrix_apps": (
        "status: outcome of our latest request to the portal, not a live check: 200 success, another HTTP code is the "
        "portal's refusal, 0 no requests yet, any other number below 200 (negative too) means the portal could not be "
        "reached"
    ),
    "amo_installations": (
        "expires_at: access token expiry; the token is renewed at the next request, so a past date alone is not a "
        "fault (amo_check shows whether the token works). chats: Chats API scope; empty means the chat channel "
        "is not connected"
    ),
    "amo_sources": (
        "source_id: its id in amoCRM. is_default: manager messages through a source of no number go out from it. "
        "service/channel/date_end: the channel writing to the source (WABA number, WhatsApp Web, OLX account) and its "
        "paid period; empty channel means no channel is linked"
    ),
    "amo_routes": (
        "The route works only while call_dest is amo. routing: all (every operator) or responsible (responsible user "
        "first for responsible_timeout seconds). unknown_number (call from a number without a contact): nothing, contact "
        "(create one) or unsorted (incoming lead in Unsorted)"
    ),
    "twenty_accounts": "One connection per workspace member",
    "twenty_call_routes": (
        "The members of the workspace answer the calls; member: the connection that receives the call log. The route "
        "works only while call_dest is twenty"
    ),
    "bitrix_call_routes": (
        "app: our app installed on the portal. voximplant_id and voximplant_reg_id: the number's SIP line on that portal "
        "(voximplant.sip.add ID and REG_ID; empty means not registered). The portal needs no open line of the number; the "
        "route works only while call_dest is b24"
    ),
    "telegram_account": "name: first and last name with @username. Empty when Telegram is not linked",
    "telegram_bots": (
        "is_active: webhook set. is_managed: created through our manager bot. can_connect_to_business: Business mode in "
        "@BotFather. " + CRM_NOTE
    ),
}


def add_sections(sections, built, descriptions, notes):
    """Sections of another app, added in its AppConfig.ready()."""
    SECTIONS.extend(sections)
    BUILT_SECTIONS.update(built)
    SECTION_DESCRIPTIONS.update(descriptions)
    SECTION_NOTES.update(notes)


def permitted_sections(user):
    """Section names the user may request, in response order: all of the own account, those of the permissions of any
    client."""
    permissions = {section.name: section.permission for section in SECTIONS}
    permissions |= {name: permission for name, (permission, _) in BUILT_SECTIONS.items()}
    if not any_client(user, CLIENT_PERMISSION):
        return list(permissions)
    return [name for name, permission in permissions.items() if any_client(user, permission)]


def client_data(call, arguments):
    """The requested sections, or all permitted ones."""
    wanted = arguments.get("sections", permitted_sections(call.user))
    data = {}
    truncated = []
    for section in SECTIONS:
        if section.name not in wanted:
            continue
        rows, cut = section.rows(call.owner)
        data[section.name] = (rows[0] if rows else None) if section.name == "user" else rows
        if cut:
            truncated.append(section.name)
    for name, (_, build) in BUILT_SECTIONS.items():
        if name in wanted:
            data[name] = build(call.owner)
    if truncated:
        data["truncated"] = {"sections": truncated, "limit": SECTION_LIMIT}
    # Last: a bot that cuts a long answer loses the explanations, not the data.
    data["notes"] = {name: SECTION_NOTES[name] for name in data if name in SECTION_NOTES}
    return data


def _description(user):
    lines = "\n".join(f"- {name}: {SECTION_DESCRIPTIONS[name]}" for name in permitted_sections(user))
    return (
        "Read the client's data by sections.\n"
        "Use this first: the other tools take ids and numbers from it. Request only the sections you need in `sections`; "
        "omit it to get every section below.\n"
        "Returns the sections, truncated (those cut to the limit) and notes, which explain the fields: read them before "
        "you draw conclusions.\n"
        "Sections:\n" + lines + "\n"
        "Errors: invalid_arguments."
    )


def _properties(user):
    return {"sections": {
        "type": "array",
        "items": {"type": "string", "enum": permitted_sections(user)},
        "uniqueItems": True,
        "description": "Sections to return. Omit to get every section.",
    }}


DATA_TOOLS = {
    "client_read": Tool(
        run=client_data, permission=CLIENT_PERMISSION, description=_description, properties=_properties,
        annotations=READS, client_key="phone", title="Client: read the data",
    ),
}
