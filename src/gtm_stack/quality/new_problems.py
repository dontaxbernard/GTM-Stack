"""What went wrong in a CRM since the last check: new duplicates, details that went missing, and values that are
probably wrong. It compares today's findings (`dedupe`, `plausible`, empty fields) with a small file kept from the last
check, and gives each problem the day it was first seen. It only finds and reports: nothing here changes a CRM.

Duplicates are kept as groups, not pairs. Which record of a pair is "the duplicate" flips when a contact or deal moves,
and that is not a new problem. A group of n records holds n - 1 duplicates; a new one is a record, or a whole group,
that joins another.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack.core import days
from gtm_stack.quality import dedupe, plausible
from gtm_stack.quality.review_lists import LABELS, WHY

Rows = Sequence[Mapping[str, Any]]
State = dict[str, Any]
Finding = tuple[str, str, str]  # record ("company", "contact" or "deal"), its key, the problem
VERSION = 1
START = ""  # the first-seen day of what the first check already found: open, and never new
STAMP = "%Y-%m-%dT%H:%M:%SZ"
HISTORY_DAYS = 400  # days of totals kept: over a year, so a month can be set beside the same one last year
# Past both, a change is more likely in what the tool can read (a token, a mapping, another file) than in the CRM.
SUDDEN, SUDDEN_SHARE = 5, 0.1
ROW_ID = re.compile(r"csv:.+-row-\d+", re.DOTALL)  # `crm.csv_files` names a record with no id by its file and row
HELD = "csv:="  # starts the key of such a record: what it holds
KINDS = ("duplicates", "missing", "wrong")
# True of every won deal in a CRM until one of them gets a close date, so one edit would list them all. It stays in
# `records_to_fix.csv`.
LEFT_OUT = "won, but it has no close date"
OTHER_RECORD = re.compile(r" as (?:contact|deal) .+", re.DOTALL)  # the id `plausible` ends a repeat with


class Refused(RuntimeError):
    """The check stopped, because what it would report could be wrong."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind  # for run health: a code, never the message


@dataclass(frozen=True)
class Scan:
    """Everything wrong today. Records go by key (`keys`), and `ids` gives each key's record id."""

    ids: Mapping[str, Mapping[str, str]]  # record -> key -> id
    groups: tuple[frozenset[str], ...]  # companies that look like one
    fixes: Mapping[Finding, str]  # and the id of the record each is on
    # Per company: a hash of its website (or name), and its contacts, deals and deals with an amount.
    companies: Mapping[str, list[Any]]
    loose: list[int]  # the same three numbers for records linked to no company here


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _natural(text: str) -> tuple[int, str]:
    """Orders ids as numbers, so a CRM's newer record comes after its older one ("c:9" before "c:10")."""
    return len(text), text


def keys(rows: Rows, id_column: str, says: Sequence[str]) -> dict[str, str]:
    """Record id -> a key that is the same at the next check. It is the CRM's own id. A CSV row without one is named by
    its file and row, which move when the file is sorted, so it goes by what the columns in `says` hold, and rows that
    hold the same are numbered."""
    out, seen = {}, Counter[str]()
    for r in sorted(rows, key=lambda r: _natural(str(r[id_column]))):
        key = str(r[id_column])
        if ROW_ID.fullmatch(key):
            held = _hash("\0".join(str(r.get(c) or "").strip().lower() for c in says))
            seen[held] += 1
            key = f"{HELD}{held}#{seen[held]}"
        out[str(r[id_column])] = key
    return out


def _on(record: str, key: Mapping[str, str], wrong: Mapping[str, Iterable[str]]) -> dict[Finding, str]:
    """The findings by record id, by key instead. Rows that hold the same can't be told apart from one file to the
    next, so theirs are numbered per problem: two of three have no owner, whichever two."""
    out: dict[Finding, str] = {}
    seen = Counter[tuple[str, str]]()
    for i in sorted(wrong, key=_natural):
        for problem in wrong[i]:
            k = key[i]
            if k.startswith(HELD):
                same = k.split("#")[0]
                seen[same, problem] += 1
                k = f"{same}#{seen[same, problem]}"
            out[record, k, problem] = i
    return out


def contact_keys(contacts: Rows) -> dict[str, str]:
    return keys(contacts, "contact_id", ("email_hash",))


def duplicates(accounts: Rows) -> dedupe.Result:
    """`dedupe` compares names across websites for one record of each website only. The merge list picks that record by
    its contacts and deals, so moving a contact can add or drop a match. Here it is the oldest record, which stays."""
    company = keys(accounts, "account_id", ("domain", "name"))
    oldest = sorted(company, key=lambda i: _natural(company[i]), reverse=True)
    return dedupe.find_duplicates(accounts, {i: (n, 0) for n, i in enumerate(oldest)})


def scan(accounts: Rows, contacts: Rows, deals: Rows, found: dedupe.Result, now: datetime) -> Scan:
    company = keys(accounts, "account_id", ("domain", "name"))
    person = contact_keys(contacts)
    deal = keys([d | {"account_id": company.get(str(d["account_id"]), "")} for d in map(dict, deals)], "opp_id",
                ("account_id", "amount", "created_at"))  # fmt: skip
    groups: dict[str, set[str]] = {}
    for m in found.matches:
        b, a = sorted((groups.setdefault(company[k], {company[k]}) for k in (m.duplicate_id, m.survivor_id)), key=len)
        a |= b
        groups |= dict.fromkeys(b, a)
    empty = {str(a["account_id"]): [f"missing {label}" for f, label in LABELS.items() if a.get(f) in (None, "")]
             + plausible.account(a) for a in accounts if not a.get("merged_into")}  # fmt: skip
    # Oldest first, so of two records that repeat each other the newer one is named.
    people = sorted(contacts, key=lambda r: _natural(str(r["contact_id"])))
    money = sorted(deals, key=lambda r: _natural(str(r["opp_id"])))
    fixes = _on("company", company, empty)
    for record, key, wrong in (("contact", person, plausible.contacts(people, accounts, {})),
                               ("deal", deal, plausible.deals(money, accounts, now))):  # fmt: skip
        fixes |= _on(record, key, {i: [OTHER_RECORD.sub(f" as another {record}", w) for w in why if w != LEFT_OUT]
                                   for i, why in wrong.items()})  # fmt: skip
    ids = {r: {key: i for i, key in k.items()} for r, k in (("company", company), ("contact", person), ("deal", deal))}
    companies: dict[str, list[Any]] = {
        company[str(a["account_id"])]: [_hash(site) if site else "", 0, 0, 0] for a in accounts
        for site in [dedupe.base_domain(a.get("domain")) or dedupe.split_name(a.get("name") or "")[0]]}  # fmt: skip
    loose = [0, 0, 0]
    for at, counted in ((0, contacts), (1, deals), (2, [d for d in deals if d.get("amount")])):
        for row in counted:
            if (k := company.get(str(row["account_id"]))) is None:
                loose[at] += 1
            else:
                companies[k][at + 1] += 1
    return Scan(ids, tuple(frozenset(g) for g in {id(g): g for g in groups.values()}.values()), fixes, companies, loose)


def rules(mapping_id: str) -> str:
    """Changes when a check or the field mapping does, so what it finds then isn't blamed on the CRM."""
    source = b"".join(Path(m).read_bytes() for m in (dedupe.__file__, plausible.__file__, __file__))
    return hashlib.sha256(source + mapping_id.encode()).hexdigest()


def carry(last: State, today: Scan) -> State:
    """The last check, with a company that came back under another id under that id. HubSpot gives a merged company a
    new one (until March 1, 2027), and neither old id is there any more. The website says which it was."""
    old, here = last["accounts"], today.companies
    lost = {old[k][0]: k for k in sorted(old, key=_natural, reverse=True) if k not in here and old[k][0]}
    to = {lost.pop(held): k for k in sorted(here, key=_natural) if k not in old and (held := here[k][0]) in lost}
    return last | {"accounts": {to.get(k, k): v for k, v in old.items()},
                   "groups": [{to.get(k, k): d for k, d in g.items()} for g in last["groups"]],
                   "open": [[f[0], to.get(f[1], f[1]) if f[0] == "company" else f[1], *f[2:]]
                            for f in last["open"]]}  # fmt: skip


def _sudden(what: str, n: int, of: int, hint: str) -> None:
    if (n > SUDDEN and n > SUDDEN_SHARE * of) or n == of > 2:
        raise Refused("sudden_change", f"{n} of {of} {what} since the last check. {hint}")


def check_sudden(last: State, today: Scan) -> None:
    """Refuse a loss too big to be ordinary mess, before it is reported or remembered as one. `last` is `carry`'s.
    It looks at what was there and is not, never at how many problems there are: a bad week is news, not a mistake."""
    old, here = last["accounts"], today.companies
    # Merged into another of its group: that is a cleanup, and its contacts and deals went along.
    merged = {k for g in last["groups"] if any(k in here for k in g) for k in g if k not in here}
    known = old.keys() & here.keys()
    left_out = "Is a file, or a permission of the token, missing? Or another list or account?"
    hidden = "Is a column missing from the file, hidden from the token, or named differently in the mapping?"
    _sudden("companies are not in the copy any more", len(old) - len(known) - len(merged), len(old), left_out)
    before = {(f[1], f[2]) for f in last["open"] if f[0] == "company"}
    now = {(k, p) for r, k, p in today.fixes if r == "company"}
    for label in LABELS.values():
        had = {k for k in known if (k, f"missing {label}") not in before}
        _sudden(f"companies lost their {label}", sum((k, f"missing {label}") in now for k in had), len(had), hidden)
    kept = [old[k] for k in known | merged]
    for at, what, lost, hint in ((0, "contacts", "are not in the copy any more", left_out),
                                 (1, "deals", "are not in the copy any more", left_out),
                                 (2, "deals", "lost their amount", hidden)):  # fmt: skip
        was, linked = sum(c[at + 1] for c in kept), sum(here[k][at + 1] for k in known)
        total = sum(c[at + 1] for c in here.values()) + today.loose[at]
        _sudden(f"{what} {lost}", was + last["loose"][at] - total, was + last["loose"][at], hint)
        if at < 2:  # the deals with an amount are deals, so their links are counted already. An import makes up
            # a company for a contact with no link, so only companies that were there before count.
            _sudden(f"{what} lost their company", was - linked, was, hidden)
    part = _parts(last["groups"])
    joined = sum(len({part.get(k, k) for k in g & known}) - 1 for g in today.groups if g & known)
    _sudden("companies became duplicates", joined, len(old), hidden)


def _parts(groups: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Each grouped record -> one name for its group."""
    return {k: name for g in groups for name in [min(g)] for k in g}


def compare(last: State | None, today: Scan, *, now: datetime, data_at: str, rules_id: str) -> State:
    """The file to keep: every open problem with the day it was first seen, and the day's totals of new and closed, by
    kind. Open before + new - fixed - gone = open now. `last` is `carry`'s."""
    at = now.strftime(STAMP)
    old: State = last or {"accounts": {}, "groups": [], "open": [], "history": {}}
    first = START if last is None else at
    # A date in the future (the clock was wrong) would stay new for as long; it was seen by now at the latest.
    seen = {(r, k, p): (min(d, at), blanked) for r, k, p, d, blanked in old["open"]}
    known = set(old["accounts"])

    def entry(f: Finding) -> list[Any]:
        """The finding, its day, and whether the field was filled in at the last check."""
        return [*f, *seen.get(f, (first, f[0] == "company" and f[1] in known and f[2].startswith("missing ")))]

    tally = Counter(("new", kind(p)) for _, _, p in today.fixes.keys() - seen.keys())
    for record, key, p in seen.keys() - today.fixes.keys():
        tally["fixed" if key in today.ids[record] else "gone", kind(p)] += 1
    groups, joined = _regroup(old, today, first, at)
    tally["new", "duplicates"] += joined
    here = today.companies
    where = _parts(groups)
    for g in old["groups"]:
        parts = {where.get(k, k) for k in g if k in here}
        # One merged or deleted while another of its group stays is what fixing a duplicate looks like.
        stayed = sum(k in here for k in g)
        tally["fixed" if parts else "gone", "duplicates"] += len(g) - max(stayed, 1) + max(len(parts), 1) - 1
    history = dict(old["history"])
    if last is not None:
        day = history.get(at[:10], {})
        history[at[:10]] = {what: {k: day.get(what, {}).get(k, 0) + tally[what, k] for k in KINDS}
                            for what in ("new", "fixed", "gone")}  # fmt: skip
    kept = sorted(history)[-HISTORY_DAYS:]
    return {"version": VERSION, "checked_at": at, "data_at": data_at, "rules": rules_id,
            "accounts": dict(today.companies), "loose": today.loose, "groups": groups,
            "open": sorted(map(entry, today.fixes)), "history": {d: history[d] for d in kept}}  # fmt: skip


def _regroup(old: State, today: Scan, first: str, at: str) -> tuple[list[dict[str, str | None]], int]:
    """Today's groups with the day each record joined (None for the one the others joined), and how many joined now."""
    was = {k: (n, d) for n, g in enumerate(old["groups"]) for k, d in g.items()}
    known = set(old["accounts"])
    out, joined = [], 0
    for members in sorted(map(sorted, today.groups)):
        parts: dict[object, dict[str, str | None]] = defaultdict(dict)
        for k in members:
            n, d = was.get(k, (k, None))
            parts[n][k] = min(d, at) if d else d
        for p in parts.values():  # the one the others joined has left: the longest there takes its place
            if None not in p.values():
                p[min(p, key=lambda k: (p[k], _natural(k)))] = None
        # The biggest group is the one joined; between two single records, the one that was there before.
        main, *rest = sorted(parts.values(),
                             key=lambda p: (-len(p), not known & set(p), _natural(min(p, key=_natural))))  # fmt: skip
        for p in rest:
            main |= {k: first if d is None else d for k, d in p.items()}
        joined += len(rest)
        out.append(main)
    return out, joined


def count(state: State) -> int:
    """How many problems are open."""
    return len(state["open"]) + sum(len(g) - 1 for g in state["groups"])


def since(now: datetime, days: int) -> str:
    """The first day of the last `days` days."""
    return (now - timedelta(days=days)).strftime("%Y-%m-%d")


def fresh(state: State, start: str) -> tuple[list[tuple[str, str]], list[list[Any]]]:
    """The duplicates (key, day) and other findings first seen at `start` or later."""
    return ([(k, d) for g in state["groups"] for k, d in g.items() if d and d >= start],
            [f for f in state["open"] if f[3] >= start])  # fmt: skip


def kind(problem: str) -> str:
    return "missing" if problem.startswith("missing ") else "wrong"


def closed(state: State, start: str) -> Counter[str]:
    """How many problems went away from `start` on: `fixed`, or `gone` with their record."""
    days = [t for day, t in state["history"].items() if day >= start]
    return Counter({what: sum(sum(t[what].values()) for t in days) for what in ("fixed", "gone")})


HEADER = ("found_on", "record", "record_id", "name", "contacts", "deals", "problem")


def rows(state: State, today: Scan, start: str, *, accounts: Rows, found: dedupe.Result,
         people: Mapping[str, int], money: Mapping[str, int]) -> list[tuple[object, ...]]:  # fmt: skip
    """One line per record and day, newest first, then the companies with the most deals."""
    by_id = {str(a["account_id"]): a for a in accounts}
    # A match each record is in: where it is the duplicate, else where it is the one to keep.
    twin = {m.survivor_id: (m.duplicate_id, m.kind) for m in reversed(found.matches)}
    twin |= {m.duplicate_id: (m.survivor_id, m.kind) for m in found.matches}
    dupes, fixes = fresh(state, start)
    said: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for key, day in dupes:
        i = today.ids["company"][key]
        other, kind = twin[i]
        said[days.shown(day), "company", i].append(
            f"may be the same company as {other} {by_id[other]['name']} ({WHY[kind]})")  # fmt: skip
    for record, key, problem, day, blanked in fixes:
        i = today.fixes[record, key, problem]
        said[days.shown(day), record, i].append(problem + " (it was filled in before)" * blanked)
    out = [(day, record, i, by_id[i]["name"] if record == "company" else "", people.get(i, 0) if record == "company"
            else "", money.get(i, 0) if record == "company" else "", "; ".join(why))
           for (day, record, i), why in said.items()]  # fmt: skip
    out.sort(key=lambda r: _natural(r[2]))
    out.sort(key=lambda r: (r[0], r[5] or 0, r[4] or 0), reverse=True)
    return list(out)

