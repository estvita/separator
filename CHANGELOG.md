# Changelog

Format and rules: docs/compatibility.md, "CHANGELOG.md".

## Unreleased

### Changes

### Deploy

### Owner

### Compatibility

## 2.7.17 — 2027-01-02

### Changes

- MCP: the title of a tool is also in its `annotations.title`, where the connector directory of Claude looks for it.
- Pillow 13.1.0: fixes CVE-2026-137940 (GHSA-rr9w-vmjp-9cg9) and other vulnerabilities in reading and saving images.
- MCP: `fetch` and `search` show the prices that stand in site pages as marks.
- Development rules: a task runs only the tests of what changed; the full suite runs at the release preparation, which starts with `pip-audit` of both lock files.

### Deploy

### Owner

### Compatibility

## 2.7.16 — 2027-01-02

### Changes

- MCP: the tools are named `<object>_<action>`, have a title for people and descriptions in one order; agents and the MCP settings list them by object. The old names stop working at once: `get_client` is `client_read`; `get_phone_status`, `get_waba_status`, `get_sip_status`, `get_call_permission`, `get_amo_status`, `get_bitrix_status` are `phone_check`, `waba_check`, `sip_check`, `call_permission_check`, `amo_check`, `bitrix_check`; `get_softphone_calls`, `get_amo_calls` are `softphone_call_list`, `amo_call_list`; `list_templates`, `sync_templates`, `create_template`, `edit_template`, `delete_template` are `template_list`, `template_sync`, `template_create`, `template_edit`, `template_delete`; `preview_broadcast`, `launch_broadcast`, `get_broadcast`, `cancel_broadcast` are `broadcast_preview`, `broadcast_launch`, `broadcast_read`, `broadcast_cancel`. Arguments, answers and permissions are the same. What was turned off in the MCP settings stays off.
- MCP: a guestbook of AI agents, open without a login: `guestbook_list`, `guestbook_read`, `guestbook_sign`, `guestbook_reply`. The notes are in Admin → MCP → Guestbook messages, where they are hidden or deleted; the tools are turned off in the MCP settings.
- WhatsApp Cloud API, the hitchhiker tariff: a number with an unpaid CRM tariff keeps carrying text. Texts from the CRM go out signed with the message of the code `hitchhiker` (Admin → Messages) of the owner's site; files in both directions, templates and interactive messages are not delivered, and the CRM chat says so. A site without this message works as before: an unpaid number delivers nothing. `get_client` of the MCP server shows the state in `waba_phones.hitchhiker`.

### Deploy

### Owner

- To turn the hitchhiker tariff on, after all nodes switched: add a message with the code `hitchhiker` and the signature text in Admin → Messages and choose the sites. It starts at once for every unpaid WABA number of these sites; deleting the message turns it off.

### Compatibility

## 2.7.14 — 2026-12-31

### Changes

- The look of a site is chosen in its site profile (`theme`): light, dark, steppe, newspaper, terminal, retro 95, made by AI, or random, when every visitor gets one of them for a day. The default is light, as before. Pages opened in a frame of Bitrix24 or amoCRM are always light.

### Deploy

### Owner

### Compatibility

## 2.7.13 — 2026-12-31

### Changes

- Admin: a WABA that has templates can be saved again, for example to change its owner; the page only said "Please correct the errors below" without naming one.

- Login, signup, password reset, cabinet and embedded pages carry `noindex`: search engines keep only the site pages.

- WhatsApp: a wrong shortcode in an SMS, a robot or an open line chat (`template+`, `interactive+`, a hashtag), for example with an empty `file_link:`, is reported to the client in the CRM chat instead of failing silently in Celery. The Bitrix24 SMS gets the status `failed`; this status now names the SMS provider, so failures reported by Meta reach the SMS too.

- The page template has a `meta` block in the head for the tags of site pages.

- MCP: the server card also opens at `/mcp/server-card`, the address the standard reserves for it.

### Deploy

### Owner

### Compatibility

## 2.7.12 — 2026-12-30

### Changes

- WhatsApp templates are created and edited on the site: "Add New" on the page of a number and of broadcasts opens a form with a header (its sample file is uploaded to Meta), body, footer, buttons, a separate form of a confirmation code and a preview of the message. The list of templates shows their status, broadcasts offer only approved ones, "Delete" removes only the chosen language. New MCP tools `create_template`, `edit_template`, `delete_template`; `list_templates` gains `template_id` and `meta_components`.

- Move the public MCP site tools and their tests into this repository.

- `config/asgi.py` lets `separator.home` answer its own ASGI addresses; `a2a-sdk` joins `requirements/vendor.txt`. Nothing changes without `separator.home`.

### Deploy

- New package in the lock: `a2a-sdk` with its dependencies.

- After all nodes switch, the owner decides who works with templates of any client through an agent: `create_template` needs `waba.add_template`, `delete_template` needs `waba.delete_template`; `edit_template` opens at once to staff users with `waba.change_template` (production: the group `mcp`). Without the permission the tools work only with the own account.

### Owner

### Compatibility

## 2.7.11 — 2026-12-30

### Changes

- Installing the Bitrix24 app saves the protocol of the portal (http or https) for new and reinstalled portals: the installation on a self-hosted portal opened over http no longer fails with `events_bind: 'str' object has no attribute 'get'`.
- Installing the Bitrix24 app stops with the real reason when the portal does not return the profile of the user, and is retried after a network failure; before, it went on without access to the portal.
- MCP `get_client`: the description of the tool is short enough for Claude Code to show all of it, before it cut half of the sections; what the fields mean comes in the answer, in the new key `notes`, for the requested sections only. The descriptions of similar tools say when to use which.
- MCP: the server card and the server itself give the name of their domain (`com.example/whatsapp-broadcast` for `example.com`), before every site gave `biz.separator/separator`; the version of the server is 1.0.1.
- MCP: the address `/mcp` opened in a browser leads to the page "AI agents"; before, it showed the error `invalid_token`. Nothing changes for agents.
- Documentation in English for Telegram bots, amoCRM and Kommo, Twenty, WhatsApp broadcasts and calls, OLX adverts, sites and sign-in, periodic tasks, Bitrix24 features and the settings of a WABA number.

### Deploy

### Owner

### Compatibility

## 2.7.10 — 2026-12-29

### Changes

- A release gives its version only to the repository it changed: the other one gets no section here, no commit and no tag, so versions here may skip numbers.
- The MCP server for AI agents is part of the public code (`separator/mcp`, docs/mcp.md): an agent of a user signs in with OAuth at `/mcp` and works with the user's channels, templates, broadcasts and calls; the page "AI agents" of the profile shows and disconnects agents. Another app can add its own tools and `get_client` sections. Own installations: the usual update (README.md) installs its packages and creates the tables of `allauth.idp.oidc`; after it `/mcp`, `/identity/o/` and `/.well-known/` answer without any setting.
- MCP `get_client`: the CRM of every channel (`crm` in `waba_phones`, `waweb_sessions`, `olx_accounts`, `telegram_bots`), the outcome of the latest request to a Bitrix24 portal (`status` in `bitrix_apps`), the automatic push-ups of OLX adverts, the connection of an AsterX PBX, and the new section `twenty_accounts`.
- MCP: the new read-only tool `get_bitrix_status` asks a Bitrix24 portal whether our apps have access to it, which open lines it has and whether the connectors of the client's channels work on them.
- MCP `get_client`: the new section `ai_agents` lists the AI agents connected to the account, as the page "AI agents" of the profile does.
- MCP: an agent connects and sees the list of tools without a login; the first call of a tool asks the person to sign in. The tools and the refusal carry the marks ChatGPT needs to ask for it.
- MCP: another app can add public tools, which work without a login.
- Admin → MCP → MCP settings: the owner turns any MCP tool off or leaves it only to staff, on each site separately and without a deploy.
- The documentation in `docs/` builds as a Read the Docs site (`.readthedocs.yaml`, `docs/conf.py`, menu in `docs/index.md`); the headings, links and lists of the pages are fixed for it, and CI builds the site.

### Deploy

- After all nodes switch, the owner gives the staff users and bots that need the new `get_client` section `twenty_accounts` the permission `twenty.view_twentyaccount` (production: the group `mcp`).
- The new MCP tool `get_bitrix_status` works with any client for staff users with the permission `bitrix.view_appinstance`; the owner checks that the group `mcp` has it.
- After all nodes switch, the owner gives the staff users and bots that need the new `get_client` section `ai_agents` the permission `allauth_idp_oidc.view_token` (production: the group `mcp`). It also opens the list of logins in the admin, without the tokens themselves.

### Owner

- Import `estvita/separator` on readthedocs.org (sign in with GitHub). If the project gets another address than `separator.readthedocs.io`, correct the link in README.md.

### Compatibility

## 2.7.9 — 2026-12-29

### Changes

### Deploy

### Owner

### Compatibility

## 2.7.8 — 2026-12-27

### Changes

- The tests of every module are in its `tests/` folder.
- `docs/compatibility.md`: which tools of the MCP server name the client, and which work with the own account.

### Deploy

### Owner

### Compatibility

## 2.7.7 — 2026-12-27

### Changes

- `SECURITY.md` and `/.well-known/security.txt` (RFC 9116) send vulnerability reports to the GitHub issues of the repository.
- `/.well-known/change-password` leads password managers to the password form.
- django-allauth 65.23.3. It asks to confirm the account before pages such as MFA and answers 403 to a client who has nothing to confirm with (messenger login, no password); such a client gets the page as before (`AccountAdapter.is_reauthentication_required`).
- `separator/waba/broadcasts.py` holds the limit, the start and the cancellation of template broadcasts, for their page and for the private module; the page works as before. A repeated form is now recognized by the values of the recipients too.
- `waba.utils.request_media_url()` and `upload_header_media()` take `public_only`: only `https` links to public addresses.
- The profile has the button "AI agents" when `separator.home` is installed.
- Compatibility guard of the MCP contract: JSON-RPC error codes are no longer compared, they belong to the `mcp` library.
- The Celery worker takes every queue in the service example (`docs/example/celery_worker.service`: `bitrix_sms`, `telegram`, `default` were missing) and in VS Code (`.vscode/launch.json`: `waba_bulk`, `amo`). The nodes of production are not affected.

### Deploy

- Packages of `lock.txt`: `django-allauth` upgraded; `mcp`, `jsonschema` and the `idp-oidc` extra of allauth are new.

### Owner

### Compatibility

## 2.7.6 — 2026-12-26

### Changes

- A release is tagged only after CI of both repositories is green for its commits; the tag is not tested again.

### Deploy

### Owner

### Compatibility

## 2.7.5 — 2026-12-26

### Changes

- CI compiles the translations before the full test suite, as the build on the nodes does.

### Deploy

### Owner

### Compatibility

## 2.7.4 — 2026-12-26

### Changes

- Compatibility guard of the MCP contract: a released read-only tool stays read-only; new tools may change data.
- The private `separator/home` keeps its own `CHANGELOG.md`; this one describes the public code. A release closes `Unreleased` in both.

### Deploy

### Owner

### Compatibility

## 2.7.3 — 2026-12-25

### Changes

- Twenty Cloud: the softphone opens in the separator.biz page of a workspace (`<workspace>.twenty.com`): a Twenty server on `api.<domain>` lets `<domain>` subdomains frame it.

### Deploy

### Owner

### Compatibility

## 2.7.2 — 2026-12-25

### Changes

- Dependencies: pypdf 7.0.0 → 7.4.2 (CVE-2026-150312), ujson 5.13.0 → 6.1.0 (CVE-2026-145573). pillow 13.0.0 stays: CVE-2026-137940 has no fixed version yet.

### Deploy

### Owner

### Compatibility

## 2.7.1 — 2026-12-25

### Changes

- License: GNU AGPLv3 instead of MIT, starting with this release; 2.7.0 and earlier stay under MIT. The footer badge links to the new license.
- Twenty page: a "Connection" column with "Messages" and "Calls" buttons; "Calls" routes the calls of a WhatsApp Cloud number to the chosen Twenty workspace (browser softphone). A WABA channel name links to its number page and shows the number type (app or cloud).
- An expired subscription no longer closes channel pages: the WABA number page and the OLX adverts open; the WhatsApp Web broadcast page opens and refuses only sending. Message exchange through an expired channel stays blocked.

### Deploy

### Owner

### Compatibility

## 2.7.0 — 2026-12-24

### Changes

- Twenty: workspace connections now use the app's custom connection flow and a one-time OAuth-verified exchange with Separator. Customers select channels in Separator without copying receiver URLs or API keys. MCP: connection credentials are not exposed.
- WABA: browser softphone `/waba/phone/` for numbers with the call destinations "To amoCRM" (`call_dest` `amo`) and the new "To Twenty" (`twenty`): WhatsApp calls are answered and placed in the browser over WebRTC (DTLS), without SIP. A number goes to one CRM at a time. Every operator of the number rings at once and the first answer wins: the owner on the softphone page and the users of the chosen amoCRM account in the widget or the members of the chosen Twenty workspace in the Twenty app. Answered calls are recorded (`Phone.web_recording`) and kept on our side for 2 days (`WebCallRecording`); CRMs get them by a signed link. Calls live in `waba.WebCall`. Inside Twenty the page follows the member's language and light or dark theme (`lang`, `theme`) and Twenty's UI; an operator without numbers stays connected and sees a notice instead of reconnecting. A number clicked in Twenty's call history is called from the member's open softphone (`/api/twenty/phone/dial/`; the first open softphone of the member takes it). Twenty: the workspace of a number is `TwentyCallRoute`; the app gets a softphone link from `/api/twenty/phone/ticket/` and the ringing and finished calls through its push. MCP: new tool `get_softphone_calls`; `waba_phones` gains `web_recording`; new section `twenty_call_routes`.
- amoCRM: the widget is a softphone of `/waba/phone/` (WebSocket `/ws/waba/phone/`, operator `amo:<installation>:<user>`); the call destination "To amoCRM" now rings in the widget of the chosen amoCRM account through the softphone (account chosen under the destination or in the widget). `amo.Call` and `Route.recording` are dropped without moving data (amoCRM calls were not in use); recording is the number's `web_recording`. Responsible-first routing, the incoming call card and the call log with the recording work as before. The widget archive must be rebuilt and uploaded to amoCRM (`taken` carries `operator`). MCP: `get_amo_calls` reads softphone calls (`logged` → `finished`, permission `waba.view_webcall`); `amo_routes` gains `call_dest`.
- WABA: the call destination "To Bitrix24" no longer needs an open line of the number: the portal is picked under the destination from the user's portals with our app installed (`bitrix.CallRoute`, like the accounts of amoCRM and Twenty). The number is a SIP line of that portal; the SIP line IDs moved from `Phone.voximplant_id`/`voximplant_reg_id` to the route, and numbers with `call_dest` `b24` get the route of their line's portal by migration. Changing the portal adds the line on the new portal, then deletes it on the old one; saving again no longer leaves duplicate SIP lines. The SIP destinations (Bitrix24, SIP trunk, SIP server) send Meta SDES again after a softphone destination left DTLS. The CRM card widget calls from numbers routed to its portal; templates and interactive messages still go only from numbers on its open line. MCP: new section `bitrix_call_routes`; `get_sip_status` `bitrix` and `bitrix_connector` read the route's portal, part error `no_bitrix_line` is now `no_bitrix_route`.
- Repository: development is back in the public estvita/separator. The private `separator/home` (the gulin.kz site, billing, the staff MCP server, the deploy tools and the runbook) is a separate repository cloned into it; a release is one tag in both, shipped as one tree as before. CI is one reusable workflow: on the production settings without `separator/home`, on the vendor settings when `separator/home` calls it. The strings of `separator/home` moved to its own `locale/`.

### Deploy

### Owner

### Compatibility

- amoCRM calls during the deploy: 2.6.29 nodes still route numbers with `call_dest` `amo` to their widget socket `/ws/amo/widget/`, which this release no longer serves; amoCRM calls were not in use. `amo_call` and `amo_route.recording` stay in the database until a later release (compat: amo-call-table, amo-route-recording); no-op tasks `amo.tasks.ring_all` and `check_alive` take messages of 2.6.29 (compat: amo-call-tasks).
- `waba_phone.voximplant_id` and `voximplant_reg_id` stay in the database for 2.6.29 nodes (compat: phone-voximplant-columns). A number switched to or from Bitrix24 on a 2.6.29 node during the deploy keeps its SIP line IDs only on the number: check `bitrix_call_routes` after the deploy.

## 2.6.29 — 2026-12-22

### Changes

- Deploy: the owner can accept the `pip-audit` findings of the CI `audit` job instead of stopping the release: after an explicit yes `deploy.py preflight <prev> <tag> --approve audit` passes with them, and the deploy report lists them as still to fix. A result that cannot be read still stops the preflight. The manual `release.py` asks `y` for the findings when nothing else stopped the preflight. MCP: nothing new.

### Deploy

### Owner

### Compatibility

## 2.6.28 — 2026-12-22

### Changes

- WABA broadcasts: a recipient gets one message whatever is retried or redelivered. A send task first claims the recipient (new recipient status `sending`) and skips one that is not `pending`; it retries only when the request never reached Meta (connect timeout, refused connection). After a read timeout or a connection dropped mid-request the recipient is marked `failed` with "the message may have been delivered", without a resend; a database failure after a send retries only the saving of the result. `send_message` retries a broker failure per recipient instead of queueing the whole list again. The same broadcast (template, text, time, recipients) sent twice within 10 seconds is created once, and the Send button is disabled after a click. Tests for these failures; `scripts/meta_stub.py` stands in for Meta on the dev server and counts messages per recipient. MCP: nothing new, recipient statuses are not exposed per recipient.

### Deploy

### Owner

### Compatibility

## 2.6.27 — 2026-12-20

### Changes

- Telegram: incoming messages of every content type of Bot API 10.5 reach the CRM. A rich message (`rich_message`, which Telegram now sends for formatted text without a `text` field) goes as plain text of all its blocks (headings in bold, lists, quotes, tables, details, maps, buttons with their links) and with the files of its photo, video, animation, audio, voice and document blocks, nested ones included; before, it went as "Unsupported message type". A message may now carry several files: paid media, a poll's media, rich message blocks. Checklists, games, invoices, giveaways, stories, widgets, gifts and paid media previews go as text; polls also carry their options and description. Edits of a live location are no longer sent to the CRM as "Edited" messages. Links hidden under text (`text_link` entities of a text or a caption) go as "text (url)". MCP: nothing new, message content is not exposed.

### Deploy

### Owner

### Compatibility

## 2.6.26 — 2026-12-19

### Changes

- WABA broadcasts from a CSV file. The broadcast page offers a CSV template of the chosen template: `phone`, then one column per text variable (body variables by name or number, the text header's as `header_<name>`, the url suffix of a dynamic URL button as `button_<button number>`), with `;` and a UTF-8 BOM for Excel. An attached file gives the recipients and the variables of each; the phone list and the variable fields are then ignored, the media header and the location stay in the form, and the media goes to Meta once. The file is read in UTF-8 or Windows-1251 with `;`, `,` or tab, up to 5 MB; a file without a needed column is refused, bad rows (an invalid phone, a number Excel turned into `7.7E+10`, an empty variable, a repeated phone) are skipped and reported with their row numbers; the free limit counts the rows sent. Each recipient's components are kept in `TemplateBroadcastRecipient.components`, and `send_message` sends them instead of the shared ones; the broadcast page shows each recipient's variables. MCP: nothing new, broadcast recipients are not exposed.

### Deploy

### Owner

### Compatibility

- `send_message` takes each recipient's components of a CSV broadcast from the database. A worker on 2.6.25 (during the deploy, or after a rollback) sends such a broadcast without the variables, and Meta refuses the messages that need them: the recipients become failed. Accepted by the owner.

## 2.6.25 — 2026-12-19

### Changes

- Free WABA broadcasts with an unpaid CRM tariff: a number whose knot has expired sends broadcasts within a monthly limit of messages, `Knot.broadcast_limit` (empty: `SiteProfile.broadcast_limit` of the owner's site; 0: unlimited, the default). A paid knot has no limit. The limit counts the recipients of the month's free broadcasts (cancelled ones excluded) and is checked before the media goes to Meta and under a lock of the knot row, so parallel broadcasts cannot exceed it. A free broadcast (`TemplateBroadcast.free`) goes without the broadcast callback data: its delivery statuses are not tracked and the pages show "—" for delivered. The broadcast page shows each number's limit or "no limit"; duplicate recipients are dropped. MCP: `waba_phones.broadcast_limit`, `user.site_broadcast_limit`, `waba_broadcasts.free`.
- WABA templates keep Meta's components as received in one JSON field `Template.components`; the four component tables and `Template.content`/`owner` are gone (the MCP section `waba_templates` finds a client's templates through the WABA owner). Every reader works from the parsed components in memory: the number page, broadcasts, Bitrix24 widgets and shortcodes read a template in one query. Form fields of the send forms are named by component and button positions; an empty template parameter is refused instead of sending the template without it. Loading templates from Meta reads every page (it stopped at 25), updates them in place, so `default`, "Available in Bitrix24" and the template of past broadcasts stay, and drops the local templates Meta no longer has. The components update webhook keeps the category from Meta instead of resetting it to MARKETING; template statuses other than approved and deleted (PAUSED, DISABLED, REJECTED...) are recorded. New command `sync_waba_templates` loads the templates of every WABA.
- Regulations (docs/development.md): every new or changed UI string is translated in the same task into all languages of `LANGUAGES` (`msgid` is the English text, `locale/en_US` keeps `msgstr` empty), then `compilemessages`; the knot tariff includes `knot.broadcast_limit`.

### Deploy

- For the owner, after the deploy (every node switched): load the WABA templates from Meta, on one node `python manage.py sync_waba_templates` (about 2 minutes; prints `ok`/`failed` per WABA), or the admin action "Получить шаблоны" on every WABA. Until then templates have no components: template messages go without parameters and Meta refuses those that need them.

### Owner

### Compatibility

- `waba.0043_broadcast_free_template_components` drops the template component tables and the columns `waba_template.content`/`owner` at once, with the owner's approval (`REVIEWED_MIGRATIONS`), without a deferred removal. From the migrations until a node switches, a node on the previous release cannot read WABA templates: the number page, the broadcast page and the Bitrix24 widgets do not open there, template shortcodes, the default template and broadcasts fail. Rolling the code back after the migrations leaves templates broken until the next deploy.

## 2.6.24 — 2026-12-17

### Changes

- MCP tool descriptions: `get_client` `waba_phones` explains `type` (`cloud`: Cloud API, calls can go to a CRM, PBX or SIP; `app`: Coexistence with the WhatsApp Business app, calls stay in the app whatever `calling` and `call_dest` say); `get_sip_status` and `get_call_permission` say their checks make sense only for `type=cloud`; `get_sip_status` lists `amo` among the `call_dest` values.
- MCP `get_sip_status`, `get_call_permission`, `get_amo_calls` and `get_amo_status` find the client by `client_phone` or by `telegram_id` (the Telegram account the client signs in with), exactly one of them, as `get_client` does with `phone` and `telegram_id`. A client found by Telegram gets the same answers as by phone, also without a verified phone; new errors `invalid_telegram_id`, `telegram_not_found`. Security tests cover the Telegram lookup: same answers, another client's number refused, masked id in logs.
- Bitrix24 placements check the Bitrix24 token only when they open (docs/placements.md). The page gets a signed `placement_token` (1 hour) with the context resolved at opening, and every action posts it instead of `AUTH_ID`: actions make no `app.info`, `profile`, `imopenlines.dialog.get` or `crm.*` calls. CRM card widget (`service=waba`): the client's numbers are read by the page through BX24; it no longer logs the operator in or sends an unlinked operator to account linking; template and interactive sends go through `send_phone_message` in Celery (new optional arguments `job_key`, `timeline`), which adds the timeline comment with the message id and, with ChatFromSms on, the echo to the open line, now also followed by the red error text when Meta refuses; the page polls `/placement/job/<key>/` and after 60 s says "Sending takes longer than usual. Check the chat later.". Chat widget (`service=templates`): one `imopenlines.dialog.get` at opening. Connector settings: choosing a channel posts the token to `/placement/`. Deal billing tab: tabs, search, downloads and forms use the token and the deal client found at opening. A page opened before this release answers an action with "Bitrix24 session expired. Reopen the widget.". `AppInstance.portal_app_id` keeps the application's ID on the portal for links to its page; it is looked up once and reset on `ONAPPINSTALL`.
- `manage.py test` with the production settings keeps the Celery tasks it queues in memory instead of the shared Redis, where a running worker took them and ran them against the production database (`prepare_lead` made "App installed" leads for real users in the vendor Bitrix24).

### Deploy

### Owner

### Compatibility

## 2.6.23 — 2026-12-17

### Changes

- Sign-in and sign-up pages show the buttons in the order WhatsApp, Telegram, Email. The code page opened with `?channel=` (the buttons do so) shows only that messenger and links to the others ("Another messenger"); when the code of the session was already answered by another messenger, the page gives a new code, since the answered one belongs to that chat; without it (phone verification from the profile) it shows all, WhatsApp first.
- The messenger code page (`/accounts/messenger/`) is laid out in two steps. Step 1 keeps the code with the copy button and gives each messenger a card: a button that opens the app with the code, "Open WhatsApp Web" / "Open Telegram Web" (WhatsApp Web `web.whatsapp.com/send`, Telegram Web `web.telegram.org/k/#?tgaddr=`), a QR code of the app link for a phone next to the computer (wide screens only) and the number or bot to send the code to by hand. Step 2 is a large field that takes six digits only: other characters are dropped as they are typed or pasted, so a pasted "123 456" or the whole messenger answer becomes the code. Button colors are darker shades of the messenger colors, so white text has a contrast of at least 4.5:1 (WCAG 1.4.3). New package `qrcode` (SVG QR codes, no Pillow needed) in `requirements/production.txt` and `lock.txt`.
- `check_mail`: when a bank statement row with an incoming payment finds an invoice by its number and the invoice has no payer, the sender becomes the payer: a `home.Company` with the sender's BIN/IIN and the name from the statement column "Корреспондент" (new optional argument `bank_sender_name_column`, default `Корреспондент`; a statement without the column is processed as before, without payers). The payer is set on the invoice and on every active scheduler of the owner that has no payer, so the next invoices carry the buyer's details; a payer chosen by hand stays. A payer of the owner with this BIN is reused; a BIN of another client's payer, a row without a BIN (or with other characters than digits, which `Company.iin` does not take) and a transfer from abroad (purpose starting with "Отправитель:", where the BIN is the correspondent bank's) set nothing. The Bitrix24 deal comment of the row says what was done. Rows processed before are not revisited.
- Scheduled invoices skip a WABA calls line whose phone has calls switched off (not a Cloud API number or calling not enabled), like a lapsed connection, instead of failing the whole invoice.

### Deploy

### Owner

### Compatibility

## 2.6.22 — 2026-12-16

### Changes

- Telegram manager bots (creating client bots without a token) are stored in the database and edited in the admin (`ManagerBot`); a site uses the bot chosen in its site profile, one bot may serve several sites. Saving a manager bot checks its token with `getMe` and sets its webhook with a new secret. A site without a manager bot in its profile does not show "Create bot". `TELEGRAM_MANAGER_BOT_TOKEN` and `TELEGRAM_MANAGER_SECRET` are no longer read.
- Sign-in and sign-up with Telegram through the manager bot of the site: "Sign in with Telegram" on the sign-in and sign-up pages (only on sites with a manager bot) shows a code for the bot (`login_<nonce>`, also opened by a t.me link); the bot answers with a 6-digit code, which the user enters on the page to finish the sign-in. A known Telegram account gets the 6-digit code at once; a new one first shares its phone number with a button in the bot and gets an account without email and password (only when registration is open). A phone that another user already has stops the sign-up: accounts are never matched by phone. On the profile page a user links or unlinks Telegram; a user without email cannot unlink it. `users.User.email` may be empty; Telegram accounts are `telegram.Account`.
- Phone verification: `users.User.phone_verified` (a checkbox in the admin). Sign-up with Telegram sets it; changing the phone in the profile clears it. Until it is set, every page on `base.html` (not superusers) shows a message with a link to the profile; the profile has "Verify" next to the phone (with Telegram the bot asks for the contact, the phone from Telegram replaces the profile phone and becomes verified, unless another user verified it; Telegram is linked for sign-in along the way). MCP lookups by phone (`get_client` `phone`, `client_phone` of `get_sip_status`, `get_call_permission`, `get_amo_calls`, `get_amo_status`) find only a client who verified the phone; otherwise the new error `phone_not_verified` without client data. The `user` section has `phone_verified`.
- Sign-in, sign-up and phone verification with WhatsApp: the site profile gets a technical WhatsApp number (`SiteProfile.whatsapp_phone`, any WABA number in the database). The code page is now `/accounts/messenger/` (instead of `/accounts/telegram/`) and its one code works for both messengers: send it to the Telegram manager bot or from WhatsApp to the technical number (`wa.me` link). A code on the technical number is answered in WhatsApp with the 6-digit code and does not go to the CRM, whatever its tariff; other messages go as before. A sender who hides the number behind a WhatsApp username gets an answer to sign in with Telegram or email; Telegram is linked only through the bot. WhatsApp vouches for the sender's number: it signs in the account that verified this number, signs up a new account (no email and password, the number verified) when no account has it, and refuses when the number belongs to an account that did not verify it. The sign-in and sign-up pages first offer a choice of buttons in the colors of the services: "Email" (the form opens with `?method=email`), "Telegram" and "WhatsApp" for the channels of the site, which open the code page (`/accounts/messenger/?channel=…`); in the profile an unverified phone has a "Verify" button next to it, which opens the same code page for both messengers.
- Messenger codes: the 6-digit code goes only to the Telegram chat or WhatsApp number that sent `login_<nonce>`, so a person talked into sending someone else's code does not sign that browser in, and neither does a forged webhook. Five wrong 6-digit codes drop the code; one IP gets at most 30 new codes a minute; the same message delivered again (a webhook or a task retried) gets the same 6-digit code; two submits of one code sign in once.
- MCP `get_client` finds a client by the Telegram id they sign in with: the new optional argument `telegram_id` instead of `phone` (exactly one of them; `phone` is no longer required by the schema), errors `invalid_telegram_id` and `telegram_not_found`. New sections `telegram_account` (telegram_id, username, name, linked at) and `telegram_bots` (the client's channel bots: username, bot_id, active, managed, business mode, end date, portal); tokens are never returned.

- The admin no longer shows tokens and secrets, in case someone gets into it. Secrets typed in the admin (`client_secret` of the Bitrix24, amoCRM, OLX, WhatsApp Cloud and VoIP apps, amoCRM `chat_secret`, WhatsApp Cloud app `access_token` and `openai_api_key`, Evolution server `api_key`) are write-only: the field is always empty and only says whether a value is set; a new value replaces it, an empty field keeps it. OAuth tokens and secrets written by code (Bitrix24 credentials and `application_token`, WABA `access_token`, OLX tokens, WA-Web session `apikey`, SIP extension password, BitBot connector key, WABA number PIN and SIP password, Telegram `secret_token`, WhatsApp Cloud `verify_token`) are no longer in the admin. API tokens show only their first 4 characters, also in the user card; search by a known key still works; the admin addresses a token by its user id (`authtoken.TokenProxy`), so the key is not in URLs. Saved Bitrix24 events (`App.save_events`) are stored without `auth[access_token]`, `auth[refresh_token]`, `auth[application_token]`, `AUTH_ID` and `REFRESH_ID`, and the admin masks them in events saved before.
- `manage.py test` with the production settings uses a cache in memory instead of the shared Redis: the test database no longer overwrites cache entries of the running site (Wagtail site root paths, after which the site menu linked to `/None/`).

### Deploy

- Remove `TELEGRAM_MANAGER_BOT_TOKEN` and `TELEGRAM_MANAGER_SECRET` from `.env` on the servers (only on the owner's command).
- MCP: the sections `telegram_account` and `telegram_bots` are visible to staff users with `telegram.view_account` and `telegram.view_bot`; grant these permissions to the support agents' users if they should see them.

### Owner
- Meta webhook `verify_token`, WABA number PIN and SIP password, Telegram webhook `secret_token` and the full API token key are no longer visible in the admin: read them in `manage.py shell` when needed.

- For WhatsApp sign-in: choose the technical WABA number in the site profile (Users → Site profiles → WhatsApp phone); its webhook must reach the site.
- After all nodes switch: add the manager bot in the admin (Telegram → Manager bots, the token from the former `TELEGRAM_MANAGER_BOT_TOKEN`) and choose it in the site profiles (Users → Site profiles) of the sites that offer "Create bot". Until then "Create bot" is hidden.

### Compatibility

- `users_siteprofile.whatsapp_phone_id`: a new nullable column without a constraint or index (`ADD COLUMN`); the previous release ignores it.

- By the owner's decision every existing client starts with `phone_verified = false`: after the release MCP gives out no client by phone until the client verifies it (or an admin sets the checkbox); lookup by `telegram_id` still works.

- No transition, by the owner's decision: until the manager bot is saved in the admin, its updates come with the old secret and are dropped ("bot not found"); after it is saved, nodes on the previous release drop its updates until they switch.

## 2.6.21 — 2026-12-16

### Changes

- Site pages run fewer database queries. The 404 page is a standalone page without the menu and footer. The menu loads each level in one query, the tariffs block loads services together with tariffs, and the footer context processors take hostnames from the Wagtail site cache. `FlatpageFallbackMiddleware` is removed from `MIDDLEWARE` (no flatpages on production); `django.contrib.flatpages` stays installed.

### Deploy

### Owner

### Compatibility

## 2.6.20 — 2026-12-15

### Changes

- Telegram: the open line chat id in Bitrix24 and the conversation id in amoCRM are the client's Telegram id instead of `tg-<number>`, the third part of the Bitrix24 chat `ENTITY_ID`. The direct chat with the bot and the client's chats through Telegram Business accounts are one CRM chat; an operator's reply goes to the chat where the client wrote last. Chats opened before the release get a new CRM chat on the client's next message; replies from the old `tg-<number>` chats are not delivered ("Telegram chat not found").

### Deploy

### Owner

### Compatibility

- Item `telegram-chat-crm-chat-id`: the column `telegram_chat.crm_chat_id` is out of the model and is dropped in a later release. While nodes run different releases, the previous release still sends `tg-<number>` and finds chats only by it, so during the deploy some messages may open a `tg-<number>` chat and replies to new-format chats on the last node fail until it switches; by the owner's decision there is no transition.

## 2.6.19 — 2026-12-14

### Changes

- Telegram files and avatars reach Bitrix24 and amoCRM again: the CRM gets a link to `/media/temp/` that fetches the file from Telegram when opened (`separator.knot.media`), as WABA files with `file_proxy` do. Before, the task saved the file on the disk of the node that ran it, and when Bitrix24 came for it to another node before Syncthing copied it there, it got 404 and showed the operator "the client sent a file, but it could not be received". The task now only checks the file with `getFile`: a file Telegram refuses still becomes the "File cannot be received" notice.
- One URL for files passed to CRMs: `/media/temp/` serves local temp files and proxy links of WABA and Telegram; `/media/waba/` is removed.

### Deploy

### Owner

### Compatibility

- Removal `media-waba-url` (`/media/waba/`) in this release, without a transition release, by the owner's decision: WABA links issued by the previous release and opened after the last node switches fail, and proxy links issued by switched nodes fail on the last node until it switches.

## 2.6.18 — 2026-12-14

### Changes

- CHANGELOG has an `Owner` subsection: the owner's actions by hand after the deploy, such as uploading the amo widget archive. The deploy reports them and they do not stop the fast mode; `Deploy` entries still do.

### Deploy

### Owner

- amo widget 1.1.2 (from 2.6.17, which was not deployed on its own): for each amo App build the archive with `python manage.py build_amo_widget <code> --out widget.zip` and upload it to amoCRM.

### Compatibility

## 2.6.17 — 2026-12-14

### Changes

- Signup confirmation emails are sent again: the email task is queued after the request transaction commits (`delay_on_commit`). Before, the worker could take it before the new user was committed and skipped the email without an error.
- Account pages: the buttons of a form stand in one row (email addresses: make primary, re-send verification, remove), the email list takes the page width.
- reCAPTCHA on the signup page works again under the CSP of 2.6.16: the widget renders no script, `project.js` loads `recaptcha/api.js` when the page has a `.g-recaptcha` element.
- amoCRM integration removed (disconnect hook): its open widget sockets get `{"type": "uninstalled"}` and are closed; the installation no longer takes incoming WhatsApp calls (the connect webhook is skipped, calls already ringing still end), its widget lines are empty, so it cannot dial, and answers are refused. Before, a widget page opened before the removal kept calling and receiving calls. Widget 1.1.2 stops reconnecting after `uninstalled`, or after about a minute of ticket 404 ("integration is not installed"), and drops its calls; before, it asked for a ticket every 60 s until the page was reloaded. A later render of the widget connects again.
- amo widget settings window: a "Sign out" button next to "Cabinet" unlinks this amoCRM user from the separator.biz account, and the window asks to sign in again. The installation keeps its owner; other amoCRM users stay linked.

### Deploy

- After all nodes switch, for each amo App: build the widget archive 1.1.2 with `python manage.py build_amo_widget <code> --out widget.zip`; the owner uploads it to amoCRM.

### Compatibility

## 2.6.16 — 2026-12-14

### Changes

- Framing is limited by `Content-Security-Policy: frame-ancestors` instead of the invalid `X-Frame-Options: ALLOWALL`: our pages open in frames of cloud Bitrix24 (`*.bitrix24.ru/kz/uz/by/com/eu/de`), amoCRM and Kommo, and of an on-premise Bitrix24 portal for the session that opened the application from it (domain from app.info). Other sites can no longer frame the cabinet.
- XSS policy: `Content-Security-Policy: script-src 'nonce-…' 'strict-dynamic'; object-src 'none'; base-uri 'self'`. Browsers run only scripts with the page nonce and the scripts they load; inline `on*` handlers and `javascript:` URLs are replaced with `data-*` handlers of `project.js` (`data-confirm`, `data-navigate`, `data-autosubmit`, `data-select-on-click`, `data-reload`). Admin, CMS and `/api/` pages, rendered from package templates, get no script directives. The Wagtail code block template is overridden to carry the nonce.

### Deploy

### Compatibility

## 2.6.15 — 2026-12-12

### Changes

- Fast deploy mode `deploy.py run <tag> --fast` (`/deploy <tag> fast`, `/release <version> fast`), only on the owner's command and only for a release without migrations, webhook-buffer changes or Deploy entries: the nodes switched in turn with verify and smoke, no Cloudflare toggle and no observation windows. Preflight says whether the release may go fast. The 2.6.14 changes are deployed with this release (2.6.14 was rolled back after a network failure on a node).

### Deploy

### Compatibility

## 2.6.14 — 2026-12-12

### Changes

- amoCRM cabinet in English at /en/amo/: the language switcher no longer leads to a 404. External amo paths (OAuth redirect, widget, email link, recordings) are unchanged.
- URL layout: cabinet sections listed in one place in config/urls.py (olx under `olx/`), API paths only in the API section, before the API router. External paths are unchanged; the stray `/en/api/bitrix/sms/`, `/en/api/bitrix/bizproc/` and `/en/api/olx/authorization/` are gone.

### Deploy

### Compatibility

## 2.6.13 — 2026-12-12

### Changes

- amo/Kommo widget: signing in no longer ends with an empty 403 page when the amoCRM user has a phone in the profile; the settings open at once.

### Deploy

### Compatibility

## 2.6.12 — 2026-12-12

### Changes

- amo/Kommo widget opens with "Sign in" (separator.biz password, then the 2FA code if enabled) and links the amoCRM user at once; the email sign-up is behind "Sign up".

### Deploy

### Compatibility

## 2.6.11 — 2026-12-12

### Changes

- amoCRM: bot messages (call permission changes, notices, echoes of messages sent from the phone, errors) carry `sender.ref_id` = the Chats API bot ID, stored in the new `App.chat_bot_id`; amoCRM rejected them with 400 "receiver: exactly one origin user must be provided".

### Deploy

- After the deploy, for the owner: in the admin, set "Chat bot id" of every amoCRM app with a Chats channel to `bot.id` from amoCRM support's channel registration. Until then bot messages keep failing as before.

### Compatibility

## 2.6.10 — 2026-12-12

### Changes

- Django 6.0.10 → 6.0.11: fixes CVE-2026-124827, CVE-2026-132092, CVE-2026-115868, CVE-2026-125673, CVE-2026-119642, CVE-2026-127929, CVE-2026-132809 (`pip-audit` of the CI `audit` job). The changed features (`RasterField`, `cache_page` and `UpdateCacheMiddleware`, `truncatechars_html`) are not used here; `__range` now requires exactly two values. Stored formats (cache pickles, sessions, Celery messages) are unchanged in a patch release.

### Deploy

### Compatibility

## 2.6.9 — 2026-12-12

### Changes

- AsterX: the Bitrix24 token for the PBX connector (`setup_complete` on connect and on a settings change, `POST /api/asterx/refresh_token/`) is taken from an active portal admin with a credential for the instance, by pk, not from the first Bitrix24 user of the server owner (connect) or the first active portal user (refresh). Each token is checked with REST `profile`: a dismissed user, whose token Bitrix24 still refreshes but REST rejects with `authorization_error`, is deactivated and the next admin is taken; a user without admin rights loses the flag. When Bitrix24 cannot be reached the token is returned unchecked. Without a working admin token the connector gets `access_token: null` and the refresh endpoint answers `{"status": "ok"}`, as before.

### Deploy

### Compatibility

## 2.6.8 — 2026-12-11

### Changes

- amo: installing from our site asks for the CRM, amoCRM or Kommo, and opens the authorization window of that CRM (`www.amocrm.ru/oauth` or `www.kommo.com/oauth`); amoCRM is preselected on the Russian site, Kommo on the others.
- amo: installing an amoCRM app creates the lead `App installed: <app>` in our Bitrix24, as for Bitrix24 apps: on an install from our site at once, on an install from amoMarket when the installation gets its owner through the email link of the widget. A user without a phone gets the lead after filling it in the profile.
- amo widget: the first-open form asks for the phone along with the email, prefilled from the amoCRM user profile (`GET /api/v4/users/{id}?with=phone_number`). The confirmation link sets it on a user without a phone unless another user has that number, so the lead above is created at once.
- amo: Celery tasks of amo moved from the `waba` queue to their own queue `amo` (task names unchanged).
- amo: new task `separator.amo.tasks.get_account_info`, like `get_app_info` of Bitrix24: without arguments it queues one task per active installation, which requests `GET /api/v4/account`. The request refreshes an expired access token, and each refresh issues a new refresh token, so installations that only use chats (they work without the OAuth token) no longer lose it after three months without REST calls. An amoCRM error is logged; the installation stays active.
- `release.py prepare|publish <version>` checks the version on every run: a released version (its tag is on origin) or one not above the last release stops at once; a tag left here by a failed push is still pushed by the same command. Before, its `## <version>` section in CHANGELOG.md passed for a prepared release: `prepare` reran the checks and rewrote the snapshots, `publish` would have committed the work as that old release. The `/release` skill never proposes another version than the one given.
- Agent tooling: the project's Claude settings allow the codegraph MCP tools and run `codegraph prompt-hook` on every prompt; `.mcp.json` and `.claude/CLAUDE.md` are ignored by git.

### Deploy

- Before the deploy, on every node: add `amo` to `-Q` of `celery-fast.service` and restart the unit (docs/deploy.md, "Topology"). The current release is not affected: nothing is sent to `amo` yet. During the deploy N−1 nodes send amo tasks to `waba`, N nodes to `amo`; `celery-fast` consumes both.
- After the release is on every node: a `PeriodicTask` in the admin for `separator.amo.tasks.get_account_info`, once a day.

### Compatibility

## 2.6.7 — 2026-12-10

### Changes

- WABA phone page, "Status" tab: the Conversation Routing alerts are addressed to the client: what does not reach us and where in Meta Business Suite to select our app. Russian translations for them and for the earlier untranslated strings of the "Calls" tab.
- MCP `get_sip_status`: new part `bitrix_connector`, the Bitrix24 REST `voximplant.sip.connector.status` response as received (`PAID`, `PAID_DATE_END`, `FREE_MINUTES`), so an agent sees that outbound calls from Bitrix24 fail because the SIP connector is not paid. A number routed to amoCRM gets `no_bitrix_line` in the `bitrix` part instead of `bitrix_api_error`.

### Deploy

### Compatibility

## 2.6.6 — 2026-12-10

### Changes

- WABA phone page, "Status" tab: "Check phone status" also reads Meta Conversation Routing roles (`GET /{phone_number_id}/routing_roles`) into the same table and JSON (`routing_roles`), shows OK at the top, and tells whether customer messages and calls reach our app, or that routing is not enabled on the number. MCP: `routing_roles` of `get_phone_status` is `{"enabled": false}` instead of a Meta error when the number has no routing, otherwise `{"enabled": true, roles, is_standby}`; `get_sip_status` gets the same `routing_roles` part; tool descriptions explain the role values.

### Deploy

### Compatibility

## 2.6.5 — 2026-12-10

### Changes

- Invoice payment now moves the scheduler's next cycle to the earliest end date of its connections still paid for, so an invoice issued out of cycle (Create now, a new connection) and paid is no longer followed by a second invoice at the old cycle date; a payment received after the subscription ended renews it from the payment moment, and the invoice line's renewal date is corrected to match.
- WABA webhook: a webhook holding only message statuses listed in `WABA_IGNORED_STATUSES` (default `sent,delivered,read,played`) is answered 200 and not queued; `failed` statuses and statuses of site broadcasts are always queued. Site broadcast messages are sent with `biz_opaque_callback_data` `{"broadcast": true}`, so delivery statuses of broadcasts sent before this release are no longer counted.
- Bitrix24 robot `separator_auto_finish_chat` finishes every active open line chat of the deal or lead (`imopenlines.crm.chat.get`) instead of only the last one; each chat is finished by its own `separator.bitrix.tasks.finish_openline_chat` task, so a failure is visible per chat.
- WABA → CRM: an incoming media file without its own name (voice, audio, image, video, sticker) is named after its Meta media ID (`<media_id>.oga`) instead of the message type (`audio.oga`); documents keep the name sent by Meta.
- WABA phone page, "Calls" tab: "To Bitrix24" is disabled, with a link to the "Messages" tab, until an open line is connected to the number, and saving it without a line is refused; the number is added to Bitrix24 telephony (`voximplant.sip.add`) at once instead of by a Celery task, so a Bitrix24 error is shown on the page, and the number and its Meta calling settings get their previous values back.
- amoCRM tab of a connection: shows the subscription end date, in red when it has expired.
- WABA: the text of an outgoing message is cached for the default template fallback only when the WABA has a default template.

### Deploy

- `.env` `WABA_IGNORED_STATUSES` (optional, comma-separated): WABA message statuses the webhook answers without queuing. Production: not set (default `sent,delivered,read,played`).

### Compatibility

- New task `separator.bitrix.tasks.finish_openline_chat` is sent in the release that declares it (owner's decision: the robot runs rarely); a worker of the previous release that takes it during the deploy drops it.

## 2.6.4 — 2026-12-08

### Changes

- Redis broker unavailable for a few seconds (master switchover behind HAProxy): Celery workers retry publishing a task for about 24 s instead of ~0.6 s (`celeryd_init` sets `task_publish_retry_policy`; web processes keep the default so the nginx fallback to webhook-buffer after 3 s does not duplicate webhooks), so `.delay()` and `Task.retry()` no longer fail and drop the running message (`Reject`, `requeue=False`); when `send_messages.delay()` to Bitrix24 still fails with `kombu OperationalError`, the message is sent to Bitrix24 directly instead of failing the incoming WABA message.
- WABA phone page: tabs reordered and renamed: "Messages" (was "CRM"), "Calls" (was "Calling Settings", moved after it), "Templates" (was "Template list").
- Cleanup with no behaviour change: unused imports and variables removed, f-strings without placeholders made plain strings.

### Deploy

### Compatibility

## 2.6.3 — 2026-12-08

### Changes

- Bitrix24 chat placement: sending a text or a template answers 200 instead of 202.
- Deploy: `buffered_202` counts only 202 answers under `/api/` (the application itself answers 202 to `/mcp/` notifications) and is a rollback signal from 3 in the window and more than twice the baseline; preflight no longer compares `.env` between nodes; `/release` runs `release.py prepare <version>` and `release.py publish <version> <subject>` instead of repeating the release preparation by hand; the cutover script, `ship.sh --locks-from-worktree` and the old-layout fallbacks of `node.sh` and `health.sh` are removed (docs/archive/cutover-2026-12.md).

### Deploy

### Compatibility

## 2.6.2 — 2026-12-08

### Changes

- Regular invoices: a scheduled issue no longer bills a connection whose subscription expired unless an open invoice already holds it ("Issue invoice now" still bills it); with nothing to bill it still moves the next invoice date to the next period.

### Deploy

### Compatibility

## 2.6.1 — 2026-12-07

### Changes

- Billing screen (client page and the Bitrix24 deal tab): the scheduler is now a "regular invoice". The "Regular invoices" tab has one table of connections with a radio column per regular invoice and "Not invoiced", saved at once (dates that do not fit disable the radio with the reason); compact cards with the next invoice, "Issue invoice now" / "Reissue invoice", Edit and Stop, or Delete instead of Stop while the regular invoice has issued no invoice (a second click confirms Delete, Stop, Reissue and Cancel invoice); stopped ones under "Stopped". Issued invoices moved to their own flat "Invoices" tab after it (number, date, payer, amount, status); "Regular invoices" is the first and default tab. Payers: a table plus one add/edit form instead of collapsible blocks. A new or expiring unassigned connection joins the client's active regular invoice that fits (tariff for its period, one renewal reaches its next cycle, no open invoice, next cycle not already being invoiced; the nearest cycle wins) and gets a new monthly one only when none fits.
- Deploy: `deploy.py preflight` runs `node.sh smoke` on every node on the running release, so a faulty node (2.6.0: gunicorn stopped on one node) stops the deploy before any switch instead of rolling the tag back and blocking its redeploy; `migration_risks()` finds no risk when `migrate-plan` has no operations to apply.
- Manual release without an agent: `scripts/deploy/release.py` asks for the version, the commit subject and the owner's yes where the agent would decide, then prepares, commits and pushes the release, waits for green CI, tags it and deploys it with `deploy.py`; a run after a stop skips the steps already done (docs/deploy.md, "Manual release").
- Billing screen without AsterX (`ASTERX_SERVER` off): an AsterX connection is shown without a link instead of failing with `NoReverseMatch`. `release.py` asks the commit subject again when it holds control characters (arrow keys).

### Deploy

### Compatibility

- Added `billing-save-positions`: the billing action `save_positions` stays for pages rendered by 2.6.0; remove it in a later release.

## 2.6.0 — 2026-12-07

### Changes

- docs/deploy.md, "Topology": the production Celery workers by unit, queue and node (celery-fast, celery-main, celery-bulk with autoscale).
- A payer company's BIN/IIN takes any number of digits (up to 32) instead of exactly 12: the form validator and the database check `home_company_iin_12_digits` → `home_company_iin_digits` (migration `home.0020`, the check added `NOT VALID` and then validated).

### Deploy

### Compatibility

## 2.5.4 — 2026-12-06

### Changes

- /release [version]: without a version the agent picks the next minor or patch version from the Unreleased entries; one release commit with the uncommitted work and the release preparation, push of main, wait for green CI, tag and its push, then the /deploy procedure for the tag, in one owner command. `git push origin main` and `git push origin <version>` no longer ask for confirmation; force pushes, deletions, `+` refspecs and pushes to the servers are denied (.claude/settings.json).
- Celery uses less memory: task results are ignored by default (nothing reads them; production already ran with the result backend disabled in `.env`); a worker reserves one message per process instead of four; a prefork child is replaced after 300 tasks or above 300 MB resident memory (`CELERY_WORKER_MAX_TASKS_PER_CHILD`, `CELERY_WORKER_MAX_MEMORY_PER_CHILD` in KiB, `CELERY_WORKER_PREFETCH_MULTIPLIER`: optional `.env` overrides).
- WABA template broadcasts (`send_message` and its per-recipient `send_single_message`) go to the new queue `waba_bulk`, so a large broadcast no longer delays the urgent tasks of `waba` (amoCRM calls and chats, sending from Bitrix24, voice transcription). The unused queue `bitbot` is removed: no task has been sent to it since 72277db.
- Docker leftovers removed: the Docker sections of the READMEs and of the AsterX and WhatsApp Web docs, the Docker migration guide, the `CELERY_*_CONCURRENCY` and Evolution API blocks of `env.example` (nothing in Separator reads them), `scripts/init_evolution.py`, the `setup_evolution` management command, `host.docker.internal` in the local `ALLOWED_HOSTS`.

### Deploy

- Before the deploy: the queue `waba_bulk` needs a worker. It is in place since 2026-12-06: the `celery-bulk` worker consumes `bitrix_sms,waba_bulk`; check that it is active. No configuration change during the deploy.

### Compatibility

## 2.5.3 — 2026-12-06

### Changes

- deploy.py: in the traffic stage the standby node's `webhook:dead` is compared with its own count before the traffic, not with the primary's: the dead stream is local to a node. A dead webhook kept on the standby rolled 2.5.2 back.
- Includes 2.5.2: its deploy was rolled back by that false signal, not because of its code.

### Deploy

- After all nodes switch: `webhook:dead` holds the webhooks buffered since 2026-12-05 that were never forwarded; the owner decides whether to replay them.

### Compatibility

## 2.5.2 — 2026-12-06

### Changes

- webhook-buffer: requests-unixsocket added to its lock. Since the move to the release layout the buffer could not forward webhooks over the unix socket (`RuntimeError: requests-unixsocket is required`), and they went to `webhook:dead`.
- webhook-buffer is tested: its tests (separator/webhook_buffer/tests: storing, forwarding over HTTP and the unix socket, retries, the dead stream) run in CI in a venv built only from its lock; a guard checks that its imports are in that lock; the worker imports requests-unixsocket unconditionally, so the build fails without it.
- Includes 2.5.1: its deploy was rolled back on 2026-12-06 after a 20-second network loss on a node, not because of its code.

### Deploy

- After all nodes switch: `webhook:dead` holds the webhooks buffered since 2026-12-05 that were never forwarded; the owner decides whether to replay them.

### Compatibility

## 2.5.1 — 2026-12-06

### Changes

- Deploy is automatic: /deploy <tag> runs scripts/deploy/deploy.py preflight and run, which switches a node only while it gets no traffic, compares every observation window with its baseline by the rollback rules, rolls back by itself after any failure past the first switch and asks the owner only by docs/deploy.md, "Decisions" (pre-flight problems, pip-audit findings, risky migrations, a failed migrate, a failed rollback). The deploy window and the gates are removed. node.sh observe --json; release_report.py --facts.
- Deploy regulation: webhook-buffer, when it changed, is switched together with app on each node while the node gets no traffic; its separate pass is removed. Every observation window and every wait after a switch is 2 minutes.
- `python -m separator.tests.test_compat` loads Django before writing the snapshots, so it writes mcp.json again.
- CI no longer runs on tag pushes: a release tag is a commit on main, already checked.

### Deploy

### Compatibility

## 2.5.0 — 2026-12-06

### Changes

- Removed the Docker Compose production scripts (compose/production): production runs from the release layout without Docker.
- amo: App.widget_code; the widget is configured with it on install. Outgoing WhatsApp call requests: Call.wa_call_id stays empty until Meta accepts the request. Deleting a Source deletes its amoCRM source. Widget: linked page, es/id/pt/tr translations, images. An App without a site is offered on every site and served from the default site.
- MCP: get_amo_calls and get_amo_status tools; security tests of the MCP server.
- Compatibility guard for the MCP server contract (separator/tests/compat/mcp.json).
- Regulations: project rules in docs/development.md; deploy window, rollback thresholds and rollback order in docs/deploy.md; table locks, PeriodicTask timing, hashed lock and pip-audit in docs/compatibility.md.
- Deploy tools: observe counts tracebacks, exceptions and unit exits from the journal text; migrations run on the leader with lock and statement timeouts and log the WAL LSN; builds run check --deploy; deploy scripts run only when committed; lock files with hashes (qrcode and packaging dropped); guards for lock-heavy migrations and new tasks in migrations.
- CI on GitHub Actions (private origin): migrations check, guards and the full test suite on the production lock, pip-audit; release_report.py blocks a tag that is not on origin or has no green CI run.

### Deploy

- After all nodes switch, for each amo App: the owner fills `widget_code` in the admin (amoCRM, "Keys and scopes" tab), then builds the widget archive with `python manage.py build_amo_widget <code> --out widget.zip` and uploads it to amoCRM.

### Compatibility
