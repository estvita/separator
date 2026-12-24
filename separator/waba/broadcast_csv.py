"""Recipients of a WABA broadcast from a CSV file: a phone column, then one column per text variable of the template.

Columns: body variables by their names ("name", "1"), the text header's with the prefix "header_" ("header_name",
"header_1"), the url suffix of a dynamic URL button as "button_<button number from 1>". The page builds the CSV
template from csv_columns; parse_recipients_csv reads the filled file back.
"""
import csv
import io
import re
from dataclasses import dataclass

from django.utils.html import escape
from django.utils.translation import gettext as _

from .utils import _sanitize_template_param_text

MAX_CSV_BYTES = 5 * 1024 * 1024
PHONE_COLUMN = "phone"
DELIMITERS = (";", ",", "\t")
SKIPPED_SHOWN = 20
# Excel shows a long number in scientific notation and saves it so: 7.70112E+10. The digits are lost.
_EXCEL_NUMBER = re.compile(r"\d+(?:[.,]\d+)?[eE][+-]?\d+")
_PHONE_SEPARATORS = re.compile(r"[\s\-()+]")


@dataclass
class ParsedCsv:
    rows: list  # [(phone digits, {form field name: value})], one row per phone
    skipped: list  # [(row number as Excel shows it, reason)]


def csv_columns(template):
    """[(column, form field name)] of the template's text variables; the field names are those the send form uses."""
    columns = []
    for part in template.parts:
        index, part_type = part["index"], part["type"]
        if part_type == "BODY" or (part_type == "HEADER" and part["format"] == "TEXT"):
            prefix = "header_" if part_type == "HEADER" else ""
            for name, _example in part["named"]:
                column = prefix + name
                if column == PHONE_COLUMN:
                    column = "body_" + name
                columns.append((column, f"param__{index}__named__{name}"))
            for position in range(1, len(part["positional"]) + 1):
                columns.append((f"{prefix}{position}", f"param__{index}__pos__{position}"))
        for button in part["buttons"]:
            if button["dynamic"]:
                columns.append((f"button_{button['index'] + 1}", f"param__btn__{button['index']}__pos__1"))
    return columns


def normalize_phone(value):
    """Digits of a phone number in international format, or None."""
    digits = _PHONE_SEPARATORS.sub("", value)
    return digits if re.fullmatch(r"\d{10,15}", digits) else None


def skipped_report(skipped):
    """Text for the user: how many rows were skipped and why (the first SKIPPED_SHOWN of them)."""
    details = "; ".join(
        _("row %(line)s: %(reason)s") % {"line": line, "reason": reason} for line, reason in skipped[:SKIPPED_SHOWN]
    )
    if len(skipped) > SKIPPED_SHOWN:
        details += "; …"
    return _("Rows skipped: %(count)s. %(details)s") % {"count": len(skipped), "details": details}


def _decode(data):
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1251")
    except UnicodeDecodeError:
        raise ValueError(_("Could not read the recipients file: save it as CSV in UTF-8 or Windows-1251."))


def _delimiter(header_line):
    counts = {delimiter: header_line.count(delimiter) for delimiter in DELIMITERS}
    best = max(DELIMITERS, key=counts.get)
    return best if counts[best] else ","


def parse_recipients_csv(uploaded_file, template):
    """Rows of the file for the template. Bad rows are skipped with a reason; ValueError when the file as a whole
    cannot be used (too large, unreadable, columns missing, no row to send)."""
    if uploaded_file.size > MAX_CSV_BYTES:
        raise ValueError(_("The recipients file is larger than %(size)s MB.") % {"size": MAX_CSV_BYTES // 2 ** 20})
    text = _decode(uploaded_file.read())
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text.split("\n", 1)[0]))
    header = next(reader, None)
    if not header:
        raise ValueError(_("The recipients file is empty."))

    positions = {}
    for position, cell in enumerate(header):
        positions.setdefault(cell.strip().lower(), position)
    columns = csv_columns(template)
    names = [PHONE_COLUMN, *(name for name, _key in columns)]
    missing = [column for column in names if column.lower() not in positions]
    if missing:
        raise ValueError(
            _("The recipients file has no columns: %(columns)s. Download the CSV template of this template.")
            % {"columns": ", ".join(missing)}
        )

    rows, skipped, accepted = [], [], set()
    for line, row in enumerate(reader, start=2):
        cells = [cell.strip() for cell in row]
        if not any(cells):
            continue

        def cell(column):
            position = positions[column.lower()]
            return cells[position] if position < len(cells) else ""

        raw_phone = cell(PHONE_COLUMN)
        # Messages are rendered as HTML (base.html): the cell goes into a reason escaped.
        shown_phone = escape(raw_phone) or "—"
        if _EXCEL_NUMBER.fullmatch(raw_phone):
            skipped.append((line, _(
                "Excel turned the phone number into %(value)s; format the phone column as text and fill it again"
            ) % {"value": shown_phone}))
            continue
        phone = normalize_phone(raw_phone)
        if not phone:
            skipped.append((line, _("invalid phone number %(value)s") % {"value": shown_phone}))
            continue
        if phone in accepted:
            skipped.append((line, _("repeated phone number %(value)s") % {"value": shown_phone}))
            continue
        values = {}
        for column, form_key in columns:
            value = _sanitize_template_param_text(cell(column))
            if not value:
                skipped.append((line, _("empty value in column %(column)s") % {"column": column}))
                break
            values[form_key] = value
        else:
            accepted.add(phone)
            rows.append((phone, values))

    if not rows:
        message = _("The recipients file has no rows to send.")
        raise ValueError(f"{message} {skipped_report(skipped)}" if skipped else message)
    return ParsedCsv(rows=rows, skipped=skipped)
