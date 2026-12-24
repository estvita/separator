"""Render the WhatsApp Cloud widget / amoМаркет images with headless Chrome:

    python separator/amo/widget/images/waba/src/render.py

Writes PNGs next to this folder: icon_<lang>.png 400x272, tour_1_<lang>.png 1188x616 (gallery and widget tour),
logo_small.png 108x108 (round) and the archive logos. The WhatsApp glyph is the official one, unchanged.
"""

import re
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

SRC = Path(__file__).resolve().parent
OUT = SRC.parent
_SVG = (SRC.parents[4] / "static" / "images" / "icons" / "whatsapp.svg").read_text(encoding="utf-8")
# The site icon's white ring and green fill differ at the tail (white corners on dark backgrounds):
# keep the bubble outline filled green and the white handset.
_PATHS = re.findall(r"<path [^>]*/>", _SVG)
GLYPH = _SVG.replace(_PATHS[0], _PATHS[0].replace('fill="#fff"', 'fill="#25d366"'), 1)
GLYPH = GLYPH.replace(_PATHS[1], "", 1).replace(_PATHS[2], "", 1)
CHROME = "google-chrome"

TEXTS = {
    "ru": {
        "icon_title": "Звонки и чаты WhatsApp",
        "icon_sub": "для amoCRM",
        "headline": "Звонки и чаты WhatsApp в amoCRM",
        "bullets": [
            "Принимайте звонки WhatsApp прямо в браузере",
            "Журнал звонков и записи разговоров в карточке",
            "Переписка с клиентами в чатах amoCRM",
        ],
        "incoming": "Входящий звонок WhatsApp",
        "answer": "Ответить",
        "decline": "Отклонить",
        "log": "Входящий звонок · 02:34",
        "listen": "Прослушать",
    },
    "en": {
        "icon_title": "WhatsApp Calls & Chats",
        "icon_sub": "for Kommo",
        "headline": "WhatsApp calls and chats in Kommo",
        "bullets": [
            "Answer WhatsApp calls right in your browser",
            "Call log and recordings in the contact card",
            "Chat with your clients in Kommo",
        ],
        "incoming": "Incoming WhatsApp call",
        "answer": "Answer",
        "decline": "Decline",
        "log": "Incoming call · 02:34",
        "listen": "Listen",
    },
    "es": {
        "icon_title": "Llamadas y chats de WhatsApp",
        "icon_sub": "para Kommo",
        "headline": "Llamadas y chats de WhatsApp en Kommo",
        "bullets": [
            "Atiende llamadas de WhatsApp en el navegador",
            "Registro de llamadas y grabaciones en la ficha",
            "Chatea con tus clientes en Kommo",
        ],
        "incoming": "Llamada entrante de WhatsApp",
        "answer": "Responder",
        "decline": "Rechazar",
        "log": "Llamada entrante · 02:34",
        "listen": "Escuchar",
    },
    "id": {
        "icon_title": "Panggilan & Chat WhatsApp",
        "icon_sub": "untuk Kommo",
        "headline": "Panggilan dan chat WhatsApp di Kommo",
        "bullets": [
            "Terima panggilan WhatsApp langsung di browser",
            "Log panggilan dan rekaman di kartu kontak",
            "Chat dengan pelanggan di Kommo",
        ],
        "incoming": "Panggilan WhatsApp masuk",
        "answer": "Jawab",
        "decline": "Tolak",
        "log": "Panggilan masuk · 02:34",
        "listen": "Dengarkan",
    },
    "pt": {
        "icon_title": "Chamadas e chats do WhatsApp",
        "icon_sub": "para Kommo",
        "headline": "Chamadas e chats do WhatsApp no Kommo",
        "bullets": [
            "Atenda chamadas do WhatsApp no navegador",
            "Registro de chamadas e gravações no cartão",
            "Converse com seus clientes no Kommo",
        ],
        "incoming": "Chamada do WhatsApp recebida",
        "answer": "Atender",
        "decline": "Recusar",
        "log": "Chamada recebida · 02:34",
        "listen": "Ouvir",
    },
    "tr": {
        "icon_title": "WhatsApp Aramaları ve Sohbetleri",
        "icon_sub": "Kommo için",
        "headline": "Kommo'da WhatsApp aramaları ve sohbetleri",
        "bullets": [
            "WhatsApp aramalarını doğrudan tarayıcıda yanıtlayın",
            "Kişi kartında arama geçmişi ve ses kayıtları",
            "Kommo'da müşterilerinizle sohbet edin",
        ],
        "incoming": "Gelen WhatsApp araması",
        "answer": "Yanıtla",
        "decline": "Reddet",
        "log": "Gelen arama · 02:34",
        "listen": "Dinle",
    },
}

BASE_CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { width: %(w)dpx; height: %(h)dpx; overflow: hidden; }
body { font-family: "Liberation Sans", "DejaVu Sans", sans-serif; -webkit-font-smoothing: antialiased; }
.glyph svg { width: 100%%; height: 100%%; display: block; }
.fit { white-space: nowrap; }
"""

# Shrink every .fit element until it fits its box.
FIT_JS = """
<script>
for (const el of document.querySelectorAll('.fit')) {
  let size = parseFloat(getComputedStyle(el).fontSize);
  while (el.scrollWidth > el.clientWidth && size > 8) { size -= 0.5; el.style.fontSize = size + 'px'; }
}
</script>
"""



def page(width, height, css, body):
    return (
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><style>{BASE_CSS % {'w': width, 'h': height}}{css}</style>"
        f"</head><body>{body}{FIT_JS}</body></html>"
    )


def icon(t):
    css = """
    body { background: linear-gradient(135deg, #075E54 0%, #128C7E 100%); color: #fff; position: relative; }
    .mark { position: absolute; left: 50%; top: 34px; width: 92px; height: 92px; margin-left: -46px; }
    .title { position: absolute; left: 24px; right: 24px; top: 146px; text-align: center; font-size: 27px;
             font-weight: 700; }
    .sub { position: absolute; left: 24px; right: 24px; top: 184px; text-align: center; font-size: 18px;
           color: #dcf8c6; }
    .brand { position: absolute; right: 16px; bottom: 12px; font-size: 13px; opacity: .85; letter-spacing: .3px; }
    """
    body = (
        f'<div class="mark glyph">{GLYPH}</div>'
        f'<div class="title fit">{t["icon_title"]}</div><div class="sub fit">{t["icon_sub"]}</div>'
        '<div class="brand">separator.biz</div>'
    )
    return page(400, 272, css, body)


def tour(t):
    bullets = "".join(f'<li><span class="check">&#10003;</span><span class="fit">{b}</span></li>' for b in t["bullets"])
    css = """
    body { background: linear-gradient(120deg, #f4fbf7 0%, #e3f5ea 55%, #128C7E 55.1%, #075E54 100%); position: relative; }
    .left { position: absolute; left: 64px; top: 70px; width: 560px; }
    .head { display: flex; align-items: center; gap: 14px; color: #075E54; font-size: 22px; font-weight: 700; }
    .head .glyph { width: 52px; height: 52px; }
    h1 { margin-top: 34px; font-size: 46px; line-height: 1.15; color: #0b3d36; font-weight: 700; }
    ul { list-style: none; margin-top: 40px; }
    li { display: flex; align-items: center; gap: 16px; margin-bottom: 24px; font-size: 24px; color: #1f2d2a; }
    li .fit { display: block; flex: 1; overflow: hidden; }
    .check { flex: none; width: 36px; height: 36px; border-radius: 50%; background: #25D366; color: #fff;
             font-size: 22px; font-weight: 700; display: flex; align-items: center; justify-content: center; }
    .card { position: absolute; left: 744px; top: 104px; width: 380px; border-radius: 22px; background: #1f2c34;
            color: #fff; padding: 30px 28px 28px; box-shadow: 0 24px 60px rgba(0,0,0,.35); }
    .card .label { font-size: 17px; color: #8fd9a8; display: flex; align-items: center; gap: 10px; }
    .card .label .glyph { width: 26px; height: 26px; }
    .avatar { width: 92px; height: 92px; border-radius: 50%; background: #2a3942; margin: 26px auto 14px;
              display: flex; align-items: center; justify-content: center; font-size: 40px; font-weight: 700;
              color: #25D366; }
    .who { text-align: center; font-size: 26px; font-weight: 700; }
    .num { text-align: center; font-size: 18px; color: #aebac1; margin-top: 6px; }
    .buttons { display: flex; gap: 14px; margin-top: 28px; }
    .btn { flex: 1; border-radius: 12px; padding: 15px 8px; text-align: center; font-size: 19px; font-weight: 700; }
    .ok { background: #4caf50; } .no { background: #f44336; }
    .log { position: absolute; left: 744px; top: 470px; width: 380px; border-radius: 16px; background: #fff;
           padding: 18px 22px; display: flex; align-items: center; gap: 14px; box-shadow: 0 12px 30px rgba(0,0,0,.2); }
    .play { flex: none; width: 40px; height: 40px; border-radius: 50%; background: #25D366; color: #fff;
            display: flex; align-items: center; justify-content: center; font-size: 16px; padding-left: 3px; }
    .log .text { flex: 1; font-size: 17px; color: #1f2d2a; overflow: hidden; }
    .log .listen { font-size: 16px; color: #128C7E; font-weight: 700; }
    .wave { height: 6px; border-radius: 3px; background: linear-gradient(90deg, #25D366 45%, #d7e6df 45%); margin-top: 8px; }
    .brand { position: absolute; left: 64px; bottom: 34px; font-size: 18px; color: #4a6b63; }
    """
    body = (
        f'<div class="left"><div class="head"><div class="glyph">{GLYPH}</div>WhatsApp</div>'
        f'<h1>{t["headline"]}</h1><ul>{bullets}</ul></div>'
        f'<div class="card"><div class="label"><div class="glyph">{GLYPH}</div><span class="fit">{t["incoming"]}</span></div>'
        '<div class="avatar">M</div><div class="who">Maria</div><div class="num">+1 555 010 2030</div>'
        f'<div class="buttons"><div class="btn ok fit">{t["answer"]}</div><div class="btn no fit">{t["decline"]}</div></div></div>'
        f'<div class="log"><div class="play">&#9654;</div><div class="text"><div class="fit">{t["log"]}</div>'
        f'<div class="wave"></div></div><div class="listen">{t["listen"]}</div></div>'
        '<div class="brand">separator.biz</div>'
    )
    return page(1188, 616, css, body)


def glyph_tile(width, height, background, glyph_size, caption="", caption_size=0):
    css = f"""
    body {{ background: {background}; display: flex; flex-direction: column; align-items: center; justify-content: center;
            gap: {max(caption_size // 3, 2)}px; color: #fff; }}
    .glyph {{ width: {glyph_size}px; height: {glyph_size}px; }}
    .cap {{ font-size: {caption_size}px; font-weight: 700; }}
    """
    cap = f'<div class="cap">{caption}</div>' if caption else ""
    return page(width, height, css, f'<div class="glyph">{GLYPH}</div>{cap}')


def wide_logo():
    css = """
    body { background: linear-gradient(135deg, #075E54 0%, #128C7E 100%); color: #fff; display: flex; align-items: center;
           gap: 14px; padding: 0 16px; }
    .glyph { width: 56px; height: 56px; flex: none; }
    .t1 { font-size: 21px; font-weight: 700; } .t2 { font-size: 13px; opacity: .85; margin-top: 3px; }
    """
    return page(240, 84, css, f'<div class="glyph">{GLYPH}</div><div><div class="t1">WhatsApp</div><div class="t2">separator.biz</div></div>')


def render(html, size, out):
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "page.html"
        source.write_text(html, encoding="utf-8")
        shot = Path(tmp) / "shot.png"
        subprocess.run(
            [CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
             f"--window-size={size[0]},{size[1]}", f"--screenshot={shot}", source.as_uri()],
            check=True, capture_output=True, timeout=60,
        )
        image = Image.open(shot).convert("RGB").crop((0, 0, *size))
    image.save(out, optimize=True)
    return image


def round_logo(out):
    """108x108: a dark WhatsApp-green circle with the glyph; transparent corners (antialiased mask)."""
    size, scale = 108, 4
    image = render(glyph_tile(size, size, "#075E54", 70), (size, size), out)
    mask = Image.new("L", (size * scale, size * scale), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * scale - 1, size * scale - 1), fill=255)
    image = image.convert("RGBA")
    image.putalpha(mask.resize((size, size), Image.LANCZOS))
    image.save(out, optimize=True)


def main():
    for lang, t in TEXTS.items():
        render(icon(t), (400, 272), OUT / f"icon_{lang}.png")
        render(tour(t), (1188, 616), OUT / f"tour_1_{lang}.png")
    round_logo(OUT / "logo_small.png")
    gradient = "linear-gradient(135deg, #075E54 0%, #128C7E 100%)"
    render(glyph_tile(130, 100, gradient, 52, "separator.biz", 12), (130, 100), OUT / "logo.png")
    render(wide_logo(), (240, 84), OUT / "logo_medium.png")
    render(glyph_tile(84, 84, gradient, 58), (84, 84), OUT / "logo_min.png")
    render(glyph_tile(174, 109, gradient, 56, "WhatsApp", 16), (174, 109), OUT / "logo_dp.png")


if __name__ == "__main__":
    main()
