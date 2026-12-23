"""What besides an address says two rows are one person: a phone number and a LinkedIn page, each the same however it
is written. Kept only as hashes, like addresses (`outbound.by_hand`), so "don't contact me again" still holds when the
person comes back in a later file under another address.

A hash hides a phone number from someone reading the table, not from someone who tries every number.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Collection, Iterable
from urllib.parse import unquote

PROFILE = re.compile(r"(?:https?://)?(?:[a-z]{1,3}\.)?linkedin\.com/in/([^/?#\s]+)(?:/[a-z]{2}(?:[-_][a-z]{2})?)?"
                     r"/?(?:[?#]\S*)?", re.IGNORECASE)
# Squashed headers of a person's phone number; a company's main line is not theirs.
PHONE = re.compile(r"phone|mobile|^cell|cell$|^tel|dial|directline|whatsapp")
MAIN_LINE = re.compile(r"company|account|office|main|headquarter|^hq|switchboard|fax")
EXTENSION = re.compile(r"(?:\bext(?:ension)?\b\.?|x|#)\s*\d+")
DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}|\b\d{1,2}/\d{1,2}/\d{2,4}\b")
ROUNDED = re.compile(r"\de\+?\d")  # 3.03556E+09: a spreadsheet dropped the last digits
SHORTEST = 7  # digits
Id = tuple[str, str]  # "phone" or "linkedin", and the number or page


def profile_key(url: str) -> str | None:
    """The person's part of a LinkedIn profile address, the same however it is written; None for anything else."""
    found = PROFILE.fullmatch(url.strip())
    return found[1].lower() if found else None


def phone_keys(cell: str) -> set[str]:
    """Each phone number in a cell by its last 10 digits, so a country code, brackets or an extension change nothing.

    shortcut: a number with 9 digits after its country code (France, Spain) matches only when both rows write the
    country code or both leave it out, when a business outside North America calls from these lists."""
    text = EXTENSION.sub(" ", re.sub(r"\.0$", "", unicodedata.normalize("NFKC", cell).strip().lower()))
    if DATE.search(text) or ROUNDED.search(text):
        return set()
    parts = [re.sub(r"[^0-9]", "", p) for p in re.split(r"[/;,|\n]|\bor\b", text)]
    if any(p and len(p) < SHORTEST for p in parts):  # one number written with a slash or a comma in it
        parts.append("".join(parts))
    return {p[-10:] for p in parts if len(p) >= SHORTEST}


def digest(found: Id) -> str:
    return hashlib.sha256(":".join(found).encode()).hexdigest()


def of(cells: Iterable[tuple[str, str]], numbers: Collection[str] = ()) -> set[Id]:
    """The ids on one row, from its (squashed header, cell) pairs. A LinkedIn page counts under any header, and a
    phone number under one of `numbers` whatever that column is called."""
    out: set[Id] = set()
    for header, cell in cells:
        if (page := profile_key(cell)) is not None:
            out.add(("linkedin", unicodedata.normalize("NFC", unquote(page)).lower()))
        elif header in numbers or (PHONE.search(header) and not MAIN_LINE.search(header)):
            out |= {("phone", k) for k in phone_keys(cell)}
    return out
