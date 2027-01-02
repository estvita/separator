# knot — channel ↔ CRM link and tariff

`Knot` is one row per channel: exactly one channel field (`waba_phone`, `waweb_session`, `olx_user`, `telegram_bot`),
at most one CRM target (`line` — a Bitrix24 open line, `amo_source` — an amoCRM source) and `date_end` — paid until.
`broadcast_limit` — free WABA broadcast messages per calendar month while the knot is unpaid; empty means
`SiteProfile.broadcast_limit` of the owner's site, 0 means unlimited; a paid knot has no limit (`waba.utils.broadcast_quota`).
Hitchhiker tariff: an unpaid knot of a channel in `HITCHHIKER_SERVICES` (WABA) keeps carrying text while the owner's site has
a `users.Message` with the code `hitchhiker`, its signature. CRM texts go out signed; files in both directions, templates and
interactive messages are left out and the CRM chat says so. Without the message an unpaid knot delivers nothing.
Channels and CRMs do not know about each other: all communication goes through this module.

## Files

| File | What it provides |
|---|---|
| `models.py` | `Knot`, `CHANNEL_SERVICES` (field → service code), `Knot.objects.owned(owner=...)`, `of_service(code)`, `with_owner_id()`, `knot.channel/owner/service/label`, `crm_connected`, `attach_line()`, `is_expired()`, `hitchhiker_text()`, `is_blocked()` |
| `crm.py` | channel → CRM: `target(knot, host=None)` returns `BitrixTarget` / `amo.target.AmoChatTarget` or `None` (no CRM linked) |
| `channels.py` | CRM → channel: `send_from_crm(task, knot, crm, msg)`, `send_sms(...)` — dispatch by `knot.service` |
| `media.py` | files passed to CRMs by link, all at `/media/temp/`: `proxy_url(host, kind, filename, **payload)` — a channel file fetched on request by the channel's `open_media(payload)` (`waba.utils`, `telegram.services`), so any node serves it; `serve` — the view, also for local temp files of `bitrix.utils.save_temp_file` |
| `lines.py` | UI for linking a channel to a CRM: `available`, `connect`, `relink`, `unlink`, `candidates`, `status_label`, `portal_lines`, `is_crm_admin` |
| `search.py` | `channel_page(request, queryset, fields)` — search, the "free" filter and pagination of a channel list |
| `jobs.py` | outcome of a channel send started from a CRM widget: `new()` key, `done(key, error)` in the channel task, `state(key)` for the widget (`docs/placements.md`) |
| `signals.py` | a `Knot` is created automatically when a channel is created (`CHANNEL_SENDERS`) |
| `admin.py` | `KnotInline` for a channel's admin, `KnotAdmin` |
| `tests/testing.py` | `RoutingTestCase` + `FakeHttp`: a ready world of CRMs and channels, fake external services, Celery eager |

## Rules

- Inbound, channel → CRM: `crm = knot_crm.target(knot)`; `None` means no CRM is linked: skip. After that only the target's methods
  (`send_message`, `send_file`, `send_error`, ...), no direct calls to `separator.bitrix` / `separator.amo`.
- Outbound, CRM → channel: the CRM module finds the `Knot` by its line or source and calls `knot_channels.send_from_crm`.
- Tariff: check `knot.is_blocked()` before delivery in either direction (unpaid and no hitchhiker tariff); `is_expired()` alone is
  for what the hitchhiker tariff does not open, such as the broadcast limit. An expired subscription is not an error: report it through
  `crm.send_error(...)` and finish the task normally, without retry or raise. Example: `separator/amo/tasks.py:process_chat_hook`.
- Trial: `separator.home.utils.get_trial(owner, service)` → `knot.date_end`, only under
  `if "separator.home" in settings.INSTALLED_APPS` (`home` is a private module).
- A user's channel lists: `Knot.objects.owned(owner=user).of_service(code)`, caption `knot.label`;
  in channel views — `knot_lines` and `knot_search`; choosing a channel for a line on the CRM side — `knot_lines.candidates`.

## New channel — checklist

1. A channel model with an `owner` field; no subscription field.
2. `models.py`: `OneToOneField(..., on_delete=CASCADE, related_name="knot", null=True, blank=True)` + an entry in
   `CHANNEL_SERVICES`. The knot migration recreates the `knot_exactly_one_channel` constraint.
3. `signals.py`: the model in `CHANNEL_SENDERS`.
4. `channels.py`: a `knot.service == "<code>"` branch in `send_from_crm` (and in `send_sms` if the channel supports SMS).
5. `models.py`: a branch in `Knot.label`. `admin.py`: the field in `KnotAdmin.fields` / `search_fields` / `autocomplete_fields`; `KnotInline` in the channel's admin.
6. Channel views: linking through `knot_lines`, the list through `knot_search.channel_page`.
7. Inbound: `knot_crm.target(knot)` + the `is_blocked()` check.
8. Tests on `RoutingTestCase`; the webhook format follows the service's documentation, not the existing code.

## New CRM — checklist

1. A target class with the same public interface as `BitrixTarget` (checked by `tests/test_boundaries.py`):
   `send_message`, `send_error`, `send_file`, `file_url`, `chat_notice`, `delivery_status`, `call`,
   `update_sms_status`, `register_sms_sender`, `has_feature`, `public_host`,
   properties `id`, `portal`, `site_id`, `site_domain`, `file_as_url`. Anything unsupported is a safe no-op.
2. `models.py`: `OneToOneField(..., on_delete=SET_NULL, related_name="knot", null=True, blank=True)`; include it in
   `crm_connected`.
3. `crm.py`: a branch in `target()`.
4. `search.py`: the fields in `LINE_FIELDS` and in the "free" filter.
5. Inbound from the CRM: find the `Knot` → `is_blocked()` → `knot_channels.send_from_crm`.

## Boundaries

`tests/test_boundaries.py` forbids imports channel → CRM and CRM → channel (except `separator.knot`).
`ALLOWED` — permitted links: WABA calls are routed outside knot (`Phone.call_dest`, `amo.Route`,
Voximplant SIP in Bitrix24); do not move them into knot.
`KNOWN_VIOLATIONS` — existing debt; it may only shrink.
