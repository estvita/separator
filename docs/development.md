# Development

Rules for agents that change this repository. The local `AGENTS.md` (not in git) adds the servers, the network and the owner's personal rules.

## Working with the owner

- Do not change code without an explicit instruction. When code changes are needed, agree on all edits first; write no code before approval.
- Do not change code unrelated to the topic under discussion.
- Translate every new or changed UI string in the same task into all languages of `LANGUAGES` (`config/settings/base.py`). English is the base language: `msgid` is the English text and `locale/en_US` keeps `msgstr` empty; every other locale gets its translation in `locale/<locale>/LC_MESSAGES/django.po`. Then run `python manage.py compilemessages`.
- Commit and push only on the owner's command. `/release [version]` is that command for the release commit (the uncommitted work included) and its tag.

## Language

Write all instructions for agents in English: `AGENTS.md`, this document, the regulations in `docs/`, skills, guard and test messages, comments in instruction and config files. Replies in the chat stay in the user's language.

## Version compatibility

Where the old and new versions meet (database, Celery tasks, cache, WebSocket, URLs and API, `.env`, dependencies), make only changes compatible with the old version; read [compatibility.md](compatibility.md) before such changes. Internal code (functions, classes, modules) is refactored freely: leave no old names or fallbacks.

## Channels and CRMs

Channel and CRM integrations go only through `separator/knot` (the channel ↔ CRM link and the tariff).

- Before any work on a channel (waba, waweb, olx, telegram, a new one) or a CRM (bitrix, amo, a new one), read `separator/knot/AGENTS.md`.
- Channel modules do not import `separator.bitrix` / `separator.amo`; CRM modules do not import channel modules. They connect through `knot.crm.target()`, `knot.channels`, `knot.lines`.
- A channel's tariff is only `knot.date_end` / `knot.is_expired()`, plus `knot.broadcast_limit` (free WABA broadcasts with an unpaid knot) and the hitchhiker tariff (`knot.hitchhiker_text()`: an unpaid WABA knot carries signed text); never add subscription fields to a channel model.
- `separator/knot/tests/test_boundaries.py` checks the boundaries; never add new violations to its exception lists.
- Before changing or adding a Bitrix24 placement (a page inside Bitrix24: CRM card or chat widget, connector settings, deal billing tab), read [placements.md](placements.md).
- An expired subscription is not a programming error. It must not trigger retry or raise in Celery: only notify the client in the CRM (`crm.send_error()`) and finish processing normally.

## Tests

The tests of a module are in its `tests/` folder, one `test_<topic>.py` per topic; nothing of the tests lies next to the code.

Check tests of webhook handling against the documentation of the service that sends the webhooks, not against the existing code.

## MCP server for AI agents

`/mcp` ([mcp.md](mcp.md)) serves AI agents of clients (own data only) and staff (Django permissions): client sections in `separator/mcp/data.py`, channels and templates in `separator/mcp/channels.py`, broadcasts in `separator/mcp/broadcasts.py`, what a tool is made of in `separator/mcp/tools.py`. The private `separator/home/mcp/` adds billing (tools in `billing.py`, sections in `sections.py`) and registers the public prices, search and pages tools from `separator/mcp/site.py`. `separator/mcp` never imports `separator.home`: another app adds its tools and sections in `AppConfig.ready()`.

- Every task that adds model fields, a model, a module, a channel or a CRM integration includes an MCP check: read these files and see whether the new data or state is reachable through an existing tool or `client_read` section.
- If it is not, propose MCP changes in the same reply as the main plan, without waiting to be asked:
  - a new field in an existing section or tool result;
  - a new section;
  - or a new tool: name, arguments, result fields, the one Django permission a staff user needs. Clients get every tool for their own data, so say what it shows or changes for them.
- If nothing is worth exposing, say so in one line with the reason.
- MCP edits follow the same approval rule as other code and the "MCP server" rules of [compatibility.md](compatibility.md). A tool that changes data needs the owner's approval of that tool.

## Production

- Development runs only on the local test server (port 8000, no Docker). It is not production.
- Work on production, and moving data there, only on the owner's separate direct command.
- Deploy to production only through `/deploy` or `/release` (`separator/home/docs/deploy.md`), or, by the owner without an agent, `separator/home/deploy/release.py` (same file, "Manual release"); never `git push` to the servers.
- From an agent session, reach the servers only through `separator/home/deploy/`. Raw `ssh`, `scp` and `rsync` ask the owner for confirmation (`.claude/settings.json`). `git push origin main` and `git push origin <version>` run without asking; force pushes, deletions, `+` refspecs and pushes to the servers are denied.
- Read-only diagnostics on production only on the owner's direct command. Print no secrets: no `.env` values, passwords, tokens or URLs with credentials.
- Never change the configuration of any service on the production nodes. When a configuration or architecture change looks necessary, describe it in the chat and wait for an explicit command.
- Capacity, load measurements and load tests, scaling of gunicorn or Celery: `separator/home/docs/capacity.md`.
- Public files (everything outside `separator/home`) hold no server addresses, server users or paths on the servers; those go to `separator/home/docs/`.

## Documentation site

Read the Docs builds `docs/*.md` with Sphinx and MyST (`.readthedocs.yaml`, `docs/conf.py`); a warning fails the build.

- A new page goes into the menu in `docs/index.md`; a page that is not for the site goes into `exclude_patterns` of `docs/conf.py`.
- A page has one `#` heading and skips no heading level. Links to pages and images are relative (`img/x.png`); links to files outside the site are full GitHub URLs.
- After changing a page: `pip install -r docs/requirements.txt` in a separate venv, then `python -m sphinx -W --keep-going -b html docs <a folder outside the repository>`.

## Before finishing a task

Run the checks in [compatibility.md](compatibility.md), "Before finishing a task": only the tests of what changed, never the full suite. After the owner orders a push, the work is done when CI (`.github/workflows/ci.yml`) is green for its commit: `gh run list --commit <sha>`.

## Repository

- `origin` is the public `estvita/separator`. `separator/home` is a clone of the private `estvita/separator-private`, ignored here: the gulin.kz site and billing with its MCP tools, plus the deploy tools (`deploy/`), the production runbook (`docs/`) and the `/deploy` and `/release` skills. The code here works without it: every use of `separator.home` sits under `"separator.home" in settings.INSTALLED_APPS`.
- Never copy files of `separator/home` into this repository. Commit them with `git -C separator/home`; a task that touches both is a commit in each, on one command of the owner.
- Both repositories share one line of versions. `/release` commits, pushes and tags only a repository changed since its own last release; the other one takes part in the release with its last tag.
- CI runs on every push to `main` (a release tag is a commit on `main`, so it is not checked again): migrations check, guards, the full test suite on the production lock without `separator/home`, webhook-buffer built from its own lock and tested there, the documentation site, and `pip-audit` (not blocking). It has no secrets and never deploys. `separator/home` calls the same workflow with `home: true` on its pushes to `main`: the suite then runs with `config.settings.vendor` on the public `main`. A release is tagged only after CI of both is green.
