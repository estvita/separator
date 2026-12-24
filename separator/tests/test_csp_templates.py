"""Guard: templates in separator/templates and separator/home/templates run under a nonce-based script policy (SECURE_CSP).

Every <script> carries nonce="{{ csp_nonce }}": with 'strict-dynamic' the browser ignores host allowlists, so an
external <script src> needs the nonce too. Inline handlers (onclick=, onsubmit=, ...) and javascript: URLs cannot
carry a nonce: use the data-* handlers in static/js/project.js or addEventListener in a nonce script.
"""

import re
from pathlib import Path
from unittest import skipUnless

from django.apps import apps
from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings

APP = Path(__file__).resolve().parents[1]
TEMPLATE_DIRS = (APP / "templates", APP / "home" / "templates")
SCRIPT = re.compile(r"<script\b[^>]*>", re.IGNORECASE)
NONCE = 'nonce="{{ csp_nonce }}"'
INLINE_HANDLER = re.compile(r"""\son[a-z]+\s*=\s*["']""", re.IGNORECASE)
JAVASCRIPT_URL = re.compile(r"javascript:", re.IGNORECASE)


def templates():
    for directory in TEMPLATE_DIRS:
        for path in sorted(directory.rglob("*.html")):
            yield path.relative_to(APP), path.read_text(encoding="utf-8")


def line(text, position):
    return text.count("\n", 0, position) + 1


class ScriptPolicyTests(SimpleTestCase):
    def test_every_script_has_the_nonce(self):
        missing = [
            f"{name}:{line(text, tag.start())}"
            for name, text in templates()
            for tag in SCRIPT.finditer(text)
            if NONCE not in tag.group(0) and 'type="application/json"' not in tag.group(0)
        ]
        self.assertEqual(missing, [])

    def test_no_inline_handlers_or_javascript_urls(self):
        found = [
            f"{name}:{line(text, match.start())}: {match.group(0).strip()}"
            for name, text in templates()
            for pattern in (INLINE_HANDLER, JAVASCRIPT_URL)
            for match in pattern.finditer(text)
        ]
        self.assertEqual(found, [])


def directives(response):
    policy = response.headers["Content-Security-Policy"]
    return {part.strip().split(" ")[0] for part in policy.split(";") if part.strip()}


class PackagePagesTests(TestCase):
    """Admin and API pages render package templates without nonces: no script directives there (separator.csp)."""

    def test_our_pages_get_the_script_policy(self):
        self.assertIn("script-src", directives(self.client.get("/accounts/login/")))

    def test_admin_and_api_docs_keep_framing_without_script_policy(self):
        paths = [f"/{settings.ADMIN_URL}login/", "/api/docs/"]
        if getattr(settings, "WAGTAIL_CMS_URL", None):
            paths.append(f"/{settings.WAGTAIL_CMS_URL}login/")
        for path in paths:
            with self.subTest(path=path):
                found = directives(self.client.get(path))
                self.assertIn("frame-ancestors", found)
                self.assertFalse(found & {"script-src", "object-src", "base-uri"})


class RenderedPagesTests(TestCase):
    """Package templates (form widgets, allauth elements) render on our pages too: the scripts of the rendered page,
    not only of our template files, carry the nonce of the response."""

    def scripts_without_the_nonce(self, response):
        nonce = re.search(r"'nonce-([^']+)'", response.headers["Content-Security-Policy"]).group(1)
        return [
            tag.group(0)
            for tag in SCRIPT.finditer(response.content.decode())
            if f'nonce="{nonce}"' not in tag.group(0) and 'type="application/json"' not in tag.group(0)
        ]

    def test_login_page(self):
        self.assertEqual(self.scripts_without_the_nonce(self.client.get("/accounts/login/")), [])

    # Signup is open only with DJANGO_ACCOUNT_ALLOW_REGISTRATION (default False): set here, not taken from .env.
    @skipUnless(apps.is_installed("django_recaptcha"), "reCAPTCHA is in the vendor settings")
    @override_settings(ACCOUNT_ALLOW_REGISTRATION=True)
    def test_signup_with_recaptcha_leaves_api_js_to_project_js(self):
        response = self.client.get("/accounts/signup/")

        self.assertEqual(self.scripts_without_the_nonce(response), [])
        self.assertContains(response, 'class="g-recaptcha"')
        self.assertContains(response, 'data-callback=""')
        self.assertNotContains(response, "recaptcha/api.js")

    @override_settings(ACCOUNT_ALLOW_REGISTRATION=False)
    def test_closed_signup_has_no_recaptcha(self):
        response = self.client.get("/accounts/signup/")

        self.assertEqual(self.scripts_without_the_nonce(response), [])
        self.assertNotContains(response, "g-recaptcha")
        self.assertNotContains(response, "<form")
