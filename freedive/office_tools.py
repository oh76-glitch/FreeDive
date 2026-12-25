"""Native Productivity Tools for FreeDive: Word (.docx), Excel (.xlsx), and Calendar events.

Zero external dependencies required — builds valid Office Open XML (.docx / .xlsx) files
using Python's stdlib zipfile + xml.sax.saxutils, and creates pre-filled Google Calendar / .ics
events cleanly so FreeDive can draft documents, build spreadsheets, and schedule events in <0.2s.
"""

from __future__ import annotations

import os
import re
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus
from xml.sax.saxutils import escape

from .win_helpers import open_url_in_chrome


def _safe_filename(title: str, ext: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*]+', "", (title or "FreeDive Document").strip())
    clean = re.sub(r"\s+", " ", clean)[:64].strip(" .") or "FreeDive_Output"
    if not clean.lower().endswith(ext.lower()):
        clean += ext
    return clean


def _unique_desktop_path(filename: str) -> Path:
    base_dir = Path.home() / "Desktop"
    if not base_dir.is_dir():
        base_dir = Path.home() / "Documents"
    base_dir.mkdir(parents=True, exist_ok=True)
    p = base_dir / filename
    if not p.exists():
        return p
    stem, suf = p.stem, p.suffix
    for i in range(2, 100):
        cand = base_dir / f"{stem} ({i}){suf}"
        if not cand.exists():
            return cand
    return base_dir / f"{stem}_{int(datetime.now().timestamp())}{suf}"


# ---------------------------------------------------------------------------
# 1. Native Microsoft Word (.docx) creator
# ---------------------------------------------------------------------------


def create_word_document(title: str, body: str, *, open_after: bool = True) -> tuple[bool, str, str]:
    """Create a real formatted Microsoft Word (.docx) file on Desktop and optionally open it."""
    try:
        out_path = _unique_desktop_path(_safe_filename(title, ".docx"))
        raw_lines = [ln.strip() for ln in (body or "").replace("\\n", "\n").splitlines()]
        paragraphs: list[str] = []

        # Title heading paragraph (bold, 18pt, dark green accent)
        t_esc = escape((title or "Document").strip())
        paragraphs.append(
            f'<w:p><w:pPr><w:spacing w:after="200"/></w:pPr>'
            f'<w:r><w:rPr><w:b/><w:color w:val="15803D"/><w:sz w:val="36"/></w:rPr>'
            f'<w:t xml:space="preserve">{t_esc}</w:t></w:r></w:p>'
        )

        for ln in raw_lines:
            if not ln:
                paragraphs.append("<w:p/>")
                continue
            is_heading = ln.startswith("#")
            txt = ln.lstrip("#").strip() if is_heading else ln
            esc = escape(txt)
            if is_heading:
                paragraphs.append(
                    f'<w:p><w:pPr><w:spacing w:before="180" w:after="100"/></w:pPr>'
                    f'<w:r><w:rPr><w:b/><w:sz w:val="28"/></w:rPr>'
                    f'<w:t xml:space="preserve">{esc}</w:t></w:r></w:p>'
                )
            else:
                paragraphs.append(
                    f'<w:p><w:pPr><w:spacing w:after="120"/></w:pPr>'
                    f'<w:r><w:rPr><w:sz w:val="22"/></w:rPr>'
                    f'<w:t xml:space="preserve">{esc}</w:t></w:r></w:p>'
                )

        doc_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            + "".join(paragraphs)
            + "<w:sectPr/></w:body></w:document>"
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>"
        )
        rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>"
        )

        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", rels)
            zf.writestr("word/document.xml", doc_xml)

        if open_after:
            try:
                os.startfile(str(out_path))
            except Exception:
                pass
        return True, str(out_path), out_path.name
    except Exception as exc:
        return False, str(exc), title


# ---------------------------------------------------------------------------
# 2. Native Microsoft Excel (.xlsx) creator
# ---------------------------------------------------------------------------


def _col_letter(idx_1: int) -> str:
    s = ""
    n = idx_1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        s = chr(65 + rem) + s
    return s


_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean_xml(s: str) -> str:
    return _XML_CTRL_RE.sub("", s or "")


def _split_csv_row(row_text: str) -> list[str]:
    """Split a CSV/table row while keeping quoted values and multi-arg Excel formulas intact."""
    import csv
    import io

    raw = row_text.strip()
    if not raw:
        return []
    # Markdown pipe row: | Item | Cost |
    if raw.startswith("|") or raw.endswith("|"):
        cells = [c.strip() for c in raw.strip("|").split("|")]
        if all(re.match(r"^:?-+:?$", c) for c in cells if c):
            return []
        return cells
    try:
        tokens = next(csv.reader(io.StringIO(raw)), [])
    except Exception:
        tokens = raw.split(",")
    # Rejoin unquoted formula args that got split on commas (e.g. =IF(B2>100, "Yes", "No"))
    out: list[str] = []
    i = 0
    while i < len(tokens):
        cell = tokens[i].strip()
        if cell.startswith("="):
            depth = cell.count("(") - cell.count(")")
            while depth > 0 and i + 1 < len(tokens):
                i += 1
                cell += "," + tokens[i].strip()
                depth = cell.count("(") - cell.count(")")
        out.append(cell)
        i += 1
    return out


def _repair_formula(raw_val: str, r_idx: int, c_idx: int, parsed_rows: list[list[str]]) -> str:
    """Fix degenerate LLM formulas like =SUM(B2:B2) when numeric data sits in row/col above."""
    expr = _clean_xml(raw_val[1:]).strip()
    m_deg = re.match(r"^SUM\(([A-Z]+)(\d+):([A-Z]+)(\d+)\)$", expr, re.I)
    if m_deg and m_deg.group(1).upper() == m_deg.group(3).upper() and m_deg.group(2) == m_deg.group(4):
        # Check if previous row has multiple numeric columns (horizontal budget layout like Rent,Food,Internet | 1200,400,80)
        if r_idx >= 3:
            prev_row = parsed_rows[r_idx - 2]
            num_cols = [
                idx for idx, val in enumerate(prev_row, start=1)
                if re.match(r"^-?\d+(?:\.\d+)?$", val.replace("$", "").replace(",", "").strip())
            ]
            if len(num_cols) >= 2:
                return f"SUM({_col_letter(num_cols[0])}{r_idx - 1}:{_col_letter(num_cols[-1])}{r_idx - 1})"
        # Otherwise check vertical numeric cells in same column above
        col_nums = [
            ri for ri in range(2, r_idx)
            if c_idx - 1 < len(parsed_rows[ri - 1])
            and re.match(r"^-?\d+(?:\.\d+)?$", parsed_rows[ri - 1][c_idx - 1].replace("$", "").replace(",", "").strip())
        ]
        if len(col_nums) >= 2:
            col_l = _col_letter(c_idx)
            return f"SUM({col_l}{col_nums[0]}:{col_l}{col_nums[-1]})"
    return expr


def create_excel_spreadsheet(title: str, rows_spec: str, *, open_after: bool = True) -> tuple[bool, str, str]:
    """Create a real Microsoft Excel (.xlsx) workbook from pipe/newline/Markdown CSV rows."""
    try:
        out_path = _unique_desktop_path(_safe_filename(title, ".xlsx"))
        raw = _clean_xml((rows_spec or "").replace("\\n", "\n"))
        if "\n" in raw:
            raw_rows = [r.strip() for r in raw.splitlines() if r.strip()]
        else:
            raw_rows = [r.strip() for r in raw.split("|") if r.strip()]
        parsed_rows: list[list[str]] = []
        for r in raw_rows:
            cells = _split_csv_row(r)
            if cells:
                parsed_rows.append(cells)
        if not parsed_rows:
            parsed_rows = [["Item", "Notes"], [title or "Entry", ""]]

        xml_rows: list[str] = []
        for r_idx, row in enumerate(parsed_rows, start=1):
            c_xml: list[str] = []
            for c_idx, raw_val in enumerate(row, start=1):
                raw_val = _clean_xml(raw_val)
                ref = f"{_col_letter(c_idx)}{r_idx}"
                # Formula support (=SUM(B2:B5)) with degenerate-range self-repair
                if raw_val.startswith("=") and len(raw_val) > 1:
                    f_esc = escape(_repair_formula(raw_val, r_idx, c_idx, parsed_rows))
                    c_xml.append(f'<c r="{ref}"><f>{f_esc}</f></c>')
                else:
                    # Numeric detection
                    num_clean = raw_val.replace("$", "").replace(",", "").strip()
                    is_num = bool(re.match(r"^-?\d+(?:\.\d+)?$", num_clean)) and r_idx > 1
                    if is_num:
                        c_xml.append(f'<c r="{ref}"><v>{num_clean}</v></c>')
                    else:
                        style_attr = ' s="1"' if r_idx == 1 else ""
                        c_xml.append(
                            f'<c r="{ref}" t="inlineStr"{style_attr}><is><t>{escape(raw_val)}</t></is></c>'
                        )
            xml_rows.append(f'<row r="{r_idx}">{"".join(c_xml)}</row>')

        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            + "".join(xml_rows)
            + "</sheetData></worksheet>"
        )
        styles_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2">'
            '<font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><color rgb="FF15803D"/><name val="Calibri"/></font>'
            "</fonts>"
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            "</cellXfs></styleSheet>"
        )
        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
            '<calcPr calcId="0" fullCalcOnLoad="1"/></workbook>'
        )
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>'
            "</Relationships>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/>'
            "</Relationships>"
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            "</Types>"
        )

        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("xl/workbook.xml", workbook_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
            zf.writestr("xl/styles.xml", styles_xml)
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)

        if open_after:
            try:
                os.startfile(str(out_path))
            except Exception:
                pass
        return True, str(out_path), out_path.name
    except Exception as exc:
        return False, str(exc), title


# ---------------------------------------------------------------------------
# 3. Native Calendar Event Creator (Google Calendar in Chrome + local .ics)
# ---------------------------------------------------------------------------


def _ics_escape(s: str) -> str:
    return (
        (s or "")
        .replace("\\", "\\\\")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _parse_start_dt(start_str: str) -> datetime:
    s = (start_str or "").strip()
    now = datetime.now()
    for fmt in (
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %I:%M %p",
        "%Y-%m-%d %I:%M%p",
        "%Y-%m-%d %I %p",
        "%Y-%m-%d %I%p",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=9, minute=0)
            return dt
        except ValueError:
            continue
    # Natural relative dates like "tomorrow at 3pm" or "today 5:30 pm"
    m_rel = re.match(
        r"^(today|tomorrow)(?:\s+at)?(?:\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?)?$",
        s,
        re.I,
    )
    if m_rel:
        base = now + (timedelta(days=1) if m_rel.group(1).lower() == "tomorrow" else timedelta(0))
        hr = int(m_rel.group(2)) if m_rel.group(2) else 9
        mn = int(m_rel.group(3)) if m_rel.group(3) else 0
        ampm = (m_rel.group(4) or "").lower()
        if ampm == "pm" and hr < 12:
            hr += 12
        elif ampm == "am" and hr == 12:
            hr = 0
        return base.replace(hour=min(23, hr), minute=min(59, mn), second=0, microsecond=0)
    # Default: next whole hour today
    return (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)


def add_calendar_event(
    title: str,
    start_str: str,
    duration_mins: int = 60,
    details: str = "",
    *,
    open_after: bool = True,
) -> tuple[bool, str, str]:
    """Create an RFC 5545 .ics calendar file AND open a pre-filled Google Calendar event in Chrome."""
    import uuid

    try:
        start_dt = _parse_start_dt(start_str)
        mins = max(15, min(720, int(duration_mins or 60)))
        end_dt = start_dt + timedelta(minutes=mins)
        ev_title = (title or "New Event").strip()

        # Save .ics invite cleanly under Documents\FreeDive Events
        ev_dir = Path.home() / "Documents" / "FreeDive Events"
        ev_dir.mkdir(parents=True, exist_ok=True)
        ics_path = ev_dir / _safe_filename(f"{start_dt.strftime('%Y%m%d_%H%M')}_{ev_title}", ".ics")
        dt_fmt = "%Y%m%dT%H%M%S"
        dtstamp = datetime.now().strftime(dt_fmt)
        ics = (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//FreeDive//AI Assistant//EN\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uuid.uuid4().hex}@freedive\r\n"
            f"DTSTAMP:{dtstamp}\r\n"
            f"DTSTART:{start_dt.strftime(dt_fmt)}\r\n"
            f"DTEND:{end_dt.strftime(dt_fmt)}\r\n"
            f"SUMMARY:{_ics_escape(ev_title)}\r\n"
            f"DESCRIPTION:{_ics_escape(details)}\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )
        ics_path.write_text(ics, encoding="utf-8")

        gcal_url = (
            "https://calendar.google.com/calendar/render?action=TEMPLATE"
            f"&text={quote_plus(ev_title)}"
            f"&dates={start_dt.strftime(dt_fmt)}/{end_dt.strftime(dt_fmt)}"
            + (f"&details={quote_plus(details)}" if details else "")
        )
        if open_after:
            open_url_in_chrome(gcal_url)
        label = f'{ev_title} ({start_dt.strftime("%Y-%m-%d %H:%M")})'
        return True, str(ics_path), label
    except Exception as exc:
        return False, str(exc), title
