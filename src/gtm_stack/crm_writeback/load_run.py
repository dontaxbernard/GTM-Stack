"""Load CSV files into the CRM: the plan, the last question, the sending and the check (docs/designs/19-csv-to-crm.md).

    with desk.opened("acme", "hubspot", db=..., out=..., area=load_run.AREA) as d:
        p = load_run.plan(d, [Path("leads.csv")])     # saves what is there and what would be; the CRM is only read
        c = load_run.confirmation(d, p.run_id)        # what the approver must read, and what they must type
        load_run.apply(d, p.run_id, name=..., phrase=..., digest=c.digest, user=...)

Companies go first, then people, then deals, so each is linked to its company; the empty fields are filled last. Each
batch is journaled before it is sent, and one whose answer is lost is never sent again: the run stops, and `check` looks
for its records. To go on after a stop, plan the same files again: what was added is found and left as it is.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.crm import csv_files, csv_send
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm_writeback import cleanup, csv_clean, desk, load
from gtm_stack.crm_writeback.load import NEW, Item
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.data.lifecycle import sha256_file
from gtm_stack.quality import review_lists

AREA = "load"  # its folder, beside the cleanup's
CHECK_CSV = "check.csv"  # the rows a person has to answer; kept from one plan to the next
CHECK_HEADER = ("decision", "record", "row", "name", "file_says", "crm_id", "crm_name", "crm_says", "why",
                "code")  # fmt: skip
PLAN = "plan.json"
BEFORE_CSV, AFTER_CSV, ADD_CSV = "before.csv", "after.csv", "to-add.csv"
DIFFERENT_CSV, ROWS_CSV = "differences.csv", "rows.csv"
RESULT_CSV, ADDED_CSV = "result.csv", "added.csv"
BEFORE_HEADER = ("record", "record_id", "name", "field", "value")
AFTER_HEADER = ("record", "record_id", "name", "field", "value_before", "value_after")
DIFFERENT_HEADER = ("record", "record_id", "name", "row", "field", "crm_has", "file_says", "why_not_loaded")
ROWS_HEADER = ("row", "record", "name", "answer", "why", "record_id", "not_loaded")
RESULT_HEADER = ("row", "record", "name", "outcome", "why", "record_id")
READ_BACK = "read back"
ID = "#"  # before each id in check.csv: a spreadsheet would save 201234567890 as 2.01235E+11
KINDS = {v: k for k, v in cleanup.RECORD.items()}
FIELDS_A_READ = 100  # a field's name can be 80 letters long, and Salesforce takes them in the address
# shortcut: batches between two looks at the whole CRM for records somebody else added meanwhile, and never more often
# than reading it takes calls, so looking costs no more than sending. Search for each batch's own names and addresses
# instead if a business has people typing in the same leads while a file loads.
LOOK_EVERY = 20
BUSY_WAITS = (10.0, 30.0, 60.0)  # seconds, when the CRM says it is taking no more calls
STATUSES = ("planned", "sending", "added", "checked", "added_check", "failed", "blocked", "skipped_changed")
OUTCOMES = {
    "planned": "not reached", "sending": "unknown", "added": "added", "checked": "added",
    "added_check": "added, needs a look", "failed": "not added: refused, or it never arrived", "blocked": "not tried",
    "skipped_changed": "not added: it is in your CRM by now",
}  # fmt: skip
Key = tuple[str, str]
Mark = tuple[str, str, str, str | None, str | None]  # kind, item, status, record id, detail


@dataclass(frozen=True)
class Options:
    """What the person ticked beside the files."""

    replace: tuple[str, ...] = ()  # columns whose value in the CRM the file may replace, such as accounts.industry
    details: bool = False  # fill empty contact details of people the CRM has
    dates: str | None = None  # mdy or dmy, when a file's dates could be either
    currency: str = ""  # what the CRM counts in, when it has no field for it
    mapping: Path | None = None


@dataclass
class Plan:
    run_id: str
    answers: Mapping[Key, int]  # (kind, answer) -> rows
    changes: int
    differences: int  # values that differ and stay
    quiet: int  # rows that ask to be left alone and are not loaded
    unknown: list[str]  # headers nothing is loaded from


@dataclass(frozen=True)
class Confirmation(desk.Confirmation):
    """`corrections` are the changed fields, `adds` how many new records of each kind there are, and `some` a line for
    each."""

    adds: Mapping[str, int] = field(default_factory=dict)
    some: Sequence[str] = ()

    def check_name(self, typed: str) -> None:
        if " ".join(typed.split()).casefold() != self.approver.casefold():
            raise wb.WritebackError("that is not the approver this business named; nothing changed")


@dataclass
class Outcome:
    run_id: str
    status: str
    adds: Mapping[str, int]
    fixes: Mapping[str, int] = field(default_factory=dict)
    reason: str = ""


def _loader(d: desk.Desk) -> load.Loader:
    return load.LOADERS[d.crm]


@contextmanager
def _said_plainly() -> Iterator[None]:
    """Whatever stops the reading of a file or of the CRM, as a refusal that is safe to show."""
    try:
        yield
    except (crm.ImportFailed, fieldmap.MappingError) as err:
        raise wb.WritebackError(str(err)) from None


# --- the plan ------------------------------------------------------------------------------------------------------


def columns() -> list[str]:
    """What may be ticked in `Options.replace`: nothing that says who a person is or how to reach them."""
    return [f"{obj}.{c.name}" for obj, some in load.COLUMNS.items() for c in some if not c.detail]


def plan(d: desk.Desk, paths: Sequence[Path], options: Options = Options(), *,
         now: datetime | None = None) -> Plan:  # fmt: skip
    """Work out what each row is, and save what would change. Sends nothing."""
    now = now or datetime.now(UTC)
    c = wb.connection(d.conn, d.tenant, d.crm)
    cleanup.approver(c.settings)
    limit = wb.max_adds(c.settings)
    if not limit:
        raise wb.WritebackError("loading files is off for this business: set max_adds to how many records one load may "
                                "add or change")  # fmt: skip
    if wrong := sorted(set(options.replace) - set(columns())):
        raise wb.WritebackError(f"{wrong[0]} is not a column that can be replaced: {', '.join(columns())}")
    account = d.adapter.account(d.client, c.settings)
    _settled(d.conn, d.tenant, d.crm, account)
    with _said_plainly():
        mapping = fieldmap.load(options.mapping, "csv")
        csv.field_size_limit(csv_files.MAX_CELL)
        files = [csv_files.read(p, mapping) for p in csv_files.find(paths)]
        load.dates(files, options.dates)
        book, rows, _ = csv_files.link(files, Counter())
        kinds = [obj for obj, has in (("accounts", "companies"), ("contacts", "contacts"), ("opportunities", "deals"))
                 if any(has in f.has for f in files)]  # fmt: skip
        world = load.read_world(_loader(d), d.client, kinds)
    lines = _answers(d.folder / CHECK_CSV)
    stopped, erased = lifecycle.asked_to_stop(d.conn, d.tenant)
    sorter = load.Sorter(world, book, rows, mapping.stages, _picks(lines), options.currency,
                         _added(d.conn, d.tenant, d.crm), stopped, erased | briefs.erased(d.out))  # fmt: skip
    items = sorter.run()
    diffs = load.differences(world, items, options.replace, options.details)
    changes = [x for x in diffs if x.written]
    adds = [x for x in items if x.answer == "add"]
    touched = {(x.item.object, x.item.id): x.item.name for x in changes}
    if len(adds) + len(touched) > limit:
        raise wb.WritebackError(f"{len(adds)} record(s) to add and {len(touched)} to change are over this business's "
                                f"limit of {limit} (setting max_adds): nothing was stored")  # fmt: skip
    _save_checks(d.folder / CHECK_CSV, items, lines, sorter.used)
    said = _said(d.folder)
    p = wb.Preview(wb.new_run_id(now), d.crm, "write", [])
    p.rows = [{"object": x.item.object, "record_id": x.item.id, "field": x.field, "after": x.after,
               "before": wb.canonical(x.before, world.schema[x.item.object][x.field])} for x in changes]  # fmt: skip
    p.counts["planned"] = len(p.rows)
    folder = d.run_folder(p.run_id)
    folder.mkdir(parents=True)
    data = {"run_id": p.run_id, "crm": d.crm, "said": said, "account": account, "made_at": wb.stamp(now),
            "adds": [asdict(x) | {"noes": sorted(x.noes)} for x in adds],
            "names": [[obj, rid, name] for (obj, rid), name in touched.items()],
            "rows": [*([row, x.object, x.name, x.answer, x.why, x.id, "; ".join(x.notes), x.key]
                       for x in items for row in (x.rows if x.object == "accounts" else x.rows[:1])),
                     *([f"{f.stem}-row-{n}", "", "", "skip", "not a record: a footer, or more cells than the header",
                        "", "", ""] for f in files for n in f.skipped)]}  # fmt: skip
    saved = _save(d, folder, data, world, diffs, adds, touched)

    def also() -> None:
        d.conn.execute("INSERT INTO crm_loads (tenant, run_id, crm, status, files) VALUES (?, ?, ?, 'planned', ?)",
                       (d.tenant, p.run_id, d.crm, json.dumps(saved, sort_keys=True)))  # fmt: skip
        d.conn.executemany("INSERT INTO crm_adds (tenant, run_id, crm, object, position, item, marks, status, at) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, 'planned', ?)",
                           [(d.tenant, p.run_id, d.crm, x.object, n, x.key, " ".join(x.marks), wb.stamp(now))
                            for n, x in enumerate(adds)])  # fmt: skip

    wb._store(d.conn, d.tenant, c, p, account, now, None, also)
    return Plan(p.run_id, Counter((x.object, x.answer) for x in items), len(changes), len(diffs) - len(changes),
                sum(bool(x.noes) and x.answer in ("check", "skip") for x in items),
                _unread(files))  # fmt: skip


def _unread(files: Sequence[csv_files.File]) -> list[str]:
    """The headers nothing is loaded from, so nobody thinks their notes are in the CRM."""
    loaded = {h for some in load.COLUMNS.values() for c in some for h in c.headers}
    loaded |= {*csv_clean.DEAL_NAMES, *csv_send.NAMES, "pipeline", "dealpipeline"}
    fields = {*load.FROM_BOOK.values(), "email", "role", "amount", "stage", "currency", "closed_at", "company_id",
              *load.NOES}  # fmt: skip
    out = []
    for f in files:
        used = {i for name in fields for i in f.columns.get(name, ())}
        out += [f"{f.name}: {h.strip()}" for i, h in enumerate(f.header)
                if h.strip() and i not in used and csv_files.squash(h) not in loaded]  # fmt: skip
    return out


def _save(d: desk.Desk, folder: Path, data: Mapping[str, Any], world: load.World, diffs: Sequence[load.Diff],
          adds: Sequence[Item], touched: Mapping[Key, str]) -> dict[str, str]:  # fmt: skip
    """Write every file, read each back from the disk, and return their digests."""
    changes = [x for x in diffs if x.written]
    before: list[tuple[object, ...]] = []
    for obj in wb.OBJECTS:
        rids = [i for o, i in touched if o == obj]
        names = sorted(_loader(d).fields(d.client, obj)) if rids else []
        values: dict[str, dict[str, Any]] = defaultdict(dict)
        for i in range(0, len(names), FIELDS_A_READ):
            for rid, some in _whole(d, obj, rids, names[i:i + FIELDS_A_READ]).items():
                values[rid] |= some
        before += [(cleanup.RECORD[obj], rid, touched[obj, rid], n, v) for rid in rids
                   for n, raw in sorted(values[rid].items()) if (v := wb.shown(raw)) is not None]  # fmt: skip
    before = [(*row[:4], load.whole(str(row[4]))) for row in before]
    wide = sorted({n for x in adds for n in x.values})
    tables: dict[str, tuple[Sequence[str], Sequence[Sequence[object]]]] = {
        BEFORE_CSV: (BEFORE_HEADER, before),
        AFTER_CSV: (AFTER_HEADER, [(cleanup.RECORD[x.item.object], x.item.id, x.item.name, x.field, x.before, x.after)
                                   for x in changes]),
        ADD_CSV: (("record", "row", "name", "company", *wide),
                  [(cleanup.RECORD[x.object], x.key, x.name, x.employer or world.known.named(x.company),
                    *(x.values.get(n, "") for n in wide)) for x in adds]),
        DIFFERENT_CSV: (DIFFERENT_HEADER, [(cleanup.RECORD[x.item.object], x.item.id, x.item.name, x.item.key, x.column,
                                            x.before, x.after, x.why) for x in diffs if not x.written]),
        ROWS_CSV: (ROWS_HEADER, [(row, cleanup.RECORD.get(obj, ""), name, answer, why,
                                  "" if rid.startswith(NEW) else rid, notes)
                                 for row, obj, name, answer, why, rid, notes, _ in data["rows"]])}  # fmt: skip
    for name, (header, rows) in tables.items():
        review_lists.save(folder / name, header, rows)
        if _read(folder / name) != [[_clean(str(v)) for v in row] for row in (header, *rows)]:
            raise wb.WritebackError(f"{name} could not be read back as it was saved: nothing was stored")
    with (folder / PLAN).open("w", encoding="utf-8") as f:
        f.write(json.dumps(data, sort_keys=True) + "\n")
        cleanup.to_disk(f)
    if _load(folder) != json.loads(json.dumps(data)):
        raise wb.WritebackError(f"{PLAN} could not be read back as it was saved: nothing was stored")
    return {n: sha256_file(folder / n) for n in (*tables, PLAN)}


def _whole(d: desk.Desk, obj: str, rids: Sequence[str], names: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The fields of some records. A few long notes can make an answer too big to take: then half of them at a time."""
    out: dict[str, dict[str, Any]] = {}
    waiting = [rids[i:i + d.adapter.batch] for i in range(0, len(rids), d.adapter.batch)]
    while waiting:
        some = waiting.pop()
        try:
            out |= d.adapter.read(d.client, obj, some, names)
        except ValueError:
            if len(some) == 1:
                raise wb.WritebackError(f"{cleanup.RECORD[obj]} {some[0]} holds more than can be saved first, so "
                                        "nothing was stored") from None  # fmt: skip
            waiting += [some[:len(some) // 2], some[len(some) // 2:]]
    return out


def _clean(cell: str) -> str:
    """A cell as it was before `review_lists.save` made it safe for a spreadsheet, however its lines end."""
    if cell[:1] == "'" and cell[1:].lstrip()[:1] in ("=", "+", "-", "@"):
        cell = cell[1:]
    return cell.replace("\r\n", "\n").replace("\r", "\n")


def _read(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [[_clean(cell) for cell in row] for row in csv.reader(f)]


def _load(folder: Path) -> dict[str, Any]:
    try:
        return dict(json.loads((folder / PLAN).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        raise wb.WritebackError(f"{folder / PLAN} is missing or can't be read: plan the load again") from None


# --- the rows a person answers -------------------------------------------------------------------------------------


def _answers(path: Path) -> list[dict[str, str]]:
    if not path.is_file():
        return []
    try:
        header, *rows = _read(path) or [[]]
    except (OSError, ValueError, csv.Error):
        raise wb.WritebackError(f"{path} can't be read: save it as CSV UTF-8") from None
    if not set(CHECK_HEADER) <= set(header):
        raise wb.WritebackError(f"{path} lost some of its columns ({', '.join(CHECK_HEADER)}): delete it and plan the "
                                "load again")  # fmt: skip
    lines = [dict(zip(header, row, strict=False)) for row in rows if any(x.strip() for x in row)]
    return [x | {"crm_id": x.get("crm_id", "").removeprefix(ID)} for x in lines]


def _key(line: Mapping[str, str]) -> tuple[str, str, str]:
    return KINDS.get(line.get("record", ""), ""), line.get("row", ""), line.get("code", "")


def _picks(lines: Iterable[Mapping[str, str]]) -> dict[tuple[str, str, str], load.Pick]:
    out: dict[tuple[str, str, str], load.Pick] = {}
    lines, shown = list(lines), defaultdict[tuple[str, str, str], set[str]](set)
    for line in lines:
        shown[_key(line)].add(line.get("crm_id", ""))
    for line in lines:
        said = line.get("decision", "").strip().lower()
        if not said:
            continue
        if said not in ("same", "new"):
            raise wb.WritebackError(f"{CHECK_CSV}: {line.get('row')}: the decision is same, new or nothing")
        pick = load.Pick(said, line.get("crm_id", "") if said == "same" else "", frozenset(shown[_key(line)]))
        if out.setdefault(_key(line), pick) != pick:
            raise wb.WritebackError(f"{CHECK_CSV}: {line.get('row')} has two different answers: keep one")
    return out


def _save_checks(path: Path, items: Iterable[Item], old: Iterable[Mapping[str, str]],
                 used: set[tuple[str, str, str]]) -> None:  # fmt: skip
    """The rows still to answer, and below them the answers this plan went by, so the next one does too."""
    items = list(items)
    codes = {(x.object, NEW + x.key): f"{NEW}{x.key} {load.code(x)}" for x in items if x.marks}
    rows = [("", cleanup.RECORD[x.object], x.key, x.name, x.about, codes.get((x.object, rid), rid), name, about, x.why,
             load.code(x)) for x in items if x.answer == "check" for rid, name, about in x.near[:load.NEAR]]
    kept = [tuple(line.get(h, "") for h in CHECK_HEADER) for line in old if _key(line) in used]
    _write_checks(path, [*rows, *kept])


def _write_checks(path: Path, rows: Sequence[tuple[str, ...]]) -> None:
    # Written beside the old one and swapped in whole: it may hold an hour of answers.
    draft = path.with_name(f"{path.name}.new")
    at = CHECK_HEADER.index("crm_id")
    review_lists.save(draft, CHECK_HEADER, [(*row[:at], ID + row[at], *row[at + 1:]) for row in rows])
    draft.replace(path)


def _said(folder: Path) -> list[list[str]]:
    """Every answer in the list as it is now."""
    return sorted([*key, x.decision, x.id] for key, x in _picks(_answers(folder / CHECK_CSV)).items())


@dataclass
class Question:
    """A row of the file that may be a record the CRM has."""

    record: str
    row: str
    name: str
    says: str
    why: str
    near: list[tuple[str, str, str]]  # id, name, what the CRM says
    code: str
    said: str = ""
    crm_id: str = ""  # the record it was said to be

    @property
    def id(self) -> str:
        return _id(self.record, self.row, self.code)


def _id(*which: str) -> str:
    return hashlib.sha256("\0".join(which).encode()).hexdigest()[:16]


def questions(folder: Path) -> list[Question]:
    """The list as questions, one for each row of the file."""
    out: dict[tuple[str, str, str], Question] = {}
    lines = _answers(folder / CHECK_CSV)
    picks = _picks(lines)
    for x in lines:
        q = out.setdefault(_key(x), Question(x["record"], x["row"], x["name"], x["file_says"], x["why"], [],
                                             x["code"]))  # fmt: skip
        q.near.append((x["crm_id"], x["crm_name"], x["crm_says"]))
        if pick := picks.get(_key(x)):
            q.said, q.crm_id = pick.decision, pick.id
    return list(out.values())


def answer(folder: Path, which: str, said: str, crm_id: str = "") -> None:
    """Save one answer to the list: `same` as the record `crm_id`, `new`, or nothing. `which`: the question's id."""
    lines = _answers(folder / CHECK_CSV)
    mine = [x for x in lines if _id(x["record"], x["row"], x["code"]) == which]
    if said not in ("same", "new", "") or not mine or (said == "same" and crm_id not in [x["crm_id"] for x in mine]):
        raise wb.WritebackError("this question changed since you opened the page")
    for x in mine:
        x["decision"] = ""
    if said:
        next(x for x in mine if said == "new" or x["crm_id"] == crm_id)["decision"] = said
    _write_checks(folder / CHECK_CSV, [tuple(x.get(h, "") for h in CHECK_HEADER) for x in lines])


# --- the journal ---------------------------------------------------------------------------------------------------


def _run(conn: sqlite3.Connection, tenant: str, run_id: str) -> dict[str, Any]:
    wb.run(conn, tenant, run_id)
    row = conn.execute("SELECT * FROM crm_loads WHERE tenant = ? AND run_id = ?", (tenant, run_id)).fetchone()
    if row is None:
        raise wb.WritebackError(f"run {run_id} loads no file")
    return dict(row)


def adds_of(conn: sqlite3.Connection, tenant: str, run_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM crm_adds WHERE tenant = ? AND run_id = ? ORDER BY position",
                                          (tenant, run_id))]  # fmt: skip


def _added(conn: sqlite3.Connection, tenant: str, crm_name: str) -> dict[str, list[str]]:
    """Every record earlier loads added to this CRM, by the marks of its rows."""
    out: dict[str, list[str]] = defaultdict(list)
    rows = conn.execute("SELECT marks, record_id FROM crm_adds WHERE tenant = ? AND crm = ? AND status IN "
                        "('added', 'checked', 'added_check') ORDER BY rowid", (tenant, crm_name))  # fmt: skip
    for marks, rid in rows:
        for mark in dict.fromkeys(marks.split()):
            out[mark].append(str(rid))
    return out


def _settled(conn: sqlite3.Connection, tenant: str, crm_name: str, account: str) -> None:
    """Refuse while an earlier load may still have records on their way to this account: they would be added twice."""
    row = conn.execute("SELECT l.run_id FROM crm_loads l JOIN crm_write_runs r ON r.tenant = l.tenant AND r.run_id = "
                       "l.run_id WHERE l.tenant = ? AND l.crm = ? AND r.account = ? AND (l.status = 'applying' OR "
                       "l.run_id IN (SELECT run_id FROM crm_adds WHERE tenant = ? AND status = 'sending'))",
                       (tenant, crm_name, account, tenant)).fetchone()  # fmt: skip
    if row:
        raise wb.WritebackError(f"load {row[0]} was cut off, and some of its records may be in the CRM: check it first "
                                f"(--check {row[0]})")  # fmt: skip


def _set(conn: sqlite3.Connection, tenant: str, run_id: str, rows: Iterable[Mark]) -> None:
    """Journal some records at once."""
    at = wb.stamp(datetime.now(UTC))
    with conn:
        conn.executemany("UPDATE crm_adds SET status = ?, record_id = ?, detail = ?, at = ? WHERE tenant = ? AND "
                         "run_id = ? AND object = ? AND item = ?",
                         [(status, rid, why, at, tenant, run_id, obj, item)
                          for obj, item, status, rid, why in rows])  # fmt: skip


def _finish(d: desk.Desk, run_id: str, status: str) -> None:
    with d.conn:
        d.conn.execute("UPDATE crm_loads SET status = ?, finished_at = ? WHERE tenant = ? AND run_id = ?",
                       (status, wb.stamp(datetime.now(UTC)), d.tenant, run_id))  # fmt: skip


def progress(conn: sqlite3.Connection, tenant: str, run_id: str) -> tuple[str, Counter[str], Counter[str]]:
    """A load's status, and how many new records and changed fields are in each state, from the journal alone."""
    return (str(_run(conn, tenant, run_id)["status"]), Counter(a["status"] for a in adds_of(conn, tenant, run_id)),
            Counter(x["status"] for x in wb.rows(conn, tenant, run_id, *wb.STATUSES)))  # fmt: skip


def settled_of(db: Path, tenant: str, run_id: str) -> tuple[str, Mapping[str, int], Mapping[str, int]]:
    """`progress` while the run is going, as `desk.progress` tells a cleanup's."""
    conn = warehouse.connect(db)
    try:
        return progress(conn, tenant, run_id)
    finally:
        conn.close()


# --- the last question ---------------------------------------------------------------------------------------------


def confirmation(d: desk.Desk, run_id: str) -> Confirmation:
    """What the approver reads and types. Refused when the plan may not be applied now."""
    folder = d.run_folder(run_id)
    r = _run(d.conn, d.tenant, run_id)
    files = dict(json.loads(r["files"]))
    for name, digest in files.items():
        if not (folder / name).is_file() or sha256_file(folder / name) != digest:
            raise wb.WritebackError(f"{folder / name} is missing or changed after it was saved, so nothing was sent: "
                                    "plan the load again")  # fmt: skip
    run, changes = wb.check_apply(d.conn, d.tenant, d.adapter, run_id, load=True)
    if r["status"] != "planned":
        raise wb.WritebackError(f"load {run_id} is {r['status']}: a plan is applied once; make a new one")
    _settled(d.conn, d.tenant, d.crm, run["account"])
    data = _load(folder)
    if _said(d.folder) != data["said"]:
        raise wb.WritebackError(f"an answer in {CHECK_CSV} changed after this plan was made: plan the load again")
    if not changes and not data["adds"]:
        raise wb.WritebackError(f"run {run_id} has nothing to add or change")
    who = cleanup.approver(d.connection.settings)
    names = {(obj, rid): name for obj, rid, name in data["names"]}
    changes = [{**x, "name": names[x["object"], x["record_id"]]} for x in changes]
    adds = Counter(str(x["object"]) for x in data["adds"])
    some = [f"add {cleanup.RECORD[x['object']]} {x['name']!r}{' at ' * bool(x['employer'])}{x['employer']} "
            f"({x['key']})" for x in data["adds"]]  # fmt: skip
    warning = ["You are about to change your live CRM."]
    if adds:
        kinds = desk.listed([f"{n} new {(cleanup.RECORD if n == 1 else cleanup.PLURAL)[o]}" for o in wb.OBJECTS
                              if (n := adds[o])])
        warning += [f"{kinds} will be added. Nothing is deleted or merged.",
                    "There is no button to take them out again: we never delete a record. If you want them gone, "
                    f"{ADDED_CSV} lists each one, so you can delete them in your CRM.",
                    "Any workflow your CRM runs on new records runs on these too, such as a welcome email or a task "
                    "for a rep. Turn it off first if you don't want that."]  # fmt: skip
    if changes:
        filled = sum(x["before"] is None for x in changes)
        if filled:
            warning.append(f"{filled} empty field(s) are filled.")
        if filled < len(changes):
            warning.append(f"{len(changes) - filled} field(s) are written over with the file's value.")
        warning.append(f"The old values stay saved in {folder / BEFORE_CSV}, and these changes can be undone.")
    phrase = " AND ".join([f"ADD {sum(adds.values())}"] * bool(adds) + [f"CHANGE {len(changes)}"] * bool(changes))
    shown = json.dumps([run_id, run["account"], who, phrase, changes, warning, files], sort_keys=True)
    return Confirmation(run_id, run["account"], who, phrase, changes, (), folder / BEFORE_CSV,
                        folder / (AFTER_CSV if changes else ADD_CSV), warning,
                        hashlib.sha256(shown.encode()).hexdigest(), adds=adds, some=some)  # fmt: skip


# --- sending -------------------------------------------------------------------------------------------------------


class _Stop(Exception):
    """The run can't go on; the message says why."""


@dataclass
class _Sender:
    """One run's new records on their way into the CRM."""

    d: desk.Desk
    run_id: str
    client: Client
    once: Client  # never sends a call twice
    plan: Mapping[Key, Mapping[str, Any]]
    ids: dict[Key, str] = field(default_factory=dict)  # what each new record became
    ours: set[str] = field(default_factory=set)  # all of those
    there: dict[str, list[str]] = field(default_factory=dict)  # what the CRM held of each kind before its first batch

    def all(self, tell: Callable[[int, int], None]) -> None:
        done = 0
        for obj in wb.OBJECTS:
            todo = [x for (o, _), x in self.plan.items() if o == obj]
            size, loader = self.d.adapter.batch, _loader(self.d)
            look = 0
            for n, i in enumerate(range(0, len(todo), size)):
                tell(done, len(self.plan))
                if not ig.get(self.d.conn, self.d.tenant, wb.provider_name(self.d.crm)).enabled:  # the kill switch
                    raise _Stop("write-back was turned off during the run")
                if n == look:
                    try:
                        with _said_plainly():
                            world = load.read_world(loader, self.client, (obj,))
                    except (CallFailed, wb.WritebackError) as err:
                        why = cleanup._why(err)
                        raise _Stop(f"the CRM could not be read before the next records ({why})") from None
                    if n == 0:
                        self.there[obj] = sorted(world.found[obj])
                        with self.d.conn:
                            self.d.conn.execute("UPDATE crm_loads SET there = ? WHERE tenant = ? AND run_id = ?",
                                                (json.dumps(self.there), self.d.tenant, self.run_id))  # fmt: skip
                    look = n + max(LOOK_EVERY, sum(map(len, world.found.values())) // size)
                self._batch(obj, todo[i:i + size], world)
                done += len(todo[i:i + size])

    def _batch(self, obj: str, some: Sequence[Mapping[str, Any]], world: load.World) -> None:
        ours, send, marks = self.ours, list[load.New](), list[Mark]()
        for x in some:
            at = str(x["company"])
            if at.startswith(NEW):
                at = self.ids.get(("accounts", at.removeprefix(NEW)), "")
            if gone := sorted(set(x["values"]) - set(world.schema[obj])):
                marks.append((obj, x["key"], "blocked", None, f"your CRM no longer lets us write {', '.join(gone)}"))
            elif x["company"] and at not in world.known.firms and at not in ours:
                marks.append((obj, x["key"], "blocked", None, "its company was not added, or is no longer there"))
            elif other := sorted(load.like_it(world.known, x, at) - {*x["seen"], *ours}):
                marks.append((obj, x["key"], "skipped_changed", other[0], "one like it came in after the plan"))
            else:
                marks.append((obj, x["key"], "sending", None, None))
                send.append(load.New(x["key"], x["values"], at))
        _set(self.d.conn, self.d.tenant, self.run_id, marks)
        waiting = [send] if send else []
        while waiting:
            now = waiting.pop(0)
            try:
                told = self._create(obj, now, world.schema[obj])
            except CallFailed as err:
                if len(now) > 1:  # the whole call was refused, maybe for one row: nothing of it is there
                    half = len(now) // 2
                    waiting[:0] = [now[:half], now[half:]]
                    continue
                told = {now[0].item: load.Told(None, wb.error_code(err))}
            except _Stop:
                left = [x for part in waiting for x in part]  # never sent
                _set(self.d.conn, self.d.tenant, self.run_id, [(obj, x.item, "planned", None, None) for x in left])
                raise
            _set(self.d.conn, self.d.tenant, self.run_id, [
                (obj, item, "added" if t.id else "failed", t.id, t.code) for item, t in told.items()])  # fmt: skip
            self.ids |= {(obj, item): t.id for item, t in told.items() if t.id}
            self.ours |= {t.id for t in told.values() if t.id}
            if len(told) < len(now):
                raise _Stop("the CRM did not say what became of every record it was sent")

    def _create(self, obj: str, some: Sequence[load.New], fields: Mapping[str, wb.Field]) -> dict[str, load.Told]:
        """One call. A `CallFailed` that gets out is a clear no to all of it; anything unsure stops the run."""

        def unsent(why: str) -> _Stop:
            _set(self.d.conn, self.d.tenant, self.run_id, [(obj, x.item, "planned", None, None) for x in some])
            return _Stop(why)

        for wait in (*BUSY_WAITS, None):
            # Each time again: "it never landed" is said so long after the last call, not after the first.
            _set(self.d.conn, self.d.tenant, self.run_id, [(obj, x.item, "sending", None, None) for x in some])
            try:
                return _loader(self.d).create(self.once, obj, some, fields)
            except guard.GuardRefused:
                raise unsent("not approved by a person") from None
            except wb.Unknown:
                raise _Stop("the CRM's answer to new records was unreadable: whether they landed is unknown") from None
            except CallFailed as err:
                if err.status in (0, 408) or err.status >= 500:
                    raise _Stop(f"the CRM did not answer ({wb.error_code(err)}): whether the last records landed is "
                                "unknown") from None  # fmt: skip
                if err.status in (401, 403):
                    raise unsent(f"the CRM no longer lets us add records ({wb.error_code(err)})") from None
                if err.status != 429:
                    raise
                if wait is not None:
                    self.d.pace.sleep(wait)
        raise unsent("the CRM is taking no more calls for now: plan the rest later")


def apply(d: desk.Desk, run_id: str, *, name: str, phrase: str, digest: str, user: str,
          tell: Callable[[int, int], None] = lambda n, of: None) -> Outcome:  # fmt: skip
    """Carry out a plan. `name` and `phrase` are what a person typed, `digest` is the confirmation they were shown, and
    `user` is the account they were signed in with, for the record."""
    asked = confirmation(d, run_id)
    if digest != asked.digest:
        raise wb.WritebackError("this is not what the approver was shown; nothing changed: open it again")
    asked.check_name(name)
    asked.check_phrase(phrase)
    if d.adapter.account(d.client, d.connection.settings) != asked.account:
        raise wb.WritebackError(f"load {run_id} was planned on another {d.crm} account than this connection reaches")
    data = _load(d.run_folder(run_id))
    updates = {op for op in d.connection.provider.writes if op.startswith("update")}
    # A refused batch is sent again in halves, so there can be more calls than batches, but never more than this.
    once = d.approved(set(_loader(d).adds.values()), (2 + len(BUSY_WAITS)) * len(data["adds"]), attempts=1)
    changing = d.approved(updates, len(wb.batches(d.adapter, asked.corrections)))
    with d.conn:
        d.conn.execute("UPDATE crm_loads SET status = 'applying' WHERE tenant = ? AND run_id = ?", (d.tenant, run_id))
    sender = _Sender(d, run_id, d.client, once, {(x["object"], x["key"]): x for x in data["adds"]})
    out = Outcome(run_id, "applied", {})
    try:
        sender.all(tell)
        fixed = wb.apply(d.conn, d.tenant, d.adapter, run_id, client=changing, load=True,
                         who=f"{asked.approver} ({user})")  # fmt: skip
        out.fixes, out.reason = fixed.counts, fixed.reason
        out.status = fixed.status
    except _Stop as err:
        out.status, out.reason = "stopped", str(err)
    except (CallFailed, wb.WritebackError) as err:  # refused by the first reads of the changes, before one was sent
        out.status, out.reason = "stopped", f"nothing was changed ({cleanup._why(err)})"
    out.reason = _verify(d, run_id, data) or _reread(d, run_id, datetime.now(UTC)) or out.reason
    _finish(d, run_id, out.status)
    out.fixes = Counter(x["status"] for x in wb.rows(d.conn, d.tenant, run_id, *wb.STATUSES))
    out.adds = Counter(a["status"] for a in adds_of(d.conn, d.tenant, run_id))
    with d.conn:
        ig.log_event(d.conn, d.tenant, wb.provider_name(d.crm), f"load {out.status}",
                     f"{run_id}: {out.adds['checked'] + out.adds['added_check']} added, "
                     f"{out.fixes.get('written', 0)} changed")  # fmt: skip
    return out


# --- afterwards ----------------------------------------------------------------------------------------------------


def _verify(d: desk.Desk, run_id: str, data: Mapping[str, Any], now: datetime | None = None) -> str:
    """Hold every new record to what was sent, and look for the ones whose answer was lost. Returns why it couldn't."""
    now = now or datetime.now(UTC)
    journal = adds_of(d.conn, d.tenant, run_id)
    before = json.loads(_run(d.conn, d.tenant, run_id)["there"])
    ids: dict[Key, str | None] = {(a["object"], a["item"]): a["record_id"] for a in journal}
    plan = {(x["object"], x["key"]): x for x in data["adds"]}
    for obj in wb.OBJECTS:
        mine = [a for a in journal if a["object"] == obj and a["status"] in ("added", "added_check", "sending")]
        if not mine:
            continue
        try:
            with _said_plainly():
                names, _ = load.names_for(_loader(d), d.client, obj)
                there = _loader(d).everyone(d.client, obj, names)
        except (CallFailed, wb.WritebackError) as err:
            return f"the new records could not be read back ({cleanup._why(err)}): check the load again"
        words = {c.fields[d.crm]: c.name for c in load.COLUMNS[obj]}
        companies = {a["item"]: (ids.get(("accounts", at.removeprefix(NEW))) or "") if at.startswith(NEW) else at
                     for a in mine for at in [str(plan[obj, a["item"]]["company"])]}  # fmt: skip
        # Never answered: it is one of the records that were not there before, whole if possible, or else changed since.
        lost = [a["item"] for a in mine if ids[obj, a["item"]] is None]
        known = {*ids.values(), *before.get(obj, ())}
        fresh = [i for i in there if i not in known] if lost else []
        found: dict[str, str] = {}
        pairs = sorted(((fit, item, i) for item in lost for i in fresh
                        if (fit := _fit(words, plan[obj, item]["values"], companies[item], there[i]))),
                       key=lambda f: f[0], reverse=True)  # fmt: skip
        for _, item, i in pairs:  # the closest pair of all first, so no row takes the record of another
            if item not in found and i not in found.values():
                found[item] = i
        marks = list[Mark]()
        for a in mine:
            item, x = a["item"], plan[obj, a["item"]]
            if (rid := ids[obj, item] or found.get(item)) is None:
                if wb.settled(a["at"], now):
                    marks.append((obj, item, "failed", None, "never landed"))
                continue
            off = _off(words, x["values"], companies[item], there[rid]) if rid in there else [
                "the record is not there"]  # fmt: skip
            marks.append((obj, item, "added_check" if off else "checked", rid,
                          f"not as sent: {', '.join(off)}" if off else None))  # fmt: skip
        _set(d.conn, d.tenant, run_id, marks)
        ids |= {(o, item): rid for o, item, _, rid, _ in marks}
    return ""


def _likeness(words: Mapping[str, str], sent: Mapping[str, str], company: str, r: load.Record) -> int:
    """How many values a record nobody had seen shares with one we sent, or 0 when it is another one. The CRM's own
    workflow may have changed the rest the moment it came in."""
    said = {word: v for f, word in words.items() if (v := sent.get(f))}
    same = {word for f, word in words.items() if word in said and load.alike(word, r.values.get(f, ""), said[word])}
    named = {word for word in said if word.endswith("name")}
    # An industry or a job title says nothing about who it is; a deal's amount and day together do.
    fits = same & {"email", "website"} or (r.company == company and (
        (named and named <= same) or {"amount", "close date"} <= same))  # fmt: skip
    return len(same) if fits else 0


def _reread(d: desk.Desk, run_id: str, now: datetime) -> str:
    """Read back every field the CRM said it changed. Returns why it couldn't."""
    for obj in wb.OBJECTS:
        mine = [x for x in wb.rows(d.conn, d.tenant, run_id, "written") if x["object"] == obj and not x["detail"]]
        names = sorted({x["field"] for x in mine})
        if not names:
            continue
        try:
            fields = _loader(d).schema(d.client, obj, names)
            there = wb._current(d.adapter, d.client, obj, sorted({x["record_id"] for x in mine}), names)
        except (CallFailed, wb.WritebackError) as err:
            return f"the changed fields could not be read back ({cleanup._why(err)}): check the load again"
        with d.conn:
            for x in mine:
                raw = there.get(x["record_id"], {}).get(x["field"])
                value = wb.canonical(raw, fields[x["field"]]) if x["field"] in fields else wb.shown(raw)
                status, why = ("written", READ_BACK) if value == x["after"] else (
                    "failed", "your CRM said yes, and still holds the old value") if value == x["before"] else (
                    "written", "holds something else by now")  # fmt: skip
                wb._mark(d.conn, d.tenant, run_id, obj, x["record_id"], x["field"], status, why, now)
    return ""


def _fit(words: Mapping[str, str], sent: Mapping[str, str], company: str, r: load.Record) -> tuple[bool, int] | None:
    """How well a record nobody had seen fits one we sent, higher is closer, or None when it is another one."""
    whole, like = not _off(words, sent, company, r), _likeness(words, sent, company, r)
    if not whole and not like:
        return None
    # A row that says less than the record holds may be the row of somebody else with that name.
    exact = whole and r.company == company and not any(r.values.get(f) for f in words if not sent.get(f))
    return exact, max(like, len(sent) * whole) + (r.company == company)


def _off(words: Mapping[str, str], sent: Mapping[str, str], company: str, r: load.Record) -> list[str]:
    """What of a new record the CRM holds another way."""
    out = [words.get(f, f) for f, v in sent.items() if not load.alike(words.get(f, ""), r.values.get(f, ""), v)]
    return out + ["company"] * (r.company != company and bool(company))


def check(d: desk.Desk, run_id: str, *, now: datetime | None = None) -> Outcome:
    """Settle what a stopped load left unsettled, by reading the CRM. Sends nothing."""
    now = now or datetime.now(UTC)
    r = _run(d.conn, d.tenant, run_id)
    if r["status"] == "planned":
        raise wb.WritebackError(f"load {run_id} was not applied, so there is nothing to check")
    if d.adapter.account(d.client, d.connection.settings) != wb.run(d.conn, d.tenant, run_id)["account"]:
        raise wb.WritebackError(f"load {run_id} went to another {d.crm} account than this connection reaches")
    try:
        data, gone = _load(d.run_folder(run_id)), ""
    except wb.WritebackError:
        data, gone = {}, f"{PLAN} of load {run_id} is gone, so nobody can tell which of its records landed"
    if gone:  # the next plan reads the CRM again, and finds those that did
        _set(d.conn, d.tenant, run_id, [(a["object"], a["item"], "failed", None, "can't be told: its plan is gone")
                                        for a in adds_of(d.conn, d.tenant, run_id)
                                        if a["status"] == "sending" and wb.settled(a["at"], now)])  # fmt: skip
    reason = "" if gone else _verify(d, run_id, data, now)
    try:
        wb.settle(d.conn, d.tenant, d.adapter, run_id, client=d.client, now=now)
        reason = reason or _reread(d, run_id, now)
    except (CallFailed, wb.WritebackError) as err:  # a field that is gone: it must not hold up every later load
        reason = reason or f"some changed fields can't be read any more ({cleanup._why(err)})"
    status = "stopped" if r["status"] == "applying" else r["status"]  # its process died part way
    _finish(d, run_id, status)
    if gone:
        raise wb.WritebackError(f"{gone}: wait {wb.SETTLE_MINUTES} minutes, check once more, and plan the files again")
    return Outcome(run_id, status, Counter(a["status"] for a in adds_of(d.conn, d.tenant, run_id)),
                   Counter(x["status"] for x in wb.rows(d.conn, d.tenant, run_id, *wb.STATUSES)), reason)  # fmt: skip


def save_result(d: desk.Desk, run_id: str) -> tuple[Path, Path]:
    """`result.csv`: what became of every row. `added.csv`: every record this load added, by its id in the CRM."""
    folder = d.run_folder(run_id)
    data = _load(folder)
    journal = {(a["object"], a["item"]): a for a in adds_of(d.conn, d.tenant, run_id)}
    changed: dict[Key, Counter[str]] = defaultdict(Counter)
    for x in wb.rows(d.conn, d.tenant, run_id, *wb.STATUSES):
        changed[x["object"], x["record_id"]][cleanup.OUTCOMES[x["status"]]] += 1
    rows: list[tuple[object, ...]] = []
    for row, obj, name, answer, why, rid, _, key in data["rows"]:
        kind = cleanup.RECORD.get(obj, "")
        first = rid.removeprefix(NEW) if rid.startswith(NEW) else key
        if (a := journal.get((obj, first))) and answer in ("add", "same"):
            rows.append((row, kind, name, OUTCOMES[a["status"]], a["detail"] or why, a["record_id"] or ""))
        elif answer == "fill":
            done = changed.get((obj, rid))
            said = ", ".join(f"{n} field(s) {what}" for what, n in sorted(done.items())) if done else "nothing to fill"
            rows.append((row, kind, name, f"already there: {said}", why, rid))
        else:
            said = {"same": "already there", "check": "needs your answer"}.get(answer, "not loaded")
            rows.append((row, kind, name, said, why, rid))
    review_lists.save(folder / RESULT_CSV, RESULT_HEADER, rows)
    names = {(x["object"], x["key"]): x["name"] for x in data["adds"]}
    review_lists.save(folder / ADDED_CSV, ("record", "record_id", "name"), [
        (cleanup.RECORD[obj], a["record_id"], names[obj, item]) for (obj, item), a in journal.items()
        if a["status"] in ("added", "checked", "added_check")])  # fmt: skip
    return folder / RESULT_CSV, folder / ADDED_CSV
