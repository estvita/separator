# MCP server for AI agents

An AI agent of a client works with the client's own account: channels, message templates, broadcasts and calls.
An agent of a staff member also works with any client within the staff user's Django permissions.

- Address: `https://<domain>/mcp`; each domain logs in to its own accounts
- Protocol: MCP `2026-07-28` and `2025-11-25`, Streamable HTTP, stateless, JSON responses. The official `mcp` library
  speaks it (`separator/mcp/server.py`); this repository only declares the tools
- Login: OAuth by the MCP authorization specification, for everybody (`separator/mcp/auth.py`, `allauth.idp.oidc`). The API tokens of
  Django REST framework open the rest of the API, not `/mcp`

## 1. Connect an agent

A person gives the agent the address, opens the link the agent shows, signs in and presses "Allow". Nothing is prepared
beforehand, and any agent with MCP support will do: it registers itself. The page "AI agents" of the profile
(`/users/agents/`) shows the address and the connected agents and disconnects them.

Claude Code: `claude mcp add --transport http separator https://<domain>/mcp`, then `/mcp` → Authenticate.

- Connecting, the list of tools and the calls of public tools (section 3) need no login (`is_open()` in
  `separator/mcp/server.py`). Everything else without a token gets 401 with the address of the login: the agent asks the
  person to sign in and repeats the call. An agent with a wrong or expired token gets 401 to everything.
- A person who opens the address in a browser (GET with `text/html` in `Accept`, no token) is sent to the page "AI agents".
- ChatGPT asks to sign in only by its own marks: `securitySchemes` in `_meta` of every tool (a draft of MCP, SEP-1488) and
  `mcp/www_authenticate` in the body of the 401. Other agents ignore both and read the status and `WWW-Authenticate`.
- The list and the instructions before the login are those of a client. The agent is told not to keep this list
  (`ttlMs: 0`); an agent of a staff user that keeps it anyway, or the instructions, connects again after the login.
- An access token lives an hour, the agent renews it by itself. After 90 days without use the login ends.
- Disconnecting, deactivating the user and a new password end the login at once.
- An agent whose user stops being staff keeps only that user's own data.

## 2. Connect your own bot

A bot has no browser: it logs in with an ID and a secret (OAuth client credentials).

1. Admin → Users → add a user for the bot: `is_staff` on, `is_superuser` off, no password. Put it into a group with the
   permissions of sections 3 and 4.
2. Admin → OpenID Connect IdP → Clients → Add: a name (it goes to the logs and the admin history) and the
   bot's user as Owner; the other fields are filled in. Copy the secret at once, it is shown only here.
3. Give the bot the address, the ID and the secret. In Python the `mcp` library does the rest:

```python
import asyncio

from mcp import Client
from mcp.client.auth.extensions.client_credentials import ClientCredentialsOAuthProvider
from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client
from mcp.shared.auth import OAuthToken

SITE = "https://<domain>"
CLIENT_ID = "<id>"
CLIENT_SECRET = "<secret>"


class TokenStorage:
    """Keeps the token while the bot runs; the library gets a new one when the server refuses it."""

    tokens = None

    async def get_tokens(self):
        # No token yet: a wrong one makes the server answer 401, and the library logs in.
        return self.tokens or OAuthToken(access_token="none")

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return None

    async def set_client_info(self, client_info):
        pass


storage = TokenStorage()  # one for all connections of the bot


async def main():
    auth = ClientCredentialsOAuthProvider(f"{SITE}/mcp", storage, CLIENT_ID, CLIENT_SECRET, issuer=SITE)
    async with create_mcp_http_client(auth=auth) as http:
        async with Client(streamable_http_client(f"{SITE}/mcp", http_client=http)) as client:
            for tool in (await client.list_tools()).tools:
                print(tool.name, list(tool.input_schema["properties"]))


asyncio.run(main())
```

The bot must log in before it asks for the list of tools. The list is open (section 1), so without a token there is no 401,
the library does not log in, and the bot gets the list of a client: no tool in it has `client_phone` or `telegram_id`. In
another language send any wrong token with the first request, or get a token before it. After the login `get_client`
in the list has the arguments `phone` and `telegram_id`, if the bot's user has the permission `users.view_user`.

One bot = one user = one client. To revoke access, delete the client or deactivate the user.

## 3. Tools

One set for everybody, and every agent sees all of it, before the login too. A tool works in one of two ways (`any_client()` in
`separator/mcp/tools.py`):

- with the user's own account: for a client, and for a staff user without the permission of the tool. Nothing in the tool
  names a client;
- with any client: for a staff user with the permission. Every call names the client: `client_phone` (`phone` in
  `get_client`), found only if the client verified it, or `telegram_id`, exactly one of them.

A `change` permission also opens what needs the `view` one.

A public tool (`permission=None`) works without a login, knows no client and shows only what the site shows to every
visitor. The site app registers `get_prices`, `search`, and `fetch` from `separator/mcp/site.py`.

| Tool | Does | Permission for any client |
|---|---|---|
| `get_client` | the client's data by sections (section 4) | `users.view_user` |
| `get_phone_status` | a WhatsApp number in Meta | `waba.view_phone` |
| `get_waba_status` | a WhatsApp Business account in Meta | `waba.view_waba` |
| `get_sip_status` | SIP registration of a number: Meta, our SIP server, Bitrix24 | `waba.view_phone` |
| `get_call_permission` | whether a WhatsApp user may be called | `waba.view_phone` |
| `get_amo_calls` | calls of a number in the amoCRM widget | `waba.view_webcall` |
| `get_softphone_calls` | calls of a number in the browser softphone | `waba.view_webcall` |
| `get_amo_status` | the client's apps in an amoCRM account | `amo.view_installation` |
| `get_bitrix_status` | a Bitrix24 portal: access of our apps, open lines, connectors of the client's channels | `bitrix.view_appinstance` |
| `list_templates` | message templates with their text, parameters and buttons | `waba.view_template` |
| `sync_templates` | **changes**: reloads the templates of an account from Meta | `waba.change_template` |
| `create_template` | **changes**: creates a template in Meta and sends it for review | `waba.add_template` |
| `edit_template` | **changes**: replaces the parts of a template in Meta and sends it for review again | `waba.change_template` |
| `delete_template` | **changes**: deletes one language of a template in Meta | `waba.delete_template` |
| `preview_broadcast` | checks a WhatsApp broadcast before the launch: text, recipients, limit | `waba.add_templatebroadcast` |
| `launch_broadcast` | **changes**: sends a broadcast now or at a time | `waba.add_templatebroadcast` |
| `get_broadcast` | a broadcast: recipients by status, errors | `waba.view_templatebroadcast` |
| `cancel_broadcast` | **changes**: cancels a broadcast that has not started | `waba.change_templatebroadcast` |

An app of its own can add tools: it puts them into `ADDED_TOOLS` (`separator/mcp/tools.py`) and its `get_client` sections in with
`add_sections()` (`separator/mcp/data.py`) in `AppConfig.ready()`.

The arguments, the answer and the errors of a tool are in its description (`tools/list`). A description holds at most 4096
characters (`DESCRIPTION_LIMIT` in `separator/mcp/tools.py`, checked by a test), like the instructions of the server: Claude
Code cuts longer ones. Its first sentences say when to use this tool and not a similar one. An error of a tool is an answer
with `isError: true` and `{error, message}`; it changes nothing. A call that names a client without the permission is
refused with `invalid_arguments`.

### Turning tools off

Admin → MCP → MCP settings → a site: every tool is on, only for staff, or off. A change works at once on every node,
without a deploy. An agent may show a closed tool for up to an hour more (it keeps the list), but a call gets
`tool_disabled`. The page only closes tools: one that needs a login cannot be opened to everybody there.

Every site has its own settings; the site is the one whose address the agent was given. A site without settings has every
tool on. An address that is no site's domain (an alias) has the settings of the default site (`SITE_ID`). The permissions
of users are the same on every site.

All settings are one JSON field (`Settings.data` in `separator/mcp/models.py`), so a new one needs no migration, only a
key and its field in `SettingsForm` (`separator/mcp/admin.py`).

## 4. Sections of `get_client`

The description of the tool has one line per section, to choose the sections by. What the fields mean is in `notes` of the
answer (`{section: text}`), only for the sections it holds. So a new section needs a line in `SECTION_DESCRIPTIONS` and,
when its fields do not speak for themselves, a text in `SECTION_NOTES` (`separator/mcp/data.py`).

The own account gives every section; about any client a staff user gets the sections of the permissions. A section comes
whole: there are no other permissions for its single fields.

| Permission | Section |
|---|---|
| `users.view_user` | `user` (also opens the tool) |
| `account.view_emailaddress` | `emails` |
| `allauth_idp_oidc.view_token` | `ai_agents` |
| `waba.view_waba` | `waba_accounts` |
| `waba.view_phone` | `waba_phones` |
| `voip.view_extension` | `voip_extensions` |
| `waba.view_template` | `waba_templates` |
| `waba.view_templatebroadcast` | `waba_broadcasts` |
| `waba.view_interactive` | `waba_interactives` |
| `waba.view_partnerapp` | `waba_partner_apps` |
| `waweb.view_session` | `waweb_sessions` |
| `olx.view_olxuser`, `olx.view_olxadvert` | `olx_accounts`, `olx_adverts` |
| `bitbot.view_connector`, `bitbot.view_chatbot`, `bitbot.view_command`, `bitbot.view_commandlang` | `bitbot_connectors`, `bitbot_chatbots`, `bitbot_commands`, `bitbot_command_langs` |
| `asterx.view_server`, `asterx.view_settings`, `asterx.view_context` | `asterx_servers`, `asterx_settings`, `asterx_contexts` |
| `bitrix.view_bitrix`, `bitrix.view_appinstance`, `bitrix.view_user`, `bitrix.view_line`, `bitrix.view_featuregrant`, `bitrix.view_callroute` | `bitrix_portals`, `bitrix_apps`, `bitrix_users`, `bitrix_lines`, `bitrix_features`, `bitrix_call_routes` |
| `amo.view_installation`, `amo.view_accountuser`, `amo.view_source`, `amo.view_route` | `amo_installations`, `amo_users`, `amo_sources`, `amo_routes` |
| `twenty.view_twentyaccount`, `twenty.view_twentycallroute` | `twenty_accounts`, `twenty_call_routes` |
| `telegram.view_account`, `telegram.view_bot` | `telegram_account`, `telegram_bots` |

Secrets (tokens, keys, passwords, PIN, SIP passwords, webhooks, the files themselves) are never returned.

## 5. Parts of `get_sip_status`

External responses are returned as received, without interpretation (except `routing_roles`); their meaning belongs to the agent instructions.
A failed part holds `{error, message}` or `{error, status, details}`, the other parts are still returned.

| Part | Source |
|---|---|
| `subscription` | our database: `date_end`, `expired` of our paid period |
| `call_dest` | our database: `b24`, `ext`, `pbx`, `disabled` |
| `meta` | Meta `GET /<phone_number_id>/settings` without SIP credentials |
| `routing_roles` | Meta `GET /<phone_number_id>/routing_roles`, the one interpreted part: `{"enabled": false}` when the number has no Conversation Routing (Meta error 100), otherwise `{"enabled": true, "roles": [...], "is_standby": ...}`; without the `calls` role calls do not reach us |
| `proxy` | our SIP server `GET https://<server>/status.php?user=<extension>@<server>` |
| `bitrix` | Bitrix24 REST `voximplant.sip.status` with the number's `REG_ID` |
| `bitrix_connector` | Bitrix24 REST `voximplant.sip.connector.status`: the SIP connector of the portal of the number's line (`PAID`, `PAID_DATE_END` only when paid, `FREE_MINUTES`); `PAID=false` with `FREE_MINUTES=0` means calls over SIP lines in Bitrix24, outbound ones included, do not work until the client pays for the SIP connector |

## 6. WhatsApp broadcasts

They follow the rules of the page `/waba/broadcast/` (`separator/waba/broadcasts.py`). The order of the conversation is in
the server's instructions (`BROADCAST_INSTRUCTIONS`), for the agents whose user may launch:

1. The user asks how to send a broadcast. The agent names the numbers and how many messages each may still send this month
   (`broadcasts_left` in `waba_phones`; `null`: no limit) and asks which one to send from.
2. The user chooses a template of this number's account, then gives the recipients and the variables.
3. `preview_broadcast` shows the text, the number of recipients and those skipped. It saves and sends nothing.
4. After an explicit yes, `launch_broadcast` with the same arguments. It checks everything again.

- The server cannot know whether the user was asked: the order and the yes are the agent's part. The limit is the server's:
  a broadcast that does not fit gets `limit_exceeded` with `broadcasts_left`.
- The broadcast belongs to the client: it is on the page of the client's account, not of the staff user. So for a staff
  user both tools answer with `client` (name and email, or phone without an email), and the agent names it before the yes.
- `variables` are named as in `list_templates`: for all recipients, for each one, or both (the recipient's own win).
- The same broadcast (number, template, values, recipients, time) launched again within 10 minutes is not sent: the answer
  is the first one with `created: false`. To send it again on purpose, wait.
- Up to 1000 recipients in a call; longer lists go to the site's page as a CSV file.
- `scheduled_at` has the UTC offset and is at most 28 days ahead: Meta keeps an uploaded file for 30.
- A file of the header comes only by a public `https` link, up to 25 MB; addresses of internal networks are refused, after
  redirects too.
- A template with a carousel, a coupon code or products is refused: the send form does not fill these in either.
- `cancel_broadcast` works until the sending starts.

## 7. Limits and logs

- 120 requests per minute per user, whatever the number of their agents (HTTP 429 with `Retry-After`); requests without a login are not
  counted: like the pages of the site, they give only what is public
- 100 records per section (`truncated` lists cut sections), 50 templates, 20 calls
- Requests with an `Origin` header are rejected (403): agents are not web pages
- Every call is a log line: `mcp <tool> user=<id> agent='<name>' client=<id> result=<ok or the error>`; a public tool has
  `client=-`, without a login also `user=None`
- Every change is in the admin history of the object (`LogEntry`): the user, the agent, the client and the arguments
- The record of an agent that registered itself and has no login left is deleted when it is older than 30 days

## 8. Discovery

Catalogs and agents that know only the domain find the server by `/.well-known/ai-catalog.json`,
`/.well-known/mcp/server-card.json` and `/mcp/server-card` (one card, `_card()` in `separator/mcp/server.py`; the name in
it is made of the domain: `com.example/whatsapp-broadcast` for `example.com`), the login by
`/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server`. The web server and a CDN in front of it must let
programs reach `/mcp`, `/identity/o/` and `/.well-known/`.

## 9. Security notes

- Data contains text written by other people (template names, adverts, messages). If the agent has other tools, treat this
  data as untrusted input.
- For a bot that talks to clients the server trusts the bot about who the client is. The bot's code, not the model, must
  fill `client_phone` or `telegram_id` with the number or account the person really calls or writes from. A tool the bot's
  user has no permission for comes without these arguments and works with the account of the bot's user: the bot must hide
  it.
- Before a tool that changes data the agent tells the person what will change and gets a clear yes; better when the
  agent's code enforces it.
- `allauth` reads the description of an agent that names itself by a URL only from public addresses (`Adapter`).
