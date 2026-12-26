"""The rows of an Excel workbook (.xlsx) as text, so an accounting report can be used the way it was exported.

QuickBooks writes its reports as Excel, and two things in such a file would read wrong if taken as they are:

- **An amount may be a formula that was never worked out.** Until someone opens the file in Excel and turns on editing,
  it can hold `=1200.50` with 0 beside it as the answer. A formula that is only a number is read as that number. Any
  other formula whose answer is 0 or missing is given as its text (`=B2*C2`), which nothing reads as an amount.
- **A date is a count of days**, with a format that says so. It is given as `2026-03-04`, so no one has to guess whether
  the month or the day comes first.

Only values are read: no macro, link or picture is opened. A file with an XML document type, which Excel never writes
and which can be made to unfold without end, is refused, and so is one that unpacks to more than `MOST_BYTES`.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache

# `_parse` refuses a document type, so there are no entities to unfold.
from xml.parsers import expat  # nosec B407

from gtm_stack import crm

# shortcut: rows are held in memory, about 1 GB at Excel's own limit of 1,048,576 rows; read them one by one if a
# business has reports that long.
MOST_BYTES = 1_500_000_000
MOST_ROWS, MOST_COLUMNS = 1_048_576, 16_384  # Excel's own limits
MOST_CELLS = 60_000_000  # empty ones before a full one included: a few far to the right would fill the memory
CHUNK = 1 << 20
DAYS = frozenset({14, 15, 16, 17, 22, *range(27, 32), 36, *range(50, 59)})  # Excel's built-in formats that show a day
NOT_SHOWN = re.compile(r'"[^"]*"|\\.|\[[^\]]*\]')  # the parts of a format that are no code: words, a color
NUMBER = re.compile(r"=?[(\s]*([+-]?)[(\s]*((?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d{1,2})?)[)\s]*")
Start = Callable[[str, Mapping[str, str]], None]
Text = Callable[[str], None]  # and of a tag's end, with its name


class _Bad(Exception):
    """Something no Excel file holds."""


def is_workbook(raw: bytes) -> bool:
    return raw.startswith(b"PK")


def sheets(raw: bytes, name: str) -> list[list[list[str]]]:
    """Each sheet a person can see, as rows of text. Row n of the sheet is item n - 1, empty rows included."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            return _Book(z).read()
    except (_Bad, zipfile.BadZipFile, zlib.error, expat.ExpatError, LookupError, ValueError, EOFError, RuntimeError,
            OSError, OverflowError):  # fmt: skip
        raise crm.ImportFailed("bad_file", f"{name} can't be read as an Excel file: export it again, or open it and "
                               "save it as CSV UTF-8") from None  # fmt: skip


@lru_cache(maxsize=65_536)
def _number(raw: str) -> str:
    """A number the way a person writes it. Excel keeps 80.1 as 80.099999999999994, so it is rounded to cents."""
    try:
        n = Decimal(raw)
    except InvalidOperation:
        return raw
    if not n.is_finite() or n.adjusted() > 30:
        return raw
    return str(int(n)) if n == n.to_integral_value() else f"{n:.2f}"


@lru_cache(maxsize=65_536)
def _column(ref: str) -> int:
    """`C` -> 2."""
    at = 0
    for ch in ref:
        if not "A" <= ch <= "Z":
            raise _Bad
        at = at * 26 + ord(ch) - 64
    if not 0 < at <= MOST_COLUMNS:
        raise _Bad
    return at - 1


@dataclass
class _Book:
    file: zipfile.ZipFile
    unpacked: int = 0
    cells: int = 0
    words: list[str] = field(default_factory=list)  # the texts that cells point to
    days: set[int] = field(default_factory=set)  # the cell styles that show a date
    zero: date = date(1899, 12, 30)

    def read(self) -> list[list[list[str]]]:
        found: list[str] = []  # the visible sheets' ids, in order
        targets: dict[str, str] = {}

        def book(tag: str, a: Mapping[str, str]) -> None:
            if tag == "workbookPr" and a.get("date1904") in ("1", "true"):  # old Macs count from there
                self.zero = date(1904, 1, 1)
            elif tag == "sheet" and a.get("state", "visible") == "visible":
                found.append([v for k, v in a.items() if k.endswith(":id")][0])  # noqa: RUF015 (a missing one is a LookupError)

        def link(tag: str, a: Mapping[str, str]) -> None:
            if tag == "Relationship":
                targets[a["Id"]] = posixpath.normpath(posixpath.join("/xl", a["Target"])).lstrip("/")

        self._parse("xl/workbook.xml", book)
        self._parse("xl/_rels/workbook.xml.rels", link)
        there = set(self.file.namelist())
        if "xl/sharedStrings.xml" in there:
            self._shared()
        if "xl/styles.xml" in there:
            self._styles()
        return [self._sheet(targets[i]) for i in found if "chartsheets/" not in targets[i]]

    def _parse(self, part: str, start: Start, text: Text | None = None, end: Text | None = None) -> None:
        """One part of the file, a piece at a time. Tags come without their prefix."""
        p = expat.ParserCreate()  # nosec B316
        p.buffer_text = True

        def refuse(*_: object) -> None:
            raise _Bad

        p.StartDoctypeDeclHandler = refuse
        p.StartElementHandler = lambda tag, a: start(tag.rpartition(":")[2], a)
        if text:
            p.CharacterDataHandler = text
        if end:
            p.EndElementHandler = lambda tag: end(tag.rpartition(":")[2])
        with self.file.open(part) as f:
            while piece := f.read(CHUNK):
                self.unpacked += len(piece)
                if self.unpacked > MOST_BYTES:
                    raise _Bad
                p.Parse(piece, False)
        p.Parse(b"", True)

    def _shared(self) -> None:
        now: list[str] = []
        on = [False, False]  # in a text, in a reading aid for Japanese names

        def start(tag: str, a: Mapping[str, str]) -> None:
            if tag == "si":
                now.clear()
            elif tag in ("t", "rPh"):
                on[tag == "rPh"] = True

        def end(tag: str) -> None:
            if tag == "si":
                self.words.append("".join(now))
            elif tag in ("t", "rPh"):
                on[tag == "rPh"] = False

        self._parse("xl/sharedStrings.xml", start, lambda s: now.append(s) if on == [True, False] else None, end)

    def _styles(self) -> None:
        own: dict[int, str] = {}
        inside, styles = [False], [0]

        def start(tag: str, a: Mapping[str, str]) -> None:
            if tag == "numFmt":
                own[int(a["numFmtId"])] = a["formatCode"]
            elif tag == "cellXfs":
                inside[0] = True
            elif tag == "xf" and inside[0]:
                kind = int(a.get("numFmtId", "0"))
                shown = NOT_SHOWN.sub("", own.get(kind, "")).lower()
                if (kind not in own and kind in DAYS) or "y" in shown or "d" in shown:
                    self.days.add(styles[0])
                styles[0] += 1

        def end(tag: str) -> None:
            if tag == "cellXfs":
                inside[0] = False

        self._parse("xl/styles.xml", start, None, end)

    def _sheet(self, part: str) -> list[list[str]]:
        rows: list[list[str]] = []
        cell: Mapping[str, str] = {}
        held: dict[str, str] = {}  # what is in the cell: its value, formula or own text
        into = ""  # which of them is being read
        at = 0  # the next cell's column, where a file doesn't say

        def start(tag: str, a: Mapping[str, str]) -> None:
            nonlocal cell, into, at
            if tag == "c":
                cell, at = a, _column(a["r"].rstrip("0123456789")) if "r" in a else at
                held.clear()
            elif tag == "row":
                number, at = int(a.get("r", len(rows) + 1)), 0
                if not len(rows) < number <= MOST_ROWS:
                    raise _Bad
                rows.extend([] for _ in range(number - len(rows)))
            elif tag in ("v", "f", "t"):
                into = tag
                held.setdefault(tag, "")

        def text(s: str) -> None:
            if into:
                held[into] += s

        def end(tag: str) -> None:
            nonlocal into, at
            if tag in ("v", "f", "t"):
                into = ""
            elif tag == "c":
                if not rows:
                    raise _Bad
                if value := self._value(cell, held):
                    row = rows[-1]
                    self.cells += (more := max(0, at + 1 - len(row)))
                    if self.cells > MOST_CELLS:
                        raise _Bad
                    row.extend([""] * more)
                    row[at] = value
                at += 1

        self._parse(part, start, text, end)
        return rows

    def _value(self, cell: Mapping[str, str], held: Mapping[str, str]) -> str:
        kind, value = cell.get("t", "n"), held.get("v", "")
        if kind == "s":
            at = int(value or -1)
            if not 0 <= at < len(self.words):
                raise _Bad
            return self.words[at]
        if kind == "inlineStr":
            return held.get("t", "")
        if "f" in held:
            if m := NUMBER.fullmatch(held["f"].strip()):
                kind, value = "n", m[1].replace("+", "") + m[2]
            elif not value.strip("0. "):
                return f"={held['f']}"
        if kind != "n" or not value:
            return value
        if int(cell.get("s", "0")) in self.days and (day := self._day(value)):
            return day
        return _number(value)

    def _day(self, value: str) -> str:
        try:
            days = int(Decimal(value))
            return (self.zero + timedelta(days=days)).isoformat() if days > 0 else ""
        except (InvalidOperation, OverflowError, ValueError):
            return ""

