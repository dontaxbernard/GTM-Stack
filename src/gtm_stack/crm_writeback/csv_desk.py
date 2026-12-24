"""The monthly cleanup for a business that brings its customers as CSV files: the same lists, answers and last question
as `desk.py`, with a clean copy of each file (`csv_clean.py`) at the end instead of a change to a CRM.

    with csv_desk.opened("acme", db=..., out=...) as d:
        d.make_lists(); d.answer(...); plan = d.plan(); c = d.confirmation(plan.run_id); d.apply(...)

The business's own files are only read. A plan's folder, `out/cleanup/<tenant>/csv/runs/<run>/`, holds:

    before/      each file as it was, byte for byte
    to-approve/  its clean copy, checked against the original; `apply` renames the folder to `clean/`
    taken-out/   the rows a merge took out, whole, under their file's own header
    after.csv    every cell that changed, with the old and the new value, and each value a merge did not keep
    result.csv   once approved: what happened to each answer

Every refusal is a `crm_writeback.WritebackError`, safe to show.
"""

from __future__ import annotations

import csv
import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.crm import csv_files, csv_send, sync
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm_writeback import cleanup, csv_clean, desk, worklist
from gtm_stack.crm_writeback.csv_clean import OWN
from gtm_stack.data import warehouse
from gtm_stack.data.lifecycle import sha256_file
from gtm_stack.quality import review_lists

CRM = "csv"
BEFORE, DRAFT, CLEAN, TAKEN = "before", "to-approve", "clean", "taken-out"
PLAN, FROM = "plan.json", "files.json"
CHANGES_HEADER = ("file", "row", "column", "before", "after", "why")
AGAIN = "the files were imported again after the list was made: make the list again"


@dataclass(frozen=True)
class Confirmation(desk.Confirmation):
    """The last question. No connection names an approver here, so whoever may approve it types their own name."""

    def check_name(self, typed: str) -> None:
        if len(typed.split()) < 2:
            raise wb.WritebackError("type your full name; nothing changed")


@dataclass
class CsvDesk:
    """One business's cleanup of its CSV files, open for work. Made by `opened`."""

    tenant: str
    out: Path
    folder: Path
    conn: sqlite3.Connection

    @property
    def imported(self) -> Path:
        return self.out / "crm" / CRM

    def run_folder(self, run_id: str) -> Path:
        if not wb.RUN_ID.fullmatch(run_id):  # it names a folder
            raise wb.WritebackError("a run id looks like 20261219T120000Z-1a2b3c")
        return self.folder / "runs" / run_id

    # --- the lists ---

    def _files(self) -> list[csv_files.File]:
        try:
            return list(csv_send.imported(self.imported))
        except (crm.ImportFailed, fieldmap.MappingError) as err:
            raise wb.WritebackError(str(err)) from None

    def make_lists(self) -> tuple[int, int]:
        """Work out what could be cleaned in the files last imported. Returns how many merges and fields there are."""
        cleaner = csv_clean.Cleaner(self._files())
        accounts, contacts, deals = self._tables()
        found = review_lists.duplicates(accounts, contacts, deals)
        merges = review_lists.merge_rows(accounts, contacts, deals, found)
        no = self._said_no()
        declined = {frozenset((_bare(r[2]), _bare(r[7]))) for r in merges if _pair(r[3], r[4], r[8], r[9]) in no}
        going = {_bare(m.duplicate_id) for m in found.matches} - {i for pair in declined for i in pair}
        fixes: list[tuple[object, ...]] = []
        for obj, fields in csv_clean.FIELDS.items():
            known = {rid: x for rid, x in cleaner.records(obj).items() if rid not in going}
            now = {rid: {f: cleaner.current(obj, rows, f) for f in fields} for rid, (_, rows) in known.items()}
            kinds = {f: wb.Field(f, "text" if f in csv_clean.SPELLED else "other", True) for f in fields}
            rows = worklist.fix_rows(obj, kinds, now, {rid: name for rid, (name, _) in known.items()}, CRM)
            # An empty field the files have no column for is no gap a person could fill.
            fixes += [r for r in rows if now[_bare(r[2])][str(r[4])] is not None]
        # A row's number is its id where the file gives none, so an id can be somebody else in the next file.
        worklist.save(self.folder, merges, fixes, declined, ids_last=False)
        (self.folder / FROM).write_text(json.dumps(csv_send.fingerprint(self.imported)), encoding="utf-8")
        return len(merges), len(fixes)

    def _said_no(self) -> set[frozenset[tuple[str, str]]]:
        """The pairs answered no on the last list, by both companies' names and websites."""
        try:
            return {_pair(p.name, p.details["keep_domain"], p.merge_name, p.details["merge_domain"])
                    for p in self.proposals() if p.kind == "merge" and p.decision == "no"}  # fmt: skip
        except wb.WritebackError:  # no list yet, or one too broken to read
            return set()

    def _tables(self) -> list[list[dict[str, Any]]]:
        path = self.imported / "warehouse.db"
        if not path.is_file():
            raise wb.WritebackError("no files were imported yet: run make csv-import first")
        conn = warehouse.connect(path)
        try:
            warehouse.migrate(conn)
            return [[dict(r) for r in warehouse.rows(conn, t)] for t in desk.KEYS]
        finally:
            conn.close()

    def proposals(self) -> list[worklist.Proposal]:
        return worklist.proposals(self.folder)

    def answer(self, answers: Mapping[str, worklist.Answer]) -> None:
        worklist.answer(self.folder, answers)

    # --- the plan and the last question ---

    def plan(self, *, now: datetime | None = None) -> cleanup.Plan:
        """Make the clean copies and save them beside the originals, to be approved. The originals are only read."""
        now = now or datetime.now(UTC)
        yes, no, changes = worklist.read(self.folder, CRM)
        try:
            made_from = json.loads((self.folder / FROM).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise wb.WritebackError(worklist.NO_LIST) from None
        if made_from != csv_send.fingerprint(self.imported):
            raise wb.WritebackError(AGAIN)
        if not yes and not changes:
            raise wb.WritebackError("no row says yes, so there is nothing to clean")
        cleanup.check_pairs(yes, no, changes, CRM, len(yes), bool)
        files = self._files()
        cleaner = csv_clean.Cleaner(files)
        stop: list[tuple[cleanup.Pair, str]] = []
        go: dict[str, list[cleanup.Pair]] = {}
        for p in yes:
            others = [x.merge for x in go.get(p.keep, [])]
            if why := cleaner.cannot(p.keep, p.merge, others, (p.keep_name, p.merge_name)):
                stop.append((p, why))
            else:
                go.setdefault(p.keep, []).append(p)
        fixes, left_out = [], []
        for c in changes:
            rid = c.record_id.removeprefix(OWN)
            if why := cleaner.correct(c.object, rid, c.field, str(c.was or ""), str(c.value)):
                left_out.append(f"{cleanup.RECORD[c.object]} {c.name}, {c.field}: {why}")
            else:
                fixes.append({"object": c.object, "record_id": rid, "field": c.field, "before": c.was or None,
                              "after": c.value, "name": c.name})  # fmt: skip
        for keep, pairs in go.items():
            cleaner.merge(keep, [p.merge for p in pairs])
        pairs = [p for some in go.values() for p in some]
        run = wb.new_run_id(now)
        folder = self.run_folder(run)
        doubts = self._save(folder, files, cleaner, {p.merge: p.keep for p in pairs})
        listed = cleaner.list_of_changes()
        data = {"merges": [asdict(p) for p in pairs], "fixes": fixes, "doubts": doubts,
                "taken_out": len(cleaner.out), "changes": [asdict(c) for c in listed],
                "into": {p.keep: cleaner.label(p.keep) for p in pairs}}  # fmt: skip
        (folder / PLAN).write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        self._store(run, now, fixes, [*((p, "planned", None) for p in pairs), *((p, "blocked", w) for p, w in stop),
                                      *((p, "declined", None) for p in no)])  # fmt: skip
        return cleanup.Plan(run, fixes, pairs, stop, sum(not c.kept for c in listed), {"planned": len(fixes)},
                            left_out, 0)  # fmt: skip

    def _save(self, folder: Path, files: list[csv_files.File], cleaner: csv_clean.Cleaner,
              groups: Mapping[str, str]) -> list[str]:  # fmt: skip
        """Write the originals, the clean copies and the rows taken out, and check them as they are on the disk."""
        record = csv_send.last(self.imported) or {}
        paths = {Path(f["path"]).name: Path(f["path"]) for f in record["files"]}
        listed, again = cleaner.list_of_changes(), []
        for name in (BEFORE, DRAFT, TAKEN):
            (folder / name).mkdir(parents=True)
        fields = fieldmap.load(Path(record["mapping"]) if record["mapping"] else None, CRM)
        tables = cleaner.tables()
        for f in files:
            clean, gone = tables[f.name]
            _write(folder / BEFORE / f.name, paths[f.name].read_bytes())
            _write(folder / DRAFT / f.name, csv_clean.write(clean, f.delimiter))
            if gone:
                _write(folder / TAKEN / f.name, csv_clean.write(gone, f.delimiter))
            original = csv_files.read(folder / BEFORE / f.name, fields).table
            changed = {(c.row, c.column): (c.before, c.after) for c in listed if c.file == f.name and c.kept}
            out = [row for name, row in cleaner.out if name == f.name]
            if not csv_clean.kept_whole(original, _table(folder / DRAFT / f.name, f.delimiter),
                                        _table(folder / TAKEN / f.name, f.delimiter) if gone else [], changed, out):
                raise wb.WritebackError(f"the clean copy of {f.name} doesn't hold everything the file did, so it was "
                                        "not made: nothing changed")  # fmt: skip
            again.append(csv_files.read(folder / DRAFT / f.name, fields))
        review_lists.save(folder / cleanup.AFTER_CSV, CHANGES_HEADER, csv_clean.lines(listed))
        names = {r: cleaner.label(r) or r for r in set(groups.values())}
        apart, mixed = csv_clean.read_again(cleaner, again, groups)
        doubts = []
        if apart:
            doubts.append(f"{len(apart)} of the companies you said to merge would not all read as one if you bring "
                          "the clean files in again, because a file has no company website or id to join them by: "
                          + _some(names[r] for r in sorted(apart)))  # fmt: skip
        if mixed:
            doubts.append(f"{len(mixed)} companies would be read differently from now on, mixed up with another or "
                          "split, because their names or websites no longer tell them apart: "
                          + _some(names.get(r) or cleaner.label(r) or r for r in sorted(mixed)))  # fmt: skip
        return doubts

    def _store(self, run: str, now: datetime, fixes: list[dict[str, Any]],
               pairs: list[tuple[cleanup.Pair, str, str | None]]) -> None:  # fmt: skip
        folder, at = self.run_folder(run), wb.stamp(now)
        files = {str(p.relative_to(folder)): sha256_file(p) for p in sorted(folder.rglob("*")) if p.is_file()}
        with self.conn:
            self.conn.execute(
                "INSERT INTO crm_write_runs (tenant, run_id, crm, account, kind, made_at, settings_sha256, status) "
                "VALUES (?, ?, ?, 'files', 'write', ?, ?, 'previewed')",
                (self.tenant, run, CRM, at, csv_send.fingerprint(self.imported)))  # fmt: skip
            self.conn.executemany(
                "INSERT INTO crm_writes (tenant, run_id, crm, object, record_id, field, before, after, status, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?)",
                [(self.tenant, run, CRM, x["object"], x["record_id"], x["field"], x["before"], x["after"], at)
                 for x in fixes])  # fmt: skip
            self.conn.execute("INSERT INTO crm_cleanups (tenant, run_id, crm, status, files) VALUES (?, ?, ?, "
                              "'planned', ?)", (self.tenant, run, CRM, json.dumps(files, sort_keys=True)))  # fmt: skip
            self.conn.executemany(
                "INSERT INTO crm_merges (tenant, run_id, crm, position, keep_id, merge_id, status, detail, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(self.tenant, run, CRM, n, p.keep, p.merge, status, why, at)
                 for n, (p, status, why) in enumerate(pairs)])  # fmt: skip
            ig.log_event(self.conn, self.tenant, CRM, "cleanup planned",
                         f"{run}: {len(fixes)} corrections, {len(pairs)} pairs answered")  # fmt: skip

    def _plan(self, run_id: str) -> tuple[Path, dict[str, Any], dict[str, str]]:
        """A plan that may be approved now: made here, not yet approved, not too old, its saved files untouched."""
        folder, run = self.run_folder(run_id), wb.run(self.conn, self.tenant, run_id)
        if run["crm"] != CRM:
            raise wb.WritebackError(f"run {run_id} is a cleanup of {run['crm']}, not of files")
        if run["status"] != "previewed":
            raise wb.WritebackError(f"run {run_id} is {run['status']}: its clean files are in {folder / CLEAN}")
        if datetime.fromisoformat(run["made_at"].replace("Z", "+00:00")) < datetime.now(UTC) - timedelta(
                hours=wb.PREVIEW_HOURS):  # fmt: skip
            raise wb.WritebackError(f"run {run_id} is older than {wb.PREVIEW_HOURS} hours: plan the cleanup again")
        if (folder / CLEAN).is_dir() and not (folder / DRAFT).exists():  # approved, and cut off before it was noted
            (folder / CLEAN).rename(folder / DRAFT)
        cleanup.check_files(self.conn, self.tenant, run_id, folder)
        files = cleanup.saved_files(self.conn, self.tenant, run_id)
        return folder, json.loads((folder / PLAN).read_text(encoding="utf-8")), files

    def confirmation(self, run_id: str) -> Confirmation:
        """What the approver reads and types. Refused when the plan may not be approved now."""
        folder, data, files = self._plan(run_id)
        if not data["fixes"] and not data["merges"]:
            raise wb.WritebackError(f"run {run_id} has nothing to change")
        kept = [c for c in data["changes"] if c["kept"]]
        merges = [_question(p) for p in data["merges"]]
        warning = ["This makes a clean copy of each of your files. Your own files are never changed.",
                   f"{len(kept)} cell(s) differ in the clean files. {folder / cleanup.AFTER_CSV} lists every one, with "
                   "the old and the new value."]  # fmt: skip
        if merges:
            warning.append(f"{len(merges)} pair(s) of companies become one each. {data['taken_out']} row(s) are left "
                           f"out of the clean files, because another row holds that company. Each is saved whole in "
                           f"{folder / TAKEN}. No row about a person or a deal is left out.")  # fmt: skip
            warning.append("Where the two disagree, the clean file has the value of the company that stays. The "
                           "other value is in the list of changes.")  # fmt: skip
        warning += data["doubts"]
        warning.append(f"Your files as they are now are saved in {folder / BEFORE}. Keep that folder. If you put the "
                       "clean files in the place of your own, or load them into another tool, that folder is the only "
                       "copy of what they said before.")  # fmt: skip
        phrase = " AND ".join([f"MERGE {len(merges)}"] * bool(merges)
                              + [f"CHANGE {len(data['fixes'])}"] * bool(data["fixes"]))  # fmt: skip
        shown = json.dumps([run_id, phrase, data, warning, files], sort_keys=True)
        return Confirmation(run_id, "files", "", phrase, data["fixes"], merges, folder / BEFORE,
                            folder / cleanup.AFTER_CSV, warning,
                            hashlib.sha256(shown.encode()).hexdigest())  # fmt: skip

    def after(self, run_id: str) -> list[dict[str, object]]:
        """Each value a merge changes or doesn't keep, once, under `cleanup.AFTER_HEADER`."""
        _, data, _ = self._plan(run_id)
        rows = [("company", "", f"{c['file']}, row {c['row']}", "field", c["header"], c["after"], c["before"], "merge")
                for c in data["changes"] if not c["kept"]]  # fmt: skip
        return [dict(zip(cleanup.AFTER_HEADER, r, strict=True)) for r in rows]

    # --- the clean files ---

    def apply(self, run_id: str, *, name: str, phrase: str, digest: str, user: str) -> cleanup.Outcome:
        """Hand over the clean copies that were shown. `name` and `phrase` are what a person typed."""
        asked = self.confirmation(run_id)
        if digest != asked.digest:
            raise wb.WritebackError("this is not what the approver was shown; nothing changed: open it again")
        asked.check_name(name)
        asked.check_phrase(phrase)
        folder, data, _ = self._plan(run_id)
        pairs = cleanup.merges(self.conn, self.tenant, run_id)
        done = {"planned": "merged"}
        review_lists.save(folder / cleanup.RESULT_CSV, cleanup.RESULT_HEADER, [
            *(("correct", x["record_id"], x["name"], x["field"], x["before"] or "", x["after"], "", "",
               cleanup.OUTCOMES["written"], "") for x in data["fixes"]),
            *(("merge", m["keep_id"], data["into"].get(m["keep_id"], ""), "", "", "", m["merge_id"], "",
               cleanup.OUTCOMES[done.get(m["status"], m["status"])], m["detail"] or "") for m in pairs)])  # fmt: skip
        (folder / DRAFT).rename(folder / CLEAN)
        key, at = (self.tenant, run_id), wb.stamp(datetime.now(UTC))
        with self.conn:  # all of it or none: cut off before this, the plan can be approved again
            self.conn.execute("UPDATE crm_writes SET status = 'written', at = ? WHERE tenant = ? AND run_id = ?",
                              (at, *key))  # fmt: skip
            self.conn.execute("UPDATE crm_merges SET status = 'merged', result_id = keep_id, at = ? WHERE tenant = ? "
                              "AND run_id = ? AND status = 'planned'", (at, *key))  # fmt: skip
            self.conn.execute("UPDATE crm_cleanups SET status = 'applied', finished_at = ? WHERE tenant = ? AND "
                              "run_id = ?", (at, *key))  # fmt: skip
            self.conn.execute("UPDATE crm_write_runs SET status = 'applied', approved_by = ?, approved_at = ? WHERE "
                              "tenant = ? AND run_id = ?",
                              (f"{' '.join(name.split())} ({user})", at, *key))  # fmt: skip
            ig.log_event(self.conn, self.tenant, CRM, "cleanup applied", run_id)
        return cleanup.Outcome(run_id, "applied", {"written": len(data["fixes"])},
                               Counter(done.get(m["status"], m["status"]) for m in pairs))  # fmt: skip


def _question(p: Mapping[str, str]) -> str:
    doubt = f" CHECK FIRST: {p['why']}." if p["suggestion"] == "check first" else ""
    return f"merge {p['merge_name']!r} (id {p['merge']}) into {p['keep_name']!r} (id {p['keep']}).{doubt}"


def _write(path: Path, raw: bytes) -> None:
    with path.open("wb") as f:
        f.write(raw)
        cleanup.to_disk(f)


def _table(path: Path, delimiter: str) -> list[list[str]]:
    csv.field_size_limit(csv_files.MAX_CELL)
    return csv_clean.table(path.read_bytes(), delimiter)


def _bare(record_id: object) -> str:
    return str(record_id).removeprefix(OWN)


def _pair(name: object, site: object, other: object, other_site: object) -> frozenset[tuple[str, str]]:
    return frozenset({(str(name or ""), str(site or "")), (str(other or ""), str(other_site or ""))})


def _some(names: Any) -> str:
    named = list(names)
    return ", ".join(named[:5]) + (f" and {len(named) - 5} more" if len(named) > 5 else "")


@contextmanager
def opened(tenant: str, *, db: Path, out: Path) -> Iterator[CsvDesk]:
    """Open one business's cleanup of its files, under the lock its lists are written with."""
    if not ig.NAME.fullmatch(tenant):
        raise wb.WritebackError("bad tenant id")
    folder, shared = out / "cleanup" / tenant / CRM, out / "writeback" / tenant / CRM
    for path in (db.parent, folder, shared):
        path.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)  # everything under it is the business's own data: only this account may read it
    conn = warehouse.connect(db)
    try:
        warehouse.migrate(conn)
        with sync.lock(shared / "writeback.lock"):
            yield CsvDesk(tenant, out, folder, conn)
    except sync.Busy as err:
        raise wb.WritebackError(str(err)) from None
    finally:
        conn.close()
