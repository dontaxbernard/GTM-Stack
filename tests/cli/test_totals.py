"""What was done since the beginning: each number once, in the right month, with wrong credit planted one at a time."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.cli import totals
from gtm_stack.data import warehouse
from gtm_stack.outbound import monthly
from gtm_stack.revenue import listed
from tests.outbound.monthly_world import World, at


class Ever(World):
    """A business with a CRM copy on disk too."""

    def __init__(self, folder: Path, crm: str = "hubspot") -> None:
        super().__init__(crm=crm)
        self.folder = folder

    def found(self, deal: str, when: str, amount: int | None = None, currency: str = "USD", **kw: Any) -> None:
        self.listed(f"{self.crm}:{deal}", when, **kw)
        self.conn.execute("UPDATE revenue_listed SET amount = ?, currency = ? WHERE record_id = ? AND listed_at = ?",
                          (amount, currency, f"{self.crm}:{deal}", when))  # fmt: skip

    def joined(self, keep: str, gone: str, result: str, when: str, *, run: str = "r1", kind: str = "opportunities",
               position: int = 0) -> None:  # fmt: skip
        self.conn.execute("INSERT INTO crm_merges (tenant, run_id, crm, object, position, keep_id, merge_id, result_id, "
                          "status, at) VALUES ('acme', ?, ?, ?, ?, ?, ?, ?, 'merged', ?)",
                          (run, self.crm, kind, position, keep, gone, result, when))  # fmt: skip

    def copied(self, *deals: tuple[str, str | None, int | None], read: str | None = at("12-20"),
               gone: tuple[str, ...] = ()) -> None:  # fmt: skip
        with contextlib.closing(warehouse.connect(self.folder / "warehouse.db")) as copy:
            warehouse.migrate(copy)
            warehouse.load(copy, "accounts", [{
                "account_id": "a", "domain": "", "name": "A", "segment_id": None, "employees": None, "region": None,
                "owner_id": None, "source_ids": "{}", "merged_into": None, "deleted_in_crm_at": None}])  # fmt: skip
            warehouse.load(copy, "opportunities", [{
                "opp_id": f"{self.crm}:{i}", "account_id": "a", "stage": "s", "amount": n, "created_at": at("11-01"),
                "closed_at": None, "outcome": o, "loss_reason": None,
                "deleted_in_crm_at": at("12-01") if i in gone else None} for i, o, n in deals])  # fmt: skip
            if read:
                copy.execute("INSERT INTO crm_reads (crm, at, no_calls_read) VALUES (?, ?, 1)", (self.crm, read))
                copy.commit()

    def summary(self, **change: Any) -> None:
        ready = {"quiet": {"records": 2, "value": {"USD": 500}}, "lost": {"records": 1, "value": {}},
                 "new_lead": {"records": 0, "value": {}}}  # fmt: skip
        s = {"made_at": at("12-21"), "ready": ready, "check_first": 3, "do_not_call_read": True} | change
        (self.folder / listed.SUMMARY).write_text(json.dumps(s), encoding="utf-8")

    def totals(self) -> totals.Totals:
        return totals.build(self.conn, self.tenant, self.crm, self.folder)


@pytest.fixture
def w(tmp_path: Path) -> Ever:
    return Ever(tmp_path)


def test_nothing_yet_is_said_and_is_no_zero(w: Ever) -> None:
    t = w.totals()
    assert t.fixes.none == "no cleanup has been applied to the CRM yet" and not t.looked
    assert (t.newest, t.won, t.read, t.months) == (None, None, None, [])


def test_every_month_is_counted_and_adds_up_to_the_monthly_pages(w: Ever) -> None:
    w.writeback()
    w.run()
    w.wrote("1", at("11-05"))
    w.wrote("2", at("12-05"), before="Reno")
    w.wrote("3", at("12-05"), field="gtm_score")  # routine
    w.wrote("4", at("12-05"), status="undone")
    w.wrote("5", at("12-06"), status="sending")
    w.joined("k", "g", "k", at("12-07"), kind="accounts")
    w.found("9", at("10-03"), 100)
    t = w.totals()
    assert [m.first for m in t.months] == [date(2026, 12, 1), date(2026, 11, 1), date(2026, 10, 1)]
    assert sorted((f.day.month, f.what, f.record_id) for f in t.fixes.all) == [
        (11, "blank", "1"), (12, "corrected", "2"), (12, "merged", "g"), (12, "unsure", "5")]  # fmt: skip
    pages = [w.report(month=m).fixed.value or 0 for m in t.months]
    assert sum(pages) == sum(f.what != "unsure" for f in t.fixes.all) == 3


@pytest.mark.parametrize("marked", ["undone", "written"])  # the second: the undo was cut off before it marked the first
def test_an_undone_fix_is_out_even_when_the_undo_came_in_another_month(w: Ever, marked: str) -> None:
    w.writeback()
    w.run()
    w.run("u1", undo_of="r1")
    w.wrote("1", at("11-05"), status=marked)
    w.wrote("1", at("12-05"), run="u1")
    assert w.totals().fixes.all == []


def test_a_deal_counts_from_the_first_listing_at_the_first_amount_known(w: Ever) -> None:
    w.found("21", at("11-05"), None, kind="lost", outcome="lost")
    w.found("22", at("12-05"), 700, kind="lost", outcome="lost")
    w.found("23", at("12-06"), 50, kind="quiet")
    w.found("23", at("12-20"), 60, kind="lost", outcome="lost")  # quiet first, then lost: under both
    w.found("31", at("12-06"), kind="new_lead")
    w.listed("hubspot:77", at("12-06"), tenant="other")
    w.listed("salesforce:78", at("12-06"), crm="salesforce")
    w.run()
    w.joined("21", "22", "40", at("12-10"))  # one deal, two records; HubSpot gave it a new id
    w.found("40", at("12-28"), 900, kind="lost", outcome="lost")  # and the list then names that one
    t = w.totals()
    assert t.found["lost"] == [(date(2026, 11, 5), monthly.Deal("40", "", 700, "", "USD")),
                               (date(2026, 12, 20), monthly.Deal("23", "", 60, "", "USD"))]  # fmt: skip
    assert [d.key for _, d in t.found["quiet"]] == ["23"] and [d.key for _, d in t.found["new_lead"]] == ["31"]
    assert t.looked and t.newest is None


def test_a_person_and_a_deal_with_one_number_are_not_mixed_up(w: Ever) -> None:
    """HubSpot numbers each kind of record on its own."""
    w.run()
    w.joined("21", "22", "21", at("12-10"), kind="contacts")
    for i in ("21", "22"):
        w.found(i, at("12-05"), 5)
        w.found(i, at("12-06"), kind="new_lead")
    t = w.totals()
    assert (len(t.found["quiet"]), len(t.found["new_lead"])) == (2, 1)


def test_won_since_is_only_what_was_listed_and_is_won_now(w: Ever) -> None:
    w.run()
    for i in ("1", "2", "3", "4", "5"):
        w.found(i, at("12-01"), 10)
    w.found("6", at("12-01"), kind="new_lead")
    w.found("7", at("12-01"), 10, kind="lost", outcome="lost")
    w.found("8", at("12-01"), 10, kind="lost", outcome="lost")
    w.joined("4", "5", "50", at("12-10"))
    w.joined("7", "8", "7", at("12-10"))
    # 4 and 5 are the two records of one deal, in a copy from before they were merged. 9 was never on the list.
    w.copied(("1", "won", 800), ("2", None, 10), ("3", "won", 5), ("4", "won", None), ("5", "won", 70), ("6", "won", 1),
             ("7", "won", 30), ("8", "won", None), ("9", "won", 9999), gone=("3",))  # fmt: skip
    t = w.totals()
    assert t.won == [monthly.Deal("1", "", 800, "won"), monthly.Deal("50", "", 70, "won"),
                     monthly.Deal("7", "", 30, "won")]  # fmt: skip
    assert t.read and t.read.isoformat().startswith("2026-12-20")


def test_a_copy_that_never_said_when_it_was_read(w: Ever) -> None:
    w.copied(read=None)
    t = w.totals()
    assert (t.won, t.read) == ([], None)


def test_the_newest_list_is_read_as_it_was_written(w: Ever) -> None:
    w.summary()
    n = w.totals().newest
    assert n and (n.ready, n.value["quiet"], n.check_first, n.no_calls_read) == (
        {"quiet": 2, "lost": 1, "new_lead": 0}, {"USD": 500}, 3, True)  # fmt: skip
    assert w.totals().looked


BAD: dict[str, Callable[[Ever], Any]] = {
    "cut off": lambda w: (w.folder / listed.SUMMARY).write_text('{"made_at"', encoding="utf-8"),
    "not text": lambda w: (w.folder / listed.SUMMARY).write_bytes(b"\xff\xfe\x00"),
    "a list": lambda w: (w.folder / listed.SUMMARY).write_text("[]", encoding="utf-8"),
    "no date": lambda w: w.summary(made_at="soon"),
    "a date that is no text": lambda w: w.summary(made_at=5),
    "a kind missing": lambda w: w.summary(ready={"quiet": {"records": 1, "value": {}}}),
    "sums that are no sums": lambda w: w.summary(ready={k: {"records": 1, "value": 7} for k in ("quiet", "lost", "new_lead")}),
}


@pytest.mark.parametrize("bad", BAD)
def test_a_damaged_list_reads_as_not_looked_for_yet(w: Ever, bad: str) -> None:
    BAD[bad](w)
    t = w.totals()
    assert t.newest is None and not t.looked


def test_files_show_the_newest_list_only(tmp_path: Path) -> None:
    """Their ids can change at each import, so the same deal would be counted twice."""
    w = Ever(tmp_path, "csv")
    w.found("1", at("12-01"), 10)
    t = w.totals()
    assert not t.looked and t.found == {} and t.fixes.none == "no cleanup has been applied to the files yet"
    w.summary()
    w.copied(("1", "won", 10))
    t = w.totals()
    assert t.looked and t.newest and t.won is None and t.months == []
