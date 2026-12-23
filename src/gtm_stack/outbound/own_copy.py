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
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from gtm_stack import evals as ev
from gtm_stack import outbound
from gtm_stack.crm import csv_files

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
VERSIONS = ("A", "B")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,59}")
LAST_DAY = 28  # a sequence ends 30 days after its first email (`sequences.ENDS_AFTER`)


class BadCopy(ValueError):
    """The file can't be used; the message says what to change."""


@dataclass(frozen=True)
class Written:
    """One lead's emails, or `why` it is left out for now."""

    steps: tuple[dict[str, Any], ...] = ()
    version: str | None = None
    touched: bool = False  # the `[after]` date has come: the lead was already contacted
    why: str | None = None


@dataclass(frozen=True)
class Copy:
    emails: tuple[tuple[int, str, str], ...]  # day, subject and body: templates, or column names when `per_lead`
    per_lead: bool = False
    test: str | None = None
    version_column: str = ""
    after_column: str = ""
    after_days: int = 0

    @property
    def columns(self) -> list[str]:
        """Every CSV column this copy reads."""
        own = [c for _, *pair in self.emails for c in pair] if self.per_lead else []
        return own + [c for c in (self.version_column, self.after_column) if c]

    def fill(self, account: str, role: str | None) -> tuple[dict[str, Any], ...]:
        return outbound.fill(self.emails, account, role)

    def write(self, cells: Mapping[str, set[str]], account: str, role: str | None, now: datetime) -> Written:
        """One lead's emails. `cells`: the values each column holds for this person, over all their rows."""
        if any(len(v) > 1 for v in cells.values()):
            return Written(why="its rows disagree on its emails, version or date")
        row = {c: next(iter(v), "") for c, v in cells.items()}
        steps = self.fill(account, role)
        if self.per_lead:
            steps = tuple({"day": day, "subject": row.get(s, ""), "body": row.get(b, "")} for day, s, b in self.emails)
        version = row.get(self.version_column, "").upper() or None
        if self.test and version not in VERSIONS:
            return Written(why=f"its {self.version_column} is not A or B")
        if not self.after_column:
            return Written(steps, version)
        since = _day(row.get(self.after_column, ""))
        if since is None:
            return Written(why=f"its {self.after_column} date is empty or unclear (write it like 2026-12-31)")
        early = now < since + timedelta(days=self.after_days)
        return Written(steps, version, since <= now,
                       f"{self.after_days} days have not passed since its {self.after_column} date" if early else None)


def _day(raw: str) -> datetime | None:
    """A date that reads one way only: 03/04/2026 could be March or April, and a guess would email someone early."""
    read = {t for order in csv_files.ORDERS if (t := csv_files.read_date(raw, order))}
    return datetime.fromisoformat(read.pop()) if len(read) == 1 else None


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
    try:
        test, after = doc.get("test"), doc.get("after")
        copy = Copy(emails, per_lead, test["name"] if test is not None else None,
                    test["column"].strip() if test is not None else "",
                    after["column"].strip() if after is not None else "",
                    after["days"] if after is not None else 0)  # fmt: skip
        ok = ((test is None or bool(NAME.fullmatch(copy.test or "") and copy.version_column))
              and (after is None or bool(copy.after_column and type(copy.after_days) is int and copy.after_days >= 0)))
    except (KeyError, TypeError, AttributeError):
        ok = False
    if not ok:
        raise BadCopy(f"{path.name}: [test] needs a name (letters, digits, spaces, - and _) and a column, and [after] "
                      "a column and days (0 or more)")  # fmt: skip
    keys = [csv_files.squash(c) for c in copy.columns]
    if not all(keys) or len(set(keys)) != len(keys):
        raise BadCopy(f"{path.name}: each column it names must be a different one, with a letter or digit in its name")
    if copy.columns and (extra := sorted(set(doc) - {"email", "test", "after"})):  # a misspelled [test] is no test
        raise BadCopy(f"{path.name}: it doesn't know {', '.join(extra)} (only [[email]], [test] and [after])")
    return copy
