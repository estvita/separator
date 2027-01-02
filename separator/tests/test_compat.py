"""The previous release keeps running next to the new one during a deploy (see docs/compatibility.md).

Guards against changes that break the release still running on other nodes: released migrations,
Celery task names, external URLs, the MCP server contract, required env keys, and the deferred
removals list (docs/compat-pending.toml).

Snapshots of the released state live in separator/tests/compat/ and are rewritten only when a release
is prepared: `python -m separator.tests.test_compat` (see docs/compatibility.md, "Release preparation").
"""

import ast
import hashlib
import json
import os
import re
import sys
import tempfile
import tomllib
from functools import cache
from pathlib import Path

from django.conf import settings
from django.contrib.postgres.functions import RandomUUID
from django.contrib.postgres.operations import AddConstraintNotValid
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import connection
from django.db import migrations
from django.db import models
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.state import ModelState
from django.db.migrations.state import ProjectState
from django.db.models.fields import NOT_PROVIDED
from django.test import SimpleTestCase
from django.urls import Resolver404
from django.urls import resolve

REPO = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "compat"
PENDING = REPO / "docs" / "compat-pending.toml"
# The private separator/home repository keeps its part of the snapshots and of the deferred removals itself;
# without it the guards check the public part alone.
HOME = REPO / "separator" / "home"
HOME_DATA = HOME / "compat"
HOME_PENDING = HOME / "compat-pending.toml"
DOC = "docs/compatibility.md"

UNRELEASED = "unreleased"
WAITING, REMOVING = "waiting", "removing"
KINDS = {"field", "table", "task", "url", "mcp", "env", "ws", "cache", "api", "other"}
DB_KINDS = {"field", "table"}
REMOVAL_TARGET = {"field": "migration", "table": "migration", "task": "task", "url": "url", "mcp": "tool"}

# Unreleased migrations whose breaking operations the project owner approved: "app.name" -> who and why.
# Add entries only with the owner's explicit approval; drop them when the release ships.
REVIEWED_MIGRATIONS = {}

SKIP_DIRS = {"tests", "test", "migrations", "static", "media", "node_modules", "__pycache__"}
MARKER = re.compile(r"(?:#|//|\{#)\s*compat:\s*([\w.-]+)")
VARCHAR = re.compile(r"varchar\((\d+)\)")
# db_default expressions PostgreSQL evaluates per row: adding such a column rewrites the table.
VOLATILE_EXPRESSIONS = {"Random", "RandomUUID", "UUID4", "UUID7"}
VOLATILE_FUNCTIONS = {"RANDOM", "GEN_RANDOM_UUID", "UUIDV4", "UUIDV7", "CLOCK_TIMESTAMP", "TIMEOFDAY", "NEXTVAL"}
LOCKS = '"Locks on existing tables"'
# environ.Env methods whose third positional argument is the default; for the rest it is the second.
ENV_DEFAULT_THIRD = {"__call__", "list", "tuple", "dict", "get_value"}


def _lines(name):
    for path in (DATA / name, HOME_DATA / name):
        if path.parent == HOME_DATA and not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                yield line


def _is_home(line):
    """A snapshot line of separator/home: its migration or env file path, or its task name."""
    return "separator/home/" in line or line.startswith("separator.home.")


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _sources(root, suffixes):
    """(relative path, path) of project sources outside tests, migrations, static and media."""
    for base in ("separator", "config"):
        for dirpath, dirnames, filenames in os.walk(root / base):
            dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
            for filename in sorted(filenames):
                if not filename.endswith(suffixes) or filename.endswith(".min.js"):
                    continue
                if filename == "conftest.py":
                    continue
                path = Path(dirpath) / filename
                yield path.relative_to(root), path


def _parse(path):
    return ast.parse(path.read_text(encoding="utf-8"), str(path))


# Deferred removals ------------------------------------------------------------------------------


def pending_items():
    files = [PENDING, *([HOME_PENDING] if HOME_PENDING.exists() else [])]
    return [item for path in files for item in tomllib.loads(path.read_text(encoding="utf-8")).get("item", [])]


def removing(target):
    """Values of `target` (migration / task / url) of items whose removal is in this release."""
    return {item[target] for item in pending_items() if item.get("status") == REMOVING and item.get(target)}


def compat_markers(root=REPO):
    found = {}
    for rel, path in _sources(root, (".py", ".js", ".html")):
        for match in MARKER.finditer(path.read_text(encoding="utf-8", errors="ignore")):
            found.setdefault(match.group(1), set()).add(rel.as_posix())
    return found


# Migrations -------------------------------------------------------------------------------------


def migration_files(root=REPO):
    for dirpath, dirnames, filenames in os.walk(root / "separator"):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS - {"migrations"})
        if Path(dirpath).name != "migrations":
            continue
        for filename in sorted(filenames):
            if filename.endswith(".py") and filename != "__init__.py":
                path = Path(dirpath) / filename
                yield path.relative_to(root).as_posix(), path


def released_migrations():
    """Relative path -> sha256 of migrations shipped in releases: they are applied on production."""
    return {path: digest for digest, path in (line.split() for line in _lines("migrations.sha256"))}


def _repo_path(migration):
    path = Path(sys.modules[type(migration).__module__].__file__).resolve()
    return path.relative_to(REPO).as_posix() if path.is_relative_to(REPO / "separator") else None


def _model(state, app_label, model_name):
    return state.models.get((app_label, model_name.lower()))


def _field(state, app_label, model_name, field_name):
    model = _model(state, app_label, model_name)
    return model.fields.get(field_name) if model else None


def _table(app_label, model):
    return model.options.get("db_table") or f"{app_label}_{model.name_lower}"


def _column(name, field):
    if field.many_to_many:
        return None
    return field.db_column or (f"{name}_id" if field.many_to_one or field.one_to_one else name)


def _db_type(field):
    if field.is_relation:
        target = field.remote_field.model
        target = target.lower() if isinstance(target, str) else target._meta.label_lower
        return f"{type(field).__name__}->{target}"
    try:
        return field.db_type(connection)
    except Exception:  # noqa: BLE001 - a field that cannot render its type is compared by class
        return type(field).__name__


def _same_or_wider(old, new):
    if old == new:
        return True
    old_varchar = VARCHAR.fullmatch(old or "")
    if old_varchar and new == "text":
        return True
    new_varchar = VARCHAR.fullmatch(new or "")
    return bool(old_varchar and new_varchar and int(new_varchar[1]) >= int(old_varchar[1]))


def _volatile(expression):
    if not hasattr(expression, "get_source_expressions"):
        return False
    function = str(getattr(expression, "function", None) or "").upper()
    if type(expression).__name__ in VOLATILE_EXPRESSIONS or function in VOLATILE_FUNCTIONS:
        return True
    return any(_volatile(source) for source in expression.get_source_expressions() if source is not None)


def _add_field_locks(operation):
    """Index builds, constraint checks and rewrites that adding `operation.field` causes on an existing table."""
    field, name = operation.field, f"{operation.model_name}.{operation.name}"
    found = []
    if field.many_to_one or field.one_to_one:
        if field.db_constraint or field.db_index or field.unique:
            found.append(f"AddField {name}: foreign key on an existing table locks it while the index and constraint are built")
    elif field.unique or field.db_index:
        found.append(f"AddField {name}: index on an existing table is built under a write lock")
    if field.db_default is not NOT_PROVIDED and _volatile(field.db_default):
        found.append(f"AddField {name}: volatile db_default rewrites the table")
    return found


def _alter_field_locks(operation, old, new):
    name = f"{operation.model_name}.{operation.name}"
    found = []
    if new.unique and not old.unique and not new.primary_key:
        found.append(f"AlterField {name}: unique constraint on an existing table is built under a write lock")
    elif new.db_index and not old.db_index and not new.unique:
        found.append(f"AlterField {name}: index on an existing table is built under a write lock")
    if getattr(new, "db_constraint", False) and new.is_relation and not (old.is_relation and getattr(old, "db_constraint", False)):
        found.append(f"AlterField {name}: foreign key constraint is checked under a lock")
    return found


def _operation_problems(app_label, operation, before, after, released):  # noqa: C901, PLR0911, PLR0912
    """Why `operation` breaks code of the released state or locks its tables, given the project state around it."""
    if isinstance(operation, migrations.SeparateDatabaseAndState):
        problems, state = [], before
        for inner in operation.database_operations:
            inner_after = state.clone()
            inner.state_forwards(app_label, inner_after)
            problems += _operation_problems(app_label, inner, state, inner_after, released)
            state = inner_after
        return problems
    if isinstance(operation, migrations.RunSQL):
        return ["RunSQL: needs manual review"]
    if isinstance(operation, migrations.RunPython):
        return [] if operation.reverse_code else ["RunPython without reverse_code"]
    if isinstance(operation, migrations.DeleteModel):
        return [f"DeleteModel {operation.name}"] if _model(released, app_label, operation.name) else []
    if isinstance(operation, migrations.RenameModel):
        if not _model(released, app_label, operation.old_name):
            return []
        old = _table(app_label, _model(before, app_label, operation.old_name))
        new = _table(app_label, _model(after, app_label, operation.new_name))
        return [f"RenameModel {operation.old_name} -> {operation.new_name}: table {old} -> {new}"] if old != new else []
    if isinstance(operation, migrations.AlterModelTable):
        if not _model(released, app_label, operation.name):
            return []
        old = _table(app_label, _model(before, app_label, operation.name))
        new = _table(app_label, _model(after, app_label, operation.name))
        return [f"AlterModelTable {operation.name}: table {old} -> {new}"] if old != new else []
    if isinstance(operation, migrations.AddField):
        field = operation.field
        if not _model(released, app_label, operation.model_name):
            return []
        breaking = (
            not field.many_to_many
            and not field.null
            and field.db_default is NOT_PROVIDED
            and not getattr(field, "generated", False)
        )
        found = [f"AddField {operation.model_name}.{operation.name}: NOT NULL without db_default"] if breaking else []
        return found + _add_field_locks(operation)
    if isinstance(operation, AddIndexConcurrently):
        return []
    if isinstance(operation, migrations.AddIndex):
        if not _model(released, app_label, operation.model_name):
            return []
        return [f"AddIndex {operation.model_name}.{operation.index.name}: existing table, use AddIndexConcurrently"]
    if isinstance(operation, AddConstraintNotValid):
        return []
    if isinstance(operation, migrations.AddConstraint):
        if not _model(released, app_label, operation.model_name):
            return []
        return [f"AddConstraint {operation.model_name}.{operation.constraint.name}: existing table is locked while it is checked"]
    if isinstance(operation, migrations.AlterUniqueTogether):
        if not _model(released, app_label, operation.name):
            return []
        old = {tuple(item) for item in _model(before, app_label, operation.name).options.get("unique_together", ())}
        new = {tuple(item) for item in _model(after, app_label, operation.name).options.get("unique_together", ())}
        added = sorted(new - old)
        return [f"AlterUniqueTogether {operation.name}: {added} on an existing table is built under a write lock"] if added else []
    if isinstance(operation, migrations.RemoveField):
        if _field(released, app_label, operation.model_name, operation.name):
            return [f"RemoveField {operation.model_name}.{operation.name}"]
        return []
    if isinstance(operation, migrations.RenameField):
        if not _field(released, app_label, operation.model_name, operation.old_name):
            return []
        old = _field(before, app_label, operation.model_name, operation.old_name)
        new = _field(after, app_label, operation.model_name, operation.new_name)
        if old.many_to_many or _column(operation.old_name, old) != _column(operation.new_name, new):
            return [f"RenameField {operation.model_name}.{operation.old_name} -> {operation.new_name}: column changes"]
        return []
    if isinstance(operation, migrations.AlterField):
        if not _field(released, app_label, operation.model_name, operation.name):
            return []
        old = _field(before, app_label, operation.model_name, operation.name)
        new = _field(after, app_label, operation.model_name, operation.name)
        changes = []
        if _column(operation.name, old) != _column(operation.name, new):
            changes.append("column changes")
        if old.null and not new.null:
            changes.append("NULL -> NOT NULL")
        old_type, new_type = _db_type(old), _db_type(new)
        if not _same_or_wider(old_type, new_type):
            changes.append(f"type {old_type} -> {new_type}")
        found = [f"AlterField {operation.model_name}.{operation.name}: {', '.join(changes)}"] if changes else []
        return found + _alter_field_locks(operation, old, new)
    return []


@cache
def migration_problems():
    """"app.name" -> problems, for unreleased migrations that break code of the released state."""
    loader = MigrationLoader(None, ignore_no_migrations=True)
    released_paths = set(released_migrations())
    ours = {key: _repo_path(migration) for key, migration in loader.disk_migrations.items()}
    ours = {key: path for key, path in ours.items() if path}
    released_nodes = {key for key, path in ours.items() if path in released_paths}
    leaves = [
        key
        for key in released_nodes
        if not any(child.key in released_nodes for child in loader.graph.node_map[key].children)
    ]
    released = loader.graph.make_state(nodes=leaves, at_end=True, real_apps=loader.unmigrated_apps)
    problems = {}
    for key in sorted(set(ours) - released_nodes):
        app_label = key[0]
        state = loader.project_state(key, at_end=False)
        found = []
        for operation in loader.disk_migrations[key].operations:
            after = state.clone()
            operation.state_forwards(app_label, after)
            found += _operation_problems(app_label, operation, state, after, released)
            state = after
        if found:
            problems[".".join(key)] = found
    return problems


# Celery tasks -----------------------------------------------------------------------------------


def _task_name(decorator):
    """Explicit name= of a Celery task decorator, "" for the default name, None if not a task decorator."""
    target = decorator.func if isinstance(decorator, ast.Call) else decorator
    is_task = (isinstance(target, ast.Name) and target.id == "shared_task") or (
        isinstance(target, ast.Attribute) and target.attr in ("task", "shared_task")
    )
    if not is_task:
        return None
    if isinstance(decorator, ast.Call):
        for keyword in decorator.keywords:
            if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                return keyword.value.value
    return ""


def celery_task_names(root=REPO):
    """Celery names of all tasks: explicit name= or "<module>.<function>" (Celery's default)."""
    names = set()
    for rel, path in _sources(root, (".py",)):
        module = ".".join(rel.with_suffix("").parts).removesuffix(".__init__")
        for node in ast.walk(_parse(path)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for decorator in node.decorator_list:
                    name = _task_name(decorator)
                    if name is not None:
                        names.add(name or f"{module}.{node.name}")
    return names


def migration_task_references(root=REPO):
    """Unreleased migration -> task names it mentions that are not in the released snapshot.

    A PeriodicTask created for such a task fires right after migrate, while workers of the previous
    release still consume the queues: they do not know the task and drop it.
    """
    released_paths = set(released_migrations())
    new_tasks = celery_task_names(root) - set(_lines("celery_tasks.txt"))
    found = {}
    for rel, path in migration_files(root):
        if rel in released_paths:
            continue
        names = {
            node.value
            for node in ast.walk(_parse(path))
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in new_tasks
        }
        if names:
            found[rel] = sorted(names)
    return found


# External URLs ----------------------------------------------------------------------------------


def external_urls():
    """(kind, path as listed, path to resolve) from separator/tests/compat/external_urls.txt."""
    for line in _lines("external_urls.txt"):
        kind, raw = line.split()
        if kind not in ("http", "http-vendor", "asgi-vendor", "ws"):
            raise ValueError(f"external_urls.txt: unknown kind {kind!r} for {raw}")
        yield kind, raw, raw.format(HEALTH_CHECK_TOKEN=getattr(settings, "HEALTH_CHECK_TOKEN", ""))


def url_is_served(kind, path):
    if kind == "asgi-vendor":
        from separator.home.mcp.a2a import PATHS

        return path in PATHS
    if kind == "ws":
        from separator.asterx.routing import websocket_urlpatterns as asterx_patterns
        from separator.waba.routing import websocket_urlpatterns as waba_patterns

        return any(pattern.resolve(path.lstrip("/")) for pattern in [*waba_patterns, *asterx_patterns])
    try:
        # Wagtail's page view catches any path, so landing there means the route is gone.
        return resolve(path).url_name != "wagtail_serve"
    except Resolver404:
        return False


def _checked_urls():
    vendor = "separator.home" in settings.INSTALLED_APPS
    return [(kind, raw, path) for kind, raw, path in external_urls() if not kind.endswith("-vendor") or vendor]


# MCP server -------------------------------------------------------------------------------------


class _AllPermissions:
    """Staff user with every permission: the MCP snapshot covers every tool, argument and section."""

    is_active = is_staff = is_superuser = True
    pk = None

    def has_perm(self, perm, obj=None):
        return True


def home_enabled():
    return "separator.home" in settings.INSTALLED_APPS


def _mcp_argument(schema):
    argument = {"type": schema.get("type")}
    enum = schema.get("enum") or (schema.get("items") or {}).get("enum")
    if enum is not None:
        argument["enum"] = sorted(enum)
    return argument


def _home_permission(permission):
    return permission.startswith("home.")


def mcp_contract(home=True):
    """Protocol version and tool input schemas the MCP server offers to agents of staff; home=False: without the tools
    and client_read sections of separator.home."""
    from separator.mcp import data, server
    from separator.mcp.tools import ADDED_TOOLS

    user = _AllPermissions()
    tools = {}
    for name, tool in server.TOOLS.items():
        if not home and name in ADDED_TOOLS:  # also when its code is public: only separator.home registers it
            continue
        declared = server.declaration(name, tool, user)
        schema = declared.input_schema
        tools[name] = {
            "read_only": declared.annotations.read_only_hint,
            "required": sorted(schema["required"]),
            "arguments": {arg: _mcp_argument(spec) for arg, spec in sorted(schema["properties"].items())},
        }
    if not home:
        permissions = {section.name: section.permission for section in data.SECTIONS}
        permissions |= {name: permission for name, (permission, _) in data.BUILT_SECTIONS.items()}
        sections = tools["client_read"]["arguments"]["sections"]
        sections["enum"] = [name for name in sections["enum"] if not _home_permission(permissions[name])]
    return {"protocol": server.PROTOCOL_VERSIONS[0], "tools": tools}


def released_mcp(home):
    """The whole contract is in separator/home, the public file holds it without the private part."""
    return json.loads(((HOME_DATA if home else DATA) / "mcp.json").read_text(encoding="utf-8"))


def mcp_problems(released, current, gone=frozenset()):
    """Changes that break agents holding the released tool list (cached for TTL_MS, or served by the
    other release during a deploy). `gone` holds "tool" and "tool.argument" removals of this release."""
    problems = []
    if current["protocol"] != released["protocol"]:
        problems.append(f"protocol version {released['protocol']} is no longer the served one")
    for name, tool in current["tools"].items():
        if not isinstance(tool["read_only"], bool):
            problems.append(f"{name}: declare readOnlyHint, true or false")
        elif not tool["read_only"] and released["tools"].get(name, {}).get("read_only"):
            problems.append(f"{name}: a released read-only tool stays read-only; add a new tool for the change")
    for name, old in released["tools"].items():
        if name in gone:
            continue
        new = current["tools"].get(name)
        if new is None:
            problems.append(f"tool {name} is gone")
            continue
        for arg in sorted(set(new["required"]) - set(old["required"])):
            problems.append(f"{name}: argument {arg} became required")
        for arg, spec in old["arguments"].items():
            if f"{name}.{arg}" in gone:
                continue
            now = new["arguments"].get(arg)
            if now is None:
                problems.append(f"{name}: argument {arg} is gone")
                continue
            if now["type"] != spec["type"]:
                problems.append(f"{name}.{arg}: type {spec['type']} -> {now['type']}")
            lost = sorted(set(spec.get("enum", [])) - set(now.get("enum", [])))
            if lost:
                problems.append(f"{name}.{arg}: values {lost} are gone")
    return problems


# Environment ------------------------------------------------------------------------------------


def _env_key(node):
    """Variable read by env(...) / env.<type>(...) without a default, else None."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    if isinstance(func, ast.Name) and func.id == "env":
        method = "__call__"
    elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "env":
        method = func.attr
    else:
        return None
    var = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "var"), None)
    if not (isinstance(var, ast.Constant) and isinstance(var.value, str)):
        return None
    if any(keyword.arg == "default" for keyword in node.keywords):
        return None
    if len(node.args) > (2 if method in ENV_DEFAULT_THIRD else 1):
        return None
    return var.value


def _os_environ_key(node):
    """Variable read by os.environ["KEY"], else None."""
    if not (isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load)):
        return None
    value = node.value
    if not (isinstance(value, ast.Attribute) and value.attr == "environ"):
        return None
    if not (isinstance(value.value, ast.Name) and value.value.id == "os"):
        return None
    key = node.slice
    return key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None


def required_env(root=REPO):
    """"<path> <KEY>" for every environment variable read without a default."""
    found = set()
    for rel, path in _sources(root, (".py",)):
        in_settings = rel.parts[:2] == ("config", "settings")
        for node in ast.walk(_parse(path)):
            key = (in_settings and _env_key(node)) or _os_environ_key(node)
            if key:
                found.add(f"{rel.as_posix()} {key}")
    return found


# Snapshots --------------------------------------------------------------------------------------


def _write_snapshot(name, lines, header=""):
    """Public lines to separator/tests/compat, lines of separator/home to its own compat directory."""
    (DATA / name).write_text(header + "".join(line for line in lines if not _is_home(line)), encoding="utf-8")
    if HOME.exists():
        HOME_DATA.mkdir(exist_ok=True)
        (HOME_DATA / name).write_text(header + "".join(line for line in lines if _is_home(line)), encoding="utf-8")


def write_snapshots(root=REPO):
    """Rewrite the released-state snapshots from the tree at `root` (a release commit)."""
    header = "# Snapshot of the released state. Rewritten only during release preparation (docs/compatibility.md).\n"
    _write_snapshot("migrations.sha256", [f"{_sha256(path)}  {rel}\n" for rel, path in migration_files(root)])
    _write_snapshot("celery_tasks.txt", [f"{name}\n" for name in sorted(celery_task_names(root))], header)
    _write_snapshot("required_env.txt", [f"{key}\n" for key in sorted(required_env(root))], header)
    # Imported code, not `root`: run the command in a checkout of the release commit.
    (DATA / "mcp.json").write_text(json.dumps(mcp_contract(home=False), indent=2) + "\n", encoding="utf-8")
    if home_enabled():
        (HOME_DATA / "mcp.json").write_text(json.dumps(mcp_contract(), indent=2) + "\n", encoding="utf-8")


# Tests ------------------------------------------------------------------------------------------


class MigrationCompatTests(SimpleTestCase):
    def test_released_migrations_are_unchanged(self):
        changed = sorted(
            path
            for path, digest in released_migrations().items()
            if not (REPO / path).is_file() or _sha256(REPO / path) != digest
        )
        self.assertEqual(changed, [], f"Released migrations are applied on production: never edit or delete them ({DOC})")

    def test_unreleased_migrations_keep_released_code_working(self):
        allowed = removing("migration") | set(REVIEWED_MIGRATIONS)
        problems = {key: found for key, found in migration_problems().items() if key not in allowed}
        self.assertEqual(
            problems,
            {},
            "Migrations break the previous release, which keeps running on other nodes. "
            f'Recipes: {DOC}, "Database and migrations" and {LOCKS}; removals go through docs/compat-pending.toml',
        )

    def test_reviewed_migrations_are_current(self):
        stale = sorted(key for key in REVIEWED_MIGRATIONS if key not in migration_problems())
        self.assertEqual(stale, [], "Migrations are released or no longer break anything: remove them from REVIEWED_MIGRATIONS")


class MigrationOperationTests(SimpleTestCase):
    """The migration guard on synthetic operations: "thing" is a released table, "fresh" is not."""

    app = "compat_test"

    def released(self):
        state = ProjectState()
        for name in ("thing", "other"):
            fields = [("id", models.AutoField(primary_key=True))]
            if name == "thing":
                fields.append(("name", models.CharField(max_length=10)))
            state.add_model(ModelState(self.app, name, fields, options={"unique_together": set()}))
        return state

    def problems(self, operation):
        before = self.released()
        before.add_model(ModelState(self.app, "fresh", [("id", models.AutoField(primary_key=True))]))
        after = before.clone()
        operation.state_forwards(self.app, after)
        return _operation_problems(self.app, operation, before, after, self.released())

    def assertFlagged(self, operation):
        self.assertNotEqual(self.problems(operation), [], operation.describe())

    def assertAllowed(self, operation):
        self.assertEqual(self.problems(operation), [], operation.describe())

    def test_index_on_existing_table_must_be_concurrent(self):
        self.assertFlagged(migrations.AddIndex("thing", models.Index(fields=["name"], name="thing_name")))
        self.assertAllowed(AddIndexConcurrently("thing", models.Index(fields=["name"], name="thing_name")))
        self.assertAllowed(migrations.AddIndex("fresh", models.Index(fields=["id"], name="fresh_id")))

    def test_constraint_on_existing_table(self):
        unique = models.UniqueConstraint(fields=["name"], name="thing_name_unique")
        check = models.CheckConstraint(condition=models.Q(id__gt=0), name="thing_id_positive")
        self.assertFlagged(migrations.AddConstraint("thing", unique))
        self.assertFlagged(migrations.AddConstraint("thing", check))
        self.assertAllowed(AddConstraintNotValid("thing", check))
        self.assertAllowed(migrations.AddConstraint("fresh", models.UniqueConstraint(fields=["id"], name="fresh_u")))
        self.assertFlagged(migrations.AlterUniqueTogether("thing", {("id", "name")}))

    def test_foreign_key_on_existing_table(self):
        self.assertFlagged(
            migrations.AddField("thing", "other", models.ForeignKey(f"{self.app}.other", models.CASCADE, null=True))
        )
        self.assertFlagged(
            migrations.AddField("thing", "one", models.OneToOneField(f"{self.app}.other", models.CASCADE, null=True))
        )
        loose = models.ForeignKey(f"{self.app}.other", models.CASCADE, null=True, db_constraint=False, db_index=False)
        self.assertAllowed(migrations.AddField("thing", "other", loose))
        self.assertAllowed(
            migrations.AddField("fresh", "other", models.ForeignKey(f"{self.app}.other", models.CASCADE, null=True))
        )

    def test_added_field_with_index_or_volatile_default(self):
        self.assertFlagged(migrations.AddField("thing", "code", models.CharField(max_length=5, null=True, unique=True)))
        self.assertFlagged(migrations.AddField("thing", "code", models.CharField(max_length=5, null=True, db_index=True)))
        self.assertFlagged(migrations.AddField("thing", "uid", models.UUIDField(db_default=RandomUUID())))
        self.assertAllowed(migrations.AddField("thing", "code", models.CharField(max_length=5, db_default="")))
        self.assertAllowed(migrations.AddField("fresh", "uid", models.UUIDField(db_default=RandomUUID())))

    def test_altered_field_gaining_index_or_unique(self):
        self.assertFlagged(migrations.AlterField("thing", "name", models.CharField(max_length=10, unique=True)))
        self.assertFlagged(migrations.AlterField("thing", "name", models.CharField(max_length=10, db_index=True)))
        self.assertAllowed(migrations.AlterField("thing", "name", models.CharField(max_length=20)))


class CeleryTaskCompatTests(SimpleTestCase):
    def test_released_task_names_still_exist(self):
        missing = set(_lines("celery_tasks.txt")) - celery_task_names() - removing("task")
        self.assertEqual(
            sorted(missing),
            [],
            "Celery task names of the released state are gone: old workers, delayed tasks and PeriodicTask use them. "
            f'When moving a function, set name="old.name"; removal: {DOC}, "Celery"',
        )

    def test_new_task_named_in_a_migration_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "separator" / "demo"
            (app / "migrations").mkdir(parents=True)
            (app / "tasks.py").write_text("@shared_task\ndef ping():\n    pass\n", encoding="utf-8")
            (app / "migrations" / "0001_schedule.py").write_text(
                'TASK = "separator.demo.tasks.ping"\nOLD = "separator.amo.tasks.check_alive"\n', encoding="utf-8"
            )
            self.assertEqual(
                migration_task_references(Path(tmp)),
                {"separator/demo/migrations/0001_schedule.py": ["separator.demo.tasks.ping"]},
            )

    def test_migrations_schedule_only_released_tasks(self):
        self.assertEqual(
            migration_task_references(),
            {},
            "Migrations name tasks that the previous release does not have: its workers drop them. "
            f'Create the PeriodicTask in the next release ({DOC}, "Celery")',
        )


class ExternalUrlCompatTests(SimpleTestCase):
    def test_external_urls_are_served(self):
        gone = removing("url")
        missing = [raw for kind, raw, path in _checked_urls() if raw not in gone and not url_is_served(kind, path)]
        self.assertEqual(
            missing,
            [],
            "External URLs are no longer served, but Bitrix24, Meta, amoCRM, Telegram, OLX, the PBX and the widget "
            f'call them. Add a new URL next to the old one ({DOC}, "External URLs and API")',
        )


class McpCompatTests(SimpleTestCase):
    def test_released_mcp_contract_still_works(self):
        for home in (False, True) if home_enabled() else (False,):
            with self.subTest(home=home):
                self.assertEqual(
                    mcp_problems(released_mcp(home), mcp_contract(home), removing("tool")),
                    [],
                    "Agents keep the released MCP tool list for an hour and talk to both releases during a deploy. "
                    f'Tools, arguments and values are only added, new arguments are optional ({DOC}, "MCP server")',
                )

    def test_a_read_only_tool_never_starts_to_write(self):
        def contract(**read_only):
            return {"protocol": "1", "tools": {
                name: {"read_only": value, "required": [], "arguments": {}} for name, value in read_only.items()
            }}

        released = contract(read=True, write=False)
        self.assertEqual(mcp_problems(released, contract(read=True, write=False, new_write=False)), [])
        self.assertEqual(mcp_problems(released, contract(read=True, write=True)), [])
        self.assertEqual(len(mcp_problems(released, contract(read=False, write=False))), 1)
        self.assertEqual(len(mcp_problems(released, contract(read=True, write=False, undeclared=None))), 1)


class EnvCompatTests(SimpleTestCase):
    def test_no_new_required_env(self):
        new = sorted(required_env() - set(_lines("required_env.txt")))
        self.assertEqual(
            new,
            [],
            "New required environment variables: the nodes do not have them yet. Add a default that keeps the old "
            f'behavior and a "Deploy" entry in CHANGELOG.md ({DOC}, ".env")',
        )

    def test_required_env_snapshot_is_current(self):
        stale = sorted(set(_lines("required_env.txt")) - required_env())
        self.assertEqual(stale, [], "Variables are no longer required: remove them from separator/tests/compat/required_env.txt")


class PendingRemovalsTests(SimpleTestCase):
    def test_items_are_well_formed(self):
        items = pending_items()
        ids = [item.get("id") for item in items]
        errors = [f"duplicate id: {item_id}" for item_id in sorted({i for i in ids if ids.count(i) > 1})]
        for item in items:
            name = item.get("id", "?")
            missing = [field for field in ("id", "what", "kind", "since", "status") if not item.get(field)]
            if missing:
                errors.append(f"{name}: missing fields {missing}")
            if item.get("kind") not in KINDS:
                errors.append(f"{name}: kind must be one of {sorted(KINDS)}")
            if item.get("status") not in (WAITING, REMOVING):
                errors.append(f"{name}: status must be {WAITING!r} or {REMOVING!r}")
            if item.get("status") == REMOVING:
                if item.get("since") == UNRELEASED:
                    errors.append(f"{name}: removal is allowed only in a release after since, and since is still {UNRELEASED!r}")
                target = REMOVAL_TARGET.get(item.get("kind"))
                if target and not item.get(target):
                    errors.append(f"{name}: set {target} for the removal")
        self.assertEqual(errors, [], f'docs/compat-pending.toml: format in {DOC}, "Deferred removals"')

    def test_markers_match_items(self):
        markers = compat_markers()
        items = {item["id"]: item for item in pending_items() if item.get("id")}
        found = {
            "marker without an item": sorted(set(markers) - set(items)),
            f"{WAITING!r} item without a marker in code": sorted(
                item_id
                for item_id, item in items.items()
                if item.get("status") == WAITING and item.get("kind") not in DB_KINDS and item_id not in markers
            ),
            f"{REMOVING!r} item, but marked code is still there": sorted(
                f"{item_id}: {sorted(markers[item_id])}"
                for item_id, item in items.items()
                if item.get("status") == REMOVING and item_id in markers
            ),
        }
        self.assertEqual(found, dict.fromkeys(found, []), f"Markers # compat: <id> and docs/compat-pending.toml ({DOC})")

    def test_removals_are_done(self):
        listed = {raw: (kind, path) for kind, raw, path in _checked_urls()}
        not_done = []
        for item in pending_items():
            if item.get("status") != REMOVING:
                continue
            name = item.get("id", "?")
            migration = item.get("migration")
            if migration and migration not in migration_problems():
                not_done.append(f"{name}: {migration} is not among unreleased migrations or removes nothing")
            task = item.get("task")
            if task and task in celery_task_names():
                not_done.append(f"{name}: task {task} is still declared")
            tool = item.get("tool")
            if tool:
                tool_name, _, arg = tool.partition(".")
                offered = mcp_contract()["tools"]
                if tool_name in offered and (not arg or arg in offered[tool_name]["arguments"]):
                    not_done.append(f"{name}: MCP {tool} is still offered")
            url = item.get("url")
            if url and url not in listed:
                not_done.append(f"{name}: {url} is not in separator/tests/compat/external_urls.txt")
            elif url and url_is_served(*listed[url]):
                not_done.append(f"{name}: {url} is still served")
        self.assertEqual(not_done, [], f"{REMOVING!r} items in docs/compat-pending.toml are not done")


if __name__ == "__main__":
    import django

    # The same default as manage.py; mcp_contract() imports models, so apps must be loaded.
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.production")
    django.setup()
    write_snapshots(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else REPO)
