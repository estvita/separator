"""Channels and CRMs meet only in separator.knot (see separator/knot/AGENTS.md)."""

import ast
import inspect
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]  # .../separator (the package)
CHANNELS = ("waba", "waweb", "olx", "telegram")
CRMS = ("bitrix", "amo")

# Allowed: WABA calls are routed outside knot (Phone.call_dest, amo.Route, bitrix.CallRoute, Voximplant SIP). file -> apps.
ALLOWED = {
    "bitrix/tasks.py": {"waba"},  # register_voximplant_sip
    "bitrix/calls.py": {"waba"},  # CRM route of call_dest b24
    "amo/calls.py": {"waba"},
    "amo/numbers.py": {"waba"},
    "amo/views.py": {"waba"},  # widget: numbers' call routing
}

# Existing debt: file -> forbidden apps it imports. Only shrink this list.
KNOWN_VIOLATIONS = {
    "waba/models.py": {"bitrix"},
    "telegram/tasks.py": {"bitrix"},
    "bitrix/utils.py": {"waba"},
    "bitrix/placements.py": {"waba"},
    "amo/tasks.py": {"waba"},
}


def _excused(path):
    return ALLOWED.get(path, set()) | KNOWN_VIOLATIONS.get(path, set())


def _sources(app):
    for path in sorted((ROOT / app).rglob("*.py")):
        rel = path.relative_to(ROOT)
        if "tests" in rel.parts or "migrations" in rel.parts or rel.name in ("tests.py", "conftest.py"):
            continue
        yield rel, path


def _imported_apps(rel, path):
    package = ["separator", *rel.parts[:-1]]
    apps = set()
    for node in ast.walk(ast.parse(path.read_text(), str(path))):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = package[: len(package) - node.level + 1] if node.level else []
            module = ".".join([*base, node.module] if node.module else base)
            names = [module] if node.module else [f"{module}.{alias.name}" for alias in node.names]
        else:
            continue
        for name in names:
            parts = name.split(".")
            if len(parts) > 1 and parts[0] == "separator":
                apps.add(parts[1])
    return apps


def _violations(apps, forbidden):
    found = {}
    for app in apps:
        for rel, path in _sources(app):
            bad = _imported_apps(rel, path) & set(forbidden)
            if bad:
                found[rel.as_posix()] = bad
    return found


class BoundaryTests(SimpleTestCase):
    def assert_no_new(self, found, direction):
        new = {path: sorted(apps - _excused(path)) for path, apps in found.items() if apps - _excused(path)}
        self.assertEqual(
            new, {}, f"{direction} imports bypass separator.knot (see separator/knot/AGENTS.md)"
        )

    def test_channels_do_not_import_crms(self):
        self.assert_no_new(_violations(CHANNELS, CRMS), "Channel -> CRM")

    def test_crms_do_not_import_channels(self):
        self.assert_no_new(_violations(CRMS, CHANNELS), "CRM -> channel")

    def test_known_violations_are_current(self):
        found = {**_violations(CHANNELS, CRMS), **_violations(CRMS, CHANNELS)}
        for name, entries in (("KNOWN_VIOLATIONS", KNOWN_VIOLATIONS), ("ALLOWED", ALLOWED)):
            stale = {
                path: sorted(apps - found.get(path, set()))
                for path, apps in entries.items()
                if apps - found.get(path, set())
            }
            self.assertEqual(stale, {}, f"No longer imported: remove these entries from {name}")


class CrmTargetInterfaceTests(SimpleTestCase):
    # Used only inside BitrixTarget itself, not part of the CRM target interface.
    BITRIX_ONLY = {"connector_code", "line_id"}

    def test_amo_target_matches_bitrix_target(self):
        from separator.amo.target import AmoChatTarget
        from separator.knot.crm import BitrixTarget

        def public(cls):
            return {name for name, _ in inspect.getmembers(cls) if not name.startswith("_")}

        self.assertEqual(sorted(public(BitrixTarget) - self.BITRIX_ONLY - public(AmoChatTarget)), [])
