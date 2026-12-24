"""Plain text and files of a Telegram rich message (Bot API RichMessage, RichBlock, RichText).

https://core.telegram.org/bots/api#richmessage
"""

# Blocks whose files go to the CRM: block type -> (field with the file object, default extension).
MEDIA_BLOCKS = {
    "animation": ("animation", ".mp4"),
    "audio": ("audio", ".mp3"),
    "document": ("document", ""),
    "photo": ("photo", ".jpg"),
    "video": ("video", ".mp4"),
    "voice_note": ("voice_note", ".ogg"),
}


def rich_text(value):
    """Plain text of a RichText: a string, an array of RichText or one of the RichText* objects."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(rich_text(part) for part in value)
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    if kind == "custom_emoji":
        return value.get("alternative_text") or ""
    if kind == "mathematical_expression":
        return value.get("expression") or ""
    if kind == "anchor":
        return ""
    if kind == "button":
        return button_text(value.get("button") or {})
    text = rich_text(value.get("text"))
    if kind == "url" and value.get("url") and value["url"] not in text:
        return f"{text} ({value['url']})" if text else value["url"]
    return text


def button_text(button):
    text = rich_text(button.get("text"))
    url = button.get("url")
    return f"{text} ({url})" if url and url not in text else text


def caption_text(caption):
    """Text of a RichBlockCaption with its credit."""
    if not caption:
        return ""
    if not isinstance(caption, dict):
        return rich_text(caption)
    return with_credit(rich_text(caption.get("text")), caption.get("credit"))


def with_credit(text, credit):
    credit = rich_text(credit)
    return "\n".join(part for part in (text, f"— {credit}" if credit else "") if part)


def block_lines(block):
    """Lines of plain text of one RichBlock."""
    kind = block.get("type")
    if kind == "heading":
        text = rich_text(block.get("text"))
        return [f"[B]{text}[/B]"] if text else []
    if kind in ("paragraph", "pre", "footer"):
        return [rich_text(block.get("text"))]
    if kind == "pullquote":
        return [with_credit(rich_text(block.get("text")), block.get("credit"))]
    if kind == "mathematical_expression":
        return [block.get("expression") or ""]
    if kind == "divider":
        return ["———"]
    if kind == "list":
        return [line for item in block.get("items") or [] for line in list_item_lines(item)]
    if kind in ("blockquote", "expandable_blockquote"):
        return [*blocks_lines(block.get("blocks")), with_credit("", block.get("credit"))]
    if kind in ("collage", "slideshow"):
        return [*blocks_lines(block.get("blocks")), caption_text(block.get("caption"))]
    if kind == "details":
        return [rich_text(block.get("summary")), *blocks_lines(block.get("blocks"))]
    if kind == "table":
        rows = [" | ".join(rich_text(cell.get("text")) for cell in row) for row in block.get("cells") or []]
        return [rich_text(block.get("caption")), *rows]
    if kind == "map":
        location = block.get("location") or {}
        link = f"https://maps.google.com/?q={location.get('latitude')},{location.get('longitude')}"
        return [caption_text(block.get("caption")), link]
    if kind == "buttons":
        return [button_text(button) for button in block.get("buttons") or []]
    if kind in MEDIA_BLOCKS:
        return [caption_text(block.get("caption"))]
    # anchor, thinking and block types unknown to this code carry no text for the CRM.
    return []


def list_item_lines(item):
    if item.get("has_checkbox"):
        mark = "☑" if item.get("is_checked") else "☐"
    else:
        mark = item.get("label") or "•"
    lines = blocks_lines(item.get("blocks"))
    if not lines:
        return [mark]
    return [f"{mark} {lines[0]}", *lines[1:]]


def blocks_lines(blocks):
    return [line for block in blocks or [] if isinstance(block, dict) for line in block_lines(block) if line]


def message_text(rich_message):
    """Plain text of a RichMessage, blocks on separate lines."""
    return "\n".join(blocks_lines((rich_message or {}).get("blocks")))


def media_blocks(blocks):
    """(kind, file object, default extension) of every media block, nested blocks included, in order."""
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind in MEDIA_BLOCKS:
            field, ext = MEDIA_BLOCKS[kind]
            media = block.get(field)
            if kind == "photo":
                media = media[-1] if media else None
            if media and media.get("file_id"):
                yield kind, media, ext
        elif kind == "list":
            for item in block.get("items") or []:
                yield from media_blocks(item.get("blocks"))
        else:
            yield from media_blocks(block.get("blocks"))
