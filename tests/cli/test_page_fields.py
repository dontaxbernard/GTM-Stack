"""The page's questions about messy fields: what is ready can be answered in one press for each kind, and a guess is asked
about by itself."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from gtm_stack.cli import page_view, page_work
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import worklist
from tests.cli.page_browser import Person, Seen
from tests.cli.test_page_clean import Business, refused
from tests.crm_writeback.test_cleanup import seed

CITIES = "correct company hubspot:{} city"


class Messy(Business):
    """The same business, with four companies in Reno and the ways people typed it, and a company name in capitals."""

    def __init__(self, tmp: Path) -> None:
        super().__init__(tmp)
        for n, city in ((11, "Reno"), (12, "Reno"), (13, "RENO"), (14, "reno")):
            self.fake.records["companies"][str(n)] = {"name": f"Dune {n}", "domain": f"dune{n}.example", "city": city}
        self.fake.records["companies"]["15"] = {"name": "DUNE BUGGY PARTS", "domain": "dbp.example", "city": "Reno"}
        self.desk.on({"fields": "accounts:name,city", "max_merges": "10", "merge_records": "accounts", "approver": "Ana Ruiz"})
        (self.desk.out / "crm" / "hubspot" / "warehouse.db").unlink()
        seed(self.desk.out, "hubspot", self.fake.records["companies"])
        self.lists()

    def said(self) -> dict[str, tuple[str, str]]:
        return {p.id: (p.decision, p.change_to) for p in worklist.proposals(self.work.folder("hubspot")) if p.kind == "correct"}


@pytest.fixture
def biz(tmp_path: Path) -> Messy:
    return Messy(tmp_path)


def bulk(p: Person) -> Seen:
    return p.see("/?details=1")


def test_everything_ready_in_a_field_is_answered_in_one_press(biz: Messy) -> None:
    seen = bulk(biz.p)
    assert "company city: 3 ready" in seen.text and ["Dune 13", "RENO", "Reno"] in [row[:3] for t in seen.tables for row in t]
    assert biz.p.press(seen.form("/answer-all"), "yes").status == 303
    now = biz.said()
    assert {i for i, (said, _) in now.items() if said == "yes"} == {CITIES.format(n) for n in (5, 13, 14)}
    assert now[CITIES.format(13)] == ("yes", "Reno") and biz.fake.writes() == 0
    seen = bulk(biz.p)
    assert "Saved: yes to 3 of company city." in seen.text
    assert not [f for f in seen.forms if f["action"] == "/answer-all"]  # nothing is left to answer that way


def test_all_of_a_field_can_be_left_as_it_is(biz: Messy) -> None:
    assert biz.p.press(bulk(biz.p).form("/answer-all"), "no").status == 303
    assert sum(said == "no" for said, _ in biz.said().values()) == 3


def test_an_old_page_can_not_answer_for_a_list_that_changed(biz: Messy) -> None:
    seen = bulk(biz.p)
    form = seen.form("/answer-all")
    assert biz.p.press(seen.details()[CITIES.format(13)], "no").status == 303
    before = biz.said()
    assert refused(biz.p.press(form, "yes"), 409, "this list changed since you opened the page")
    assert refused(biz.p.post("/answer-all", {**form["fields"], "field": "company tier", "answer": "yes"}), 409, "changed")
    assert refused(biz.p.post("/answer-all", {**form["fields"], "answer": "guess"}), 400, "That answer can't be read.")
    assert biz.said() == before


def test_a_press_waits_its_turn(biz: Messy) -> None:
    form = bulk(biz.p).form("/answer-all")
    with sync.lock(biz.desk.out / "writeback" / "acme" / "hubspot" / "writeback.lock"):
        assert refused(biz.p.press(form, "yes"), 409, "another program is using the lists")
    assert not any(said for said, _ in biz.said().values())


def test_an_empty_field_a_merge_can_fill_says_with_what(biz: Messy) -> None:
    assert "Empty, but hubspot:4 on merges.csv has Napa." in bulk(biz.p).text


def test_a_guess_is_a_question_with_its_own_answer(biz: Messy) -> None:
    seen, which = bulk(biz.p), "correct company hubspot:15 name"
    assert "Is it Dune Buggy Parts? We are not sure: the name is all in one kind of letter." in seen.text
    form = seen.details()[which]
    assert form["fields"]["change_to"] == "" and [v for _, v, _ in form["buttons"]] == ["guess", "yes", "no", "not sure"]
    assert biz.p.press(form, "yes").status == 409  # nothing was typed
    assert biz.said()[which] == ("", "")
    assert biz.p.press(form, "guess").status == 303
    assert biz.said()[which] == ("yes", "Dune Buggy Parts") and biz.fake.writes() == 0
    plain = bulk(biz.p).details()[CITIES.format(13)]
    assert biz.p.press({**plain, "buttons": [("answer", "guess", False)]}, "guess").status == 409  # there is no guess to take


def test_the_list_can_be_downloaded(biz: Messy) -> None:
    r = biz.p.get(f"/file/{worklist.FIXES}")
    rows = list(csv.DictReader(io.StringIO(r.body.decode("utf-8-sig"))))
    assert r.status == 200 and {x["change_to"] for x in rows if x["field"] == "city" and x["change_to"]} == {"Reno", "Las Vegas"}


def test_the_last_look_shows_the_first_and_counts_the_rest(biz: Messy, monkeypatch: pytest.MonkeyPatch) -> None:
    assert biz.p.press(bulk(biz.p).form("/answer-all"), "yes").status == 303
    monkeypatch.setattr(page_view, "CELLS", 1)
    seen = biz.ready("no", "no")
    assert "And 2 more, all in the records after, below." in seen.text


def test_a_long_list_says_how_many_more_there_are(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(page_view, "CELLS", 2)
    some = [worklist.Proposal(f"correct company hubspot:{n} city", "correct", "company", f"hubspot:{n}", f"<b>{n}</b>", "w",
                              "", field="city", value_now="reno", change_to="Reno") for n in range(5)]  # fmt: skip
    text = page_view.in_bulk(page_work.ready(some))
    assert "And 3 more, in the list to download." in text and "&lt;b&gt;1" in text and "<b>1" not in text
