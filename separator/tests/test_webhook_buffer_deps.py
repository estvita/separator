"""Guard: webhook-buffer runs from its own venv, built only from requirements/webhook-buffer.lock.

Every package its code imports must be in that lock, and the lock follows the versions of
requirements/lock.txt. Fix a failure in requirements/webhook-buffer.in and recompile the lock
(the command is in its header); never import optionally to get around it.
"""

import ast
import re
import sys
from importlib.metadata import packages_distributions
from pathlib import Path

from django.test import SimpleTestCase

REPO = Path(__file__).resolve().parents[2]
BUFFER = REPO / "separator" / "webhook_buffer"
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==(\S+)", re.MULTILINE)


def normalize(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def pins(path):
    return {normalize(name): version for name, version in PIN.findall(path.read_text())}


def buffer_imports():
    """Top-level names of absolute imports in the buffer code (its tests excluded)."""
    names = set()
    for path in BUFFER.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return names - set(sys.stdlib_module_names) - {"separator"}


class WebhookBufferLockTests(SimpleTestCase):
    def test_every_import_is_in_the_lock(self):
        lock = pins(REPO / "requirements" / "webhook-buffer.lock")
        distributions = packages_distributions()
        missing = []
        for name in sorted(buffer_imports()):
            owners = [normalize(dist) for dist in distributions.get(name, [name])]
            if not any(owner in lock for owner in owners):
                missing.append(f"{name} ({', '.join(owners)})")
        self.assertEqual(missing, [], "imported by separator/webhook_buffer but not in requirements/webhook-buffer.lock")

    def test_no_optional_imports(self):
        # An import inside try/except hides a missing package until the first forward.
        for path in BUFFER.glob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.Try):
                    imports = [child for child in node.body if isinstance(child, (ast.Import, ast.ImportFrom))]
                    self.assertEqual(imports, [], f"{path.name}:{node.lineno}: optional import in webhook-buffer")

    def test_versions_follow_lock_txt(self):
        app = pins(REPO / "requirements" / "lock.txt")
        differ = {
            name: (version, app.get(name))
            for name, version in pins(REPO / "requirements" / "webhook-buffer.lock").items()
            if name in app and app[name] != version
        }
        self.assertEqual(differ, {}, "webhook-buffer.lock and lock.txt pin different versions: (buffer, app)")
