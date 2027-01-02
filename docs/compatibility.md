# Version compatibility

Rules for the agent that writes code. The deploy agent takes its work list from the "Deploy" sections of `CHANGELOG.md` and `separator/home/CHANGELOG.md`.

## Why

A deploy rolls a release out node by node: srv3 → srv4 → srv5 (the private runbook `separator/home/docs/deploy.md`). While srv5 switches, srv4 on the new release serves all traffic. Migrations run **before** the first node switches. A rollback switches back to the previous release and leaves the database as it is.

So for a while the previous release (N−1) and the new one (N) run side by side, and both must work with one database, one set of queues and one cache:

- code N−1 runs on the database after migrations N;
- code N handles messages, cache entries and clients left by N−1;
- after a rollback, code N−1 runs on the database after migrations N.

A change is compatible when both releases work correctly in any combination.

## Where versions meet

The rules below apply only here:

| Place | What outlives one release |
| --- | --- |
| PostgreSQL | schema and data; migrations N are applied while code N−1 still runs |
| Celery (Redis) | queued messages, delayed `countdown`/`eta` tasks, redeliveries after `acks_late`, `PeriodicTask` rows with task names |
| django_redis cache | pickled objects: old code reads what new code stored, and the other way round |
| Sessions | stored in the database as JSON |
| Channel layer, WebSocket | messages between nodes with a `type` field; open connections of the amo widget and the PBX |
| Inbound HTTP and WebSocket | Bitrix24, Meta, amoCRM, Telegram, OLX, the waweb gateway, the PBX, the amo widget, browsers with an open page and old JS |
| MCP server | tool lists cached by agents for an hour; agents calling both releases during a deploy; logins of agents (tokens and clients of `allauth.idp.oidc`) |
| webhook-buffer | webhooks accepted during an outage and delivered later, possibly to another release |
| `.env` on the nodes | variables added on the servers by hand |
| Dependencies | packages installed on a node when a release is built |

Everything else is internal code: functions, classes, modules, templates, calls within one process. Change it freely and leave no old names or fallbacks behind.

## Database and migrations

**Never edit or delete an applied migration**, not even for a typo. Released migrations are listed in `separator/tests/compat/migrations.sha256`.

Code N−1 sees the schema after migrations N, so migration N must not remove or change anything N−1 reads or writes.

| Task | How |
| --- | --- |
| New column | `null=True` or `db_default=...`. Plain `default=` is not enough: it is a Python value, the database does not know it, and an `INSERT` from code N−1 fails on NOT NULL |
| New model | free |
| Remove a field | Release N: drop the field from the model with `SeparateDatabaseAndState`. `state_operations` holds `RemoveField`; `database_operations` holds `AlterField` with `null=True` if the column was NOT NULL without `db_default`. Add a deferred removal item. Release N+1: a migration with `RunSQL("ALTER TABLE ... DROP COLUMN IF EXISTS ...", reverse_sql=migrations.RunSQL.noop)` |
| Remove a model | The same: N — `SeparateDatabaseAndState` with `DeleteModel` in `state_operations` only, foreign keys to it become NULL; N+1 — `RunSQL("DROP TABLE IF EXISTS ...")` |
| Rename a field | In Python only: the new name with `db_column="old_name"`. The column stays |
| Rename a model | Avoid. If needed: the new name with `db_table="old_table"` in `Meta` |
| NULL → NOT NULL, type change | A new field next to the old one (N), backfill and switch the code to it (N or N+1), remove the old field as above |
| Wider `max_length` | free; narrowing is a type change |
| `RunPython` | Idempotent: running it twice breaks nothing. With `reverse_code` (`migrations.RunPython.noop` is fine). Uses `apps.get_model`, never imports models |
| `PeriodicTask` in a migration | After the change: `PeriodicTasks.objects.update_or_create(ident=1, defaults={"last_update": timezone.now()})` with `PeriodicTasks = apps.get_model("django_celery_beat", "PeriodicTasks")`. Without it beat does not reload the schedule. The migration depends on the latest `django_celery_beat` migration |
| Indexes on existing tables | `AddIndexConcurrently` / `RemoveIndexConcurrently` in a migration with `atomic = False` |

### Locks on existing tables

`migrate` runs on the leader with `lock_timeout=5s` and `statement_timeout=30min` (`node.sh migrate`). An operation that waits for a lock longer than 5 s fails, and the deploy stops. An operation that holds a lock while it scans, indexes or rewrites a table blocks the running release for that time. On a table that exists in production:

| Task | How |
| --- | --- |
| Index | `AddIndexConcurrently`, migration with `atomic = False`; never `AddIndex`, `db_index=True` or `Index` in `Meta.indexes` applied by a plain migration |
| ForeignKey, OneToOneField | One migration with `atomic = False` and `SeparateDatabaseAndState`. `state_operations`: the plain `AddField` with `null=True`. `database_operations`: `AddField` with `db_constraint=False`, `db_index=False`, `null=True`, then `RunSQL` with `CREATE INDEX CONCURRENTLY` (`CREATE UNIQUE INDEX CONCURRENTLY` for a one-to-one), `ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY ... NOT VALID` and `ALTER TABLE ... VALIDATE CONSTRAINT ...`, with the names `sqlmigrate` prints for the plain `AddField`. `RunSQL` needs the owner's approval |
| Unique | One migration with `atomic = False` and `SeparateDatabaseAndState`: `state_operations` hold the unique field or `UniqueConstraint`; `database_operations` hold `RunSQL` with `CREATE UNIQUE INDEX CONCURRENTLY ...`, then `ALTER TABLE ... ADD CONSTRAINT ... UNIQUE USING INDEX ...`, with the names `sqlmigrate` prints for the plain operation. Owner's approval |
| Check constraint | `AddConstraintNotValid`, then `ValidateConstraint` (`django.contrib.postgres.operations`) |
| `db_default` | Only non-volatile values and expressions: a constant, `Now()`. A volatile one (`RandomUUID()`, `Random()`, `UUID4()`, `UUID7()`) rewrites the whole table under an exclusive lock |
| Data backfill of a large table | Not in a schema migration: a management command or a task that updates in batches, plus a "Deploy" entry "after migrations" |

A small table (a few thousand rows) may take the plain operation: only with the owner's approval, through `REVIEWED_MIGRATIONS` (below).

### Guard

The guard checks unreleased migrations and skips operations on models and fields that do not exist in the released state. It fails on:

- `RemoveField`, `DeleteModel`;
- `RenameField` and `RenameModel` that change a column or a table;
- `AlterModelTable`;
- `AlterField` that turns NULL into NOT NULL, changes the type (except widening varchar) or the column;
- `AddField` NOT NULL without `db_default`;
- `RunSQL`, always: it needs manual review;
- `RunPython` without `reverse_code`;
- on existing tables (see "Locks on existing tables"):
  - `AddIndex` that is not `AddIndexConcurrently`;
  - `AddConstraint` other than `AddConstraintNotValid`, `AlterUniqueTogether` that adds a set;
  - `AddField` with a foreign key (unless `db_constraint=False` and `db_index=False`), with `unique` or `db_index`, or with a volatile `db_default`;
  - `AlterField` that adds `unique`, `db_index` or a foreign key constraint;
- a migration that names a task absent from the released `celery_tasks.txt` (see "Celery").

Inside `SeparateDatabaseAndState` only `database_operations` are checked.

When the guard catches a migration:

1. Rewrite it following the table above.
2. If it is the second step of a removal, add a `removing` item with `migration` (see "Deferred removals").
3. If the operation is safe but the guard cannot tell (for example `RunSQL` with `CREATE INDEX`), ask the project owner. Only with their explicit approval add the migration to `REVIEWED_MIGRATIONS` in `separator/tests/test_compat.py`, stating who approved it and why.

## Celery

Tasks are serialized as JSON: the message holds the task name and arguments. A worker of either release may execute it.

**The task name is a contract.** No task sets `name=`, so the name is `<module>.<function>`. Moving or renaming the function changes the name: workers will not find the task and `PeriodicTask` stops firing. The snapshot of names is `separator/tests/compat/celery_tasks.txt`.

| Task | How |
| --- | --- |
| Move or rename a function | Set `name="old.path.function"` in the decorator. The name stays |
| Change a task name | Release N: the new task plus an alias under the old name that calls it; mark the alias with `# compat: <id>` and add an item. Release N+1: a data migration switches `PeriodicTask.task` to the new name (and updates `PeriodicTasks`); the code that creates `PeriodicTask` (`separator/olx/models.py`, `separator/olx/utils.py`, `separator/waba/views.py`) writes the new name. Release N+2 or later: remove the alias once `celery inspect scheduled` and `PeriodicTask` no longer reference the old name. Switching in N is wrong: beat N−1 on srv5 sends the new name right after migrate, and N−1 workers drop it |
| New task | Declare it in release N, start sending it in N+1. Otherwise N−1 nodes take a task they do not know from the shared queue and drop it |
| `PeriodicTask` for a new task | Only in N+1, by a migration or by code. beat runs on srv5, which switches last: it fires the task right after migrate, and N−1 workers drop it. The guard fails on a migration that names a task absent from the released snapshot |
| New argument | Optional only, with a default: old messages do not pass it. To remove an argument, stop passing it (N), then drop it from the signature (N+1) |
| Argument meaning | Do not change it. A different meaning needs a new argument |
| Remove a task | Stop sending it (N), delete the function (N+1): a `removing` item with `task` |
| New queue | Add it to `CELERY_QUEUES` and a "Deploy" entry: the servers need a worker for it. Send to it only after the worker runs |

**Idempotency.** A task may run twice: `CELERY_TASK_ACKS_LATE` returns it to the queue after a worker restart; the Redis broker delivers again a task not acknowledged within the visibility timeout (one hour by default), which also hits tasks with an `eta` or `countdown` longer than an hour; a deploy restart kills a worker that does not stop within 120 s, and its tasks return to the queue. A webhook may also arrive twice: webhook-buffer replays requests accepted during an outage (header `X-Webhook-Buffered`), and external systems retry unacknowledged calls. Handlers and tasks deduplicate by external ID, a unique constraint, `get_or_create` or `update_or_create`.

An expired subscription is not an error: the task notifies the client in Bitrix and finishes without retry or exceptions.

## Cache and sessions

- When the structure of a cached object changes (fields, class, format), change the key: add a version suffix, for example `amo:token:v2:<id>`. The old key expires on its own.
- Do not cache instances of classes that may be renamed or moved: pickle stores the class path. Prefer dicts and plain types.
- New session keys are optional: read them with `.get()` and a default. Never change the meaning of an existing key.

## Channel layer and WebSocket

- New message `type`: the consumer handler in release N, sending in N+1. An N−1 consumer crashes on an unknown `type`.
- Removing a type: stop sending (N), remove the handler (N+1).
- JSON for the amo widget and the PBX: fields are only added; client and server ignore unknown fields. Renaming or removing a field works like a removal: both fields first, then the old one goes.

## External URLs and API

URLs called from outside are listed in `separator/tests/compat/external_urls.txt`. The guard checks that each one is served.

- Never rename or remove a listed URL.
- A new external URL goes into the list with a "who calls" comment.
- To move a URL:
  1. Release N: the new URL next to the old one, which keeps working. A "Deploy" entry for re-registration: Telegram `setWebhook`, the Meta app webhook, Bitrix24 handlers on every portal (`event.bind`, `placement.bind`, the SMS provider, robots), the amoCRM integration hook and redirect_uri, the URL configured in the PBX.
  2. After re-registration: a `removing` item with `url`, and the old URL goes.
- amo widget:
  - backend N works with the previous widget version: users keep the old JS open;
  - order: deploy the backend first, then upload the new widget archive (an "Owner" entry).
- API responses and JSON for the browser: fields are only added. A format change needs a new field or a new URL.
- Webhook tests follow the documentation of the sending service, not our code.

## MCP server

`/mcp` serves tools to AI agents of clients and staff. The code is in `separator/mcp/`: `server.py` (server), `auth.py` (login), `tools.py` (what a tool is made of), `data.py`, `channels.py`, `broadcasts.py` (tools); `separator/home/mcp/` adds the billing tools and sections. The official `mcp` library speaks the protocol. Agents keep `tools/list` for `TTL_MS` (an hour), and during a deploy the nodes run different releases, so an agent may read the list from one release and call the other.

The released contract is in `separator/tests/compat/mcp.json`, with the billing part of `separator/home` in `separator/home/compat/mcp.json`: protocol version, tool names, arguments with their types and allowed values, required arguments. It is taken for a staff user with every permission; a client's agent gets the same tools without the arguments that name the client. The guard fails when:

- a tool, an argument or an allowed value (for example a `client_read` section) is gone;
- an argument changed type;
- an existing tool got a new required argument;
- the protocol version changed;
- a tool does not declare `readOnlyHint`, or a released read-only tool is no longer marked `readOnlyHint: true`.

Rules:

- Tools, arguments, section names and allowed values are only added. New arguments of existing tools are optional and keep the old behavior when omitted.
- Result fields are only added; a field never changes meaning or type. A format change needs a new field or a new tool.
- A released read-only tool stays read-only: agents call it without asking anybody. A change of data is a new tool with `readOnlyHint: false`, `destructiveHint` and `idempotentHint`; each one needs the owner's approval, and `WRITE_TOOLS` in `separator/mcp/tests/test_security.py` lists them (those of billing: `separator/home/tests/mcp_world.py`).
- A tool works only with the data of `call.owner`: every query goes through `call.owned()` or the owner. With the tool's Django permission a staff user's agent works with any client and every call names the client (`Tool.client_key`, `telegram_id`); without it the tool has no such arguments and works with the user's own account (`any_client()`). Our bots fill the client in by code and hide a tool without these arguments. `McpClientModeTests` in `separator/mcp/tests/test_security.py` calls every tool with another client's ids.
- A public tool (`permission=None`) works without a login: it only reads, takes nothing that names a client and shows only what everybody may see. Each one needs the owner's approval; `PUBLIC_TOOLS` in the same tests lists them. The only public tools that change data are `guestbook_sign` and `guestbook_reply` (approved by the owner on 2027-01-02, `PUBLIC_WRITE_TOOLS`): they write only to the tables of the guestbook, and since nobody is logged in, the note itself is the record of the change instead of `audit()`. A tool that needs a login never becomes public, a public one may get more optional arguments.
- `Settings.data` (`separator/mcp/models.py`) is JSON that both releases read during a deploy: keys are only added, and a missing key means the old behavior.
- A tool that changes data goes through the services of the client's own page, needs the Django add/change/delete permission of the model from a staff user and leaves an entry in the admin history (`audit()`).
- Repeating a call after a lost answer must do no harm: the tool sets a state instead of switching it, or finds what the first call did. Where that is impossible, the description says to call it once.
- Rename or removal:
  1. Release N: the new name next to the old one, which keeps working, marked `# compat: <id>`, plus an item `kind = "mcp"`.
  2. A later release: the item becomes `removing` with `tool = "name"` (or `"name.argument"`), and the old one goes.
- Protocol versions come with the `mcp` library; `PROTOCOL_VERSIONS` names those of the server card. An upgrade that drops one is a deferred removal.
- Agents stay logged in across releases: `resource_url()`, the scope `mcp`, the addresses under `/identity/o/` and `/.well-known/` do not change.
- Permissions: a tool or section that becomes visible to more staff users is a "Deploy" entry for the owner.

## .env

- A new variable always has a `default` that keeps the current behavior, plus a "Deploy" entry with its name, purpose and production value (no secrets: secrets go to the owner separately).
- Required variables without a default are forbidden. The existing ones are in `separator/tests/compat/required_env.txt`. Making a variable required needs the owner's approval and a check that it is set on every node (`health.sh` compares the `.env` key sets).
- Security settings (`DJANGO_SECRET_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, cookie and HSTS settings) get no new defaults that are unsafe in production. A new warning of `check --deploy` fails the build on the nodes: fix it, or add it to `SILENCED_SYSTEM_CHECKS` in `config/settings/production.py` with the reason, with the owner's approval.
- Removing a variable: the code stops reading it and a "Deploy" entry says "remove from the servers". It is removed from the servers only on the owner's command.

## Dependencies

- Inputs: `requirements/production.txt`, `requirements/vendor.txt` (includes production.txt) and `requirements/asterx.txt`.
- `requirements/lock.txt` is the exact package set of the nodes, with hashes. It is generated, never edited by hand:

  ```bash
  cd requirements
  pip-compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --output-file=lock.txt vendor.txt asterx.txt
  pip-compile --generate-hashes --allow-unsafe --strip-extras --no-emit-index-url --output-file=webhook-buffer.lock webhook-buffer.in
  ```

  pip-compile keeps the versions already in the output file. `webhook-buffer.lock` comes from `requirements/webhook-buffer.in`, which takes its versions from `lock.txt` (`-c lock.txt`).
- A new package: into the right input, then `pip-compile` without `--upgrade`. The lock diff holds only that package and its new dependencies; anything else means stop and report.
- Do not upgrade other packages. Upgrades are a separate task on the owner's command (`pip-compile --upgrade-package <name>`), with a check of stored formats (pickle in the cache, Celery messages, session serialization).
- A package needed by a new migration ships in the same release as the migration.
- Development tools are in `requirements/dev.txt`; they never reach the nodes.
- Once a month: `pip-audit -r requirements/lock.txt --require-hashes --disable-pip`. A vulnerability with a fixed version becomes a proposed upgrade task for the owner. Every release repeats the check before its first step ("Release preparation").
- A lock change needs no "Deploy" entry: the build installs it into a new venv. A "Deploy" entry is needed only for system packages (apt) and anything installed outside the lock.

## Deferred removals

Whatever can only be removed in a later release goes into `docs/compat-pending.toml`; items of the private `separator/home` go into its own `separator/home/compat-pending.toml`:

```toml
[[item]]
id = "amo-token-v1"            # unique: letters, digits, dot, dash, underscore
what = "Old amo token cache key"
kind = "cache"                 # field | table | task | url | mcp | env | ws | cache | api | other
since = "unreleased"           # the release in which the code stopped using it
status = "waiting"             # waiting | removing
# for status = "removing":
# migration = "amo.0009_drop_token_v1"   # kind field / table
# task = "separator.amo.tasks.old_name"  # kind task
# url = "/api/old/"                      # kind url, the path as in external_urls.txt
# tool = "client_read.old_argument"      # kind mcp: a tool or tool.argument
```

Every piece of code kept for the old release carries the marker `# compat: <id>` (`{# compat: <id> #}` in templates, `// compat: <id>` in JS): a task alias, an old URL, reading an old key, handling an old format. `field` and `table` items need no marker: the migration tracks them.

Item lifecycle:

1. **Added**: `status = "waiting"`, `since = "unreleased"`, a line in the "Compatibility" section of the CHANGELOG of the same repository.
2. **Release shipped**: release preparation replaces `since` with the version.
3. **Removal**: in any later release, once release `since` runs on all nodes and the item's own conditions hold (tasks: no references in queues or `PeriodicTask`; URLs: external systems re-registered). The item becomes `removing` with its target field, the marked code goes, fields and tables get a drop migration.
4. **Item deleted**: during preparation of the release that ships the removal.

The guard checks:

- the list format;
- that every marker has an item;
- that every `waiting` item (except `field` and `table`) has a marker;
- that every `removing` item is actually done and no markers remain.

## CHANGELOG.md

Each repository has its own file with the same format and one line of versions; a file holds only the versions that changed its repository: `CHANGELOG.md` for the public code, `separator/home/CHANGELOG.md` for the private `separator/home` (the site, billing with its MCP tools, the deploy tools). A task writes to the file of the repository it changes; a task that changes both writes to both, and the public entry holds no details of the private module.

Every task updates the `## Unreleased` section:

- **Changes**: one line per task: what changed for users or the system.
- **Deploy**: everything the deploy agent does outside the code, with exact names and order:
  - `.env` variables to add or remove;
  - new packages;
  - new queues and workers;
  - one-off commands: before migrations, after migrations or after all nodes switch;
  - re-registration in external systems;
  - service configuration changes on the servers: only as an entry for the owner, the deploy agent does not apply them.
- **Owner**: what the owner does by hand after the deploy, outside the servers; the deploy agent only reports it:
  - building and uploading the amo widget archive.
- **Compatibility**: deferred removal items added and removals done.

Leave an empty subsection empty. For the deploy agent, no entries means no actions outside the code. Say in every "Deploy" entry when it is done: one that needs something before or during the deploy stops the agent, one for after it does not, in the fast mode too.

## Before finishing a task

Run only the tests of what changed, once, when the change is finished. The full suite belongs to the release: its preparation runs it, and CI of both repositories runs it again before the tag.

```bash
# the test files that cover the change
DJANGO_SETTINGS_MODULE=config.settings.vendor python manage.py test separator.<app>.tests.test_<topic>
# only when a model changed
DJANGO_SETTINGS_MODULE=config.settings.vendor python manage.py makemigrations --check --dry-run
# the guards, only when the change touches what they check: migrations, Celery tasks, external URLs, required variables,
# MCP tools, imports between channels and CRMs
DJANGO_SETTINGS_MODULE=config.settings.vendor python manage.py test separator.tests separator.knot.tests.test_boundaries
```

- All tests of an app or the full suite: only on the owner's command.
- No tests after a change of texts, translations, comments, styles or documentation.
- When the owner says "without tests", run none.
- Search the tests for the changed function, field or text and correct their expectations in the same task, also when no tests are run: an outdated expectation stops the release.
- The report names the tests that ran and says that the rest waits for the release.

`config.settings.vendor` needs the private `separator/home`; without it run the same checks with `config.settings.production`.

When `separator/webhook_buffer` or `requirements/webhook-buffer.*` changed, also build its venv from its lock alone and run its tests there, as the CI `webhook-buffer` job does (Redis: `WEBHOOK_BUFFER_TEST_REDIS_URL`, default `redis://127.0.0.1:6379/0`):

```bash
python -m venv /tmp/buffer && /tmp/buffer/bin/pip install -q --no-deps -r requirements/webhook-buffer.lock && /tmp/buffer/bin/pip check
/tmp/buffer/bin/python -m unittest discover -s separator/webhook_buffer/tests -t .
```

The guards need no database. Never silence a red guard by editing the snapshots in `separator/tests/compat/`: they change only during release preparation.

## Release preparation

Only on the owner's command. `/release [version]` (`separator/home/.claude/skills/release/SKILL.md`) is that command for every step below; after step 7 it deploys the tag by `separator/home/docs/deploy.md`. `separator/home/deploy/release.py` implements the steps (`prepare <version>`: 1–6, `publish <version> <subject>`: 7): change both together.

Only a repository changed since its own last release tag (later commits or uncommitted paths) gets the version: the section in `CHANGELOG.md`, the commit and the tag. The other one gets nothing and takes part in the release with its last release.

Before step 1, while no file is changed, `prepare` runs `pip-audit` on `requirements/lock.txt` and `requirements/webhook-buffer.lock`, so that a vulnerable package is found before the push. A finding stops the release: the package is upgraded ("Dependencies") and `prepare` runs again. The line names the newest version on PyPI: `pip-audit` often does not know that it holds the fix, so read its release notes. Only without a fixed version may the owner accept the findings: `prepare <version> --accept-audit`.

1. In `docs/compat-pending.toml` and `separator/home/compat-pending.toml`:
   - delete the `removing` items shipped in this release;
   - set `since` of the `since = "unreleased"` items to the release version.
2. Remove released migrations from `REVIEWED_MIGRATIONS` in `separator/tests/test_compat.py`.
3. In `separator/tests/compat/external_urls.txt` delete the URLs removed in the release and add new ones.
4. Rewrite the snapshots from the clean tree of the release commit:

   ```bash
   python -m separator.tests.test_compat
   ```

   The command rewrites `migrations.sha256`, `celery_tasks.txt`, `required_env.txt` and `mcp.json`. The lines of `separator/home` go to `separator/home/compat/`, the rest to `separator/tests/compat/`; the whole `mcp.json` goes to `separator/home/compat/` with `DJANGO_SETTINGS_MODULE=config.settings.vendor`, the public one never holds the billing part. `mcp.json` comes from the imported code, so run the command in a checkout of the release commit.
5. In `CHANGELOG.md` of each changed repository rename `## Unreleased` to `## <version> — <date>` and add a new empty `## Unreleased` with the four subsections above it. A release needs entries in at least one of the two files.
6. Guards and the full test suite are green locally. The suite runs with `--noinput --parallel 4`, in about two minutes; more processes run the owner's laptop out of memory.
7. On the owner's command:
   1. commit and `git push origin main` in the changed repositories, this one first, then `separator/home`: its CI tests its commit with the public `main`;
   2. CI for the commit is green in both (`gh run list --commit <sha>`), that of `separator/home` in a run started after the public push, also when only the public code changed (`gh workflow run ci.yml --ref main` starts it without a push); the findings of its `audit` job (`pip-audit`) that the owner did not accept before step 1 are shown to the owner;
   3. an annotated tag `<version>` (SemVer, no `v`) on that commit and `git push origin <version>`, in the changed repositories, only after CI of both is green.
