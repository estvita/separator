"""Build the amoCRM widget archive for an App: python manage.py build_amo_widget separator --out widget.zip"""

import io
import json
import zipfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from PIL import Image, ImageDraw, ImageFont

from separator.amo.models import App

WIDGET_DIR = Path(__file__).resolve().parents[2] / "widget"
# amoCRM widget images: name -> size
LOGOS = {
    "logo_main.png": (400, 272),
    "logo_small.png": (108, 108),
    "logo.png": (130, 100),
    "logo_medium.png": (240, 84),
    "logo_min.png": (84, 84),
    "logo_dp.png": (174, 109),
}
TOUR_SIZE = (1188, 616)  # tour is mandatory: one image per locale from manifest tour.tour_images
# Ready images per knot service (images/<service>/, made by its src/render.py); logo_main.png is the English icon.
IMAGE_SOURCES = {"logo_main.png": "icon_en.png"}
LOGO_TEXT = "separator.biz"
LOGO_COLOR = (18, 140, 126)
FONTS = ("DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")


def _font(size):
    for name in FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def logo(size):
    width, height = size
    image = Image.new("RGB", size, LOGO_COLOR)
    draw = ImageDraw.Draw(image)
    font_size = height
    while font_size > 6:
        font = _font(font_size)
        box = draw.textbbox((0, 0), LOGO_TEXT, font=font)
        if box[2] - box[0] <= width * 0.85 and box[3] - box[1] <= height * 0.5:
            break
        font_size -= 1
    box = draw.textbbox((0, 0), LOGO_TEXT, font=font)
    draw.text(((width - box[2] - box[0]) / 2, (height - box[3] - box[1]) / 2), LOGO_TEXT, font=font, fill="white")
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class Command(BaseCommand):
    help = "Build the amoCRM widget zip for an App (backend URL from the App site or the default site)."

    def add_arguments(self, parser):
        parser.add_argument("code", help="App code (widget code)")
        parser.add_argument("--out", default="widget.zip")
        parser.add_argument("--backend", help="Backend URL instead of the App site, e.g. https://separator.biz")

    def handle(self, code, out, backend=None, **options):
        app = App.objects.filter(code=code).select_related("site").first()
        if not app:
            raise CommandError(f"amo App '{code}' not found")
        backend = (backend or app.base_url).rstrip("/")

        manifest = json.loads((WIDGET_DIR / "manifest.json").read_text(encoding="utf-8"))
        script = (
            (WIDGET_DIR / "script.js").read_text(encoding="utf-8")
            .replace("__BACKEND__", backend)
            .replace("__TELEPHONY__", "true" if app.telephony else "false")
        )
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            archive.writestr("script.js", script)
            for path in sorted((WIDGET_DIR / "i18n").glob("*.json")):
                strings = json.loads(path.read_text(encoding="utf-8"))
                # Each app (WhatsApp Cloud, OLX) is its own widget: its name comes from the App.
                strings["widget"]["name"] = app.name
                archive.writestr(f"i18n/{path.name}", json.dumps(strings, ensure_ascii=False, indent=2))
            images_dir = WIDGET_DIR / "images" / app.service
            ready = images_dir.is_dir()

            def image(name, size):
                return (images_dir / name).read_bytes() if ready else logo(size)

            for name, size in LOGOS.items():
                archive.writestr(f"images/{name}", image(IMAGE_SOURCES.get(name, name), size))
            for paths in manifest["tour"]["tour_images"].values():
                for path in paths:
                    archive.writestr(path.lstrip("/"), image(Path(path).name, TOUR_SIZE))
        self.stdout.write(self.style.SUCCESS(f"{out}: widget for {backend}"))
