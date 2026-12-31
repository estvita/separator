"""Service pages stay out of search results: only site pages (Wagtail) may be indexed."""

from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import translation

APP = Path(__file__).resolve().parents[1]
TEMPLATE_DIRS = (APP / "templates", APP / "home" / "templates")
NOINDEX = '<meta name="robots" content="noindex"'


class NoindexTemplateTests(SimpleTestCase):
    def test_every_template_with_its_own_head_has_the_tag(self):
        missing = []
        for directory in TEMPLATE_DIRS:
            for path in sorted(directory.rglob("*.html")):
                text = path.read_text(encoding="utf-8")
                if "<head>" in text and NOINDEX not in text:
                    missing.append(str(path.relative_to(APP)))
        self.assertEqual(missing, [])


class NoindexPageTests(TestCase):
    def test_account_pages_in_both_languages(self):
        for language in {settings.LANGUAGE_CODE, *dict(settings.LANGUAGES)}:
            for name in ("account_login", "account_signup", "account_reset_password"):
                with translation.override(language):
                    path = reverse(name)
                with self.subTest(path=path):
                    self.assertContains(self.client.get(path), NOINDEX, count=1)
