"""Values that can be read but are probably wrong: test records, addresses nobody reads, and numbers and dates that
can't be true. Each is a reason for a person to look, never a change to the record."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from gtm_stack.quality import dedupe

Rows = Sequence[Mapping[str, Any]]
# A name that says so, whole ("Test Company 3") or anywhere ("Acme DO NOT USE", "Birch (test)"). A real name that only
# holds the word ("Test Rite Labs", "Demo Dental") is left alone.
TEST_NAME = re.compile(
    r"(?:(?:my|a|the|new) )?(?:test|testing|dummy|fake|demo|sample|example)"
    r" (?:company|corp|corporation|inc|llc|ltd|co|user|person|account|record|customer|client|business"
    r"|organi[sz]ation|lead|contact|entry|data|import)s?(?: \w?\d+)?"
    r"|(?:z{2,} )?(?:test|testing|asdf\w*|qwerty\w*|x{3,}|foo ?bar|abc ?123)(?: ?\d+)?"
    r"|.*\b(?:do not use|don ?t use|delete me|please delete|to be deleted|ignore this)\b.*")
TEST_MARK = re.compile(r"[\[(<*]\s*(?:test|testing|dummy)\s*[\])>*]", re.IGNORECASE)
TEST_SITE = re.compile(r"(?:asdf|qwerty)\w*\..+|(?:example|test)\.(?:com|net|org)")
# The part before the @ of a mailbox that sends and is never read, without dots, dashes and `+tags`.
MACHINE = re.compile(r"(?:no|donot|dont|never)reply\w*|mailerdaemon|postmaster|bounces?|autorepl\w+|autoresponder"
                     r"|notifications?|unsubscribe|listserv")  # fmt: skip
# What people type into a required box: `none@none.example`, `noemail@noemail.example`, `na@na.example`.
NOTHING = r"(?:none|na|noemail|nomail|noaddress|nobody|unknown|null|placeholder|fake|invalid|notprovided|x{2,})"
PLACEHOLDER = re.compile(rf"(?:{NOTHING}|test|email|user|name)\d*@{NOTHING}\.[a-z]+")
WEB_ADDRESS = re.compile(r"(?:https?:|www\.)", re.IGNORECASE)
MOST_PEOPLE = 5_000_000  # over twice the largest employer there is
FIRST_YEAR = "1990"
STALE = timedelta(days=3 * 365)
# shortcut: a deal this many times the middle one, once there are enough to have a middle, is read as a slip of zeros;
# take the limit from the business's own history once one finds it too loose.
TOO_BIG, ENOUGH = 500, 20
NOT_LINKED = "not linked to a company that was read"


def test_record(name: object, domain: object = "") -> bool:
    text = str(name or "")
    words = " ".join(re.sub(r"[\W_]+", " ", text.casefold()).split())
    return bool(TEST_NAME.fullmatch(words) or TEST_MARK.search(text) or TEST_SITE.fullmatch(str(domain or "").lower()))


def machine_address(email: str) -> bool:
    """Whether an address is a machine's (`no-reply@`), so an email to it reaches nobody."""
    local = email.strip().rsplit("@", 1)[0].split("+")[0]
    return bool(MACHINE.fullmatch(re.sub(r"[\W_]", "", local).lower()))


def placeholder_address(email: str) -> bool:
    """Whether an address only fills the box (`none@none.example`)."""
    local, _, host = email.strip().lower().rpartition("@")
    return bool(PLACEHOLDER.fullmatch(re.sub(r"[\W_]", "", local) + "@" + host))


def account(row: Mapping[str, Any]) -> list[str]:
    out = []
    if (row.get("employees") or 0) < 0:
        out.append("the number of employees is below zero")
    if (row.get("employees") or 0) > MOST_PEOPLE:
        out.append("no company has that many employees")
    if WEB_ADDRESS.match(str(row.get("name") or "")):
        out.append("the name is a web address")
    if test_record(row.get("name"), row.get("domain")):
        out.append("looks like a test record")
    return out


def contacts(rows: Rows, accounts: Rows, mail: Mapping[str, str]) -> dict[str, list[str]]:
    """By contact id. `mail`: the base domain of each contact's work address, where it is known (the warehouse keeps
    only a hash of the address)."""
    at = {str(a["account_id"]): dedupe.base_domain(a.get("domain")) for a in accounts}
    owners: dict[str, list[str]] = defaultdict(list)
    for a, base in at.items():
        if base:
            owners[base].append(a)
    first: dict[str, str] = {}
    out: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        key, linked, base = str(r["contact_id"]), str(r["account_id"]), mail.get(str(r["contact_id"]))
        if linked not in at:
            out[key].append(NOT_LINKED)
        elif base and at[linked] and base != at[linked] and owners.get(base):
            out[key].append(f"the address is on another company's website domain ({owners[base][0]})")
        elif base and at[linked] and dedupe.typo(base.split(".")[0], str(at[linked]).split(".")[0]):
            out[key].append("the address's domain is a letter or two from the company's website: may be misspelled")
        if (digest := r.get("email_hash")) and first.setdefault(digest, key) != key:
            out[key].append(f"the same address as contact {first[digest]}")
    return dict(out)


def deals(rows: Rows, accounts: Rows, now: datetime, clash: Collection[str] = ()) -> dict[str, list[str]]:
    """By deal id. Dates are compared by day, since two tools rarely agree on the hour. `clash`: the deals whose file
    calls them both won and lost."""
    live = {str(a["account_id"]) for a in accounts}
    tomorrow, stale = ((now + d).strftime("%Y-%m-%d") for d in (timedelta(days=1), -STALE))
    priced = [r["amount"] for r in rows if (r.get("amount") or 0) > 0]
    limit = TOO_BIG * median(priced) if len(priced) >= ENOUGH else float("inf")
    dated = any(r.get("closed_at") for r in rows)  # a file with no close dates at all isn't missing them one by one
    first: dict[tuple[Any, ...], str] = {}
    out: dict[str, list[str]] = defaultdict(list)
    for r in rows:
        key, amount = str(r["opp_id"]), r.get("amount")
        created, closed = ((r.get(c) or "")[:10] for c in ("created_at", "closed_at"))
        if str(r["account_id"]) not in live:
            out[key].append(NOT_LINKED)
        if amount is not None and amount < 0:
            out[key].append("the amount is below zero")
        if (amount or 0) > limit:
            out[key].append(f"the amount is over {TOO_BIG} times the middle deal's")
        if r.get("outcome") == "won" and not amount:
            out[key].append("won, but it has no amount")
        if r.get("outcome") == "won" and dated and not closed:
            out[key].append("won, but it has no close date")
        if key in clash:
            out[key].append("its stage and its won column disagree")
        if "" < min(created or "9", closed or "9") < FIRST_YEAR:
            out[key].append(f"dated before {FIRST_YEAR}")
        elif not r.get("outcome") and created and created < stale:
            out[key].append("still open more than 3 years after it was created")
        if created and closed and closed < created:
            out[key].append("closed before it was created")
        if max(created, closed) > tomorrow:
            out[key].append(f"{'created' if created > tomorrow else 'closed'} on a day that hasn't come yet")
        same = (r["account_id"], amount, r.get("stage"), r.get("outcome"), created)
        if amount and created and first.setdefault(same, key) != key:
            out[key].append(f"the same company, amount, stage and create date as deal {first[same]}")
    return dict(out)
