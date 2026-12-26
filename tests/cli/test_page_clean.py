"""The page's Clean step against the made-up HubSpot account of `test_cleanup.py`, which can really lose data: what a
person reads on the page is what is sent, and nothing is sent without every screen in between."""

from __future__ import annotations

import csv
import json
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_import, page, page_view, page_work
from gtm_stack.cli.page_work import Work
from gtm_stack.core.client import Monitor, Response
from gtm_stack.crm_writeback import cleanup, desk, worklist
from gtm_stack.data import warehouse
from tests.cli.page_browser import Person, Seen
from tests.crm_writeback.people_world import Force, Hub, sf
from tests.crm_writeback.stress import ENV as ORG_ENV
from tests.crm_writeback.stress import SF_SETTINGS as ORG_SETTINGS
from tests.crm_writeback.stress import _json
from tests.crm_writeback.test_cleanup import SETTINGS, Desk, only, seed
from tests.crm_writeback.test_people import FIRM, Office, deal, human, person
from tests.crm_writeback.test_salesforce_merge import A, B, Shop
from tests.crm_writeback.test_writeback import ENV, HS

KEY = HS["token"].removeprefix("env:")
TOKEN = ENV[KEY]
CITY = "correct company hubspot:3 city"


class Business:
    """One business's computer: the made-up account, and the page open on it with the cleaning key pasted in."""

    def __init__(self, tmp: Path, *, key: bool = True) -> None:
        self.desk = Desk(tmp)
        self.desk.on()
        seed(self.desk.out, "hubspot", self.desk.fake.records["companies"], ("51",))
        self.fake = self.desk.fake
        self.waited: list[float] = []
        self.start(key=key)
        if key:
            self.lists()

    def start(self, *, key: bool = True) -> None:
        """The page, opened anew: whatever it held in memory is gone."""
        env = {KEY: TOKEN} if key else {}
        self.work = Work("acme", self.desk.out, self.desk.db, env, transport=self.fake, sleep=self.waited.append)
        self.p = Person(page.App(self.work))

    def lists(self) -> None:
        """What reading the CRM ends with (its own tests cover the read)."""
        records = self.desk.out / "crm" / "hubspot" / "records_to_fix.csv"
        records.write_text("record,record_id,name,problem\n", encoding="utf-8")
        self.work._lists("hubspot")

    def answer(self, *said: str, **details: str) -> None:
        for i, s in enumerate(said):
            assert self.p.press(self.p.see().questions()[i][1], s).status == 303
        for rid, value in details.items():
            form = self.p.see("/?details=1").details()[f"correct company hubspot:{rid[1:]} city"]
            assert self.p.press(form, "yes", change_to=value).status == 303

    def ready(self, *said: str, **details: str) -> Seen:
        """Answer, get it ready, and open the first of the two screens."""
        self.answer(*said, **details)
        assert self.p.press(self.p.see().form("/plan")).status == 303
        assert "Ready to look over" in self.p.wait().text
        self.p.approved()
        return self.p.see("/confirm")

    def sure(self, name: str = "Ana Ruiz") -> Seen:
        r = self.p.press(self.p.see("/confirm").form("/approve"), name=name)
        assert (r.status, r.headers["Location"]) == (303, "/sure"), r.body
        return self.p.see("/sure")

    def sent(self) -> list[tuple[str, str]]:
        """The merges HubSpot was sent: the record kept, the record merged into it."""
        return [(b["primaryObjectId"], b["objectIdToMerge"]) for r in self.fake.sent if r.url.endswith("/merge")
                for b in [json.loads(r.body or b"")]]  # fmt: skip


@pytest.fixture
def biz(tmp_path: Path) -> Business:
    return Business(tmp_path)


def refused(r: page.Reply, status: int, says: str) -> bool:
    return r.status == status and says in Seen(r.body.decode()).text


# --- the whole path -------------------------------------------------------------------------------------------------


def test_what_the_page_shows_is_what_hubspot_is_sent(biz: Business) -> None:
    seen = biz.p.see()
    shown = [tuple(x.removeprefix("hubspot:") for x in t["Record number"][:2]) for t, _ in seen.questions()]
    assert len(shown) == 2 and "0 of 2 answered" in seen.text
    seen = biz.ready("yes", "yes", c5="Las Vegas")
    assert "account" in seen.text and biz.fake.writes() == 0
    listed = re.findall(r"id (\d+)", " ".join(li for li in seen.text.split("merge ")[1:]))
    assert [(k, g) for g, k in zip(listed[::2], listed[1::2], strict=True)] == shown
    (changes,) = [t for t in seen.tables if t[0] == ["Record", "Detail", "Now", "After"]]
    assert changes[1:] == [["Cobalt Foods", "city", " Las  Vegas", "Las Vegas"]]
    (lost,) = [t for t in seen.tables if t[0] == ["Record", "Detail", "Stays", "Not kept"]]
    assert ["Alder Labs", "city", "Reno", "Sparks"] in lost
    seen = biz.sure()
    assert "MERGES ARE PERMANENT" in seen.text and "Nothing has changed yet." in seen.text
    assert "Permanently merge 2 pairs of companies and change 1 value in HubSpot" in seen.text
    assert biz.fake.writes() == 0
    assert biz.p.press(seen.form("/clean"), phrase="MERGE 2 AND CHANGE 1").status == 303
    seen = biz.p.wait()
    assert "HubSpot is cleaned." in seen.text and biz.sent() == shown
    assert ["merged", "2"] in seen.tables[0] and ["changed", "1"] in seen.tables[0]
    assert "Your CRM has changed since these lists were made" in seen.text and seen.questions() == []
    assert biz.fake.records["companies"]["5"]["city"] == "Las Vegas"
    for name in (cleanup.BEFORE_CSV, cleanup.AFTER_CSV, cleanup.RESULT_CSV, cleanup.LIVE_CSV):
        r = biz.p.get(f"/file/{name}")
        assert r.status == 200 and r.body.count(b"\n") > 1
    (biz.desk.out / "crm" / "hubspot" / "warehouse.db").unlink()
    seed(biz.desk.out, "hubspot", biz.fake.records["companies"])
    biz.lists()  # read again: the next round starts with the last one still in view
    assert "The last cleanup" in biz.p.see().text and biz.p.see().questions() == []


def test_the_record_that_stays_can_be_swapped(biz: Business) -> None:
    table, form = biz.p.see().questions()[0]
    keep, gone, _ = table["Record number"]
    r = biz.p.press(form, "swap")
    table, new = biz.p.see(r.headers["Location"]).questions()[0]
    assert table["Record number"][:2] == [gone, keep]
    assert not any(on for *_, on in new["buttons"])  # which one stays is not a yes
    assert refused(biz.p.press(form, "swap"), 409, "changed since you opened the page")  # a double click swaps once
    biz.p.press(new, "yes")
    assert biz.ready("yes").text.count("merge ") >= 1
    assert biz.p.press(biz.sure().form("/clean"), phrase="MERGE 1").status == 303
    biz.p.wait()
    assert biz.sent() == [(gone.removeprefix("hubspot:"), keep.removeprefix("hubspot:"))]


def test_no_and_not_sure_are_saved_and_never_merged(biz: Business) -> None:
    biz.answer("no", "not sure")
    seen = biz.p.see()
    assert "2 of 2 answered" in seen.text and "Say yes to at least one change first." in seen.text
    assert [p.decision for p in worklist.proposals(biz.work.folder("hubspot")) if p.kind == "merge"] == [
        "no", "not sure"]  # fmt: skip
    seen = biz.ready("no", "not sure", c3="Elko")
    assert "Companies that become one" not in seen.text and "Values that change" in seen.text
    seen = biz.sure()
    assert "Permanently change 1 value in HubSpot" in seen.text
    biz.p.press(seen.form("/clean"), phrase="CHANGE 1")
    biz.p.wait()
    assert biz.sent() == [] and biz.fake.records["companies"]["3"]["city"] == "Elko"


def test_a_detail_is_saved_as_typed_and_needs_a_value(biz: Business) -> None:
    seen = biz.p.see()
    assert "Fill in details (0 of" in seen.text
    form = seen.details()[CITY]
    assert refused(biz.p.press(form, "yes"), 409, "needs the right value")
    r = biz.p.press(form, "yes", change_to=" Elko ")
    assert r.status == 303 and r.headers["Location"].startswith("/?details=1#q-")
    assert biz.p.press(form, "yes", change_to="Elko").status == 303  # a double click is the same answer
    p = next(p for p in worklist.proposals(biz.work.folder("hubspot")) if p.id == CITY)
    assert (p.decision, p.change_to) == ("yes", "Elko")
    assert biz.p.see("/?details=1").details()[CITY]["fields"]["change_to"] == "Elko"
    biz.p.press(form, "yes", change_to='"><b x="')
    assert biz.p.see("/?details=1").details()[CITY]["fields"]["change_to"] == '"><b x="'


# --- nothing without every step -------------------------------------------------------------------------------------


def test_each_screen_needs_the_one_before(biz: Business) -> None:
    assert refused(biz.p.get("/file/before.csv"), 404, "not there yet")
    for target in ("/confirm", "/sure"):
        assert refused(biz.p.get(target), 409, "get it ready again")
    for target in ("/approve", "/clean"):
        assert refused(biz.p.post(target, {"digest": "x", "name": "Ana Ruiz", "phrase": "MERGE 1"}), 409, "ready again")
    seen = biz.ready("yes")
    assert biz.p.get("/sure").headers["Location"] == "/confirm"
    digest = seen.form("/approve")["fields"]["digest"]
    assert refused(biz.p.post("/clean", {"digest": digest, "phrase": "MERGE 1"}), 409, "not what the approver")
    assert refused(biz.p.post("/approve", {"digest": "0" * 64, "name": "Ana Ruiz"}), 409, "not the list you were")
    for name in ("", "yes", "Ana"):
        r = biz.p.press(seen.form("/approve"), name=name)
        assert refused(r, 409, "your full name")
    clean = biz.sure("  ana   ruiz ").form("/clean")
    for typed in ("", "yes", "merge 1", "MERGE 2"):
        assert refused(biz.p.press(clean, phrase=typed), 409, "not confirmed")
    assert refused(biz.p.post("/clean", {"digest": "0" * 64, "phrase": "MERGE 1"}), 409, "not what the approver")
    assert refused(biz.p.post("/clean", {"phrase": "MERGE 1"}), 409, "not what the approver")
    assert biz.fake.writes() == 0
    assert biz.p.press(clean, phrase="MERGE 1").status == 303
    biz.p.wait()
    assert refused(biz.p.press(clean, phrase="MERGE 1"), 409, "get it ready again")  # pressed twice, done once
    assert len(biz.sent()) == 1


@pytest.mark.parametrize("how", ["page", "file"])
def test_an_answer_changed_after_it_was_ready_starts_over(biz: Business, how: str) -> None:
    biz.ready("yes", "yes")
    clean = biz.sure().form("/clean")
    if how == "page":
        biz.answer("no")
        assert "Look over every change" not in biz.p.see().text
    else:
        path = biz.work.folder("hubspot") / worklist.MERGES
        path.write_text(path.read_text(encoding="utf-8").replace("yes,", "no,", 1), encoding="utf-8")
    assert refused(biz.p.press(clean, phrase="MERGE 2"), 409, "answers changed") and biz.fake.writes() == 0


def test_getting_it_ready_again_needs_the_approver_again(biz: Business) -> None:
    biz.ready("yes")
    clean = biz.sure().form("/clean")
    biz.p.press(biz.p.see().form("/plan"))
    biz.p.wait()
    assert refused(biz.p.press(clean, phrase="MERGE 1"), 409, "has not been asked about this") and biz.fake.writes() == 0
    biz.p.approved()
    assert refused(biz.p.press(clean, phrase="MERGE 1"), 409, "not what the approver") and biz.fake.writes() == 0


def test_a_saved_copy_that_changed_is_never_applied(biz: Business) -> None:
    biz.ready("yes")
    clean = biz.sure().form("/clean")
    assert biz.work.ready is not None
    path = biz.work.folder("hubspot") / "runs" / biz.work.ready.run_id / cleanup.AFTER_CSV
    path.write_text(path.read_text(encoding="utf-8") + "x", encoding="utf-8")
    r = biz.p.press(clean, phrase="MERGE 1")
    assert r.status == 409 and biz.fake.writes() == 0


def test_a_yes_that_cannot_be_merged_says_why(biz: Business) -> None:
    biz.fake.records["companies"]["2"]["hs_parent"] = "x"
    biz.fake.links["2"]["companies"] = ["1"]
    seen = biz.ready("yes", "yes")
    assert "Not merged, although you said yes" in seen.text
    biz.answer("yes", "no")
    biz.p.press(biz.p.see().form("/plan"))
    seen = biz.p.wait()
    assert "Nothing is left to change. Not merging" in seen.text and biz.work.ready is None


def test_a_value_someone_changed_since_and_merges_over_the_limit_are_told(tmp_path: Path) -> None:
    biz = Business(tmp_path)
    with biz.desk.conn() as conn:
        conn.execute("UPDATE integrations SET settings = replace(settings, '\"max_merges\": \"10\"', '\"max_merges\": \"1\"')")
    biz.answer("yes", "yes", c5="Las Vegas")
    biz.fake.records["companies"]["5"]["city"] = "Henderson"
    biz.p.press(biz.p.see().form("/plan"))
    biz.p.wait()
    biz.p.approved()
    seen = biz.p.see("/confirm")
    assert "Not changed, although you said yes" in seen.text and "Cobalt Foods (id 5), city" in seen.text
    assert "1 more merge(s) with a yes wait for the next cleanup" in seen.text and seen.text.count("merge company '") == 1
    assert "Values that change" not in seen.text


# --- while it runs, and when it breaks ------------------------------------------------------------------------------


def test_while_it_cleans_the_page_counts_and_nothing_else_runs(biz: Business) -> None:
    going, go = threading.Event(), threading.Event()

    def pause() -> None:
        going.set()
        go.wait(10)

    biz.fake.on_merge = pause
    biz.ready("yes", "yes")
    biz.p.press(biz.sure().form("/clean"), phrase="MERGE 2")
    assert going.wait(10)
    seen = biz.p.see()
    assert "Cleaning HubSpot" in seen.text and "0 of 2 changes done" in seen.text and seen.forms == []
    for target in ("/confirm", "/sure"):
        assert refused(biz.p.get(target), 409, "still working")
    for target in ("/close", "/clean", "/plan", "/answer", "/check"):
        assert refused(biz.p.post(target, {}), 409, "still working")
    biz.fake.on_merge = None
    go.set()
    assert "HubSpot is cleaned." in biz.p.wait().text and len(biz.sent()) == 2


def test_progress_that_cannot_be_read_is_left_out(biz: Business) -> None:
    assert biz.work.progress() is None
    biz.work.job = page_work.Job("Cleaning HubSpot", 0.0, "20261219T120000Z-1a2b3c")
    assert biz.work.progress() is None and "changes done" not in biz.p.see().text


def test_a_merge_with_no_clear_answer_is_checked_not_sent_again(
        biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    biz.fake.trouble, real = "503", biz.fake.send
    biz.ready("yes")
    monkeypatch.setattr(biz.fake, "send", lambda request, timeout: (  # after the merge nothing can be read
        Response(401, {}, b"{}") if biz.sent() else real(request, timeout)))
    biz.p.press(biz.sure().form("/clean"), phrase="MERGE 1")
    seen = biz.p.wait()
    monkeypatch.setattr(biz.fake, "send", real)
    assert "It stopped early" in seen.text and "need a look" in seen.text and "--check" not in seen.text
    assert len(biz.sent()) == 1
    biz.start(key=False)  # the page was closed: checking needs the key again
    check = biz.p.see()
    assert [f["action"] for f in check.forms if f["action"] in ("/check", "/key")] == ["/key"]
    run = biz.work.last("hubspot")
    assert run is not None
    assert refused(biz.p.post("/check", {"run": run.run_id}), 400, "needs the cleaning key")
    assert refused(biz.p.post("/check", {"run": "other"}), 400, "no such cleanup")
    assert biz.p.press(check.form("/key"), token=f" {TOKEN} ").status == 303
    biz.p.press(biz.p.see().form("/check"))
    seen = biz.p.wait()
    assert "still need a look" in seen.text and "wait 10 minutes" in seen.text  # it could still land
    monkeypatch.setattr(wb, "SETTLE_MINUTES", 0)
    biz.p.press(biz.p.see().form("/check"))
    assert "is clear" in biz.p.wait().text and len(biz.sent()) == 1


def test_a_check_that_settles_nothing_says_so(biz: Business) -> None:
    biz.fake.trouble = "loses"
    biz.ready("yes")
    biz.p.press(biz.sure().form("/clean"), phrase="MERGE 1")
    seen = biz.p.wait()
    assert "1 change(s) need a look" in seen.text
    biz.p.press(seen.form("/check"))
    assert "Checked: 1 change(s) still need a look" in biz.p.wait().text


def test_a_cleanup_cut_off_part_way_is_checked_before_anything_else(biz: Business) -> None:
    def cut() -> None:
        raise KeyboardInterrupt

    biz.fake.on_merge = cut
    biz.ready("yes", "yes")
    clean = biz.sure().form("/clean")["fields"]["digest"]
    assert biz.work.ready is not None
    run = biz.work.ready.run_id
    with pytest.raises(KeyboardInterrupt), biz.work._desk("hubspot") as d:
        d.apply(run, name="Ana Ruiz", phrase="MERGE 2", digest=clean, user="x")
    biz.fake.on_merge = None
    biz.start()
    seen = biz.p.see()
    assert "cut off before it finished" in seen.text and seen.questions() == []
    assert not [f for f in seen.forms if f["action"] == "/plan"]
    biz.p.press(seen.form("/check"))
    seen = biz.p.wait()
    assert "cut off" not in seen.text and "is clear" in seen.text and len(biz.sent()) == 1


def test_a_crm_that_stops_answering_changes_nothing(biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:
    biz.answer("yes")
    monkeypatch.setattr(biz.fake, "send", lambda *_: Response(500, {}, b"{}"))
    biz.p.press(biz.p.see().form("/plan"))
    assert "A CRM read failed" in biz.p.wait().text and biz.work.ready is None


def _raise(err: Exception) -> Callable[..., Any]:
    def go(*_: Any, **kw: Any) -> Any:
        raise err

    return go


# --- keys, and where cleaning is not turned on ----------------------------------------------------------------------


def test_the_cleaning_key_is_asked_for_held_and_never_saved(tmp_path: Path) -> None:
    b = Business(tmp_path, key=False)
    b.lists()  # no key yet: duplicates only
    seen = b.p.see()
    assert "Fill in details" not in seen.text and "which never saves it" in seen.text
    assert refused(b.p.press(seen.form("/key"), token="  "), 400, "Paste the key first")
    assert b.p.press(seen.form("/key"), token="wrong").status == 303
    b.answer("yes")
    assert b.p.press(b.p.see().form("/plan")).status == 303
    b.p.wait()
    assert b.p.press(b.p.see().form("/key"), token=TOKEN).status == 303
    assert TOKEN not in b.p.see().text
    assert "Ready to look over" not in b.p.see().text
    b.ready()
    for f in tmp_path.rglob("*"):
        assert not f.is_file() or TOKEN.encode() not in f.read_bytes()


def test_one_hubspot_key_reads_and_cleans(biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:
    used: list[tuple[str, dict[str, str]]] = []

    def main(args: list[str], *, env: dict[str, str], **kw: Any) -> int:
        used.append((args[1], env))
        return 0

    monkeypatch.setattr(crm_import, "main", main)
    biz.work.env.clear()
    assert "held until you close this page" in biz.p.see("/?from=hubspot").text
    biz.p.post("/read", {"crm": "hubspot", "HUBSPOT_TOKEN": TOKEN})
    seen = biz.p.wait()
    assert used[0][1]["HUBSPOT_TOKEN"] == TOKEN and biz.work.keys("hubspot") == ({"token": KEY}, True)
    assert "Fill in details" in seen.text and TOKEN not in seen.text


def test_details_that_cannot_be_looked_up_do_not_stop_the_duplicates(
        biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(desk.Desk, "make_lists", _raise(wb.WritebackError("no luck")))
    assert biz.work._lists("hubspot") == "Missing details could not be looked up: no luck."
    assert len(biz.p.see().questions()) == 2 and "Fill in details" not in biz.p.see().text


def test_an_answered_detail_is_kept_when_details_cannot_be_looked_up(
        biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    biz.answer(c3="Elko")
    before = next(p for p in worklist.proposals(biz.work.folder("hubspot")) if p.id == CITY)
    monkeypatch.setattr(desk.Desk, "make_lists", _raise(wb.WritebackError("no luck")))
    biz.lists()
    (left,) = [p for p in worklist.proposals(biz.work.folder("hubspot")) if p.kind == "correct"]
    assert left == before and (left.decision, left.change_to) == ("yes", "Elko")
    # The manager is still told that a person typed it, not that our lists back it up.
    (change,) = worklist.read(biz.work.folder("hubspot"), "hubspot")[2]
    assert (change.value, change.why, change.sure) == ("Elko", "typed by whoever answered the list", False)


def test_an_answer_whose_row_was_mixed_up_in_a_spreadsheet_is_not_carried_over(
        biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    biz.answer(c3="Elko")
    file = biz.work.folder("hubspot") / worklist.FIXES
    name = next(p.name for p in worklist.proposals(file.parent) if p.id == CITY)
    file.write_text(file.read_text(encoding="utf-8-sig").replace(name, "Someone Else"), encoding="utf-8")
    monkeypatch.setattr(desk.Desk, "make_lists", _raise(wb.WritebackError("no luck")))
    biz.lists()
    assert not [p for p in worklist.proposals(file.parent) if p.kind == "correct"]


def test_answers_outlive_a_new_list_when_nothing_about_them_changed(biz: Business) -> None:
    (one, first), _ = biz.p.see().questions()
    biz.p.press(first, "swap")
    biz.answer("yes", "not sure", c3="Elko")
    biz.lists()
    again = biz.p.see()
    assert again.questions()[0][0]["Record number"][:2] == one["Record number"][1::-1]
    assert [next(v for _, v, on in f["buttons"] if on) for _, f in again.questions()] == ["yes", "not sure"]
    assert biz.p.see("/?details=1").details()[CITY]["fields"]["change_to"] == "Elko"


def test_a_business_without_cleaning_turned_on_is_told(tmp_path: Path) -> None:
    b = Business(tmp_path)
    for spoil in ("UPDATE integrations SET enabled = 0", "DELETE FROM integrations"):
        with b.desk.conn() as conn:
            conn.execute(spoil)
        seen = b.p.see()
        assert "Cleaning HubSpot is not turned on yet" in seen.text
        assert not [f for f in seen.forms if f["action"] in ("/plan", "/key")]
        assert refused(b.p.post("/key", {"token": "x"}), 400, "Paste the key")
    b.work.db = tmp_path / "none.db"
    assert "not turned on yet" in b.p.see().text and b.work.last("hubspot") is None


def test_salesforce_is_cleaned_from_the_page_too(tmp_path: Path) -> None:
    d, shop = Desk(tmp_path), Shop()
    with d.conn() as conn:
        ig.connect(conn, "acme", "salesforce-write", {"token": "env:GTM_ACME_HS"}, settings=ORG_SETTINGS)
        assert ig.test(conn, "acme", "salesforce-write", transport=shop, audit=guard.ListAudit(), monitor=Monitor(),
                       env=ORG_ENV)[0]  # fmt: skip
        ig.enable(conn, "acme", "salesforce-write")
    seed(d.out, "salesforce", {A: {"name": "Alder Labs", "domain": "alder.example"},
                               B: {"name": "ALDER  LABS", "domain": "alder.example"}})  # fmt: skip
    (d.out / "crm" / "salesforce" / "records_to_fix.csv").write_text("record,record_id,name,problem\n")
    work = Work("acme", d.out, d.db, {}, transport=shop)
    p = Person(page.App(work))
    work._lists("salesforce")
    p.press(p.see().form("/key"), token=ORG_ENV["GTM_ACME_HS"])
    work._lists("salesforce")
    p.press(p.see().questions()[0][1], "yes")
    p.press(p.see().form("/plan"))
    p.wait()
    p.approved()
    r = p.press(p.see("/confirm").form("/approve"), name="Ana Ruiz")
    seen = p.see(r.headers["Location"])
    assert "salesforce can't separate them" in seen.text and "hubspot" not in seen.text.lower()
    p.press(seen.form("/clean"), phrase="MERGE 1")
    assert "Salesforce is cleaned." in p.wait().text
    assert B not in shop.co and shop.co[A]["Score__c"] == "5.0"


def app_desk(tmp_path: Path) -> tuple[Work, Person, Shop]:
    """Salesforce, cleaned with the app's own id and secret."""
    d, shop = Desk(tmp_path), Shop()
    shop.answers["/services/oauth2/token"] = _json({"access_token": ORG_ENV["GTM_ACME_HS"]})
    with d.conn() as conn:
        ig.connect(conn, "acme", "salesforce-write", settings=ORG_SETTINGS,
                   secret_refs={"client_id": "env:GTM_ACME_ID", "client_secret": "env:GTM_ACME_PASS"})  # fmt: skip
        assert ig.test(conn, "acme", "salesforce-write", transport=shop, audit=guard.ListAudit(), monitor=Monitor(),
                       env={"GTM_ACME_ID": "app-id", "GTM_ACME_PASS": "app-pass"})[0]  # fmt: skip
        ig.enable(conn, "acme", "salesforce-write")
    seed(d.out, "salesforce", {A: {"name": "Alder Labs", "domain": "alder.example"},
                               B: {"name": "ALDER  LABS", "domain": "alder.example"}})  # fmt: skip
    (d.out / "crm" / "salesforce" / "records_to_fix.csv").write_text("record,record_id,name,problem\n")
    work = Work("acme", d.out, d.db, {}, transport=shop)
    work._lists("salesforce")
    return work, Person(page.App(work)), shop


def test_an_app_that_signs_in_itself_is_asked_for_by_both_its_names(tmp_path: Path) -> None:
    work, p, _ = app_desk(tmp_path)
    form = p.see().form("/key")
    assert "Consumer key" in p.see().text and "Consumer secret" in p.see().text and "Cleaning key" not in p.see().text
    assert refused(p.press(form, client_id="app-id", client_secret=" "), 400, "Paste the key first")
    assert not work.keys("salesforce")[1] and not work.env
    assert not Work("acme", work.out, work.db, {"GTM_ACME_ID": "app-id"}).keys("salesforce")[1]  # one of the two
    after = page_view.result("salesforce", page_work.Last("r1", {}, {}, open=True), key=False, asked=page_view.KEY_NAMES)
    assert "Consumer key" in after and "Consumer secret" in after
    p.press(form, client_id=" app-id ", client_secret="app-pass")
    assert work.env == {"GTM_ACME_ID": "app-id", "GTM_ACME_PASS": "app-pass"} and work.keys("salesforce")[1]
    p.press(p.see().questions()[0][1], "yes")
    p.press(p.see().form("/plan"))
    assert "Ask Ana Ruiz" in p.wait().text and "Look over every change" in p.approved().text


def test_the_app_pasted_to_read_salesforce_also_cleans_it(tmp_path: Path) -> None:
    work, _, _ = app_desk(tmp_path)
    work.env["GTM_ACME_ID"] = "app-id"
    work._go = lambda *a, **k: None  # type: ignore[method-assign]  # what is held is the question here, not the read
    work.read("salesforce", {"SALESFORCE_CLIENT_SECRET": " app-pass "})
    assert work.env == {"GTM_ACME_ID": "app-id", "GTM_ACME_PASS": "app-pass"} and work.keys("salesforce")[1]


def test_what_reads_salesforce_is_never_taken_for_an_access_token(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    with d.conn() as conn:
        ig.connect(conn, "acme", "salesforce-write", {"token": "env:GTM_ACME_HS"}, settings=ORG_SETTINGS)
        conn.execute("UPDATE integrations SET enabled = 1, status = 'ok'")
    work = Work("acme", d.out, d.db, {"GTM_ACME_HS": "held"}, transport=Shop())
    work._go = lambda *a, **k: None  # type: ignore[method-assign]
    work.read("salesforce", {"SALESFORCE_CLIENT_ID": "app-id", "SALESFORCE_CLIENT_SECRET": "app-pass"})
    assert work.env == {"GTM_ACME_HS": "held"}


def test_an_unlocked_file_error_is_told_without_the_path(biz: Business, monkeypatch: pytest.MonkeyPatch) -> None:
    form = biz.p.see().questions()[0][1]
    monkeypatch.setattr(os, "open", _raise(PermissionError("/secret/path")))
    r = biz.p.press(form, "yes")
    assert r.status == 500 and b"secret" not in r.body


def test_each_step_leaves_a_health_record(biz: Business) -> None:
    biz.ready("yes")
    rows = [f for f in (biz.desk.out / "health").rglob("*") if f.is_file()]
    assert rows and b"crm-cleanup" in b"".join(f.read_bytes() for f in rows)


def test_the_answers_in_the_file_are_the_ones_on_the_page(biz: Business) -> None:
    biz.answer("yes", "no")
    with (biz.work.folder("hubspot") / worklist.MERGES).open(encoding="utf-8-sig", newline="") as f:
        assert [r["decision"] for r in csv.DictReader(f)] == ["yes", "no"]


# --- people and deals -----------------------------------------------------------------------------------------------


def _people(tmp: Path, crm: str, not_read: str | None = None) -> tuple[Office[Any], Person, Work]:
    """The page on a CRM where one person is twice, in HubSpot beside one deal twice and in Salesforce one lead."""
    world = Hub() if crm == "hubspot" else Force()
    office = Office[Any](world, tmp)
    if isinstance(world, Hub):
        world.recs["accounts"] = {"1": {"name": "Alder Labs"}}
        for i in ("1", "2"):
            world.recs["contacts"][i] = person(phone="212-555-0101" if i == "1" else "")
            world.recs["opportunities"][i] = deal()
            world.tie(("opportunities", i), ("accounts", "1"))
    else:
        world.recs["accounts"] = {FIRM: {"Name": "Alder Labs"}}
        for n in (1, 2):
            world.recs["contacts"][sf("contacts", n)] = human()
            world.recs["leads"][sf("leads", n)] = human(at="", Company="Birch", IsConverted="false")
    office.sync()
    if not_read is not None:
        conn = warehouse.connect(office.out / "crm" / crm / "warehouse.db")
        with conn:
            conn.execute("INSERT INTO crm_reads (crm, at, no_calls_read, not_read) VALUES (?, 'x', 1, ?)", (crm, not_read))
        conn.close()
    work = Work("acme", office.out, office.db, ORG_ENV, transport=world, sleep=lambda s: None)
    (office.out / "crm" / crm / "records_to_fix.csv").write_text("record,record_id,name,problem\n", encoding="utf-8")
    work._lists(crm)
    return office, Person(page.App(work)), work


def test_the_page_says_when_the_leads_were_not_read(tmp_path: Path) -> None:
    _, who, _ = _people(tmp_path, "salesforce", '{"leads": []}')
    assert "The leads were NOT looked at, so duplicates among them are missing here" in who.see().text


@pytest.mark.parametrize(("crm", "kinds", "button", "told"), [
    ("hubspot", ["Same person: merge", "Same deal: merge"],
     "Permanently merge 1 pair of contacts and merge 1 pair of deals in HubSpot", False),
    ("salesforce", ["Same person: merge", "Same lead: merge"],
     "Permanently merge 1 pair of contacts and merge 1 pair of leads in Salesforce", True)])  # fmt: skip
def test_people_and_deals_are_asked_about_and_merged(
        crm: str, kinds: list[str], button: str, told: bool, tmp_path: Path) -> None:  # fmt: skip
    office, who, _ = _people(tmp_path, crm)
    seen = who.see()
    assert [k for k in kinds if k in seen.text] == kinds and len(seen.questions()) == 2
    assert ("no way to merge two deals" in seen.text) is told
    assert "ana@a.example" in seen.text and "at Alder Labs" in seen.text
    for n in range(2):
        assert who.press(who.see().questions()[n][1], "yes").status == 303
    who.press(who.see().form("/plan"))
    who.wait()
    who.approved()
    seen = who.see("/confirm")
    assert "Records that become one" in seen.text and seen.text.count("merge contact ") == 1
    who.press(seen.form("/approve"), name="Ana Ruiz")
    seen = who.see("/sure")
    assert button in seen.text and office.w.writes == 0
    assert who.press(seen.form("/clean"), phrase="MERGE 2").status == 303
    who.wait()
    assert [m["obj"] for m in office.w.merged] == ["contacts", "opportunities" if crm == "hubspot" else "leads"]


# --- a long list, and a trial of it ------------------------------------------------------------------------------------


def _many(tmp_path: Path, n: int, **more: tuple[str, str]) -> Business:
    """`n` pairs of companies, all with a yes."""
    biz = Business(tmp_path, key=False)
    biz.desk.on({**SETTINGS, "max_merges": "all"})
    only(biz.desk, **{f"c{i + 1000 * k}": (f"Firm {i}", f"firm{i}.example") for i in range(1, n + 1) for k in (0, 1)}, **more)
    biz.start()
    biz.lists()
    biz.desk.edit(worklist.MERGES, lambda r: r.update(decision="yes"))
    biz.p.press(biz.p.see().form("/plan"))
    biz.p.wait()
    biz.p.approved()
    return biz


def test_a_trial_from_the_page_then_the_rest(tmp_path: Path) -> None:
    biz = _many(tmp_path, 12)
    seen = biz.sure()
    assert "We suggest a small trial first. Type TRY 10 instead, and only 10 merges are made" in seen.text
    assert biz.p.press(seen.form("/clean"), phrase="TRY 10").status == 303
    seen = biz.p.wait()
    assert "The trial is done. Open the merged records in your CRM" in seen.text and biz.fake.merges == 10
    assert "2 merges still to do" in seen.text and "Or leave those" in seen.text
    page_ = biz.p.get("/").body.decode()
    assert page_.count('<a href="https://app.hubspot.com/contacts/4242/record/0-2/') == 10
    old = seen.form("/go-on")
    assert refused(biz.p.post("/go-on", {"run": "other"}), 400, "no such cleanup to go on with")
    biz.start(key=False)
    assert refused(biz.p.post("/go-on", old["fields"]), 400, "needs the cleaning key")
    assert biz.p.press(biz.p.see().form("/key"), token=TOKEN).status == 303
    r = biz.p.press(biz.p.see().form("/go-on"))
    assert (r.status, r.headers["Location"]) == (303, "/confirm")
    seen = biz.p.see("/confirm")
    assert seen.text.count("merge company '") == 2
    seen = biz.sure()
    assert "goes on with a cleanup that stopped: 10 of its 12 merges" in seen.text and "small trial" not in seen.text
    assert biz.p.press(seen.form("/clean"), phrase="MERGE 2").status == 303
    assert "HubSpot is cleaned" in biz.p.wait().text and biz.fake.merges == 12 and len(set(biz.sent())) == 12
    assert refused(biz.p.post("/go-on", old["fields"]), 400, "no such cleanup to go on with")


def test_a_long_list_is_cut_on_the_screen_and_whole_in_a_file(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(page_view, "LISTED", 5)
    monkeypatch.setattr(page_view, "CELLS", 1)
    biz = _many(tmp_path, 6, c90=("Zed", "zed.example"), c91=("Zed Europe", "zed.example"), c92=("Yew", "yew.example"),
                c93=("Yew Europe", "yew.example"))  # fmt: skip
    seen = biz.p.see("/confirm")
    assert seen.text.count("merge company '") == 5 and "CHECK FIRST" in seen.text and "And 3 more. " in seen.text
    (lost,) = [t for t in seen.tables if t[0] == ["Record", "Detail", "Stays", "Not kept"]]
    assert len(lost) == 2 and "And 1 more, all in the records after" in seen.text
    assert biz.p.get(f"/file/{desk.PLANNED}").body.count(b"\r\n") == 9  # a line for each, and the names on top


def test_the_page_says_why_it_waits(biz: Business) -> None:
    seen: list[str] = []
    biz.work.sleep = lambda s: seen.append(biz.p.see().text)
    biz.ready("yes", "yes")
    real, busy = biz.fake.send, [1]

    def send(request: Any, timeout: float) -> Response:
        if request.url.endswith("/merge") and busy:
            return Response(429, {}, b"{}" if busy.pop() else b"")
        return real(request, timeout)

    biz.fake.send = send  # type: ignore[method-assign]
    biz.p.press(biz.sure().form("/clean"), phrase="MERGE 2")
    after = biz.p.wait()
    assert any("The CRM takes no more calls for now" in x and "Trying again in 1 minute" in x for x in seen), seen
    assert "HubSpot is cleaned" in after.text and biz.fake.merges == 2
