"""Writes made-up Excel files the way accounting systems do, without the code that reads them."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from html import escape

NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
HEAD = '<?xml version="1.0" encoding="UTF-8"?>'
# Style 1 is Excel's own short date, 2 a date of the file's own, 3 money whose format has words and a color in it.
STYLES = (f'{HEAD}<styleSheet {NS}><numFmts count="2"><numFmt numFmtId="164" formatCode="mm\\/dd\\/yyyy"/>'
          '<numFmt numFmtId="165" formatCode="[Red]&quot;USD paid&quot;#,##0.00\\d"/></numFmts><cellStyleXfs count="1">'
          '<xf numFmtId="14"/></cellStyleXfs><cellXfs count="4"><xf numFmtId="0"/><xf numFmtId="14"/>'
          '<xf numFmtId="164"/><xf numFmtId="165"/></cellXfs></styleSheet>')  # fmt: skip


@dataclass(frozen=True)
class Formula:
    """A formula with the answer the file holds for it."""

    text: str
    answer: str = ""


def _cell(ref: str, v: object) -> str:
    if v is None or v == "":
        return ""
    if isinstance(v, Formula):
        return f'<c r="{ref}"><f>{escape(v.text)}</f>{f"<v>{v.answer}</v>" if v.answer else ""}</c>'
    if isinstance(v, date):
        return f'<c r="{ref}" s="1"><v>{(v - date(1899, 12, 30)).days}</v></c>'
    if isinstance(v, int | float):
        return f'<c r="{ref}" s="3"><v>{v!r}</v></c>'
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(str(v))}</t></is></c>'


def sheet(rows: Iterable[Sequence[object]]) -> str:
    out = [f"{HEAD}<worksheet {NS}><sheetData>"]
    for n, cells in enumerate(rows, 1):
        inside = "".join(_cell(f"{chr(65 + i)}{n}", v) for i, v in enumerate(cells))
        out.append(f'<row r="{n}">{inside}</row>' if inside else "")
    return "".join([*out, "</sheetData></worksheet>"])


def packed(parts: Mapping[str, str | bytes]) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return raw.getvalue()


def parts(*sheets: str, names: Sequence[str] = (), hidden: Sequence[int] = (), before: str = "") -> dict[str, str | bytes]:
    """The parts of a file that holds these sheets. `before` is put ahead of the list of sheets."""
    names = names or [f"Sheet{n}" for n in range(1, len(sheets) + 1)]
    listed = "".join(f'<sheet name="{escape(x)}" sheetId="{n}"{" state=" + chr(34) + "hidden" + chr(34) if n in hidden else ""} '
                     f'r:id="rId{n}"/>' for n, x in enumerate(names, 1))
    links = "".join(f'<Relationship Id="rId{n}" Type="x" Target="worksheets/sheet{n}.xml"/>' for n in range(1, len(sheets) + 1))
    return {"xl/workbook.xml": f'{HEAD}<workbook {NS} xmlns:r="{REL}">{before}<sheets>{listed}</sheets></workbook>',
            "xl/_rels/workbook.xml.rels": f"{HEAD}<Relationships>{links}</Relationships>", "xl/styles.xml": STYLES,
            **{f"xl/worksheets/sheet{n}.xml": s for n, s in enumerate(sheets, 1)}}  # fmt: skip


def workbook(rows: Iterable[Sequence[object]]) -> bytes:
    return packed(parts(sheet(rows)))
