"""Whether a person's own text and LinkedIn page are theirs, judged by the names in the CSV files.

A column that slid down one row in a spreadsheet gives everyone their neighbour's note or page, and each row still looks
complete. So a greeting (`Hi David,`) and a page's address (`linkedin.com/in/david-smith-1a2b`) are held against the
contact's name. One that fits another person in the files is wrong for sure (`why` it is left out). One that fits nobody
may be a nickname or a number, so it is only something to `check`.

Names are read for this and dropped: nothing here is stored or printed.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import cached_property
from urllib.parse import unquote

Words = tuple[str, ...]
GREETING = re.compile(r"\s*(?:hi|hello|hey|dear|good (?:morning|afternoon|evening))\s+([^\W\d_]+)", re.IGNORECASE)
NOBODY = frozenset({"there", "all", "team", "everyone", "folks", "friend", "again", "i", "we"})
TITLES = frozenset({"mr", "mrs", "ms", "dr", "jr", "sr", "phd", "mba", "ii", "iii"})
OTHER_TEXT = "its text greets another person on the list"
OTHER_PAGE = "its LinkedIn address has another person's name from the list"
SLID = 3  # rows with another listed person's text or page: that many is a column that slid, not a slip on one row
SLID_SHARE = 50  # but on a long list, one row in this many: among 40,000 people every nickname is someone's first name
SHORT = 3  # letters: a shorter piece of a name turns up in too many addresses by chance


def words(name: str) -> Words:
    """A name's words in plain lower-case letters (`José Pérez Jr.` -> `jose`, `perez`)."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))
    return tuple(w for w in re.findall(r"[^\W\d_]+", plain) if w not in TITLES)


@dataclass(frozen=True)
class Names:
    """Everyone's names in the files, by the hash of their address."""

    by_person: Mapping[str, set[str]] = field(default_factory=dict)

    def of(self, person: str) -> set[Words]:
        return {w for n in self.by_person.get(person, ()) if (w := words(n))}

    @cached_property
    def _by_first(self) -> dict[str, set[Words]]:
        """Every listed name by its first word: worked out once, since each row is held against everyone's."""
        out: dict[str, set[Words]] = {}
        for person in self.by_person:
            for w in self.of(person):
                out.setdefault(w[0], set()).add(w)
        return out

    def _others(self, first: str, own: set[Words]) -> set[Words]:
        return self._by_first.get(first, set()) - own

    def greets(self, person: str, text: str) -> bool:
        """Whether the text greets somebody by name, so that `greeting` can tell whose it is."""
        found = GREETING.match(text)
        return found is not None and bool(set(words(found[1])) - NOBODY) and bool(self.of(person))

    def greeting(self, person: str, text: str) -> tuple[str | None, str | None]:
        """(why the text is someone else's, or None; what to check about it, or None)."""
        found, own = GREETING.match(text), self.of(person)
        name = words(found[1])[:1] if found else ()
        if not name or name[0] in NOBODY or not own or any(same(name[0], w) for ws in own for w in ws):
            return None, None
        if self._others(name[0], own):
            return OTHER_TEXT, None
        return None, "the text greets a name that isn't this contact's"

    def page(self, person: str, key: str) -> tuple[str | None, str | None]:
        """The same for a LinkedIn page, by its address (`crm.person_ids.profile_key`)."""
        page, own = "".join(words(unquote(key))), self.of(person)
        if not own or any(ws[0] in page and ws[-1] in page for ws in own):
            return None, None
        if any(len(ws) > 1 and len(ws[-1]) >= SHORT and ws[-1] in page[n:]
               for n in range(1, len(page)) for ws in self._others(page[:n], own)):  # fmt: skip
            return OTHER_PAGE, None
        if any(len(w) >= SHORT and w in page for ws in own for w in ws):
            return None, None
        return None, "the LinkedIn address doesn't hold this contact's name: open it and check it is them"


def slid(strangers: int, rows: int) -> bool:
    """Whether this many rows with another person's text, of the rows where one would show, mean the column moved."""
    return strangers >= max(SLID, rows / SLID_SHARE)


def same(greeted: str, own: str) -> bool:
    """One name, or its short form: Ben and Benjamin."""
    short, long = sorted((greeted, own), key=len)
    return short == long or (len(short) >= SHORT and long.startswith(short))
