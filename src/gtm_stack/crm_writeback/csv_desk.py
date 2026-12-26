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

`said-no.json`, beside the two lists, keeps every "no" for the next month, and `look-alikes.csv` the companies,
people and deals with two rows that look like one but can't be one row, each with why.

Every refusal is a `crm_writeback.WritebackError`, safe to show.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping, Sequence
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
from gtm_stack.crm_writeback import cleanup, csv_clean, csv_twins, desk, tidy, worklist
from gtm_stack.crm_writeback.csv_clean import OWN
from gtm_stack.data import warehouse
from gtm_stack.data.lifecycle import sha256_file
from gtm_stack.quality import dedupe, review_lists

CRM = "csv"
KEEP, GONE = (worklist.MERGE_HEADER.index(f"{side}_record_id") for side in ("keep", "merge"))
BEFORE, DRAFT, CLEAN, TAKEN = "before", "to-approve", "clean", "taken-out"
PLAN, FROM, NO = "plan.json", "files.json", "said-no.json"
ALIKE = "look-alikes.csv"
LOOK = "look-at.csv"  # every row and company the last question warns about
ROW_ID = re.compile(r".+-row-[0-9]+\Z")  # what stands for a record's id where the file gives none
# One record of a pair a person said no to: its kind, its id if the file gives one, its name, and what tells it apart.
Side = tuple[str, str, str, str]
OWN_ID = re.compile(r"id ([^;]+)")  # how a row's own id starts what a person or a deal is known by
ALIKE_HEADER = ("record", "one", "one_name", "one_known_by", "other", "other_name", "other_known_by", "why_two_rows")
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
    crm: str = CRM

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
            files = list(csv_send.imported(self.imported))
        except (crm.ImportFailed, fieldmap.MappingError) as err:
            raise wb.WritebackError(str(err)) from None
        if len({f.name.casefold() for f in files}) < len(files):  # many disks would write one over the other
            raise wb.WritebackError("two files have one name but for capitals: rename one and import again")
        return files

    def make_lists(self) -> tuple[int, int]:
        """Work out what could be cleaned in the files last imported. Returns how many merges and fields there are."""
        cleaner = csv_clean.Cleaner(self._files())
        accounts, contacts, deals = self._tables()
        found = review_lists.duplicates(accounts, contacts, deals)
        merges = review_lists.merge_rows(accounts, contacts, deals, found)
        ask, apart = _still_to_ask(cleaner, merges)
        merges = worklist.companies(ask)
        no = self._said_no()
        declined = _declined(merges, no)
        one = {b: a for a, b in _ids(merges) if ("accounts", frozenset((a, b))) not in declined}
        for obj, (same, alike) in csv_twins.Twins(cleaner, self._fields().stages).found(one, lambda obj, t: bool(
                _declined(worklist.twin_rows(obj, [t], CRM), no))).items():  # fmt: skip
            merges += worklist.twin_rows(obj, same, CRM)
            apart += [(cleanup.RECORD[obj], t.keep.id, t.keep.name, t.keep.about, t.merge.id, t.merge.name,
                       t.merge.about, why) for t, why in alike]  # fmt: skip
        declined |= _declined(merges, no)
        going = {(worklist.OBJECT[str(r[2])], b): a for r, (a, b) in zip(merges, _ids(merges), strict=True)
                 if (worklist.OBJECT[str(r[2])], frozenset((a, b))) not in declined}  # fmt: skip
        fixes: list[tuple[object, ...]] = []
        near = _near(accounts, contacts, cleaner, going)
        for obj, fields in csv_clean.FIELDS.items():
            known = cleaner.records(obj)
            every = {rid: {f: cleaner.current(obj, rows, f) for f in fields} for rid, (_, rows) in known.items()}
            now = {rid: x for rid, x in every.items() if (obj, rid) not in going}
            twin: dict[str, list[tuple[str, Mapping[str, Any]]]] = defaultdict(list)
            for rid in every.keys() - now.keys():
                twin[going[obj, rid]].append((rid, every[rid]))
            kinds = {f: wb.Field(f, "text" if f in csv_clean.SPELLED else "other", True) for f in fields}
            rows = worklist.fix_rows(obj, kinds, now, {rid: name for rid, (name, _) in known.items()}, CRM, twin,
                                     near if obj == "accounts" else {})  # fmt: skip
            # An empty field the files have no column for is no gap a person could fill.
            fixes += [r for r in rows if now[_bare(r[2])][str(r[4])] is not None]
        # A row's number is its id where the file gives none, so an id can be somebody else in the next file.
        new = self.folder / f"{NO}.new"
        new.write_text(json.dumps(sorted(no), indent=1) + "\n", encoding="utf-8")
        new.replace(self.folder / NO)
        worklist.save(self.folder, merges, fixes, declined)
        review_lists.save(self.folder / ALIKE, ALIKE_HEADER, apart)
        (self.folder / FROM).write_text(json.dumps(csv_send.fingerprint(self.imported)), encoding="utf-8")
        return len(merges), len(fixes)

    def _said_no(self) -> set[tuple[Side, Side]]:
        """Every pair a person said no to, on this list or an earlier one, unless they changed their mind since."""
        no: set[tuple[Side, Side]] = set()
        try:
            no = {(_said(a), _said(b)) for a, b in json.loads((self.folder / NO).read_text(encoding="utf-8"))}
        except FileNotFoundError:
            pass
        except (ValueError, TypeError):
            raise wb.WritebackError(f"{self.folder / NO} can't be read, and it holds the pairs you said no to. Move it "
                                    "away to be asked about them again") from None  # fmt: skip
        try:
            last = [p for p in self.proposals() if p.kind == "merge"]
        except wb.WritebackError:  # no list yet, or one too broken to read
            last = []
        for p in last:
            pair = _sides(p.record, (p.record_id, p.name, p.details["keep_domain"] or p.details["keep_about"]), (
                p.merge_record_id, p.merge_name, p.details["merge_domain"] or p.details["merge_about"]))  # fmt: skip
            no = no | {pair} if p.decision == "no" else no - {pair}
        return no

    def _older_noes(self) -> list[cleanup.Pair]:
        """The noes of earlier months, between the records of this list: it may offer each with a third record only, and
        the yeses would then join the two. Like on the list, a no that could be about several pairs is about none."""
        ids: dict[Side, set[str]] = defaultdict(set)
        for p in (p for p in self.proposals() if p.kind == "merge"):
            for i, name, x in ((p.record_id, p.name, "keep"), (p.merge_record_id, p.merge_name, "merge")):
                ids[_side(p.record, i, name, p.details[f"{x}_domain"] or p.details[f"{x}_about"])].add(_bare(i))
        return [cleanup.Pair(min(ids[a]), min(ids[b]), object=worklist.OBJECT[a[0]])
                for a, b in sorted(self._said_no()) if len(ids[a]) == 1 and len(ids[b]) == 1]  # fmt: skip

    def _fields(self) -> fieldmap.Mapping_:
        """The columns and stages the files were last imported with."""
        named = (csv_send.last(self.imported) or {}).get("mapping")
        return fieldmap.load(Path(named) if named else None, CRM)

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
        cleanup.check_pairs(yes, [*no, *self._older_noes()], changes, CRM, len(yes), bool)
        files = self._files()
        cleaner = csv_clean.Cleaner(files)
        yes = [p for obj in cleanup.RECORD for p in cleanup.from_the_top([p for p in yes if p.object == obj])]
        stop: list[tuple[cleanup.Pair, str]] = []
        go: dict[str, list[cleanup.Pair]] = {}
        gone: dict[str, dict[str, cleanup.Pair]] = {obj: {} for obj in cleanup.RECORD}  # by the record merged away
        for p in (cleanup.going_with(p, gone["accounts"]) for p in yes if p.object == "accounts"):
            others = [x.merge for x in go.get(p.keep, [])]
            if why := cleaner.cannot(p.keep, p.merge, others, (p.keep_name, p.merge_name)):
                stop.append((p, why))
            else:
                go.setdefault(p.keep, []).append(p)
                gone["accounts"][p.merge] = p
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
        same = {p.merge: p.keep for p in pairs}
        rows, about = csv_twins.Twins(cleaner, self._fields().stages), dict[str, str]()
        for p in no:
            rows.differ(p.object, p.keep, p.merge)
        for p in yes:
            if p.object != "accounts":
                p = cleanup.going_with(p, gone[p.object])
                about = {i: rows.about(i) for i in (p.keep, p.merge) if i not in about} | about
                if why := rows.join(p.object, p.keep, p.merge, (p.keep_name, p.merge_name)):
                    stop.append((p, why))
                else:
                    pairs.append(p)
                    gone[p.object][p.merge] = p
        run = wb.new_run_id(now)
        folder = self.run_folder(run)
        doubts = self._save(folder, files, cleaner, same)
        listed = cleaner.list_of_changes()
        data = {"answers": _answers(yes, no, changes), "merges": [asdict(p) for p in pairs], "fixes": fixes,
                "doubts": doubts, "about": about, "taken_out": len(cleaner.out), "changes": [asdict(c) for c in listed],
                "into": {f"{p.object} {p.keep}": cleaner.label(p.keep) if p.object == "accounts" else p.keep_name
                         for p in pairs}}  # fmt: skip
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
        quiet: tuple[set[str], set[str]] = set(), set()  # everyone who said no, in the originals and in the copies
        for name in (BEFORE, DRAFT, TAKEN):
            (folder / name).mkdir(parents=True)
        fields = self._fields()
        tables = cleaner.tables()
        for f in files:
            clean, gone = tables[f.name]
            _write(folder / BEFORE / f.name, paths[f.name].read_bytes())
            _write(folder / DRAFT / f.name, csv_clean.write(clean, f.delimiter, csv_clean.encoding(f)))
            if gone:
                _write(folder / TAKEN / f.name, csv_clean.write(gone, f.delimiter, csv_clean.encoding(f)))
            original = csv_files.read(folder / BEFORE / f.name, fields).table
            changed = {(c.row, c.column): (c.before, c.after) for c in listed if c.file == f.name and c.kept}
            out = [row for name, row in cleaner.out if name == f.name]
            if not csv_clean.kept_whole(original, _table(folder / DRAFT / f.name, f),
                                        _table(folder / TAKEN / f.name, f) if gone else [], changed, out):
                raise wb.WritebackError(f"the clean copy of {f.name} doesn't hold everything the file did, so it was "
                                        "not made: nothing changed")  # fmt: skip
            again.append(csv_files.read(folder / DRAFT / f.name, fields))
            for said, table in zip(quiet, (original, again[-1].table), strict=True):
                said |= {x for cells in table if csv_send.opted_out(f.header, cells) for x in csv_twins.mails_in(cells)}
        if lost := quiet[0] - quiet[1]:  # an address is only ever filled in, never changed
            raise wb.WritebackError(f"{len(lost)} person(s) who said not to contact them would no longer be marked "
                                    "so, so no clean copy was made: nothing changed. Tell us; it should not happen")
        review_lists.save(folder / cleanup.AFTER_CSV, CHANGES_HEADER, csv_clean.lines(listed))
        names = {r: cleaner.label(r) or r for r in set(groups.values())}
        apart, mixed, placed = csv_clean.read_again(cleaner, again, groups)
        doubts: list[tuple[str, list[str]]] = [
            ("{n} row(s) don't say \"do not contact\", though another row about the same company does. They stay as "
             "they are", cleaner.unsaid),
            ("{n} second row(s) about a company you merged stay beside the first, because they say something of their "
             "own, such as another person or order. Each keeps its own record id, so another tool may still count "
             "them apart", [f"{cleaner.label(groups.get(r.account, r.account))} (row {r.number} of {r.file.name})"
                            for r, _ in cleaner.beside.values()]),
            ("{n} row(s) that fit no company, or more than one, would be read as about one from now on. Check that it "
             "is the right one", [f"row {r.number} of {r.file.name}: {at}" for r, at in placed]),
            ("Letters like é may look wrong on this page and in the lists, because these files are not saved as UTF-8. "
             "In the clean files they are just as they were", [f.name for f in files if f.guessed_text]),
            ("{n} of the companies you said to merge would not all read as one if you bring the clean files in again, "
             "because their rows have no website or id to join them by", [names[r] for r in sorted(apart)]),
            ("{n} companies would be read differently from now on, mixed up with another or split, because their names "
             "or websites no longer tell them apart",
             [names.get(r) or cleaner.label(r) or r for r in sorted(mixed)])]  # fmt: skip
        doubts = [(why.format(n=len(some)), some) for why, some in doubts if some]
        if doubts:
            review_lists.save(folder / LOOK, ("why", "which"), [(why, x) for why, some in doubts for x in some])
        return [f"{why}: {_some(some, folder / LOOK)}" for why, some in doubts]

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
                "INSERT INTO crm_merges (tenant, run_id, crm, object, position, keep_id, merge_id, status, detail, at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(self.tenant, run, CRM, p.object, n, p.keep, p.merge, status, why, at)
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
        data = json.loads((folder / PLAN).read_text(encoding="utf-8"))
        self._files()  # refuses when one of the business's own files changed since it was imported
        if run["settings_sha256"] != csv_send.fingerprint(self.imported):
            raise wb.WritebackError(f"the files were imported again after run {run_id} was planned: plan it again")
        if data["answers"] != _answers(*worklist.read(self.folder, CRM)):
            raise wb.WritebackError(f"an answer changed after run {run_id} was planned: plan it again")
        return folder, data, cleanup.saved_files(self.conn, self.tenant, run_id)

    def confirmation(self, run_id: str) -> Confirmation:
        """What the approver reads and types. Refused when the plan may not be approved now."""
        folder, data, files = self._plan(run_id)
        if not data["fixes"] and not data["merges"]:
            raise wb.WritebackError(f"run {run_id} has nothing to change")
        kept = [c for c in data["changes"] if c["kept"]]
        lost: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for c in data["changes"]:
            if not c["kept"]:
                lost[f"{csv_files.stem(Path(c['file']))}-row-{c['row']}"].append((c["header"], c["before"], c["after"]))
        merges = [_question(p, data.get("about", {}), lost[p["merge"]]) for p in data["merges"]]
        warning = ["This makes a clean copy of each of your files. Your own files are never changed.",
                   f"{len(kept)} cell(s) differ in the clean files. {folder / cleanup.AFTER_CSV} lists every one, with "
                   "the old and the new value."]  # fmt: skip
        kinds = Counter(p["object"] for p in data["merges"])
        if n := kinds["accounts"]:
            warning.append(f"{n} pair(s) of companies become one each: every row about either has the one name and "
                           "website.")  # fmt: skip
        if parts := [f"{kinds[obj]} pair(s) of {cleanup.PLURAL[obj]}" for obj in csv_twins.KINDS if kinds[obj]]:
            warning.append(f"{' and '.join(parts)} become one row each: the first fills its empty cells from the "
                           "second, which is left out.")  # fmt: skip
        if merges:
            warning.append((f"{data['taken_out']} row(s) are left out of the clean files, because another row of the "
                              f"same file is about the same one. Each is saved whole in {folder / TAKEN}. "
                              if data["taken_out"] else "No row is left out of any file. ")
                           + "Two rows both stay when one can't hold what they say, such as two email addresses of one "
                           "person. What two people or two deals disagree on is on their line.")  # fmt: skip
            warning.append("Where a row that is left out disagrees with the one that stays, the clean file has the "
                           "value of the one that stays, except that a \"do not contact\" on either is kept. The "
                           "list of changes has the other value.")  # fmt: skip
            warning.append("If these files came from a CRM, it still holds both records of each pair: clean files "
                           "change nothing there.")  # fmt: skip
        warning += data["doubts"]
        warning.append(f"Your files as they are now are saved in {folder / BEFORE}. Keep that folder. If you put the "
                       "clean files in the place of your own, or load them into another tool, that folder is the only "
                       "copy of what they said before.")  # fmt: skip
        phrase = " AND ".join([f"MERGE {len(merges)}"] * bool(merges)
                              + [f"CHANGE {len(data['fixes'])}"] * bool(data["fixes"]))  # fmt: skip
        shown = json.dumps([run_id, phrase, data, warning, files], sort_keys=True)
        return Confirmation(run_id, "files", "", phrase, data["fixes"], merges, folder / BEFORE,
                            folder / cleanup.AFTER_CSV, warning,
                            hashlib.sha256(shown.encode()).hexdigest(), dict(kinds))

    def after(self, run_id: str) -> list[dict[str, object]]:
        """Every cell that changes, and each value of a row left out that the one that stays doesn't have, under
        `cleanup.AFTER_HEADER`."""
        _, data, _ = self._plan(run_id)
        rows = [("row", "", f"{c['file']}, row {c['row']}", "cell" if c["kept"] else "field", c["header"],
                 c["after"], c["before"], "" if c["kept"] else "merge") for c in data["changes"]]  # fmt: skip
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
            *(("correct", cleanup.RECORD[x["object"]], x["record_id"], x["name"], x["field"],
               x["before"] or "", x["after"], "", "", cleanup.OUTCOMES["written"], "") for x in data["fixes"]),
            *(("merge", cleanup.RECORD[m["object"]], m["keep_id"],
               data["into"].get(f"{m['object']} {m['keep_id']}", ""), "", "", "", m["merge_id"], "",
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


def _question(p: Mapping[str, str], about: Mapping[str, str], lost: Sequence[tuple[str, str, str]]) -> str:
    doubt = f" CHECK FIRST: {p['why']}." if p["suggestion"] == "check first" else ""
    if p["object"] == "accounts":
        return f"merge {p['merge_name']!r} (id {p['merge']}) into {p['keep_name']!r} (id {p['keep']}).{doubt}"
    gone, stays = (f"{p[f'{x}_name']!r} ({p[x]}: {about[p[x]]})" for x in ("merge", "keep"))
    return f"merge {cleanup.RECORD[p['object']]} {gone} into {stays}. {desk.disagree(lost)}.{doubt}"


def _write(path: Path, raw: bytes) -> None:
    with path.open("wb") as f:
        f.write(raw)
        cleanup.to_disk(f)


def _answers(yes: Sequence[cleanup.Pair], no: Sequence[cleanup.Pair], changes: Sequence[wb.Change]) -> str:
    """Says whether the answers are still the ones a plan was made from."""
    said = [sorted(str(x) for x in some) for some in (yes, no, changes)]
    return hashlib.sha256(json.dumps(said).encode()).hexdigest()


def _still_to_ask(cleaner: csv_clean.Cleaner, merges: Sequence[tuple[Any, ...]]
                  ) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:  # fmt: skip
    """The pairs a yes would change something about, and the rows of one file that both stay, with why."""
    ask, read_as_one = [], defaultdict(list)
    for r in merges:
        if cleaner.nothing_to_do(_bare(r[2]), _bare(r[7])):
            read_as_one[r[2]].append(r)
        else:
            ask.append(r)
    apart = []
    for some in read_as_one.values():
        side = {_bare(some[0][2]): some[0][2:7], **{_bare(r[7]): r[7:12] for r in some}}
        for (keep, gone), why in cleaner.in_one_file(list(side)).items():
            if why:
                apart.append(("company", *side[keep][:3], *side[gone][:3],
                              f"each says something of its own under {', '.join(why)}"))  # fmt: skip
            else:
                ask.append((*some[0][:2], *side[keep], *side[gone], some[0][12]))
    return ask, apart


def look_alikes(folder: Path) -> int:
    """How many pairs of the last list look like one but need two rows."""
    path = folder / ALIKE
    if not path.is_file():
        return 0
    with path.open(encoding="utf-8-sig", newline="") as f:
        return sum(1 for _ in csv.DictReader(f))


def _table(path: Path, f: csv_files.File) -> list[list[str]]:
    csv.field_size_limit(csv_files.MAX_CELL)
    return csv_clean.table(path.read_bytes(), f.delimiter, csv_clean.encoding(f))


def _bare(record_id: object) -> str:
    return str(record_id).removeprefix(OWN)


def _sides(record: str, a: Sequence[object], b: Sequence[object]) -> tuple[Side, Side]:
    """A pair, the same whichever comes first, without row numbers: they mean nothing next month."""
    # shortcut: a person or deal without a record id is known by its details, so a no is asked again once one of them
    # changes; keep a hash of the address when a customer's files have no ids and their noes keep coming back.
    one, two = sorted(_side(record, *x) for x in (a, b))
    return one, two


def _side(record: str, rid: object, name: object, known_by: object) -> Side:
    if record != "company" and (own := OWN_ID.match(str(known_by))):
        return record, own[1], "", ""
    return record, "" if ROW_ID.match(_bare(rid)) else _bare(rid), str(name or ""), str(known_by or "")


def _near(accounts: Sequence[Mapping[str, Any]], contacts: Sequence[Mapping[str, Any]], cleaner: csv_clean.Cleaner,
          going: Mapping[tuple[str, str], str]) -> dict[str, tidy.Near]:  # fmt: skip
    """What the people in the files say about their companies: the website their addresses share."""
    people: dict[str, list[dict[str, str]]] = defaultdict(list)
    rows = cleaner.records("contacts")
    for c in contacts:
        if c["account_id"] and (rid := _bare(c["contact_id"])) in rows and ("contacts", rid) not in going:
            at = _bare(c["account_id"])
            email = cleaner.current("contacts", rows[rid][1], "email") or ""
            people[going.get(("accounts", at), at)].append({"email": email})
    taken = {dedupe.base_domain(a["domain"]) for a in accounts}
    return {at: tidy.of_people({}, some, taken) for at, some in people.items()}


def _said(saved: Sequence[str]) -> Side:
    record, rid, name, known_by = saved
    return str(record), str(rid), str(name), str(known_by)


def _ids(merges: Sequence[Sequence[object]]) -> list[tuple[str, str]]:
    return [(_bare(r[KEEP]), _bare(r[GONE])) for r in merges]


def _declined(merges: Sequence[Sequence[object]], no: Collection[tuple[Side, Side]]) -> set[tuple[str, frozenset[str]]]:
    """The pairs on this list a person said no to. A no is about one pair: where it could be about several, each is
    asked again."""
    sides = [_sides(str(r[2]), *((r[k], r[k + 1], r[k + 2] or r[k + 5]) for k in (KEEP, GONE))) for r in merges]
    often = Counter(sides)
    return {(worklist.OBJECT[str(r[2])], frozenset(pair))
            for r, pair, both in zip(merges, _ids(merges), sides, strict=True)
            if both in no and often[both] == 1}  # fmt: skip


def _some(names: Sequence[str], path: Path) -> str:
    """The first few, each short enough to read, and where the rest are."""
    first = ", ".join(n if len(n) <= 120 else f"{n[:120]}..." for n in names[:5])
    return first + (f" and {len(names) - 5} more, all in {path}" if len(names) > 5 else "")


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
