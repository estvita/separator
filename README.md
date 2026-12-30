# Separator

Self-hosted hub that connects messaging channels to CRMs. One installation serves any number of users and their accounts: every channel (a WhatsApp number, a Telegram bot, an OLX account…) is linked to at most one CRM, and messages, files and calls flow both ways.

Documentation: [separator.readthedocs.io](https://separator.readthedocs.io/).

**Channels**

- WhatsApp Cloud API (WABA): messages, templates, broadcasts, calls with a browser softphone — [docs](docs/waba.md), [broadcasts](docs/waba_broadcasts.md), [calls](docs/waba_calls.md)
- WhatsApp Web — [docs](docs/waweb.md)
- Telegram bots — [docs](docs/telegram.md)
- OLX — [docs](docs/olx.md), [adverts](docs/olx_adverts.md)
- Asterisk PBX (AsterX) — [docs](docs/asterx.md)
- Chat-bot connector BitBot: Dify, Typebot, Langflow — [docs](docs/bitbot.md)

**CRMs**

- Bitrix24: open lines, telephony, local and marketplace apps with OAuth 2.0 — [docs](docs/bitrix.md)
- amoCRM / Kommo — [docs](docs/amo.md)
- Twenty — [docs](docs/twenty.md)

**AI agents**

- MCP server at `/mcp`: any agent with MCP support works with its user's channels, templates, broadcasts and calls — [docs](docs/mcp.md)

Channels and CRMs never call each other directly: they meet in `separator/knot` (the channel ↔ CRM link and the paid period), so a new channel works with every CRM and the other way round.

**Stack:** Python 3.13, Django, Celery, Django Channels, PostgreSQL, Redis.

## Install

Needs Python 3.13, PostgreSQL 15+ and Redis.

```bash
git clone https://github.com/estvita/separator
cd separator
python3 -m venv .venv && source .venv/bin/activate
pip install --no-deps -r requirements/lock.txt

python scripts/generate_keys.py   # .env from docs/example/env.example with new keys: only on a NEW install
nano .env                         # DATABASE_URL, REDIS_URL, DJANGO_ALLOWED_HOSTS, CSRF_TRUSTED_ORIGINS

python manage.py migrate
python manage.py collectstatic --noinput
python manage.py compilemessages
python manage.py createsuperuser
python manage.py runserver 0.0.0.0:8000
```

`SALT_KEY` encrypts tokens and secrets in the database: keep it safe and never regenerate it on a running installation (`generate_keys.py` rewrites it). Upgrading an installation without encryption: [docs/encryption_migration.md](docs/encryption_migration.md).

The admin is at `/admin/` unless `DJANGO_ADMIN_URL` says otherwise.

## Run in production

- the web app with gunicorn (WSGI) and daphne (ASGI, for the WebSocket of the softphone and the PBX);
- a Celery worker for the queues and Celery beat for the periodic tasks;
- nginx in front; optionally [webhook-buffer](docs/webhook_buffer.md), which keeps incoming webhooks while the app is down.

Example systemd units and an nginx config: [docs/example](docs/example). Updating: `git pull`, `pip install --no-deps -r requirements/lock.txt`, `python manage.py migrate`, `collectstatic`, `compilemessages`, then restart the services.

## Contributing

1. Fork, branch from `main`, open a pull request to `main`.
2. Before pushing:

   ```bash
   pip install -r requirements/dev.txt
   DJANGO_SETTINGS_MODULE=config.settings.production python manage.py makemigrations --check --dry-run
   DJANGO_SETTINGS_MODULE=config.settings.production python manage.py test
   ```

3. CI (`.github/workflows/ci.yml`) runs the same on every pull request, plus the compatibility guards, the webhook-buffer tests and `pip-audit`.

Rules worth knowing before a change:

- Production updates node by node, so the old and the new release run side by side on one database and one set of queues. Migrations, Celery task names, URLs and `.env` must stay compatible with the previous release: [docs/compatibility.md](docs/compatibility.md).
- Channels and CRMs talk only through `separator/knot`: [separator/knot/AGENTS.md](separator/knot/AGENTS.md).
- UI strings are English `msgid`s; add the Russian translation to `locale/ru_RU/LC_MESSAGES/django.po`.
- Note user-visible changes under `## Unreleased` in [CHANGELOG.md](CHANGELOG.md).
- Project rules for people and AI agents: [docs/development.md](docs/development.md).

`separator/home` is the private module of the hosted service (its site and billing). It is not part of this repository and not needed: the code works without it, and `config.settings.vendor` is the only setting that requires it.

## License

Copyright (C) 2024–2026 estvita.

[GNU AGPLv3](LICENSE) for releases after 2.7.0; 2.7.0 and earlier stay under MIT. Running a modified Separator as a network service obliges you to offer its source to the service's users (AGPLv3, section 13).
