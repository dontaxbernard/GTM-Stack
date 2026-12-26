"""The business's own emails, for a list of leads it chose itself (`make outbound-run CRM=csv ARGS="--copy ..."`).

One text for everyone, filled in per company:

    [[email]]
    day = 0
    subject = "A question for {account}"
    body = \"\"\"
    Hi, I run a repair shop near {account}. As {role}, do you handle the vans yourself?
    \"\"\"

Three `[[email]]` tables, `day` 0 first. `{account}` is the company's name and `{role}` the person's job title (or "a
leader there"). The same checks as GTM Stack's own copy apply, on a sample company here and on every lead later.

Or each lead's own text, from columns of the CSV files: two or three emails, sent as written, nothing filled in.

    [[email]]
    day = 0
    subject_column = "Email 1 Subject"
    body_column = "Email 1 Body"

Either way, two more tables are optional. `[test]` needs every lead to have a version, A or B, in a column; a person
decides who gets which. `[after]` holds each lead back until some days after a date in a column, such as the day a
LinkedIn note was sent by hand.

    [test]
    name = "opener"
    column = "Test Version"

    [after]
    column = "LinkedIn Note Sent"
    days = 3

Two more name text a person uses by hand, from the daily list of `make by-hand`. With `[linkedin]`, `[after]` takes only
`days`, counted from the day the note was recorded as sent.

    [linkedin]
    column = "LinkedIn Note"
    profile = "LinkedIn Profile"
    message = "LinkedIn Message"          # optional: what to send once they accept
    second_message = "LinkedIn Message 2" # optional: what to send if two days bring no answer
    products = ["Your Product"]           # what you sell: a note or first message that names one is held (`pitch`)

    [phone]
    column = "Call Notes"
    number = "Phone"

A text that sounds like AI is held (`humanizer`). To keep a phrase you wrote on purpose, put it at the top of the file:

    wording_ok = ["here's the thing"]
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from gtm_stack import evals as ev
from gtm_stack import outbound
from gtm_stack.crm import csv_files, csv_send
from gtm_stack.outbound import humanizer
from gtm_stack.quality import dedupe

SAMPLE = "Birch Labs"
FIXES = {
    "copy_shape": "it needs 3 emails, days rising from 0, subjects up to 70 characters and bodies up to 700",
    "copy_filled": "only {account} and {role} can be filled in",
    "copy_personal": "the first email must name the company with {account}",
    "copy_safe": "it can't hold links, email addresses or tabs",
}
# The same checks, said about one lead's own text.
LEAD_FIXES = {
    "copy_shape": f"no subject or body can be empty, subjects go up to 70 characters and bodies up to "
                  f"{outbound.OWN_BODY_MAX:,}",
    "copy_filled": "it holds { or }, and nothing is filled in",
    "copy_personal": "its first email must name the company as the company column writes it",
    "copy_safe": FIXES["copy_safe"],
}  # fmt: skip
OFF_SITE = {
    "none": "it has no website of its own to check its address against",
    "other": f"its address is not on its website's domain (if that is right, type the address's domain in a "
             f"{csv_send.CONFIRMED} column)",
}  # fmt: skip
VERSIONS = ("A", "B")
WORD, LETTER = re.compile(r"\w+|\W"), re.compile(r"\w")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,59}")
REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,54}")  # with ":linkedin" it is a campaign_ref (`metrics`)
MAX_WAIT = 365  # days; an [after] date older than this is no real one (1900-01-01 is an empty cell in some exports)
NOTE_DUE = "its LinkedIn note is not recorded as sent yet"
LAST_DAY = 28  # a sequence ends 30 days after its first email (`sequences.ENDS_AFTER`)


CHECKED = csv_send.CHECKED
ON_LINKEDIN = {"column", "profile", "message", "second_message", "products"}


class BadCopy(ValueError):
    """The file can't be used; the message says what to change."""


@dataclass(frozen=True)
class Written:
    """One lead's emails, or `why` it is left out for now."""

    steps: tuple[dict[str, Any], ...] = ()
    version: str | None = None
    touched: bool = False  # the `[after]` date has come: the lead was already contacted
    why: str | None = None
    waiting: bool = False  # `why` is only that its day hasn't come: everything else about it is right


@dataclass(frozen=True)
class Copy:
    emails: tuple[tuple[int, str, str], ...]  # day, subject and body: templates, or column names when `per_lead`
    per_lead: bool = False
    test: str | None = None
    version_column: str = ""
    after_column: str = ""
    after_days: int = 0
    linkedin: tuple[str, str] | None = None  # the columns of the note and of the profile address
    message: str = ""  # the column of the LinkedIn message to send once they accept
    second_message: str = ""  # and the one for when they don't answer it
    products: tuple[str, ...] = ()  # what the business sells, which LinkedIn never opens with
    phone: tuple[str, str] | None = None  # the columns of what to say and of the phone number
    after_note: bool = False  # `after_days` count from the recorded LinkedIn note, not from a column
    wording_ok: tuple[str, ...] = ()  # phrases the writer keeps, whatever `humanizer` says

    @property
    def text_columns(self) -> list[str]:
        """The columns that hold one lead's own text, which must all be on one row."""
        emails = [c for _, *pair in self.emails for c in pair] if self.per_lead else []
        later = filter(None, (self.message, self.second_message))
        return [*emails, *(self.linkedin or ()), *later, *(self.phone or ())]

    @property
    def columns(self) -> list[str]:
        """Every CSV column this copy reads."""
        return self.text_columns + [
            c for c in (self.version_column, self.after_column, CHECKED if self.linkedin else "") if c]

    def fill(self, account: str, role: str | None) -> tuple[dict[str, Any], ...]:
        return outbound.fill(self.emails, account, role)

    def write(self, cells: Mapping[str, set[str]], account: str, role: str | None, now: datetime,
              noted: datetime | None = None) -> Written:  # fmt: skip
        """One lead's emails. `cells`: the values each column holds for this person, over all their rows. `noted`: when
        their LinkedIn note was recorded as sent."""
        if any(len(v) > 1 for v in cells.values()):
            return Written(why="its rows disagree on its emails, version, date or website")
        row = {c: next(iter(v), "") for c, v in cells.items()}
        steps = self.fill(account, role)
        if self.per_lead:
            steps = tuple({"day": day, "subject": row.get(s, ""), "body": row.get(b, "")} for day, s, b in self.emails)
        # Before anything about versions: a wrong address is another person's, whose version must not be kept.
        if self.text_columns and (off := OFF_SITE.get(row.get(csv_send.SITE, "none"))):
            return Written(why=off)
        version = row.get(self.version_column, "").upper() or None
        if self.test and version not in VERSIONS:
            return Written(why=f"its {self.version_column} is not A or B")
        if not (self.after_column or self.after_note):
            return Written(steps, version)
        if self.after_note and noted is None:
            return Written(steps, version, why=NOTE_DUE, waiting=True)
        since = noted if self.after_note else _day(row.get(self.after_column, ""))
        what = "LinkedIn note" if self.after_note else f"{self.after_column} date"
        if since is None or since < now - timedelta(days=MAX_WAIT):
            return Written(why=f"its {what} is empty, unclear or over a year old (write it like "
                               "2026-12-31)")  # fmt: skip
        early = now - timedelta(days=self.after_days) < since
        return Written(steps, version, since <= now,
                       f"{self.after_days} days have not passed since its {what}" if early else None, early)


class Companies:
    """The names of the companies on the list, by their first word, so a text is held against all of them at once."""

    def __init__(self, names: Iterable[str]) -> None:
        self.by_first: dict[str, list[str]] = {}
        for name in sorted(set(filter(None, names)), key=len, reverse=True):
            self.by_first.setdefault(WORD.findall(name)[0], []).append(name)

    def other(self, texts: Iterable[str], own: str) -> bool:
        """Whether any text names, in whole words, a company on the list that isn't the lead's own. The longest name
        wins, so "Birch Building Society" is not a mention of "Birch"."""
        text, end = "\n".join(texts), 0
        for word in WORD.finditer(text):
            at = word.start()
            if at < end or (at and not LETTER.match(word[0]) and LETTER.match(text, at - 1)):
                continue
            for name in self.by_first.get(word[0], ()):
                if text.startswith(name, at) and not LETTER.match(text, at + len(name)):
                    if name != own and not dedupe.same_name(name, own):
                        return True
                    end = at + len(name)
                    break
        return False


def _day(raw: str) -> datetime | None:
    """A date that reads one way only: 03/04/2026 could be March or April, and a guess would email someone early."""
    try:
        read = {datetime.fromisoformat(t) for order in csv_files.ORDERS if (t := csv_files.read_date(raw, order))}
    except (OverflowError, ValueError):  # year 1, which some exports write for no date
        return None
    return read.pop() if len(read) == 1 else None


def load(path: Path) -> Copy:
    """The emails in a file, checked."""
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        steps = doc["email"]
        per_lead = any("subject_column" in s or "body_column" in s for s in steps)
        end = "_column" if per_lead else ""
        emails = tuple((s["day"], s["subject" + end].strip(), s["body" + end].strip()) for s in steps)
    except OSError:
        raise BadCopy(f"{path.name} can't be read (is the path right?)") from None
    except tomllib.TOMLDecodeError as err:
        raise BadCopy(f"{path.name} is not valid TOML: {err}") from None
    except (KeyError, TypeError, AttributeError, UnicodeDecodeError):
        raise BadCopy(f"{path.name} needs three [[email]] tables, each with day, subject and body, or two or three, "
                      "each with day, subject_column and body_column") from None  # fmt: skip
    kept = doc.get("wording_ok", [])
    tables = [t for v in doc.values() for t in (v if isinstance(v, list) else [v]) if isinstance(t, dict)]
    if any("wording_ok" in t for t in tables):
        raise BadCopy(f"{path.name}: wording_ok is inside a table, where it does nothing: move that line to the top of "
                      "the file, above the first [[email]]")  # fmt: skip
    if not (isinstance(kept, list) and all(isinstance(w, str) and w.strip() for w in kept)):
        raise BadCopy(f'{path.name}: wording_ok is a list of the phrases you keep, like ["here\'s the thing"], at the '
                      "top of the file")  # fmt: skip
    if per_lead:
        days = [day for day, _, _ in emails]
        if not (len(days) in outbound.OWN_STEPS and all(type(d) is int for d in days) and days[0] == 0
                and all(a < b for a, b in pairwise(days)) and days[-1] <= LAST_DAY):  # fmt: skip
            raise BadCopy(f"{path.name}: it needs 2 or 3 emails, days rising from 0 to {LAST_DAY} at most")
    else:
        case = ev.Case("sample", {"account": SAMPLE}, {})
        filled = {"steps": list(outbound.fill(emails, SAMPLE, None))}
        for c in ev.deterministic(filled, case, outbound.COPY_CHECKS):
            if not c.passed:
                raise BadCopy(f"{path.name}: {FIXES[c.name]}")
        if why := humanizer.held([t for s in filled["steps"] for t in (s["subject"], s["body"])], kept):
            raise BadCopy(f"{path.name}: {why}")
    try:
        test, after = doc.get("test"), doc.get("after")
        pairs = [None if (t := doc.get(k)) is None else (t["column"].strip(), t[other].strip())
                 for k, other in (("linkedin", "profile"), ("phone", "number"))]
        after_note = bool(after is not None and pairs[0] and "column" not in after)
        if pairs[0] and after is not None and not after_note:
            raise BadCopy(f"{path.name}: with [linkedin], [after] takes only days: they count from the day you record "
                          "the note as sent, so take its column out")
        more = doc["linkedin"] if pairs[0] else {}
        first, second = (more[k].strip() if k in more else "" for k in ("message", "second_message"))
        products = tuple(p.strip() for p in more.get("products", ()))
        fits = (bool(first) == ("message" in more) and bool(second) == ("second_message" in more)
                and bool(first or not second) and set(more) <= ON_LINKEDIN
                and all(products) and not isinstance(more.get("products"), str))  # fmt: skip
        copy = Copy(emails, per_lead, test["name"] if test is not None else None,
                    test["column"].strip() if test is not None else "",
                    after["column"].strip() if after is not None and not after_note else "",
                    after["days"] if after is not None else 0, pairs[0],
                    first, second, products, pairs[1], after_note, tuple(kept))  # fmt: skip
        ok = (fits and (test is None or bool(NAME.fullmatch(copy.test or "") and copy.version_column))
              and (after is None or bool((copy.after_column or after_note) and type(copy.after_days) is int
                                    and 0 <= copy.after_days <= MAX_WAIT)))
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise BadCopy(f"{path.name}: [test] needs a name (letters, digits, spaces, - and _) and a column, [after] "
                      f"a column and days (0 to {MAX_WAIT}), [linkedin] a column and profile, then maybe "
                      "message, second_message (after message) and products (a list), and [phone] a column "
                      "and number")  # fmt: skip
    if (copy.linkedin or copy.phone) and not REF.fullmatch(copy.test or "ok"):
        raise BadCopy(f"{path.name}: with [linkedin] or [phone], the test's name has no spaces and up to 55 characters")
    keys = [csv_files.squash(c) for c in copy.columns]
    if not all(keys) or len(set(keys)) != len(keys):
        raise BadCopy(f"{path.name}: each column it names must be a different one, with a letter or digit in its name")
    # A misspelled [test] or [after] must not be ignored. A shared text's file may hold other plain settings.
    if extra := sorted(k for k in set(doc) - {"email", "test", "after", "linkedin", "phone", "wording_ok"}
                       if copy.columns or isinstance(doc[k], dict | list)):  # fmt: skip
        raise BadCopy(f"{path.name}: it doesn't know {', '.join(extra)} (only [[email]], [test], [after], [linkedin], "
                      "[phone] and wording_ok)")  # fmt: skip
    return copy
