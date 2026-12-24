"""Clean a business's CRM: the field corrections and company merges a person said yes to, with the records saved
before and after. Design: docs/designs/16-crm-cleanup.md.

    plan    read every affected record, save `before.json`, `before.csv` and `after.csv`, and store the plan.
            Nothing is sent.
    apply   check the saved files, then write the corrections (`crm_writeback.apply`), then merge one pair at a time:
            read both records again, merge, read the result back and compare it with what both held. The first merge
            that fails, or that lost something, stops the run.
    check   read the merges a run left unsettled, and save what the CRM holds now. Sends nothing.

A merge can't be undone, so it is off until the business sets `max_merges`, is never sent twice, and is skipped when
either record changed after `before.json` was saved. Nothing here deletes a record or empties a field.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Protocol

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.data.lifecycle import sha256_file
from gtm_stack.quality import review_lists

RECORD = {"accounts": "company", "contacts": "contact", "opportunities": "deal"}
BEFORE, BEFORE_CSV, AFTER_CSV = "before.json", "before.csv", "after.csv"
LAST_LOOK = "before-merge.jsonl"  # both records of each pair again, read just before its merge
RESULT_CSV, LIVE_CSV = "result.csv", "after-live.csv"
SAVED_HEADER = ("record", "record_id", "name", "what", "field", "value")
AFTER_HEADER = ("record", "record_id", "name", "what", "field", "value_after", "value_replaced", "from_record_id")
RESULT_HEADER = ("change", "record_id", "name", "field", "before", "after", "merged_record_id",
                 "result_record_id", "outcome", "detail")  # fmt: skip
# shortcut: the waits, in seconds, for a CRM to show a merged record whole; set them from the first live test CRM.
WAITS = (2.0, 5.0, 10.0, 20.0)
NOT_READ = "not read back yet"
# Two companies linked to each other as parent and child are two companies on purpose.
FAMILY = "companies"
# A link's label ("Primary", "Parent Company") is saved as a kind of its own: "contacts labelled Primary".
LABELLED = " labelled "
# Logged by the hour on a busy account. A new one is no reason to skip a pair: a merge moves it like the others.
ACTIVITY = frozenset({"notes", "calls", "emails", "meetings", "tasks", "communications", "postal_mail",
                      "Tasks", "Events", "Emails", "Notes", "Attachments", "ContentDocumentLinks"})  # fmt: skip


@dataclass(frozen=True)
class Snapshot:
    """One record as the CRM holds it: every field with a value, and the ids of what is linked to it, by kind."""

    values: Mapping[str, str]
    links: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class Pair:
    """Two records a person decided on, by the CRM's own ids, with the names they were shown."""

    keep: str
    merge: str
    keep_name: str = ""
    merge_name: str = ""
    suggestion: str = ""  # what the list said of the pair: "merge" or "check first", and why
    why: str = ""


class Merger(Protocol):
    """The calls a CRM needs before its companies can be merged. `decides` are the fields where the CRM doesn't
    simply keep the kept record's value, with its rule in words; `merge_seconds` is how long one merge may take;
    `also_lost` tells the approver what else a merge ends, in this CRM."""

    decides: Mapping[str, str]
    merge_seconds: float
    also_lost: str

    def fields(self, client: Client) -> dict[str, bool]:
        """Every company field by name, and whether a person can edit it (the CRM changes the others itself)."""
        ...

    def rules(self, client: Client) -> dict[str, list[Any]]:
        """`together`: sets of fields that only make sense side by side, such as an address. `numbered`: fields where
        each record has a value of its own that nobody can carry over. Empty for a CRM that fills fields itself."""
        ...

    def kinds(self, client: Client, rid: str) -> tuple[list[str], list[str]]:
        """The kinds of link to read beside the usual ones, and those we can't read, or know not to move."""
        ...

    def snapshot(self, client: Client, rids: Sequence[str], names: Sequence[str],
                 more: Sequence[str] = ()) -> dict[str, Snapshot]:  # fmt: skip
        """Each record that exists, with every field and link, `more` being kinds of link beside the usual ones."""
        ...

    def refuses(self, client: Client) -> Callable[[Snapshot, Snapshot], str | None]:
        """This CRM's own reasons not to merge a second record into a first one, or None."""
        ...

    def merge(self, client: Client, keep: str, merge: str, fill: Mapping[str, str]) -> str:
        """Merge one pair and return the id of the record the CRM kept. `fill` are the values only the other record
        has, for a CRM that doesn't fill the empty fields by itself. Raises `Unknown` when it may have landed."""
        ...

    def now_at(self, client: Client, rid: str) -> str | None:
        """The id the CRM answers with for `rid`: itself, the record it was merged into, or None if it has neither."""
        ...


MERGERS: dict[str, Merger] = {}


@dataclass(frozen=True)
class Plan:
    run_id: str
    fixes: list[dict[str, Any]]
    pairs: list[Pair]
    blocked: list[tuple[Pair, str]]
    replaced: int  # values held only by a record merged away, that the merged record won't keep
    counts: Mapping[str, int]
    left_out: list[str]  # corrections not in the plan, by name, with why
    waiting: int  # pairs with a yes over the limit for one run: the next plan takes them


@dataclass
class Outcome:
    run_id: str
    status: str
    fixes: Mapping[str, int]
    merges: Counter[str] = field(default_factory=Counter)
    reason: str = ""


# --- the plan ------------------------------------------------------------------------------------------------------


def approver(settings: Mapping[str, str]) -> str:
    """The person at the business who may approve a cleanup (setting `approver`)."""
    name = " ".join(settings.get("approver", "").split())
    if not name:
        raise wb.WritebackError("name who may approve a cleanup first: connect again with --setting approver=\"...\"")
    return name


def check_pairs(pairs: Sequence[Pair], declined: Sequence[Pair], changes: Iterable[wb.Change], crm: str,
                limit: int, valid: Callable[[str], bool]) -> None:  # fmt: skip
    """Refuse a set of yeses that can't be carried out one pair at a time, in any order."""
    if pairs and not limit:
        raise wb.WritebackError("merging is off for this business: set max_merges to how many pairs one cleanup may "
                                "merge")  # fmt: skip
    if not all(valid(i) for p in pairs for i in (p.keep, p.merge)):
        raise wb.WritebackError(f"a merge names a record id that is not one of {crm}'s")
    gone = Counter(p.merge for p in pairs)
    if twice := sorted(i for i, n in gone.items() if n > 1):
        raise wb.WritebackError(f"company {twice[0]} would be merged into two others: say yes to one")
    if both := sorted({p.keep for p in pairs} & set(gone)):
        raise wb.WritebackError(f"company {both[0]} would be kept in one merge and merged away in another: say yes to "
                                "one, and to the other next time")  # fmt: skip
    into = {p.keep: p.keep for p in pairs} | {p.merge: p.keep for p in pairs}  # each record -> the one it ends up in
    if odd := [p for p in declined if p.keep in into and into[p.keep] == into.get(p.merge)]:
        raise wb.WritebackError(f"companies {odd[0].keep} and {odd[0].merge} got a no, but the yeses would make them "
                                f"one record, {into[odd[0].keep]}: change one of the answers")  # fmt: skip
    if lost := sorted({c.record_id for c in changes if c.object == "accounts"
                       and c.record_id.removeprefix(f"{crm}:") in gone}):  # fmt: skip
        raise wb.WritebackError(f"{lost[0]} would be corrected and then merged away: correct the record that is kept")


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def title(s: Snapshot) -> str:
    """The company's name, however the CRM spells the field."""
    return s.values.get("name") or s.values.get("Name", "")


def blocked(p: Pair, found: Mapping[str, Snapshot], group: Sequence[str] = ()) -> str | None:
    """Why this pair must not be merged, whatever the person said, or None. `group` are the other records merging into
    the same one."""
    if p.keep not in found or p.merge not in found:
        return "a record is no longer in the CRM"
    keep, merge = found[p.keep], found[p.merge]
    if not _same(title(keep), p.keep_name) or not _same(title(merge), p.merge_name):
        return "a company was renamed after the list was made"
    # A record already merging into the same one counts too: the pairs of a group end up as one company.
    if any(p.merge in found[i].links.get(FAMILY, ()) or i in merge.links.get(FAMILY, ()) for i in (p.keep, *group)):
        return "the two companies are linked as parent and child"
    parents = [{i for k, ids in s.links.items() if k.startswith(FAMILY + LABELLED) and "parent" in k.lower()
                for i in ids} for s in (keep, *(found[i] for i in group), merge)]  # fmt: skip
    if parents[-1] and any(p and p != parents[-1] for p in parents[:-1]):
        return "the two companies have different parent companies, and one would be lost"
    return None


def followed(s: Snapshot, now_id: Callable[[str], str]) -> Snapshot:
    """The record with each company it names or is linked to by the id that company has now, since our merges change
    some. For comparing only: the files keep what the CRM answered."""

    def now(i: str) -> str:
        return now_id(i) if len(i) == 18 else i  # a Salesforce id is one record; HubSpot numbers each kind on its own

    return Snapshot({n: now(v) for n, v in s.values.items()},
                    {k: in_order({now_id(i) if k.startswith(FAMILY) else now(i) for i in ids})
                     for k, ids in s.links.items()})  # fmt: skip


def tested(adapter: wb.Adapter, links: Callable[[Client], None]) -> Any:
    """A connection test that also reads everything a merge needs, once merging is on."""
    first = wb.test(adapter)

    def test(client: Client, secrets: Mapping[str, str], settings: Mapping[str, str]) -> str:
        said = first(client, secrets, settings)
        if wb.max_merges(settings):
            try:
                links(client)
            except wb.WritebackError as err:
                raise ig.IntegrationError(str(err)) from None
        return said

    return test


def in_order(ids: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(ids, key=_order))


def _apart(keep: Snapshot, merge: Snapshot, rules: Mapping[str, Any]) -> set[str]:
    """Fields the kept record has empty and must not get from the other: half of another address beside its own, an
    amount in another currency, a number that is the other record's own."""
    return {n for n in rules.get("numbered", ()) if n in merge.values} | {
        n for group in rules.get("together", ()) for n in group if n not in keep.values and any(
            m in keep.values and not _same(keep.values[m], merge.values.get(m, "")) for m in group)}  # fmt: skip


def expected(keep: Snapshot, merge: Snapshot, editable: Mapping[str, bool],
             rules: Mapping[str, Any]) -> tuple[Snapshot, dict[str, str]]:  # fmt: skip
    """The record a merge should leave, and the values it won't: the kept record's value wins, a field it has empty is
    filled from the other unless the CRM's `rules` keep the two apart, and everything linked to either is linked to it
    (with the kept record's labels)."""
    apart, numbered = _apart(keep, merge, rules), rules.get("numbered", ())
    replaced = {n: v for n, v in merge.values.items() if (editable.get(n) or n in numbered)
                and (n in apart or n in keep.values) and keep.values.get(n) != v}  # fmt: skip
    links = {k: in_order({*keep.links.get(k, ()), *(() if LABELLED in k else merge.links.get(k, ()))})
             for k in sorted({*keep.links, *(k for k in merge.links if LABELLED not in k)})}  # fmt: skip
    return Snapshot({**{n: v for n, v in merge.values.items() if n not in apart}, **keep.values}, links), replaced


def _order(rid: str) -> tuple[int, str]:
    return len(rid), rid


def plan(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, pairs: Sequence[Pair],
         declined: Sequence[Pair], changes: Sequence[wb.Change], *, client: Client, runs: Path,
         now: datetime | None = None) -> Plan:  # fmt: skip
    """Save every affected record and store what would be changed. Sends nothing."""
    now = now or datetime.now(UTC)
    c = wb.connection(conn, tenant, adapter.crm)
    approver(c.settings)
    if not pairs and not changes:
        raise wb.WritebackError("no row says yes, so there is nothing to clean")
    if any(ch.value is None or not str(ch.value).strip() for ch in changes):
        raise wb.WritebackError("a cleanup never empties a field")
    merger = MERGERS[adapter.crm] if pairs else None
    limit = wb.max_merges(c.settings)
    check_pairs(pairs, declined, changes, adapter.crm, limit, adapter.valid_id)
    editable = merger.fields(client) if merger else {}
    refuses = merger.refuses(client) if merger else None
    rules = merger.rules(client) if merger else {}
    more, unread = _kinds(merger, client, pairs) if merger else ([], [])
    found: dict[str, Snapshot] = {}
    go: list[Pair] = []
    stop: list[tuple[Pair, str]] = []
    waiting, now_id = list(pairs), now_ids(conn, tenant, adapter.crm)
    while merger and refuses and waiting and len(go) < limit:
        # A blocked pair doesn't use up the limit: the next one takes its place.
        some, waiting = waiting[:limit - len(go)], waiting[limit - len(go):]
        found |= merger.snapshot(client, in_order({i for p in some for i in (p.keep, p.merge)} - set(found)),
                                 sorted(editable), more)  # fmt: skip
        family = {i: followed(s, now_id) for i, s in found.items()}
        for p in some:
            group = [x.merge for x in go if x.keep == p.keep]
            why = blocked(p, family, group) or next(
                (w for i in (p.keep, *group) if (w := refuses(found[i], found[p.merge]))), None)  # fmt: skip
            if why is None:
                go.append(p)
            else:
                stop.append((p, why))
    names = {(ch.object, ch.record_id.split(":", 1)[-1]): ch.name for ch in changes}
    made = wb.preview(conn, tenant, adapter, changes, client=client, now=now)
    if made.dropped:
        why = ", ".join(f"{k} {made.counts[k]}" for k in wb.DROPPED if made.counts[k])
        bad = "; ".join(_left_out(made, names)[:5])
        raise wb.WritebackError(f"{made.dropped} correction(s) can't be written ({why}): fix those rows and plan again"
                                + (f". {bad}" if bad else ""))  # fmt: skip
    account = wb.run(conn, tenant, made.run_id)["account"]
    folder = runs / made.run_id
    folder.mkdir(parents=True)
    records = {i: asdict(found[i]) for p in go for i in (p.keep, p.merge)}
    data = {"run_id": made.run_id, "crm": adapter.crm, "account": account, "made_at": wb.stamp(now),
            "merges": [asdict(p) for p in go], "records": records, "editable": editable if go else {},
            "corrections": [{**{k: r[k] for k in ("object", "record_id", "field", "before")},
                             "name": names[r["object"], r["record_id"]]} for r in made.rows],
            "links_read": more, "links_not_read": unread, "rules": rules,
            "decides": dict(merger.decides) if merger else {}}  # fmt: skip
    with (folder / BEFORE).open("w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        to_disk(f)
    if load(folder) != (_snapshots(records), data):  # read back from the disk, not trusted from memory
        raise wb.WritebackError("the before file could not be read back as it was saved: nothing was stored")
    saved = [("accounts", i, found[i]) for i in records]
    review_lists.save(folder / BEFORE_CSV, SAVED_HEADER,
                      [*_lines(saved), *(_line(r, r["before"], names) for r in made.rows)])  # fmt: skip
    after, replaced = _after(go, found, data, made.rows)
    review_lists.save(folder / AFTER_CSV, AFTER_HEADER, after)
    files = {n: sha256_file(folder / n) for n in (BEFORE, BEFORE_CSV, AFTER_CSV)}
    with conn:
        conn.execute("INSERT INTO crm_cleanups (tenant, run_id, crm, status, files) VALUES (?, ?, ?, 'planned', ?)",
                     (tenant, made.run_id, adapter.crm, json.dumps(files, sort_keys=True)))  # fmt: skip
        rows = [(p, "planned", None) for p in go] + [(p, "blocked", why) for p, why in stop]
        rows += [(p, "declined", None) for p in declined]
        conn.executemany("INSERT INTO crm_merges (tenant, run_id, crm, position, keep_id, merge_id, status, detail, "
                         "at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [(tenant, made.run_id, adapter.crm, n, p.keep, p.merge, status, why, wb.stamp(now))
                          for n, (p, status, why) in enumerate(rows)])  # fmt: skip
        ig.log_event(conn, tenant, c.provider.name, "cleanup planned",
                     f"{made.run_id}: {len(made.rows)} corrections, {len(go)} merges, {len(stop)} blocked")  # fmt: skip
    return Plan(made.run_id, made.rows, go, stop, replaced, dict(made.counts), _left_out(made, names),
                len(waiting))  # fmt: skip


def _kinds(merger: Merger, client: Client, pairs: Sequence[Pair]) -> tuple[list[str], list[str]]:
    """The kinds of link this key can read, tried on a company that is still there: one that is gone answers like a
    kind the key can't read, and its links would be left out of every company's file."""
    for i in dict.fromkeys(i for p in pairs for i in (p.keep, p.merge)):
        if merger.now_at(client, i) == i:
            out = merger.kinds(client, i)
            if merger.now_at(client, i) == i:
                return out
    return [], []  # every pair is blocked: there is nothing to read


def _left_out(made: wb.Preview, names: Mapping[tuple[str, str], str]) -> list[str]:
    return [f"{RECORD[obj]} {names[obj, rid]} (id {rid}), {name}: {why}" for obj, rid, name, why in made.named]


def to_disk(f: IO[Any]) -> None:
    """Past the system's own cache too, so a power cut can't take it."""
    f.flush()
    os.fsync(f.fileno())


# --- the saved files -----------------------------------------------------------------------------------------------


def _snapshots(records: Mapping[str, Mapping[str, Any]]) -> dict[str, Snapshot]:
    return {i: Snapshot(r["values"], {k: tuple(v) for k, v in r["links"].items()}) for i, r in records.items()}


def load(folder: Path) -> tuple[dict[str, Snapshot], dict[str, Any]]:
    """The records in a run's before file, and the whole file."""
    try:
        data = json.loads((folder / BEFORE).read_text(encoding="utf-8"))
        for r in data["records"].values():  # JSON has no tuples: back to the form they were saved from
            r["links"] = {k: tuple(v) for k, v in r["links"].items()}
        return _snapshots(data["records"]), data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise wb.WritebackError(f"{folder / BEFORE} is missing or can't be read") from None


def saved_files(conn: sqlite3.Connection, tenant: str, run_id: str) -> dict[str, str]:
    """The before and after files by name, with the SHA-256 each had when it was saved."""
    return dict(json.loads(_cleanup(conn, tenant, run_id)["files"]))


def check_files(conn: sqlite3.Connection, tenant: str, run_id: str, folder: Path) -> None:
    """The before and after files are still where they were saved, byte for byte, or nothing may be sent."""
    for name, digest in saved_files(conn, tenant, run_id).items():
        path = folder / name
        if not path.is_file():
            raise wb.WritebackError(f"{path} is missing, so nothing was sent: plan the cleanup again")
        if sha256_file(path) != digest:
            raise wb.WritebackError(f"{path} changed after it was saved, so nothing was sent: plan the cleanup again")


def _lines(records: Iterable[tuple[str, str, Snapshot]]) -> list[tuple[object, ...]]:
    out: list[tuple[object, ...]] = []
    for obj, rid, s in records:
        head = (RECORD[obj], rid, title(s))
        out += [(*head, "field", n, v) for n, v in sorted(s.values.items())]
        out += [(*head, "linked", kind, i) for kind, ids in sorted(s.links.items()) for i in ids]
    return out


def _line(row: Mapping[str, Any], value: str | None, names: Mapping[tuple[str, str], str]) -> tuple[object, ...]:
    head = RECORD[row["object"]], row["record_id"], names.get((row["object"], row["record_id"]), "")
    return *head, "field", row["field"], value or ""


def names_in(data: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    """Whose record each correction in a before file is for."""
    return {(r["object"], r["record_id"]): r["name"] for r in data["corrections"]}


def _after(pairs: Sequence[Pair], found: Mapping[str, Snapshot], data: Mapping[str, Any],
           fixes: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[object, ...]], int]:  # fmt: skip
    """The after file's rows: every value the change leaves, beside the value it replaces."""
    fixed = {(r["record_id"], _spelled(r["field"], data["editable"])): r for r in fixes if r["object"] == "accounts"}
    rules = data.get("rules", {})  # none in a file from before they were saved
    out: list[tuple[object, ...]] = []
    replaced = 0
    for keep in dict.fromkeys(p.keep for p in pairs):
        result = found[keep]
        for (rid, name), r in fixed.items():
            if rid == keep:
                result = Snapshot({**result.values, name: r["after"]}, result.links)
        lost: list[tuple[str, str, str]] = []
        for p in (p for p in pairs if p.keep == keep):
            result, gone = expected(result, found[p.merge], data["editable"], rules)
            lost += [(n, v, p.merge) for n, v in sorted(gone.items())]
        for n, v, merge in lost:  # once all are merged: a later one can fill what an earlier one could not
            kept = result.values.get(n, "")
            if rule := data["decides"].get(n):
                kept = _ruled(rule, f"{kept} or {v}")
            out.append(("company", keep, title(result), "field", n, kept, v, merge))
        replaced += len(lost)
        told = {line[4] for line in out if line[1] == keep}
        ids = [keep, *(p.merge for p in pairs if p.keep == keep)]
        for *who, what, col, value in _lines([("accounts", keep, result)]):
            if col in told:
                continue
            cell = value  # a rule can change even a value the two records agree on
            if what == "field" and not data["editable"].get(str(col)) and col not in rules.get("numbered", ()):
                both = dict.fromkeys(found[i].values.get(str(col), "") for i in ids)
                cell = _ruled(WORKED_OUT, " or ".join(v for v in both if v))
            elif what == "field" and (rule := data["decides"].get(str(col))):
                cell = _ruled(rule, str(value))
            out.append((*who, what, col, cell, "", ""))
    names = names_in(data)
    out += [(*_line(r, r["after"], names), r["before"] or "", r["record_id"]) for r in fixes]
    return out, replaced


def _spelled(name: str, editable: Mapping[str, bool]) -> str:
    """A field the way the CRM spells it: Salesforce takes any mix of capitals in a business's list."""
    return next((n for n in editable if n.casefold() == name.casefold()), name)


WORKED_OUT = "it sets this field itself, not a person"  # a count or a date: it keeps one or works out a new one


def _ruled(rule: str, values: str) -> str:
    return f"decided by the CRM ({rule}): {values}"


def after_rows(conn: sqlite3.Connection, tenant: str, run_id: str, folder: Path) -> list[dict[str, object]]:
    """What the after file says, by column, worked out again from the before file (which has no spreadsheet quoting)."""
    check_files(conn, tenant, run_id, folder)
    before, data = load(folder)
    rows, _ = _after([Pair(**p) for p in data["merges"]], before, data,
                     wb.rows(conn, tenant, run_id, *wb.STATUSES))  # fmt: skip
    return [dict(zip(AFTER_HEADER, r, strict=True)) for r in rows]


# --- apply ---------------------------------------------------------------------------------------------------------


def _cleanup(conn: sqlite3.Connection, tenant: str, run_id: str) -> dict[str, Any]:
    wb.run(conn, tenant, run_id)  # refuses a bad or unknown run id
    row = conn.execute("SELECT * FROM crm_cleanups WHERE tenant = ? AND run_id = ?", (tenant, run_id)).fetchone()
    if row is None:
        raise wb.WritebackError(f"run {run_id} is not a cleanup")
    return dict(row)


def merges(conn: sqlite3.Connection, tenant: str, run_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM crm_merges WHERE tenant = ? AND run_id = ? ORDER BY position",
                                          (tenant, run_id))]  # fmt: skip


def run_status(conn: sqlite3.Connection, tenant: str, run_id: str) -> str:
    return str(_cleanup(conn, tenant, run_id)["status"])


def last_declined(conn: sqlite3.Connection, tenant: str, crm: str) -> set[frozenset[str]]:
    """The pairs whose latest answer was no, in either order: next month's list starts them at no."""
    latest = {frozenset((r["keep_id"], r["merge_id"])): r["status"] for r in conn.execute(
        "SELECT keep_id, merge_id, status FROM crm_merges WHERE tenant = ? AND crm = ? ORDER BY run_id",
        (tenant, crm))}  # fmt: skip
    now_id = now_ids(conn, tenant, crm)
    return {frozenset(map(now_id, pair)) for pair, status in latest.items() if status == "declined"}


def now_ids(conn: sqlite3.Connection, tenant: str, crm: str) -> Callable[[str], str]:
    """Which record an id stands for since our merges: one can give the kept company a new id, and an answer about the
    old one still holds."""
    moved: dict[str, str] = {}
    at: dict[tuple[str, str], str] = {}  # a run writes every merge of a group under the id it was kept by at the start
    for r in conn.execute("SELECT run_id, keep_id, merge_id, result_id FROM crm_merges WHERE tenant = ? AND crm = ? "
                          "AND result_id IS NOT NULL ORDER BY run_id, position", (tenant, crm)):  # fmt: skip
        group = r["run_id"], r["keep_id"]
        moved |= dict.fromkeys((r["keep_id"], r["merge_id"], at.get(group, r["keep_id"])), r["result_id"])
        at[group] = r["result_id"]

    def now_id(i: str) -> str:
        for _ in range(len(moved)):
            i = moved.get(i, i)
        return i

    return now_id


def check_apply(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, folder: Path, *,
                now: datetime | None = None) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """The run, its corrections and its merges, if it may be applied now (before anyone is asked)."""
    check_files(conn, tenant, run_id, folder)
    r, fixes = wb.check_apply(conn, tenant, adapter, run_id, now=now, cleanup=True)
    todo = [m for m in merges(conn, tenant, run_id) if m["status"] == "planned"]
    if not fixes and not todo:
        raise wb.WritebackError(f"run {run_id} has nothing to change")
    return r, fixes, todo


def _set(conn: sqlite3.Connection, m: dict[str, Any], status: str, detail: str | None = None,
         result: str | None = None) -> None:  # fmt: skip
    m |= {"status": status, "detail": detail, "result_id": result or m["result_id"]}
    with conn:
        conn.execute("UPDATE crm_merges SET status = ?, detail = ?, result_id = ?, at = ? WHERE tenant = ? AND "
                     "run_id = ? AND keep_id = ? AND merge_id = ?",
                     (status, detail, m["result_id"], wb.stamp(datetime.now(UTC)), m["tenant"], m["run_id"],
                      m["keep_id"], m["merge_id"]))  # fmt: skip


def _finish(conn: sqlite3.Connection, tenant: str, run_id: str, status: str) -> None:
    with conn:
        conn.execute("UPDATE crm_cleanups SET status = ?, finished_at = ? WHERE tenant = ? AND run_id = ?",
                     (status, wb.stamp(datetime.now(UTC)), tenant, run_id))  # fmt: skip


def changed(was: Snapshot, now: Snapshot, editable: Mapping[str, bool], ours: Iterable[str] = ()) -> bool:
    """Whether a person changed a record: a field they can edit, or anything linked to it, except that a new note, call
    or email doesn't count. `ours` are the fields this run has just corrected."""
    names = {n for n in {*was.values, *now.values} if editable.get(n)} - set(ours)
    return any(was.values.get(n) != now.values.get(n) for n in names) or any(
        set(was.links.get(k, ())) - set(now.links.get(k, ()))
        or (k.split(LABELLED)[0] not in ACTIVITY and set(now.links.get(k, ())) - set(was.links.get(k, ())))
        for k in {*was.links, *now.links})


def missing(sources: Sequence[Snapshot], result: Snapshot | None, editable: Mapping[str, bool],
            decides: Mapping[str, str], own: Iterable[str], *, rules: Mapping[str, Any] | None = None,
            strict: bool = True) -> str | None:  # fmt: skip
    """What the merged record should hold and doesn't, as counts, or None. `sources` are the kept record, then each one
    merged into it. `strict` also counts a value that isn't the one the after file promised, unless the CRM has its own
    rule for the field; it is off for a later check, when a person may have edited it since."""
    if result is None:
        return "the merged record was not found"
    want = sources[0]
    for s in sources[1:]:
        want, _ = expected(want, s, editable, rules or {})
    links = sum(len(set(ids) - set(result.links.get(k, ())) - set(own))
                for k, ids in want.links.items() if LABELLED not in k)  # fmt: skip
    lost = sum(1 for n, v in want.values.items() if editable.get(n) and (
        n not in result.values or (strict and n not in decides and result.values[n] != v)))  # fmt: skip
    return f"{lost} field(s) and {links} link(s) are not as expected on the merged record" if lost or links else None


def apply(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, *, client: Client, once: Client,
          folder: Path, who: str, sleep: Callable[[float], None] = time.sleep) -> Outcome:  # fmt: skip
    """Carry out a stored plan. `client` and `once` carry the person's yes; `once` never retries, because a merge
    whose answer was lost must not be sent again."""
    _, _, todo = check_apply(conn, tenant, adapter, run_id, folder)
    before, data = load(folder)
    with conn:
        conn.execute("UPDATE crm_cleanups SET status = 'applying' WHERE tenant = ? AND run_id = ?", (tenant, run_id))
    try:
        refuses = _same_sight(MERGERS[adapter.crm], client, data) if todo else None
        fixed = wb.apply(conn, tenant, adapter, run_id, client=client, who=who, cleanup=True)
    except (CallFailed, wb.WritebackError) as err:  # refused by its first reads, before any correction was sent
        _finish(conn, tenant, run_id, "stopped")
        why = f"the CRM could not be read ({wb.error_code(err)})" if isinstance(err, CallFailed) else str(err)
        return Outcome(run_id, "stopped", {}, reason=why)
    done = Outcome(run_id, "applied", fixed.counts)
    if fixed.status != "applied" or fixed.counts.get("failed") or fixed.counts.get("sending"):
        done.reason = fixed.reason or "a correction was not written"
    elif refuses:
        done.reason = _merge_all(conn, tenant, adapter, todo, before, data, client, once, folder, refuses, sleep)
    if done.reason:
        done.status = "stopped"
    done.merges = Counter(m["status"] for m in merges(conn, tenant, run_id))
    _finish(conn, tenant, run_id, done.status)
    with conn:
        ig.log_event(conn, tenant, wb.provider_name(adapter.crm), f"cleanup {done.status}",
                     f"{run_id}: {fixed.counts.get('written', 0)} corrected, "
                     f"{done.merges['merged']} merged")  # fmt: skip
    return done


def _same_sight(merger: Merger, client: Client, data: Mapping[str, Any]) -> Callable[[Snapshot, Snapshot], str | None]:
    """The CRM's reasons to refuse a pair, once we know that we still see what the files were made with: a field or a
    kind of link that came into sight since is in no file, and a merge could drop it."""
    seen = merger.fields(client), merger.rules(client), _kinds(merger, client, [Pair(**p) for p in data["merges"]])
    if seen != (data["editable"], data.get("rules", {}), (data["links_read"], data["links_not_read"])):
        raise wb.WritebackError("what this connection may see or edit in the CRM changed after the before file was "
                                "saved, so nothing was sent: plan the cleanup again")  # fmt: skip
    return merger.refuses(client)


def _merge_all(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, todo: Sequence[dict[str, Any]],
               state: dict[str, Snapshot], data: Mapping[str, Any], client: Client, once: Client, folder: Path,
               refuses: Callable[[Snapshot, Snapshot], str | None], sleep: Callable[[float], None]) -> str:  # fmt: skip
    """Merge each pair in turn. Returns why it stopped, or "" when it reached the end."""
    merger, editable, at = MERGERS[adapter.crm], data["editable"], dict[str, str]()
    ours: dict[str, set[str]] = {}
    for x in wb.rows(conn, tenant, todo[0]["run_id"], "written"):
        ours.setdefault(x["record_id"], set()).add(_spelled(x["field"], editable))
    for m in todo:
        if not ig.get(conn, tenant, wb.provider_name(adapter.crm)).enabled:  # the kill switch
            return "write-back was turned off during the run"
        keep, gone = at.get(m["keep_id"], m["keep_id"]), m["merge_id"]
        try:
            found = merger.snapshot(client, [keep, gone], sorted(editable), data["links_read"])
        except (CallFailed, wb.WritebackError) as err:
            return f"a record could not be read before its merge ({_why(err)}): it was not merged"
        now_id = now_ids(conn, tenant, adapter.crm)
        if any(i not in found or changed(followed(state[i], now_id), followed(found[i], now_id), editable,
                                         ours.get(i, ())) for i in (keep, gone)):  # fmt: skip
            _set(conn, m, "skipped_changed", "a record changed after the before file was saved")
            continue
        if why := refuses(found[keep], found[gone]):  # a value no person can edit can still have come since
            _set(conn, m, "skipped_changed", why)
            continue
        with (folder / LAST_LOOK).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"keep": keep, "merge": gone, "records": {i: asdict(found[i]) for i in (keep, gone)}})
                    + "\n")  # fmt: skip
            to_disk(f)
        _set(conn, m, "sending")
        try:
            result = merger.merge(once, keep, gone, _only_in(found[gone], found[keep], editable, data))
        except guard.GuardRefused as err:
            _set(conn, m, "failed", err.result.rule_id)
            return "not approved by a person"
        except CallFailed as err:
            if err.status == 429:  # turned away before it was looked at
                _set(conn, m, "planned")
                return "the CRM is taking no more calls for now, so the rest was not merged: plan it again later"
            if err.status in (0, 408) or err.status >= 500:
                return f"the CRM did not answer a merge ({wb.error_code(err)}): whether it landed is unknown"
            _set(conn, m, "failed", wb.error_code(err))
            return f"the CRM refused a merge ({wb.error_code(err)})"
        except wb.Unknown:
            return "the CRM's answer to a merge was unreadable: whether it landed is unknown"
        _set(conn, m, "merged_check", NOT_READ, result)  # "merged" only once it is read back whole
        why, now = _verify(merger, client, [found[keep], found[gone]], result, data, now_ids(conn, tenant, adapter.crm),
                           sleep)  # fmt: skip
        if now is None or why is not None:
            _set(conn, m, "merged_check", why)
            return f"two companies were merged, but {why}"
        _set(conn, m, "merged")
        at[m["keep_id"]], state[result] = result, now
    return ""


def _only_in(s: Snapshot, other: Snapshot, editable: Mapping[str, bool], data: Mapping[str, Any]) -> dict[str, str]:
    apart = _apart(other, s, data.get("rules", {}))
    return {n: v for n, v in s.values.items() if editable.get(n) and n not in other.values and n not in apart}


def _why(err: CallFailed | wb.WritebackError) -> str:
    return wb.error_code(err) if isinstance(err, CallFailed) else str(err)


def _verify(merger: Merger, client: Client, sources: Sequence[Snapshot], result: str, data: Mapping[str, Any],
            now_id: Callable[[str], str], sleep: Callable[[float], None], *,
            strict: bool = True) -> tuple[str | None, Snapshot | None]:  # fmt: skip
    """Read a merged record back until it holds what both records held, or the waits run out."""
    why: str | None = None
    now: Snapshot | None = None
    for wait in (0.0, *WAITS):
        if wait:
            sleep(wait)
        try:
            now = merger.snapshot(client, [result], sorted(data["editable"]), data["links_read"]).get(result)
        except (CallFailed, wb.WritebackError) as err:
            why = f"the result could not be read ({_why(err)})"
            continue
        why = missing([followed(s, now_id) for s in sources], now and followed(now, now_id), data["editable"],
                      data["decides"], [now_id(result)], rules=data.get("rules"), strict=strict)  # fmt: skip
        if why is None:
            break
    return why, now


# --- afterwards ----------------------------------------------------------------------------------------------------


def check(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, *, client: Client,
          folder: Path, sleep: Callable[[float], None] = time.sleep,
          now: datetime | None = None) -> Outcome:  # fmt: skip
    """Settle the changes a run left unsettled by reading the CRM. Sends nothing."""
    now = now or datetime.now(UTC)
    c = _cleanup(conn, tenant, run_id)
    if c["status"] == "planned":
        raise wb.WritebackError(f"run {run_id} was not applied, so there is nothing to check")
    if adapter.account(client, wb.connection(conn, tenant, adapter.crm, undo=True).settings) != wb.run(
            conn, tenant, run_id)["account"]:  # fmt: skip
        raise wb.WritebackError(f"run {run_id} changed another {adapter.crm} account than this connection reaches")
    _, data = load(folder)
    looks, all_of = _last_looks(folder), merges(conn, tenant, run_id)
    for m in all_of:
        if m["status"] == "sending":
            result, kept = (MERGERS[adapter.crm].now_at(client, m[k]) for k in ("merge_id", "keep_id"))
            if result is None:
                continue  # gone altogether: nobody can say, so it stays unknown
            if result == m["merge_id"] or result != kept:  # still apart, whatever anyone else merged since
                if wb.settled(m["at"], now):  # before that it may still be on its way
                    _set(conn, m, "failed", "never landed" if result == m["merge_id"] else
                         f"never landed: someone else merged the company into {result}")  # fmt: skip
            else:
                _set(conn, m, "merged_check", NOT_READ, result)
        if m["status"] == "merged_check":
            why: str | None = f"{LAST_LOOK} can't be read, so compare the two by hand"
            if m["merge_id"] in looks:
                why, _ = _verify(MERGERS[adapter.crm], client, looks[m["merge_id"]], m["result_id"], data,
                                 now_ids(conn, tenant, adapter.crm), sleep, strict=False)  # fmt: skip
            _set(conn, m, "merged" if why is None else "merged_check", why)
    wb.settle(conn, tenant, adapter, run_id, client=client, now=now)
    fixes = Counter(r["status"] for r in wb.rows(conn, tenant, run_id, *wb.STATUSES))
    out = Outcome(run_id, c["status"], fixes, Counter(m["status"] for m in all_of))
    if c["status"] == "applying":  # its process died part way
        out.status = "stopped"
        _finish(conn, tenant, run_id, "stopped")
    return out


def _last_looks(folder: Path) -> dict[str, list[Snapshot]]:
    """Both records as they were read just before each merge was sent, by the id merged away. That is what the merged
    record is held to: after an earlier merge the kept record holds more than the before file shows."""
    out: dict[str, list[Snapshot]] = {}
    path = folder / LAST_LOOK
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else ():
        try:
            x = json.loads(line)
            out[x["merge"]] = [Snapshot(**x["records"][i]) for i in (x["keep"], x["merge"])]
        except (ValueError, KeyError, TypeError):  # cut off by a crash, before its merge was sent
            continue
    return out


def save_result(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, *, client: Client,
                folder: Path) -> None:  # fmt: skip
    """`result.csv`: what happened to each approved change. `after-live.csv`: the changed records as the CRM holds
    them now. The first is written from the journal alone, so it is saved even when the CRM can't be read."""
    fixes, pairs = wb.rows(conn, tenant, run_id, *wb.STATUSES), merges(conn, tenant, run_id)
    before, data = load(folder)
    names = names_in(data)
    review_lists.save(folder / RESULT_CSV, RESULT_HEADER, [
        *(("correct", r["record_id"], names[r["object"], r["record_id"]], r["field"], r["before"] or "",
           r["after"] or "", "", "", OUTCOMES[r["status"]], r["detail"] or "") for r in fixes),
        *(("merge", m["keep_id"], _both(before, m), "", "", "", m["merge_id"], m["result_id"] or "",
           OUTCOMES[m["status"]], m["detail"] or "") for m in pairs)])  # fmt: skip
    rows: list[tuple[object, ...]] = []
    if results := list(dict.fromkeys(m["result_id"] for m in pairs if m["result_id"])):
        found = MERGERS[adapter.crm].snapshot(client, results, sorted(data["editable"]), data["links_read"])
        rows += _lines(("accounts", i, found[i]) for i in results if i in found)
    for obj in wb.OBJECTS:
        mine = [r for r in fixes if r["object"] == obj and r["status"] in ("written", "sending")]
        for i in range(0, len(mine), adapter.batch):
            some = mine[i:i + adapter.batch]
            now = adapter.read(client, obj, sorted({r["record_id"] for r in some}), sorted({r["field"] for r in some}))
            rows += [_line(r, wb.shown(now[r["record_id"]].get(r["field"])), names)
                     for r in some if r["record_id"] in now]  # fmt: skip
    review_lists.save(folder / LIVE_CSV, SAVED_HEADER, rows)


def _both(before: Mapping[str, Snapshot], m: Mapping[str, Any]) -> str:
    sides = [title(before[i]) for i in (m["merge_id"], m["keep_id"]) if i in before]
    return " into ".join(sides)


# How each journal status reads to the person who approved it.
OUTCOMES = {
    "planned": "not reached", "sending": "unknown", "written": "changed", "failed": "failed",
    "skipped_changed": "skipped, changed since approval", "undone": "put back", "declined": "not approved",
    "blocked": "not tried", "merged": "merged", "merged_check": "merged, needs a look",
}  # fmt: skip
