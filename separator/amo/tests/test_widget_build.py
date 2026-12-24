"""build_amo_widget: archive images per knot service and i18n for every manifest locale."""

import io
import json
import tempfile
import zipfile
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase
from PIL import Image

from separator.amo.management.commands.build_amo_widget import LOGOS, TOUR_SIZE, WIDGET_DIR, logo
from separator.amo.models import App

MAX_IMAGE = 300 * 1024  # amoCRM limit for each widget image


def key_paths(data, prefix=""):
    paths = set()
    for key, value in data.items():
        paths |= key_paths(value, f"{prefix}{key}.") if isinstance(value, dict) else {prefix + key}
    return paths


class WidgetBuildTests(TestCase):
    def build(self, code, service):
        App.objects.create(name=f"{code} name", code=code, client_id=f"{code}-id", client_secret="s", service=service)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "widget.zip"
            call_command("build_amo_widget", code, out=str(out), backend="https://separator.biz", stdout=io.StringIO())
            with zipfile.ZipFile(out) as archive:
                return {name: archive.read(name) for name in archive.namelist()}

    def size(self, data):
        return Image.open(io.BytesIO(data)).size

    def test_waba_archive_has_whatsapp_images(self):
        files = self.build("whatsapp-cloud", App.Service.WABA)
        manifest = json.loads(files["manifest.json"])
        images = WIDGET_DIR / "images" / "waba"

        for name, size in LOGOS.items():
            self.assertEqual(self.size(files[f"images/{name}"]), size, name)
            self.assertLessEqual(len(files[f"images/{name}"]), MAX_IMAGE, name)
        self.assertEqual(files["images/logo_main.png"], (images / "icon_en.png").read_bytes())

        tours = manifest["tour"]["tour_images"]
        self.assertEqual(set(tours), set(manifest["widget"]["locale"]))
        for locale, paths in tours.items():
            for path in paths:
                data = files[path.lstrip("/")]
                self.assertEqual(self.size(data), TOUR_SIZE, path)
                self.assertLessEqual(len(data), MAX_IMAGE, path)
                self.assertEqual(data, (images / Path(path).name).read_bytes())

    def test_i18n_for_every_locale(self):
        files = self.build("whatsapp-cloud", App.Service.WABA)
        manifest = json.loads(files["manifest.json"])
        reference = key_paths(json.loads(files["i18n/ru.json"]))
        for locale in manifest["widget"]["locale"]:
            strings = json.loads(files[f"i18n/{locale}.json"])
            self.assertEqual(key_paths(strings), reference, locale)
            self.assertEqual(strings["widget"]["name"], "whatsapp-cloud name")
            self.assertLessEqual(len(strings["widget"]["short_description"]), 50, locale)

    def test_service_without_images_gets_placeholders(self):
        files = self.build("olx", App.Service.OLX)
        for name, size in LOGOS.items():
            self.assertEqual(files[f"images/{name}"], logo(size), name)
        self.assertEqual(files["images/tour_1_ru.png"], logo(TOUR_SIZE))
