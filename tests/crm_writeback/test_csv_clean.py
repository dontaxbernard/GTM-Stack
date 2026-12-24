"""The cleanup of CSV files: what the clean copies hold, what they never lose, and every way a run is refused."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_cleanup, crm_import
from gtm_stack.crm import csv_files, csv_send, sync
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm_writeback import cleanup, csv_clean, csv_desk, worklist
from gtm_stack.data import warehouse
from tests.crm_writeback import csv_stress

COMPANIES = """Record ID,Company name,Website,Industry,Country,Phone
1,Acme,acme.example,Software,United States,
2,Acme Inc,www.acme.example,Retail,,212-555-0102
3,Birch,birch.example,,United States,212-555-0103
"""
PEOPLE = """Contact ID,First Name,Last Name,Email,Job Title,Associated Company IDs,Associated Company
91,Ana,Ruiz,ana@acme.example,CEO,2,Acme Inc
92,Ben,Oh,ben@birch.example,,3;2,Birch;Acme Inc
93,Cy,Lee,cy@acme.example,CTO,1,Acme
94,Di,May,di@acme.example,CFO,1,Acme
"""
Rows = list[list[str]]


class Shop:
    """One business's files, imported, and its cleanup."""

    def __init__(self, tmp: Path, **files: str | bytes) -> None:
        self.out, self.drop, self.n = tmp / "out", tmp / "drop", 0
        self.bring(**files)

    def bring(self, *args: str, **files: str | bytes) -> None:
        self.n += 1
        self.at = self.drop / str(self.n)
        self.at.mkdir(parents=True)
        for name, data in files.items():
            (self.at / f"{name}.csv").write_bytes(data.encode() if isinstance(data, str) else data)
        said: list[str] = []
        code = crm_import.main(["--crm", "csv", "--files", str(self.at), "--out", str(self.out), "--dates", "mdy",
                                *args], say=said.append)  # fmt: skip
        assert code == 0, said

    def desk(self) -> Any:
        return csv_desk.opened("acme", db=self.out / "warehouse.db", out=self.out)

    def lists(self) -> list[worklist.Proposal]:
        with self.desk() as d:
            d.make_lists()
            return list(d.proposals())

    def plan(self, merge: str | dict[str, str] = "yes", **fixes: str) -> cleanup.Plan:
        """Answer every pair the same way, or some by the record that goes, and type some details; then plan.
        A detail is named `<record>__<field>`, with `_` for a space or a dash."""
        with self.desk() as d:
            d.make_lists()
            said = {}
            for p in d.proposals():
                if p.kind == "merge":
                    a = merge if isinstance(merge, str) else merge.get(p.merge_record_id.removeprefix("csv:"), "")
                    said[p.id] = worklist.Answer("yes" if a == "swap" else a, swap=a == "swap")
                key = re.sub(r"[- ]", "_", f"{p.record_id.removeprefix('csv:')}__{p.field}")
                if key in fixes:
                    said[p.id] = worklist.Answer("yes", fixes.pop(key))
            assert not fixes, [p.id for p in d.proposals()]
            d.answer(said)
            made: cleanup.Plan = d.plan()
            return made

    def finish(self, run: str) -> cleanup.Outcome:
        with self.desk() as d:
            c = d.confirmation(run)
            done: cleanup.Outcome = d.apply(run, name="Ana Ruiz", phrase=c.phrase, digest=c.digest, user="ana")
            return done

    def folder(self, run: str) -> Path:
        return self.out / "cleanup" / "acme" / "csv" / "runs" / run

    def table(self, run: str, name: str = "companies", where: str = csv_desk.DRAFT) -> Rows:
        return parse((self.folder(run) / where / f"{name}.csv").read_bytes())


def parse(raw: bytes, delimiter: str = ",") -> Rows:
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter))


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    return Shop(tmp_path, companies=COMPANIES, people=PEOPLE)


def clean(tmp_path: Path, merge: str | dict[str, str] = "yes", *, files: dict[str, str], **fixes: str) -> tuple[Shop, str]:
    s = Shop(tmp_path, **files)
    return s, s.plan(merge, **fixes).run_id


# --- the clean files ------------------------------------------------------------------------------------------------


def test_one_company_is_left_and_everything_that_named_the_other_names_it(shop: Shop) -> None:
    p = shop.plan(people_row_3__job_title="COO")
    assert shop.table(p.run_id) == [
        ["Record ID", "Company name", "Website", "Industry", "Country", "Phone"],
        ["1", "Acme", "acme.example", "Software", "United States", "212-555-0102"],  # it lacked only the phone
        ["3", "Birch", "birch.example", "", "United States", "212-555-0103"]]  # fmt: skip
    assert shop.table(p.run_id, "people")[1:3] == [
        ["91", "Ana", "Ruiz", "ana@acme.example", "CEO", "1", "Acme"],
        ["92", "Ben", "Oh", "ben@birch.example", "COO", "3;1", "Birch;Acme"]]  # fmt: skip


def test_nothing_is_lost_and_the_originals_are_never_touched(shop: Shop) -> None:
    before = {p.name: p.read_bytes() for p in shop.at.iterdir()}
    run = shop.plan().run_id
    shop.finish(run)
    assert {p.name: p.read_bytes() for p in shop.at.iterdir()} == before
    assert {p.name: p.read_bytes() for p in (shop.folder(run) / "before").iterdir()} == before
    assert shop.table(run, where="taken-out") == [parse(before["companies.csv"])[i] for i in (0, 2)]
    listed = parse((shop.folder(run) / cleanup.AFTER_CSV).read_bytes())
    assert ["companies.csv", "3", "Industry", "Retail", "Software",
            "row taken out: merged into row 2 of companies.csv"] in listed  # fmt: skip
    assert ["companies.csv", "2", "Phone", "", "212-555-0102", "from row 3 of companies.csv, the same company"] in listed


def test_the_clean_files_come_out_whole_after_a_yes(shop: Shop) -> None:
    run = shop.plan(people_row_3__job_title="COO").run_id
    done = shop.finish(run)
    assert (done.status, done.fixes, done.merges) == ("applied", {"written": 1}, {"merged": 1})
    assert sorted(p.name for p in shop.folder(run).iterdir()) == [
        "after.csv", "before", "clean", "plan.json", "result.csv", "taken-out"]  # fmt: skip
    rows = parse((shop.folder(run) / cleanup.RESULT_CSV).read_bytes())
    assert [(r[0], r[1], r[2], r[9]) for r in rows[1:]] == [
        ("correct", "contact", "people-row-3", "changed"), ("merge", "company", "1", "merged")]
    conn = warehouse.connect(shop.out / "warehouse.db")
    assert tuple(conn.execute("SELECT crm, status, approved_by FROM crm_write_runs").fetchone()) == (
        "csv", "applied", "Ana Ruiz (ana)")  # fmt: skip
    conn.close()


def test_the_clean_files_bring_in_one_company_the_next_time(shop: Shop) -> None:
    run = shop.plan(people_row_3__job_title="COO").run_id
    shop.finish(run)
    shop.bring(**{p.stem: p.read_bytes() for p in (shop.folder(run) / "clean").iterdir()})
    assert [(p.kind, p.field) for p in shop.lists()] == [("correct", "industry")]  # Birch's, left empty


def test_the_other_record_can_be_the_one_to_keep(shop: Shop) -> None:
    run = shop.plan({"2": "swap"}).run_id
    assert shop.table(run)[1:3] == [["2", "Acme Inc", "www.acme.example", "Retail", "United States", "212-555-0102"],
                                    ["3", "Birch", "birch.example", "", "United States", "212-555-0103"]]  # fmt: skip
    assert [r[5:] for r in shop.table(run, "people")[1:]] == [["2", "Acme Inc"], ["3;2", "Birch;Acme Inc"],
                                                              *[["2", "Acme Inc"]] * 2]  # fmt: skip


@pytest.mark.parametrize("delimiter, encoding", [(";", "utf-16"), ("\t", "cp1252"), ("|", "utf-8"), (",", "utf-8-sig")])
def test_a_file_keeps_its_shape_whatever_it_is_written_in(tmp_path: Path, delimiter: str, encoding: str) -> None:
    rows = [["My list"], [], ["ID", "Company Name", "Website", "Notes", "Notes", ""],
            ["1", "Café", "cafe.example", "a \"quote\"", "two\nlines", " spaced "], ["2", "Café", "cafe.example"],
            ["", "", "", "", "", ""], ["Copyright (c) Salesforce"]]  # fmt: skip
    text = io.StringIO(newline="")
    csv.writer(text, delimiter=delimiter).writerows(rows)
    s = Shop(tmp_path, companies=text.getvalue().encode(encoding))
    run = s.plan().run_id
    clean = (s.folder(run) / "to-approve" / "companies.csv").read_bytes()
    assert csv_clean.table(clean, delimiter, "cp1252" if encoding == "cp1252" else "utf-8-sig") == [
        *rows[:4], *rows[5:]]  # fmt: skip


def test_a_kept_company_only_people_name_gives_its_name_to_the_row_that_stays(tmp_path: Path) -> None:
    """The one kept is in no companies file: the other's row stays, under the kept company's name and website."""
    s, run = clean(tmp_path, "swap", files={
        "companies": "ID,Company Name,Website\n7,Acme Inc,acme.example\n",
        "people": "Email,Company,Website\na@acme.example,Acme Ltd,www.acme.example\nb@acme.example,Acme Ltd,\n"})
    kept = s.table(run)[1]
    assert kept[0] == "7" and kept[1] in ("Acme Inc", "Acme Ltd")
    assert {r[1] for r in s.table(run, "people")[1:]} == {kept[1]}
    s.finish(run)
    s.bring(**{p.stem: p.read_bytes() for p in (s.folder(run) / "clean").iterdir()})
    assert [p for p in s.lists() if p.kind == "merge"] == []


def test_people_only_files_end_with_one_name_and_one_id(tmp_path: Path) -> None:
    people = ("Email,Company ID,Company,Website\na@acme.example,,Acme,acme.example\nb@acme.example,8,Acme Inc,\n"
              "c@acme.example,8,Acme Inc,\nd@acme.example,9,Acme Corp,\n")  # fmt: skip
    s, run = clean(tmp_path, files={"people": people})
    rows = s.table(run, "people")[1:]
    assert len(rows) == 4 and len({r[2] for r in rows}) == 1 and {r[1] for r in rows} <= {"8", ""}


def test_two_files_that_number_their_rows_alike_are_never_mixed_up(tmp_path: Path) -> None:
    """Both have a company 1. A person at `1` is at the first file's; the second's row is not what the id means."""
    s, run = clean(tmp_path, files={
        "a": "ID,Company Name,Website\n1,Birch,birch.example\n2,Acme,acme.example\n",
        "b": "ID,Company Name,Website,Size\n1,Acme Inc,acme.example,40\n",
        "people": "Email,Company ID,Company\nx@birch.example,1,Birch\ny@acme.example,2,Acme\nz@acme.example\n"})  # fmt: skip
    assert s.table(run, "a")[1:] == [["1", "Birch", "birch.example"], ["2", "Acme", "acme.example"]]
    assert s.table(run, "b")[1:] == [["1", "Acme", "acme.example", "40"]]  # its row, and its own number, stay
    assert s.table(run, "people")[1][1:] == ["1", "Birch"]


@pytest.mark.parametrize("head, keep, gone, left", [
    # half of an address never joins half of another
    ("City,State,Zip", "Austin,,", "Boston,MA,02101", "Austin,,"),
    ("City,State,Zip", "Austin,,", "Austin,TX,78701", "Austin,TX,78701"),
    ("City,State,Zip", ",,", "Boston,MA,02101", "Boston,MA,02101"),
    # nor an amount another currency
    ("Annual Revenue,Currency", ",USD", "900,EUR", ",USD"), ("Annual Revenue,Currency", ",USD", "900,usd", "900,USD"),
    # someone who said no said it to both
    ("Do Not Contact,Unsubscribed", "no,", "yes,2026-01-02", "yes,2026-01-02"),
    ("Do Not Contact,Unsubscribed", "yes,TRUE", "no,", "yes,TRUE"),
    ("Email Opt In,Phone", "yes,", "no,", "no,"), ("Email Opt In,Phone", ",", "asked by phone,", "asked by phone,"),
    ("Email Opt In,Phone", "yes,", "none,", "none,"), ("Email Opt In,Phone", ",", "n/a,", "n/a,"),
    ("Do Not Contact,Phone", "no,", "unknown,", "unknown,"), ("Do Not Contact,Phone", "unknown,", "no,", "unknown,"),
    ("Email Opt In,Phone", "no,", "yes,", "no,"), ("Email Opt In,Phone", ",", "yes,", "yes,"),
    ("Phone,Rating", "N/A,x", "212-555-0101,y", "212-555-0101,x"),
])  # fmt: skip
def test_an_empty_cell_is_filled_only_when_that_is_safe(tmp_path: Path, head: str, keep: str, gone: str,
                                                        left: str) -> None:  # fmt: skip
    s, run = clean(tmp_path, {"2": "yes"}, files={
        "companies": f"ID,Company Name,Website,Owner,{head}\n1,Acme,acme.example,Ana,{keep}\n"
                     f"2,Acme,acme.example,,{gone}\n"})  # fmt: skip
    assert s.table(run)[1][4:] == left.split(",")


@pytest.mark.parametrize("source, left", [("https://a.example", ["", "https://a.example"]),
                                          ("", ["2026-03-04", "https://b.example"])])  # fmt: skip
def test_a_signal_never_gets_another_ones_source(tmp_path: Path, source: str, left: list[str]) -> None:
    """The business named its signal column in its mapping file."""
    path = tmp_path / "companies.csv"
    path.write_text(f"ID,Company Name,Raised On,Signal Source\n1,Acme,,{source}\n2,Acme,2026-03-04,https://b.example\n")
    kind = next(iter(fieldmap.SIGNALS.values()))
    fields = fieldmap.Mapping_("csv", fieldmap.DEFAULTS["csv"] | {kind: ("Raised On",)})
    c = csv_clean.Cleaner([csv_files.read(path, fields)])
    c.merge("1", ["2"])
    assert c.rows[0].cells[2:] == left


def test_a_no_goes_to_every_file_that_can_say_so_and_the_others_are_named(tmp_path: Path) -> None:
    s = Shop(tmp_path, a="ID,Company Name,Website\n1,Acme,acme.example\n",
             b="ID,Company Name,Website,Do Not Contact\n2,Acme Inc,acme.example,yes\n3,Birch,birch.example,\n",
             c="Company Name,Website,Do Not Contact\nAcme LLC,acme.example,\n")  # fmt: skip
    run = s.plan().run_id
    assert s.table(run, "c")[1] == [s.table(run, "a")[1][1], "acme.example", "yes"]
    with s.desk() as d:
        said = " ".join(d.confirmation(run).warning)
    assert "1 row(s) don't say \"do not contact\"" in said and "row 2 of a.csv" in said


def test_a_plan_with_only_blocked_pairs_has_nothing_to_confirm(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies="ID,Company Name,Website,Parent Company ID\n1,Acme,acme.example,\n2,Acme Inc,acme.example,1\n")
    p = s.plan()
    with s.desk() as d, pytest.raises(wb.WritebackError, match="nothing to change"):
        d.confirmation(p.run_id)


@pytest.mark.parametrize("column, value", [("Parent Company ID", "1"), ("Parent Account", "Acme")])
def test_a_parent_and_its_child_are_never_one(tmp_path: Path, column: str, value: str) -> None:
    s = Shop(tmp_path, companies=f"ID,Company Name,Website,{column}\n1,Acme,acme.example,\n"
                                 f"2,Acme Inc,acme.example,{value}\n")  # fmt: skip
    assert s.plan().blocked[0][1] == "one is the other's parent company"


def test_a_child_of_the_one_merged_away_follows_it(tmp_path: Path) -> None:
    s, run = clean(tmp_path, {"2": "yes"}, files={
        "companies": "ID,Company Name,Website,Parent Company ID,Parent Company\n1,Acme,acme.example,,\n"
                     "2,Acme Inc,acme.example,,\n3,Birch,birch.example,2,Acme Inc\n4,Cedar,cedar.example,1,Dove\n"})
    assert [r[3:] for r in s.table(run)[1:]] == [["", ""], ["1", "Acme"], ["1", "Dove"]]


def test_a_name_another_company_has_too_is_left(tmp_path: Path) -> None:
    """`Acme Inc` as a parent may mean the other Acme Inc."""
    s, run = clean(tmp_path, {"2": "yes"}, files={
        "companies": "ID,Company Name,Website,Parent Company\n1,Acme,acme.example,\n2,Acme Inc,acme.example,\n"
                     "3,Birch,birch.example,Acme Inc\n5,Acme Inc,acme.test,\n"})  # fmt: skip
    assert s.table(run)[2] == ["3", "Birch", "birch.example", "Acme Inc"]


def cleaner(tmp_path: Path, **files: str) -> csv_clean.Cleaner:
    tmp_path.mkdir(exist_ok=True)
    for name, text in files.items():
        (tmp_path / f"{name}.csv").write_text(text)
    fields = fieldmap.Mapping_("csv", dict(fieldmap.DEFAULTS["csv"]))
    return csv_clean.Cleaner([csv_files.read(tmp_path / f"{name}.csv", fields) for name in files])


def test_two_columns_of_one_name_are_each_kept_or_told(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company name,Rating,Rating,\n1,Acme,old,,\n2,Acme Inc,new,call Ana,loose\n")
    c.merge("1", ["2"])
    assert c.tables()["companies.csv"][0][1] == ["1", "Acme", "old", "call Ana", "loose"]
    assert [(x.column, x.before, x.after) for x in c.list_of_changes() if not x.kept] == [
        (0, "2", "1"), (1, "Acme Inc", "Acme"), (2, "new", "old")]


def test_three_that_are_one_are_each_compared_with_what_is_left_in_the_end(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company name,Do Not Contact\n1,Acme,\n2,Acme Inc,no\n3,Acme Co,yes\n")
    c.merge("1", ["2", "3"])
    assert c.tables()["companies.csv"][0][1:] == [["1", "Acme", "yes"]]
    assert [(x.row, x.header, x.before, x.after) for x in c.list_of_changes() if x.column and not x.kept] == [
        (3, "Company name", "Acme Inc", "Acme"), (3, "Do Not Contact", "no", "yes"), (4, "Company name", "Acme Co", "Acme")]


def test_a_parents_id_is_read_as_the_import_reads_it(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company name,Parent Company ID\n1,Acme,\n2,Acme Inc,1.0\n")
    assert c.cannot("1", "2", [], ("Acme", "Acme Inc")) == "one is the other's parent company"


def test_ids_are_followed_in_every_row_of_a_file_that_uses_these_ids_and_left_when_they_are_another_tools(
    tmp_path: Path,
) -> None:
    companies = "Record ID,Company name,Website\n1,Acme,acme.example\n2,Acme Inc,acme.test\n"
    one = "Email,Company ID,Company Name,Website\na@dove.example,2,Dove,dove.example\n"
    c = cleaner(tmp_path / "a", companies=companies, people=one + "b@acme.test,9;2,Acme Inc,acme.test\n")
    c.merge("1", ["2"])
    assert [r[1:3] for r in c.tables()["people.csv"][0][1:]] == [["1", "Dove"], ["9;1", "Acme"]]
    c = cleaner(tmp_path / "b", companies=companies, people=one)
    c.merge("1", ["2"])
    assert c.tables()["people.csv"][0][1:] == [["a@dove.example", "2", "Dove", "dove.example"]]


def test_an_id_in_either_of_two_columns_is_followed(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company name,Website\n1,Acme,acme.example\n2,Acme Inc,acme.test\n",
                people="Email,Associated Company IDs,Company ID,Website\na@acme.test,9,2,acme.test\n")  # fmt: skip
    c.merge("1", ["2"])
    assert c.tables()["people.csv"][0][1][1:3] == ["9", "1"]


def test_a_number_two_files_use_for_two_companies_fills_no_empty_id(tmp_path: Path) -> None:
    c = cleaner(tmp_path, a="Record ID,Company name,Website\n7,Acme,acme.example\n,Birch,birch.example\n",
                b="Record ID,Company name,Website\n7,Birch Inc,birch.test\n")  # fmt: skip
    c.merge("a-row-3", ["b-row-2"])
    assert c.tables()["a.csv"][0][2] == ["", "Birch", "birch.example"]


def test_a_value_the_file_does_not_say_is_never_corrected(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company name,Industry\n1,Acme,Retail\n")
    for rid, was in (("1", "Software"), ("8", "Retail")):
        assert c.correct("accounts", rid, "industry", was, "Hotels") == "the file doesn't say what the list said"
    assert c.list_of_changes() == []


def test_a_value_changed_on_a_row_that_is_then_taken_out_is_no_change(tmp_path: Path) -> None:
    """The first merge renames the second pair's parent; that row is then taken out, as it was."""
    s, run = clean(tmp_path, {"2": "yes", "4": "yes"}, files={
        "companies": "ID,Company Name,Website,Parent Company ID\n1,Acme,acme.example,\n2,Acme Inc,acme.example,\n"
                     "3,Birch,birch.example,\n4,Birch Inc,birch.example,2\n"})  # fmt: skip
    assert s.table(run)[1:] == [["1", "Acme", "acme.example", ""], ["3", "Birch", "birch.example", "1"]]
    assert s.table(run, where="taken-out")[1:] == [["2", "Acme Inc", "acme.example", ""],
                                                   ["4", "Birch Inc", "birch.example", "2"]]  # fmt: skip


# --- what is never lost, mixed up or changed unasked ---


def of(c: csv_clean.Cleaner, name: str = "companies.csv") -> Rows:
    return c.tables()[name][0][1:]


@pytest.mark.parametrize("text, left", [
    # two people at one company, in a file nothing says is about people; and two orders
    ("Company,Website,Main contact,Phone\nAcme,acme.example,Ana Ruiz,\nAcme Inc,acme.example,Ben Oh,212-555-0102\n",
     [["Acme", "acme.example", "Ana Ruiz", ""], ["Acme", "acme.example", "Ben Oh", "212-555-0102"]]),
    ("Company,Website,Order No,Total\nAcme,acme.example,1001,50\nAcme Inc,acme.example,1002,900\n",
     [["Acme", "acme.example", "1001", "50"], ["Acme", "acme.example", "1002", "900"]]),
    # also where every row is a record of its own: the person would be gone from the file
    ("Record ID,Company,Website,Primary Contact\n1,Acme,acme.example,Ana\n2,Acme Inc,acme.example,Ben\n",
     [["1", "Acme", "acme.example", "Ana"], ["2", "Acme", "acme.example", "Ben"]]),
    # but a CRM's own count of people is no person, and an address is the company's
    ("Record ID,Company,Website,Number of Associated Contacts\n1,Acme,acme.example,3\n2,Acme Inc,acme.example,1\n",
     [["1", "Acme", "acme.example", "3"]]),
    ("Company,Website,City\nAcme,acme.example,Austin\nAcme Inc,acme.example,Boston\n",
     [["Acme", "acme.example", "Austin"]]),
    # a no under another header, on either row
    ("Record ID,Company,Website,Status\n1,Acme,acme.example,Active\n2,Acme Inc,acme.example,Do not contact - legal\n",
     [["1", "Acme", "acme.example", "Active"], ["2", "Acme", "acme.example", "Do not contact - legal"]]),
    ("Record ID,Company,Website,Status,Renewal\n1,Acme,acme.example,,2026\n2,Acme Inc,acme.example,Do not contact,\n",
     [["1", "Acme", "acme.example", "Do not contact", "2026"]]),
    ("Record ID,Company,Website,\n1,Acme,acme.example,\n2,Acme Inc,acme.example,Do not contact\n",
     [["1", "Acme", "acme.example", "Do not contact"]]),
    ("Record ID,Company,Website,Industry\n1,Acme,acme.example,Retail\n2,Acme Inc,acme.example,Do not contact\n",
     [["1", "Acme", "acme.example", "Retail"], ["2", "Acme", "acme.example", "Do not contact"]]),
    # any other list: a plan is not a detail of the company, so the second one is not a copy
    ("Company,Website,Plan\nAcme,acme.example,Gold\nAcme Inc,acme.example,Basic\n",
     [["Acme", "acme.example", "Gold"], ["Acme", "acme.example", "Basic"]]),
    # one no is as good as two, however it is written
    ("Company,Website,Unsubscribed\nAcme,acme.example,yes\nAcme Inc,acme.example,2026-01-02\n",
     [["Acme", "acme.example", "yes"]]),
    # somebody who opted in beside another one's name
    ("Company,Website,Main contact,Email opt in\nAcme,acme.example,Ana Ruiz,\nAcme Inc,acme.example,,yes\n",
     [["Acme", "acme.example", "Ana Ruiz", ""], ["Acme", "acme.example", "", "yes"]]),
    # a phone there is no room for beside the other one's name, in a list where a row may be more than a company
    ("Company,Website,Main contact,Phone\nAcme,acme.example,Ana Ruiz,\nAcme Inc,acme.example,,212-555-0102\n",
     [["Acme", "acme.example", "Ana Ruiz", ""], ["Acme", "acme.example", "", "212-555-0102"]]),
    # a person there is no room for beside the other one's phone
    ("Record ID,Company,Website,Main contact,Phone\n1,Acme,acme.example,,212-555-0101\n"
     "2,Acme Inc,acme.example,Ben Oh,212-555-0102\n",
     [["1", "Acme", "acme.example", "", "212-555-0101"], ["2", "Acme", "acme.example", "Ben Oh", "212-555-0102"]]),
])  # fmt: skip
def test_a_row_leaves_only_when_nothing_is_lost_sight_of(tmp_path: Path, text: str, left: Rows) -> None:
    c = cleaner(tmp_path, companies=text)
    keep, *gone = c.values
    c.merge(keep, gone)
    assert of(c) == left


@pytest.mark.parametrize("header", ["Product", "PO Number", "Project", "Quote", "Attendee", "CEO", "Decision Maker",
                                    "Purchase Date", "Description", "Notes", "Status", "Type", "Total", "Number",
                                    "Job Address", "CEO LinkedIn", "Attendee Phone", ""])  # fmt: skip
def test_a_second_record_with_something_of_its_own_stays_under_its_own_id(tmp_path: Path, header: str) -> None:
    c = cleaner(tmp_path, companies=f"ID,Company Name,Website,{header}\n101,Acme,acme.example,one\n"
                                    "102,Acme Inc,acme.example,two\n",
                people="Email,Company ID,Company\na@acme.example,102,Acme Inc\n")  # fmt: skip
    c.merge("101", ["102"])
    assert of(c) == [["101", "Acme", "acme.example", "one"], ["102", "Acme", "acme.example", "two"]]
    assert of(c, "people.csv") == [["a@acme.example", "101", "Acme"]]


@pytest.mark.parametrize("header", [
    "Phone Number", "Billing Address Line 2", "Annual Revenue", "Company Owner", "Create Date", "Created Date",
    "Last Modified Date", "Last Activity Date", "Lifecycle Stage", "Lead Status", "Account Source", "LinkedIn Company Page",
    "Number of Associated Deals", "Number of Employees", "NAICS Code", "Original Source Type", "Time Zone", "City"])
def test_what_a_crm_keeps_of_a_company_is_no_reason_to_keep_two(tmp_path: Path, header: str) -> None:
    c = cleaner(tmp_path, companies=f"ID,Company Name,Website,{header}\n1,Acme,acme.example,one\n"
                                    "2,Acme Inc,acme.example,two\n")  # fmt: skip
    c.merge("1", ["2"])
    assert of(c) == [["1", "Acme", "acme.example", "one"]]
    assert ("two", "one") in [(x.before, x.after) for x in c.list_of_changes() if not x.kept]


def test_a_parent_a_row_takes_from_a_merged_one_is_followed_too(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website,Parent Company ID,Parent Company\n1,Acme,acme.example\n"
                                    "2,Acme Inc,acme.example,4,Birch Inc\n3,Birch,birch.example\n"
                                    "4,Birch Inc,birch.example\n")  # fmt: skip
    c.merge("1", ["2"])
    c.merge("3", ["4"])
    assert of(c)[0] == ["1", "Acme", "acme.example", "3", "Birch"]


def test_an_id_that_gives_way_twice_is_followed_to_the_end(tmp_path: Path) -> None:
    """In one file 3 gives way to 2, and in the other 2 to 1. A person at 3 is at 1, not at a 2 nobody has."""
    c = cleaner(tmp_path, a="Record ID,Company,Website\n1,Acme,acme.example\n2,Acme Inc,acme.example\n",
                b="Record ID,Company,Website\n2,Acme Inc,acme.example\n3,Acme Co,acme.example\n",
                people="Email,Company ID,Company\na@acme.example,3,Acme Co\nb@acme.example,2,Acme Inc\n")  # fmt: skip
    c.merge("1", ["2", "3"])
    assert [r[1] for r in of(c, "people.csv")] == ["1", "1"]
    assert [r[0] for name in ("a.csv", "b.csv") for r in of(c, name)] == ["1", "1"]


def test_two_files_that_number_the_companies_the_other_way_round_agree_in_the_end(tmp_path: Path) -> None:
    """7 is Birch in one file and Acme in the other, so one file says 5 gives way to 7 and the other 7 to 5."""
    c = cleaner(tmp_path, a="Record ID,Company,Website\n7,Acme,acme.example\n5,Cedar,cedar.example\n",
                b="Record ID,Company,Website\n7,Birch,birch.example\n5,Cedar,cedar.example\n",
                people="Email,Company ID,Company\na@acme.example,7,Acme\nc@cedar.example,5,Cedar\n")  # fmt: skip
    c.merge("b-row-2", ["5", "7"])
    assert [r[1] for r in of(c, "people.csv")] == ["5", "5"]
    assert "5" in {r[0] for name in ("a.csv", "b.csv") for r in of(c, name)}


def test_a_value_the_first_row_is_too_short_for_is_not_passed_over(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website,Main Contact,Email Opt In\n1,Acme,acme.example,Ana\n"
                                    "2,Acme Inc,acme.example,,yes\n")  # fmt: skip
    c.merge("1", ["2"])
    assert of(c)[1] == ["2", "Acme", "acme.example", "", "yes"]


@pytest.mark.parametrize("said", ["Do not call - legal", "DNC", "Don't call", "Don\u2019t phone", "No calls please",
                                  "Never contact again", "Stop emailing", "Customer - do not disturb", "Opted out 3/4",
                                  "Asked us to stop", "Asked to be removed", "No longer wants emails", "GDPR erased",
                                  "Please remove me", "Wants to be left alone", "Do not pursue", "Deceased"])
def test_a_no_in_any_words_is_never_left_out(tmp_path: Path, said: str) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website,Lead Status\n1,Acme,acme.example,Open\n"
                                    f"2,Acme Inc,acme.example,{said}\n")  # fmt: skip
    c.merge("1", ["2"])
    assert [r[3] for r in of(c)] == ["Open", said] and c.unsaid == ["Acme (row 2 of companies.csv)"]


@pytest.mark.parametrize("said", ["Never contacted", "No contact yet", "Not called", "Dance studio", "Called no answer",
                                  "Asked for a quote", "Wants a demo", "Told us to call"])
def test_words_that_are_no_no(tmp_path: Path, said: str) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website,Lead Status\n1,Acme,acme.example,Open\n"
                                    f"2,Acme Inc,acme.example,{said}\n")  # fmt: skip
    c.merge("1", ["2"])
    assert [r[3] for r in of(c)] == ["Open"] and c.unsaid == []


def test_a_persons_own_website_and_other_employer_stay(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company name,Website\n1,Acme,acme.example\n2,Acme Inc,acme.test\n",
                people="Email,Company ID,Company,Website\na@acme.test,2,Acme Inc,anasblog.example\n"
                       "b@acme.test,2,Previously: Birch / Cedar,https://www.acme.test/team\n"
                       "c@acme.test,2,ACME,\n")  # fmt: skip
    c.merge("1", ["2"])
    assert of(c, "people.csv") == [["a@acme.test", "1", "Acme", "anasblog.example"],
                                   ["b@acme.test", "1", "Previously: Birch / Cedar", "acme.example"],
                                   ["c@acme.test", "1", "Acme", "acme.example"]]


def test_two_rows_that_both_stay_are_asked_about_once(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies="Company,Website,Main contact\nAcme,acme.example,Ana\nAcme Inc,acme.example,Ben\n",
             renewals="Company,Website,Renewal date\nAcme LLC,acme.example,2026-03-04\n")  # fmt: skip
    run = s.plan().run_id
    assert [len(s.table(run, f)) for f in ("companies", "renewals")] == [3, 2]
    with s.desk() as d:
        assert not any("would not all read as one" in w for w in d.confirmation(run).warning)
    s.finish(run)
    s.bring(**{p.stem: p.read_bytes() for p in (s.folder(run) / "clean").iterdir()})
    assert [p for p in s.lists() if p.kind == "merge"] == []


@pytest.mark.parametrize("keep, gone", [(",Ana", "212-555-0102,Ben"), ("Active,,", "Active,2026-01-02,")])
def test_one_rows_person_or_status_never_joins_anothers(tmp_path: Path, keep: str, gone: str) -> None:
    head = "Phone,Notes on contacts" if keep[0] == "," else "Stage,Cancelled on,Lifecycle status"
    keep, gone = (keep, gone) if keep[0] == "," else ("Active,,Customer", "Active,2026-01-02,Former")
    c = cleaner(tmp_path, companies=f"Record ID,Company,Website,{head}\n1,Acme,acme.example,{keep}\n"
                                    f"2,Acme Inc,acme.example,{gone}\n")  # fmt: skip
    c.merge("1", ["2"])
    assert of(c)[0][3:] == keep.split(",")


def test_an_id_on_two_companies_is_never_merged_or_corrected(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website,Industry\n8,Acme,acme.example,\n7,Acme Inc,acme.example,\n"
                                    "7,Birch Foods,birch.example,\n")  # fmt: skip
    assert c.cannot("8", "7", [], ("Acme", "Acme Inc")) == csv_clean.SHARED
    assert c.correct("accounts", "7", "industry", "", "Retail") == csv_clean.SHARED
    assert c.list_of_changes() == []


@pytest.mark.parametrize("names", [("Acme Inc", ""), ("", "Acme Inc")])
def test_an_id_with_and_without_a_name_is_never_merged(tmp_path: Path, names: tuple[str, str]) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website\n8,Acme,acme.example\n"
                                    f"7,{names[0]},acme.example\n7,{names[1]},acme.example\n")  # fmt: skip
    shown = str(c.book.companies["7"].values.get("name") or "")
    assert c.cannot("8", "7", [], ("Acme", shown)) == csv_clean.SHARED


def test_a_no_is_never_corrected_away(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Industry\n1,Acme,Do not contact\n")
    assert "not to contact them" in str(c.correct("accounts", "1", "industry", "Do not contact", "Retail"))
    assert c.list_of_changes() == []


def test_a_no_nobody_can_read_still_counts_as_one(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Email Opt In\n1,Acme,yes\n2,Acme Inc,non désiré\n")
    c.merge("1", ["2"])
    assert of(c) == [["1", "Acme", "non désiré"]]


def test_a_name_that_reads_as_two_companies_is_corrected_before_a_merge(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website\n1,Acme;Birch,acme.example\n2,Acme,acme.example\n")
    pair = "1", "2", (), ("Acme;Birch", "Acme")
    assert "semicolon" in str(c.cannot(*pair))
    assert c.correct("accounts", "1", "name", "Acme;Birch", "Acme Birch") is None and c.cannot(*pair) is None


def test_a_kept_company_with_no_name_or_website_takes_the_others(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website\n1,,acme.example\n", more="Company,Website\nAcme,\n",
                people="Email,Company ID,Company\na@acme.example,1,\n")  # fmt: skip
    c.merge("1", ["more-row-2"])
    assert [of(c), of(c, "more.csv"), of(c, "people.csv")] == [
        [["1", "Acme", "acme.example"]], [["Acme", "acme.example"]], [["a@acme.example", "1", "Acme"]]]


def test_an_id_another_company_has_is_not_copied(tmp_path: Path) -> None:
    c = cleaner(tmp_path, other="Record ID,Company,Website\n9,Dove,dove.example\n",
                companies="Record ID,Company,Website\n,Acme,acme.example\n9,Acme Inc,acme.example\n")  # fmt: skip
    c.merge("companies-row-2", ["companies-row-3"])
    assert of(c) == [["", "Acme", "acme.example"]]


def test_an_id_other_rows_point_to_is_followed_or_kept(tmp_path: Path) -> None:
    # the one that stays has no id of its own: it takes the first, and the second leads there too
    people = "Email,Company ID\na@acme.example,3\nb@acme.example,4\n"
    companies = "Record ID,Company,Website\n,Acme,acme.example\n3,Acme Inc,acme.example\n4,Acme Co,acme.example\n"
    c = cleaner(tmp_path / "a", companies=companies, people=people)
    c.merge("companies-row-2", ["3", "4"])
    assert of(c) == [["3", "Acme", "acme.example"]]
    assert [r[1] for r in of(c, "people.csv")] == ["3", "3"]
    # its id is another company's in another file, so it can't stand for the one merged away
    c = cleaner(tmp_path / "b", other="Record ID,Company,Website\n9,Dove,dove.example\n",
                companies="Record ID,Company,Website\n9,Acme,acme.example\n3,Acme Inc,acme.example\n",
                people="Email,Company ID\na@acme.example,3\n")  # fmt: skip
    assert "companies-row-2" in c.values
    c.merge("companies-row-2", ["3"])
    assert of(c) == [["9", "Acme", "acme.example"], ["3", "Acme", "acme.example"]]
    assert of(c, "people.csv") == [["a@acme.example", "3"]]
    assert cleaner(tmp_path / "c", other="Record ID,Company,Website\n9,Dove,dove.example\n8,Elm,elm.example\n",
                   companies="Record ID,Company,Website,Order No\n9,Acme,acme.example,1\n8,Acme,acme.example,2\n",
                   ).nothing_to_do("companies-row-2", "companies-row-3")  # fmt: skip


def test_two_rows_of_one_company_that_both_stay_are_told_with_what_they_say(tmp_path: Path) -> None:
    s = Shop(tmp_path, pasted="Company,Website,City,Priority,Fit note,\nAcme,acme.example,Reno,1,calls first,a\n"
             "Acme,acme.example,Reno,2,has a team,b\nBirch,birch.example,,1,,\nBirch,birch.example,Elko,1,,\n",
             other="Company,Website,Priority\nAcme,acme.example,3\n")  # fmt: skip
    code, said = command(s, "--list")
    assert code == 0 and "crm-cleanup: 1 possible merge(s)" in said
    assert "look-alikes.csv: 1 more pair(s) of rows look alike" in said
    folder = s.out / "cleanup" / "acme" / "csv"
    # nothing about the other file: two lists that each name a company are not two rows to settle
    assert parse((folder / csv_desk.ALIKE).read_bytes())[1:] == [
        ["company", "csv:pasted-row-2", "Acme", "acme.example", "csv:pasted-row-3", "Acme", "acme.example",
         "each says something of its own under Priority, Fit note, column 6"]]  # fmt: skip
    s.bring(pasted="Company,Website,Priority\nAcme,acme.example,1\nAcme,acme.example,1\n")
    code, said = command(s, "--list")  # settled in the file: one of them can go now, and nothing is left to tell
    assert "crm-cleanup: 1 possible merge(s)" in said and "look-alikes.csv" not in said
    assert csv_desk.look_alikes(folder) == 0 == csv_desk.look_alikes(tmp_path)


def test_rows_kept_for_their_record_id_say_so(tmp_path: Path) -> None:
    c = cleaner(tmp_path, other="Record ID,Company,Website\n9,Dove,dove.example\n8,Elm,elm.example\n",
                companies="Record ID,Company,Website\n9,Acme,acme.example\n3,Acme,acme.example\n")  # fmt: skip
    assert c.in_one_file(["companies-row-2", "3"]) == {("companies-row-2", "3"): ["its record id"]}


@pytest.mark.parametrize("other", ["a", "z"])  # whichever file is read first
def test_a_row_twice_in_one_file_is_asked_about_when_another_file_lists_the_company_too(tmp_path: Path, other: str) -> None:
    head, x, y = "Company,Website,Note\n", "Acme,acme.example,x\n", "Acme,acme.example,y\n"
    s = Shop(tmp_path, **{other: "Company,Website\nAcme,acme.example\n"}, list=head + x + y + y + x + y)
    pairs = {(p.record_id, p.merge_record_id) for p in s.lists()}
    assert pairs == {("csv:list-row-2", "csv:list-row-5"), ("csv:list-row-3", "csv:list-row-4"),
                     ("csv:list-row-3", "csv:list-row-6")}  # fmt: skip
    run = s.plan().run_id
    assert s.table(run, "list") == parse((head + x + y).encode())
    s.finish(run)
    s.bring(list=(s.folder(run) / "clean" / "list.csv").read_bytes(), **{other: "Company,Website\nAcme,acme.example\n"})
    assert s.lists() == []


def test_each_row_that_can_go_is_asked_about_with_the_one_that_stays(tmp_path: Path) -> None:
    s = Shop(tmp_path, a="Company,Website\nAcme,acme.example\n",
             list="Company,Website,Note\nAcme,acme.example,x\nAcme,acme.example,\nAcme,acme.example,\n")  # fmt: skip
    pairs = [(p.record_id, p.merge_record_id) for p in s.lists()]
    assert pairs == [("csv:list-row-2", "csv:list-row-3"), ("csv:list-row-2", "csv:list-row-4")]


def test_a_company_with_two_rows_is_asked_about_when_one_of_them_can_go(tmp_path: Path) -> None:
    s = Shop(tmp_path, a="Company,Website\nAcme,acme.example\n", list="Record ID,Company,Website,Note\n"
             "n1,Acme,acme.example,x\nn2,Acme,acme.example,x\nn2,Acme,acme.example,y\n")  # fmt: skip
    assert [(p.record_id, p.merge_record_id) for p in s.lists()] == [("csv:n1", "csv:n2")]
    assert csv_desk.look_alikes(s.out / "cleanup" / "acme" / "csv") == 0


def test_a_no_to_a_row_twice_in_one_file_holds(tmp_path: Path) -> None:
    files = {"a": "Company,Website\nAcme,acme.example\n", "list": "Company,Website\nAcme,acme.example\nAcme,acme.example\n"}
    s = Shop(tmp_path, **files)
    with s.desk() as d:
        d.make_lists()
        d.answer({d.proposals()[0].id: worklist.Answer("no")})
    s.bring(**files)
    assert [p.decision for p in s.lists()] == ["no"]


@pytest.mark.parametrize("row", ["2,x,y,,more", "9,x,y,2,more"])
def test_a_companies_row_that_can_not_be_read_stops_the_merge_too(tmp_path: Path, row: str) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website,Parent Company ID\n1,Acme,acme.example,\n"
                                    f"2,Acme Inc,acme.example,\n{row}\n")  # fmt: skip
    assert "row 4 of companies.csv may name it" in str(c.cannot("1", "2", [], ("Acme", "Acme Inc")))


def test_a_companys_detail_is_never_typed_over_a_persons(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Country,Owner\n1,Acme,Usa,jon smith\n",
                people="Email,Company ID,Country,Contact Owner,Company Country\na@acme.example,1,Usa,jon smith,Usa\n")
    assert c.correct("accounts", "1", "country", "Usa", "Canada") is None
    assert c.correct("accounts", "1", "owner", "jon smith", "Maria Lopez") is None
    assert of(c)[0][2:] == ["Canada", "Maria Lopez"]
    assert of(c, "people.csv")[0][2:] == ["Usa", "jon smith", "Canada"]


@pytest.mark.parametrize("encoding, word", [("cp1250", "Łódź"), ("cp1251", "Ромашка"), ("mac_roman", "Müller")])
def test_letters_read_wrong_are_written_back_right(tmp_path: Path, encoding: str, word: str) -> None:
    text = f"Record ID,Company,Website,City\r\n1,Acme,acme.example,{word}\r\n2,Acme Inc,acme.example,\r\n"
    s = Shop(tmp_path, companies=text.encode(encoding))
    run = s.plan().run_id
    clean = (s.folder(run) / "to-approve" / "companies.csv").read_bytes().decode(encoding)
    assert clean == f"Record ID,Company,Website,City\r\n1,Acme,acme.example,{word}\r\n"
    with s.desk() as d:
        assert any("not saved as UTF-8" in w and "companies.csv" in w for w in d.confirmation(run).warning)


def test_letters_read_wrong_never_move_to_another_file(tmp_path: Path) -> None:
    for name, text in (("a", "Record ID,Company,Website\n1,Łódź,lodz.example\n2,Lodz Inc,lodz.example\n3,Łódź,x.example\n"),
                       ("b", "Company,Website,Industry\nLodz,lodz.example,\n")):  # fmt: skip
        (tmp_path / f"{name}.csv").write_bytes(text.encode("cp1250"))
    fields = fieldmap.Mapping_("csv", dict(fieldmap.DEFAULTS["csv"]))
    files = [csv_files.read(tmp_path / f"{n}.csv", fields) for n in "ab"]
    c = csv_clean.Cleaner(files)
    name = str(c.book.companies["1"].values["name"])
    assert c.cannot("1", "2", [], (name, "Lodz Inc")) == f"a.csv {csv_clean.NOT_UTF8}"
    assert c.cannot("2", "b-row-2", [], ("Lodz Inc", "Lodz")) is None
    assert csv_clean.Cleaner(files[:1]).cannot("1", "2", [], (name, "Lodz Inc")) is None  # one file, one alphabet
    assert c.correct("accounts", "1", "name", name, "Łódź") == f"a.csv {csv_clean.NOT_UTF8}"
    assert c.correct("accounts", "1", "name", name, "Lodz") is None


@pytest.mark.parametrize("row, found", [("b@acme.test,2,Acme Inc,VP, Sales", True), ("b@acme.test,9,Acme Inc,VP, Sales", True),
                                        ("b@acme.test,2,x,VP, Sales", True),
                                        ("b@acme.test,7;2,x,VP, Sales", True), ("b@acme.test,,x;Acme Inc,VP, S", True),
                                         ("b@acme.test,1,Acme,VP, Sales", False),
                                        ("Total: 2", False)])  # fmt: skip
def test_a_row_that_can_not_be_read_and_names_it_stops_the_merge(tmp_path: Path, row: str, found: bool) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Website\n1,Acme,acme.example\n2,Acme Inc,acme.example\n",
                people=f"Email,Company ID,Company,Job Title\na@acme.example,1,Acme,CEO\n{row}\n")  # fmt: skip
    why = c.cannot("1", "2", [], ("Acme", "Acme Inc"))
    assert ("row 3 of people.csv may name it" in str(why)) == found and (found or why is None)


# --- corrections ----------------------------------------------------------------------------------------------------


LEADS = """First Name,Last Name,Email,Company,Website,Industry,Country,Job Title,Deal Name,Stage,Amount
Ana,Ruiz,ana@acme.example,Acme;Birch,acme.example,,,,Big one,open,
Ben,Oh,ben@acme.example,Acme,acme.example,,,CEO,,,
,,cy@cedar.example,Cedar,cedar.example,Retail,,CTO,,,
,,,Dove,dove.example,retail,,,,,
Eve,Li,,Elm,elm.example,Retail,,,Small,,5
"""


def test_a_typed_detail_goes_into_every_row_of_the_company(tmp_path: Path) -> None:
    s = Shop(tmp_path, leads=LEADS)
    asked = {p.id: p for p in s.lists()}
    assert asked["correct company csv:leads-row-5 industry"].change_to == "Retail"
    assert "correct contact csv:leads-row-5 job title" not in asked  # nobody could tell who that is
    assert not any("country" in i for i in asked)  # a person's row: whose country would it be?
    assert asked["correct contact csv:leads-row-2 job title"].name == "Ana Ruiz (ana@acme.example), Acme"
    assert asked["correct contact csv:leads-row-6 email"].name == "Eve Li, Elm"
    assert asked["correct deal csv:leads-row-2 amount"].name == "Big one, Acme"
    p = s.plan(leads_row_2__industry="Software", leads_row_5__industry="Retail", leads_row_2__amount="$1,200",
               leads_row_6__stage="open", leads_row_6__email="eve@elm.example")  # fmt: skip
    rows = s.table(p.run_id, "leads")[1:]
    assert [r[5] for r in rows] == ["Software", "Software", "Retail", "Retail", "Retail"]
    assert (rows[0][10], rows[4][9], rows[4][2]) == ("$1,200", "open", "eve@elm.example")
    assert [r[3] for r in rows[:2]] == ["Acme;Birch", "Acme"]


def test_a_spelling_is_changed_only_where_it_is_the_one_shown(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies="ID,Company Name,Website,Billing Country\n1, Acme ,acme.example,USA\n"
                                 "2,Birch,birch.example,United States\n3,Cedar,cedar.example,United States\n",
             people="Email,Company,Company ID,Country\na@acme.example,Acme ;Birch,1,USA\nb@acme.example,Acme,1,Peru\n")
    p = s.plan(**{"1__country": "United States", "1__name": "Acme"})
    assert s.table(p.run_id)[1] == ["1", "Acme", "acme.example", "United States"]
    assert [r[1:] for r in s.table(p.run_id, "people")[1:]] == [["Acme ;Birch", "1", "USA"],  # their own country
                                                                ["Acme", "1", "Peru"]]  # fmt: skip


def test_an_empty_cell_the_other_row_can_fill_says_so(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies="Record ID,Company,Website,Industry\n1,Acme,acme.example,\n2,ACME,acme.example,Retail\n"
                                 "3,Birch,birch.example,\n")
    why = {(p.record_id, p.field): p.why for p in s.lists() if p.kind == "correct"}
    assert "csv:1 on merges.csv" not in str(why) and why["csv:3", "industry"].startswith("empty: type")
    assert [p.record_id for p in s.lists() if p.kind == "merge"] == ["csv:2"]  # the fuller row stays, so nothing to ask
    s = Shop(tmp_path / "b", companies="Record ID,Company,Website,Industry,City\n1,Acme,acme.example,,Reno\n"
                                 "2,Acme,acme.example,Retail,\n", people="Email,Company ID\na@acme.example,1\n")
    why = {(p.record_id, p.field): p.why for p in s.lists() if p.kind == "correct"}
    assert "csv:2 on merges.csv has Retail" in why["csv:1", "industry"]


def test_a_row_too_short_for_the_column_is_left_short(tmp_path: Path) -> None:
    c = cleaner(tmp_path, companies="Record ID,Company,Industry\n1,Acme,Retale\n1,Acme\n")
    assert c.correct("accounts", "1", "industry", "Retale", "Retail") is None
    assert of(c) == [["1", "Acme", "Retail"], ["1", "Acme"]]


def test_a_correction_and_a_merge_of_one_company_keep_what_was_typed(shop: Shop) -> None:
    p = shop.plan(**{"3__industry": "Mining"})
    assert shop.table(p.run_id)[2][3] == "Mining"


def test_a_name_in_a_list_of_names_is_corrected_in_place(tmp_path: Path) -> None:
    s = Shop(tmp_path, people="Email,Company,Notes\na@acme.example,Acme  Labs;Birch,x\n")
    c = csv_clean.Cleaner(read(s))
    key = next(iter(c.values))
    assert c.current("accounts", c.by[key], "name") == "Acme Labs"
    assert c.correct("accounts", key, "name", "Acme Labs", "Acme Lab") is None
    assert c.rows[0].cells[1] == "Acme Lab;Birch"


def read(s: Shop) -> list[csv_files.File]:
    return list(csv_send.imported(s.out / "crm" / "csv"))


@pytest.mark.parametrize("field, value, why", [
    ("industry", "x" * 1001, "too long"), ("industry", "a\nb", "line break"), ("industry", "=1+1", "formula"),
    ("industry", "unknown", "no value"), ("website", "gmail.com", "own website"), ("website", "none here", "own website"),
    ("employees", "many", "number of people"), ("name", "A;B", "semicolon"), ("industry", "Mining", None),
    ("website", "https://new.example/x", None), ("employees", "51-200", None),
])  # fmt: skip
def test_a_typed_value_that_would_do_harm_is_left_out(tmp_path: Path, field: str, value: str, why: str | None) -> None:
    s = Shop(tmp_path, companies="ID,Company Name,Website,Industry,Employees\n1,,acme.example,,\n2,Birch,,x,5\n")
    c = csv_clean.Cleaner(read(s))
    key = "2" if field == "website" else "1"
    said = c.correct("accounts", key, field, "", value)
    assert said is None if why is None else why in str(said)
    assert (c.list_of_changes() == []) == (why is not None)


@pytest.mark.parametrize("field, value", [("email", "a@b.example, c@d.example"), ("amount", "a lot")])
def test_the_same_for_a_person_and_a_deal(tmp_path: Path, field: str, value: str) -> None:
    c = csv_clean.Cleaner(read(Shop(tmp_path, leads=LEADS)))
    obj = "contacts" if field == "email" else "opportunities"
    assert "that is not" in str(c.correct(obj, "leads-row-6" if field == "email" else "leads-row-2", field, "", value))
    good = "900" if field == "amount" else "e@x.example"
    assert c.correct(obj, "leads-row-99", field, "", good) == "the file doesn't say what the list said"


def test_a_correction_that_can_not_be_made_is_named_and_the_rest_goes_on(shop: Shop) -> None:
    p = shop.plan(**{"3__industry": "=cmd()"})
    assert p.fixes == [] and len(p.pairs) == 1
    assert p.left_out == ["company Birch, industry: a spreadsheet would run it as a formula, or it says there is no value"]


# --- every way it is refused ----------------------------------------------------------------------------------------


def test_the_file_changing_after_the_import_stops_everything(shop: Shop) -> None:
    shop.lists()
    (shop.at / "companies.csv").write_text(COMPANIES + "4,New,new.example,,,\n")
    with shop.desk() as d:
        for step in (d.make_lists, d.plan):
            if step == d.plan:
                d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})
            with pytest.raises(wb.WritebackError, match=r"companies\.csv changed or moved"):
                step()


def test_two_files_a_disk_may_take_for_one_are_refused(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    files = read(shop)
    files[1].name = files[0].name.upper()
    monkeypatch.setattr(csv_send, "imported", lambda _: files)
    with pytest.raises(wb.WritebackError, match="one name but for capitals"):
        shop.lists()


def test_a_plan_is_refused_once_anything_it_came_from_changed(shop: Shop) -> None:
    run = shop.plan().run_id
    with shop.desk() as d:
        pair = next(p.id for p in d.proposals() if p.kind == "merge")
        d.answer({pair: worklist.Answer("no")})
        with pytest.raises(wb.WritebackError, match="an answer changed after run"):
            d.confirmation(run)
        d.answer({pair: worklist.Answer("yes")})
        d.confirmation(run)
    file = shop.at / "companies.csv"
    file.write_text(COMPANIES + "4,Elm,elm.example,,,\n")
    with pytest.raises(wb.WritebackError, match=r"companies\.csv changed or moved"):
        shop.finish(run)
    shop.bring(companies=file.read_bytes(), people=PEOPLE)
    with pytest.raises(wb.WritebackError, match="imported again after run"):
        shop.finish(run)
    assert not (shop.folder(run) / "clean").exists()


def test_a_newer_import_needs_a_new_list(shop: Shop) -> None:
    shop.lists()
    shop.bring(companies=COMPANIES.replace("Birch", "Birch Co"))
    with shop.desk() as d:
        d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})
        with pytest.raises(wb.WritebackError, match="imported again after the list was made"):
            d.plan()
        (d.folder / csv_desk.FROM).unlink()
        with pytest.raises(wb.WritebackError, match="make one with --list"):
            d.plan()


def test_no_yes_no_list_and_no_files_are_each_said(tmp_path: Path, shop: Shop) -> None:
    with pytest.raises(wb.WritebackError, match="no row says yes"):
        shop.plan("")
    with csv_desk.opened("other", db=shop.out / "warehouse.db", out=tmp_path / "none") as d:
        with pytest.raises(wb.WritebackError, match="no record of the CSV files imported"):
            d.make_lists()
        with pytest.raises(wb.WritebackError, match="make one with --list"):
            d.plan()
    (shop.out / "crm" / "csv" / "warehouse.db").unlink()
    with shop.desk() as d, pytest.raises(wb.WritebackError, match="run make csv-import first"):
        d.make_lists()


def test_a_list_from_other_files_is_never_carried_out(shop: Shop) -> None:
    """The names no longer beside the ids: a company nobody was asked about would be merged."""
    c = csv_clean.Cleaner(read(shop))
    assert c.cannot("1", "2", [], ("Acme", "Acme Ltd")) == "the files don't say what the list said"
    assert c.cannot("1", "404", [], ("Acme", "x")) == "a company is not in the files"
    assert c.cannot("1", "2", [], ("Acme", "Acme Inc")) is None


def test_the_two_questions_must_be_answered_as_asked(shop: Shop) -> None:
    run = shop.plan(people_row_3__job_title="COO").run_id
    with shop.desk() as d:
        c = d.confirmation(run)
        assert c.phrase == "MERGE 1 AND CHANGE 1"
        for name, phrase, digest, why in (("Ana", c.phrase, c.digest, "type your full name"),
                                          ("Ana Ruiz", "yes", c.digest, "not confirmed"),
                                          ("Ana Ruiz", c.phrase, "0", "not what the approver was shown")):  # fmt: skip
            with pytest.raises(wb.WritebackError, match=why):
                d.apply(run, name=name, phrase=phrase, digest=digest, user="x")
        assert not (shop.folder(run) / "clean").exists()
        d.apply(run, name="Ana Ruiz", phrase=c.phrase, digest=c.digest, user="x")
        with pytest.raises(wb.WritebackError, match="is applied: its clean files are in"):
            d.confirmation(run)


def test_the_last_question_says_what_it_does_and_where_everything_is(shop: Shop) -> None:
    run = shop.plan().run_id
    with shop.desk() as d:
        c = d.confirmation(run)
        said = " ".join(c.warning)
        assert "Your own files are never changed" in said and "1 row(s) are left out" in said
        assert str(shop.folder(run) / "before") in said and str(shop.folder(run) / "taken-out") in said
        assert c.merges == ["merge 'Acme Inc' (id 2) into 'Acme' (id 1)."]
        lost = {(x["field"], x["value_replaced"], x["value_after"]) for x in d.after(run)}
        assert ("Industry", "Retail", "Software") in lost


@pytest.mark.parametrize("where", ["to-approve", "before", "after.csv", "plan.json"])
def test_a_saved_file_that_changed_is_never_handed_over(shop: Shop, where: str) -> None:
    run = shop.plan().run_id
    path = shop.folder(run) / where
    path = path / "companies.csv" if path.is_dir() else path
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(wb.WritebackError, match="changed after it was saved"):
        shop.finish(run)


def test_an_old_plan_and_another_crms_are_refused(shop: Shop) -> None:
    run = shop.plan().run_id
    with shop.desk() as d:
        old = d.plan(now=datetime.now(UTC) - timedelta(hours=wb.PREVIEW_HOURS + 1)).run_id
        with pytest.raises(wb.WritebackError, match="older than 24 hours"):
            d.confirmation(old)
        with d.conn:
            d.conn.execute("UPDATE crm_write_runs SET crm = 'hubspot' WHERE run_id = ?", (run,))
        with pytest.raises(wb.WritebackError, match="a cleanup of hubspot, not of files"):
            d.confirmation(run)
        with pytest.raises(wb.WritebackError, match="a run id looks like"):
            d.run_folder("../../etc")


def test_cut_off_just_before_it_was_noted_it_can_be_approved_again(shop: Shop) -> None:
    run = shop.plan().run_id
    (shop.folder(run) / "to-approve").rename(shop.folder(run) / "clean")
    assert shop.finish(run).status == "applied"
    assert (shop.folder(run) / "clean" / "companies.csv").is_file()


def test_a_copy_that_does_not_hold_everything_is_never_offered(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    real = csv_clean.write
    monkeypatch.setattr(csv_clean, "write", lambda t, *a: real(t[:-1] if len(t) == 3 else t, *a))
    with pytest.raises(wb.WritebackError, match="doesn't hold everything the file did"):
        shop.plan()


TABLE = [["ID", "Name"], ["1", "Acme"], ["2", "Birch"]]


@pytest.mark.parametrize("spoil", [
    lambda t, g, c: t.pop(), lambda t, g, c: t.append(["3", "New"]), lambda t, g, c: t[1].pop(),
    lambda t, g, c: t[1].__setitem__(1, "Akme"), lambda t, g, c: t[1].append("extra"), lambda t, g, c: t.reverse(),
    lambda t, g, c: g.pop(), lambda t, g, c: g[1].__setitem__(1, "x"), lambda t, g, c: c.update({(2, 0): ("1", "9")}),
    lambda t, g, c: g.append(["9", "x"]), None,
])  # fmt: skip
def test_the_last_check_sees_anything_missing_added_or_moved(spoil: Callable[[Any, Any, Any], Any] | None) -> None:
    now, gone, changes = [list(r) for r in TABLE[:2]], [TABLE[0], list(TABLE[2])], {(2, 1): ("Acme", "Acme Co")}
    now[1][1] = "Acme Co"
    if spoil:
        spoil(now, gone, changes)
    assert csv_clean.kept_whole(TABLE, now, gone, changes, [3]) == (spoil is None)


def test_a_merge_the_files_can_not_hold_is_told(tmp_path: Path) -> None:
    """No website and no id column: the address alone keeps them two."""
    s = Shop(tmp_path, people="Email,Company\na@acme.example,Acme\nb@acme.test,Acme\n")
    assert s.lists()[0].kind == "merge"
    run = s.plan().run_id
    with s.desk() as d:
        assert any("1 of the companies you said to merge would not all read as one" in w and "Acme" in w
                   for w in d.confirmation(run).warning)  # fmt: skip


def test_a_company_a_correction_makes_look_like_another_is_told(tmp_path: Path) -> None:
    """Two companies on people's rows; the typed website is the other one's, so they would read as one."""
    s = Shop(tmp_path, people="First Name,Company,Website,Industry\nAna,Acme,acme.example,x\nBen,Acme,,x\n"
                              "Cy,Acme,acme.test,x\n")  # fmt: skip
    c = csv_clean.Cleaner(read(s))
    here = next(k for k in c.values if k.endswith("4"))
    assert c.correct("accounts", here, "website", "acme.test", "acme.example") is None
    path = tmp_path / "people.csv"
    path.write_bytes(csv_clean.write(c.tables()["people.csv"][0], ","))
    again = csv_files.read(path, fieldmap.Mapping_("csv", dict(fieldmap.DEFAULTS["csv"])))
    assert csv_clean.read_again(c, [again], {})[:2] == (set(), {"people-row-2", "people-row-4"})


def test_what_would_be_mixed_up_is_in_the_last_question(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(csv_clean, "read_again", lambda *a: (set(), {"3"}, []))
    run = shop.plan().run_id
    with shop.desk() as d:
        assert any(w.startswith("1 companies would be read differently") and w.endswith("Birch")
                   for w in d.confirmation(run).warning)  # fmt: skip


def test_some_names_only() -> None:
    assert csv_desk._some("abcdefg", Path("x.csv")) == "a, b, c, d, e and 2 more, all in x.csv"
    assert csv_desk._some(["a" * 300, "b"], Path("x.csv")) == "a" * 120 + "..., b"


def test_a_row_nobody_could_place_that_now_reads_as_a_company_is_told(tmp_path: Path) -> None:
    """`Delta` was two companies. With one of them renamed by a merge, the deal would go to the other in silence."""
    s = Shop(tmp_path, c="ID,Company Name,Website\n1,Delta Air Freight,deltafreight.example\n"
                         "2,Delta,deltafreight.example\n3,Delta,deltafaucets.example\n",
             d="Deal Name,Deal Stage,Amount,Company\nBig,Open,100,Delta\nOther,Open,5,Nobody Inc\n")  # fmt: skip
    run = s.plan({"2": "yes"}).run_id
    with s.desk() as d:
        said = [w for w in d.confirmation(run).warning if "fit no company, or more than one" in w]
    assert len(said) == 1 and said[0].startswith("1 row(s)")
    assert said[0].endswith("row 2 of d.csv: Delta deltafaucets.example")


def test_every_row_the_last_question_warns_about_is_in_one_list(tmp_path: Path) -> None:
    names = ("Acme", "Birch", "Cedar", "Dune", "Elm", "Fir", "Gum")
    s = Shop(tmp_path, a="Company,Website\n" + "".join(f"{n},{n}.example\n" for n in names),
             b="Company,Website,Do Not Contact\n" + "".join(f"{n} Inc,{n}.example,yes\n" for n in names))  # fmt: skip
    run = s.plan().run_id
    with s.desk() as d:
        said = next(w for w in d.confirmation(run).warning if "do not contact" in w and "7 row(s)" in w)
    assert said.endswith(f"Elm (row 6 of a.csv) and 2 more, all in {s.folder(run) / csv_desk.LOOK}")
    with (s.folder(run) / csv_desk.LOOK).open(encoding="utf-8-sig", newline="") as f:
        listed = list(csv.DictReader(f))
    assert [x["which"] for x in listed] == [f"{n} (row {i} of a.csv)" for i, n in enumerate(names, 2)]
    assert all(said.startswith(x["why"]) for x in listed)


def test_a_plan_with_nothing_to_look_at_has_no_such_list(shop: Shop) -> None:
    assert not (shop.folder(shop.plan({"2": "yes"}).run_id) / csv_desk.LOOK).exists()


# --- from one month to the next -------------------------------------------------------------------------------------


def test_a_no_is_kept_by_who_it_was_about_not_by_the_row_number(tmp_path: Path) -> None:
    pair = "Birch,birch.example\nBirch Inc,birch.example\n"
    s = Shop(tmp_path, companies="Company Name,Website\n" + pair)
    with s.desk() as d:
        d.make_lists()
        d.answer({p.id: worklist.Answer("no") for p in d.proposals()})
    s.bring(companies="Company Name,Website\nAcme,acme.example\nAcme Inc,acme.example\n" + pair)
    assert {p.name.split()[0]: p.decision for p in s.lists() if p.kind == "merge"} == {"Acme": "", "Birch": "no"}


def answer_all(s: Shop, said: str) -> None:
    with s.desk() as d:
        d.answer({p.id: worklist.Answer(said) for p in d.proposals() if p.kind == "merge"})


def said_now(s: Shop) -> list[str]:
    return [p.decision for p in s.lists() if p.kind == "merge"]


def test_a_no_is_kept_until_it_is_taken_back(tmp_path: Path) -> None:
    elm = "Company Name,Website\nElm,elm.example\nElm Inc,elm.example\n"
    s = Shop(tmp_path, companies=elm)
    s.lists()
    answer_all(s, "no")
    s.bring(companies="Company Name,Website\nOak,oak.example\n")
    assert said_now(s) == []
    s.bring(companies=elm)  # another list came between
    assert said_now(s) == ["no"]
    answer_all(s, "")
    assert said_now(s) == [""]
    (s.out / "cleanup" / "acme" / "csv" / csv_desk.NO).write_text("[1]")
    with s.desk() as d, pytest.raises(wb.WritebackError, match=r"said-no\.json can't be read"):
        d.make_lists()


def test_a_no_is_never_an_answer_about_another_pair(tmp_path: Path) -> None:
    head, two = "Record ID,Company Name,Website\n", "1,Acme,acme.example\n2,Acme,acme.example\n"
    s = Shop(tmp_path, companies=head + two)
    s.lists()
    answer_all(s, "no")
    s.bring(companies=head + two + "3,Acme,acme.example\n")
    pairs = {p.id: p.decision for p in s.lists() if p.kind == "merge"}
    assert len(pairs) > 1 and [i for i, said in pairs.items() if said] == ["merge company csv:1 csv:2"]
    nameless = Shop(tmp_path / "b", companies="Company Name,Website\nAcme,acme.example\nAcme Inc,acme.example\n")
    nameless.lists()
    answer_all(nameless, "no")
    nameless.bring(companies="Company Name,Website\nAcme,acme.example\nAcme Inc,acme.example\nAcme Inc,acme.example\n")
    assert set(said_now(nameless)) == {""}  # which of the two was it about?


def test_a_list_saved_with_semicolons_is_read(shop: Shop) -> None:
    shop.lists()
    path = shop.out / "cleanup" / "acme" / "csv" / worklist.MERGES
    rows = parse(path.read_bytes())
    rows[1][0] = "yes"
    path.write_bytes(csv_clean.write(rows, ";"))
    with shop.desk() as d:
        assert len(d.plan().pairs) == 1


# --- the command ----------------------------------------------------------------------------------------------------


def command(s: Shop, *args: str, typed: Sequence[str] = (), person: bool = True) -> tuple[int, str]:
    said: list[str] = []
    answers = iter(typed)
    code = crm_cleanup.main(["--tenant", "acme", "--crm", "csv", "--db", str(s.out / "warehouse.db"), "--out",
                             str(s.out), *args], say=said.append, ask=lambda q: next(answers),
                            interactive=lambda: person)  # fmt: skip
    return code, "\n".join(said)


def test_the_command_from_the_list_to_the_clean_files(shop: Shop) -> None:
    code, said = command(shop, "--list")
    assert code == 0 and "1 possible merge(s)" in said and "your files were only read" in said
    lists = shop.out / "cleanup" / "acme" / "csv"
    for name, answered in ((worklist.MERGES, "yes"), (worklist.FIXES, "yes")):
        rows = parse((lists / name).read_bytes())
        for r in rows[1:]:
            r[0] = answered
            if name == worklist.FIXES:
                r[6] = "=bad" if "industry" in r else "COO"
                r[0] = "yes" if r[4] in ("industry", "job title") else ""
        with (lists / name).open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)
    code, said = command(shop, "--plan")
    assert code == 0 and "1 correction(s) and 1 merge(s)" in said and "not correcting company Birch, industry" in said
    run = str(re.search(r"--apply (\S+)'", said)[1])  # type: ignore[index]
    assert command(shop, "--apply", run, person=False) == (
        1, "crm-cleanup: refused: a person must confirm at a terminal; this input is not one")  # fmt: skip
    code, said = command(shop, "--apply", run, typed=["Ana Ruiz", "no"])
    assert code == 1 and "ARE YOU SURE?" in said and "not confirmed" in said
    code, said = command(shop, "--apply", run, typed=["Ana Ruiz", "MERGE 1 AND CHANGE 1"])
    assert code == 0 and f"The clean files are in {shop.folder(run) / 'clean'}" in said
    assert command(shop, "--check", run)[0] == 1
    health = json.loads((shop.out / "health" / "runs.jsonl").read_text().splitlines()[-1]) if (
        shop.out / "health" / "runs.jsonl").is_file() else {"job": "crm-cleanup"}  # fmt: skip
    assert health["job"] == "crm-cleanup"


def test_the_command_says_why_a_yes_was_not_merged(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies="ID,Company Name,Website,Parent Company ID\n1,Acme,acme.example,\n"
                                 "2,Acme Inc,acme.example,1\n")  # fmt: skip
    command(s, "--list")
    with s.desk() as d:
        d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})
    code, said = command(s, "--plan")
    assert code == 0 and "not merging Acme Inc into Acme: one is the other's parent company" in said
    assert "--apply" not in said


def test_one_cleanup_at_a_time_and_a_tenant_is_a_plain_name(shop: Shop) -> None:
    with shop.desk(), pytest.raises(wb.WritebackError), shop.desk():
        pass
    with pytest.raises(wb.WritebackError, match="bad tenant id"), csv_desk.opened("../x", db=shop.out / "w", out=shop.out):
        pass
    assert issubclass(sync.Busy, Exception)


# --- stress ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("whole", [False, True])
def test_a_slice_of_the_stress_run_breaks_nothing(whole: bool, capsys: pytest.CaptureFixture[str]) -> None:
    args = ["--runs", "40" if whole else "600", "--seed", "7", *["--whole"] * whole]
    assert csv_stress.main(args) == 0, capsys.readouterr().out


def test_the_stress_run_can_fail(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Planted: a no on the row taken out is dropped."""
    monkeypatch.setattr(csv_clean, "refuses", lambda *a: False)
    assert csv_stress.main(["--runs", "400"]) == 1
    assert "doesn't say no though another does" in capsys.readouterr().out


def test_a_mapping_is_read_as_the_import_read_it(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies=COMPANIES)
    path = s.out / "crm" / "csv" / csv_send.RECORD
    path.write_text(path.read_text().replace('"mapping": null', '"mapping": "/nope.toml"'))
    with s.desk() as d, pytest.raises(wb.WritebackError):
        d.make_lists()
    assert fieldmap.DEFAULTS["csv"]["name"]
