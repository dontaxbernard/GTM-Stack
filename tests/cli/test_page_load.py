"""The page's screens for loading files into the CRM, pressed the way a person would. Everything here is made up."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.cli import page, page_load
from gtm_stack.cli import page_view as view
from gtm_stack.cli.page_work import Work
from gtm_stack.core.client import Response
from gtm_stack.crm_writeback import load_run
from tests.cli.page_browser import Person, Seen, upload
from tests.crm_writeback.load_desk import APPROVER, ENV, Office, csv_text
from tests.crm_writeback.test_load_matching import ANA, BOTH, DEAL
from tests.crm_writeback.test_load_run import people

BO = ANA | {"First Name": "Bo", "Email": "bo@birch.example"}


def open_page(o: Office, env: dict[str, str] | None = None) -> Person:
    given = dict(ENV if env is None else env)
    return Person(page.App(Work("acme", o.home, o.home / "warehouse.db", given, transport=o.w, sleep=o.naps.append)))


def choose(p: Person, text: str, crm: str, name: str = "leads.csv", **fields: str) -> page.Reply:
    kind, body = upload({name: text.encode()}, {"crm": crm, **fields})
    return p.post("/load/files", body, kind)


def after(p: Person, target: str = "/load") -> Seen:
    while p.app.work.running():
        time.sleep(0.001)
    return p.see(target)


def read(p: Person, text: str, crm: str, **fields: str) -> Seen:
    r = choose(p, text, crm, **fields)
    assert (r.status, r.headers.get("Location")) == (303, "/load"), r.body
    return after(p)


def sign(p: Person) -> page.Reply:
    """The approver's two screens."""
    seen = p.see("/load/confirm")
    r = p.press(seen.form("/load/approve"), name=APPROVER)
    assert r.headers["Location"] == "/load/sure"
    seen = p.see("/load/sure")
    phrase = seen.text.split("To go ahead, type ")[1].split("Permanently")[0]
    phrase = phrase.split("Add ")[0].split("Change ")[0].strip()
    return p.press(seen.form("/load/go"), phrase=phrase)


def test_the_first_page_offers_it_only_where_it_is_turned_on(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    assert "/load?crm=hubspot" in open_page(o).see().links
    o.set(max_adds="")
    p = open_page(o)
    assert not [x for x in p.see().links if x.startswith("/load")]
    for r in (p.get("/load?crm=hubspot"), p.get("/load"), choose(p, csv_text(ANA), "hubspot"),
              choose(p, csv_text(ANA), "salesforce"), p.post("/load/check", {"crm": "../x"})):
        assert (r.status, b"is not turned on" in r.body) == (400, True)


def test_saved_data_of_another_version_is_said_and_left_alone(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    conn = sqlite3.connect(tmp_path / "warehouse.db")
    with conn:
        conn.execute("UPDATE schema_migrations SET sha256 = 'x'")
    conn.close()
    said = open_page(o).get("/")
    assert (said.status, b"made by another version of GTM Stack" in said.body) == (500, True)


@BOTH
def test_from_the_files_to_every_record_in(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.person("Anna", email="ana@birch.example", at=o.firm(trade="Steel"))
    p = open_page(o)
    assert "Choose your files" in p.see(f"/load?crm={crm}").text
    seen = read(p, csv_text(BO | {"Shoe Size": "42", "Industry": "Foods", "Country": "Peru"}, ANA, DEAL), crm)
    for words in ("Nothing has changed yet", "Rows that need your answer (0 of 1 answered)", "Columns that are not",
                  "Shoe Size", "1 value(s) differ from"):
        assert words in seen.text, seen.text
    assert seen.tables[0][1:] == [["Companies", "0", "1", "0", "0"], ["People", "1", "0", "1", "0"],
                                  ["Deals", "1", "0", "0", "0"]]  # fmt: skip
    r = p.press(next(f for f in seen.forms if f["action"] == "/load/answer"), "same")
    assert r.headers["Location"].startswith(f"/load?crm={crm}&page=1#q-")
    seen = p.see(r.headers["Location"])
    assert ("answer", "same", True) in [b for f in seen.forms for b in f["buttons"]]
    assert p.get("/load/confirm").status == 409  # the answer came after the plan
    assert p.press(seen.form("/load/again")).status == 303
    assert "Look over every change" in after(p).text
    assert o.w.creates == 0
    assert sign(p).status == 303
    seen = after(p)
    assert "Your files are in" in seen.text
    assert ["Added", "2"] in seen.tables[-1]
    assert (len(o.w.recs["contacts"]), len(o.w.recs["opportunities"])) == (2, 1)
    for name in (load_run.RESULT_CSV, load_run.ADDED_CSV, load_run.BEFORE_CSV):
        r = p.get(f"/load/file?crm={crm}&name={name}")
        assert (r.status, r.headers["Content-Type"]) == (200, "text/csv; charset=utf-8")


def test_the_key_is_asked_for_and_held(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o, {})
    seen = p.see("/load?crm=hubspot")
    assert "Loading files needs the HubSpot key" in seen.text
    r = p.press(seen.form("/key"), token=ENV["GTM_ACME_KEY"])
    assert r.headers["Location"] == "/load?crm=hubspot"
    seen = p.see(r.headers["Location"])
    assert "Choose your files" in seen.text
    assert ENV["GTM_ACME_KEY"] not in p.get("/load?crm=hubspot").body.decode()
    assert p.post("/key", {"load": "x", "token": "y"}).status == 400


def test_the_ticks_reach_the_plan(tmp_path: Path) -> None:
    o = Office("salesforce", tmp_path)
    o.person(email="ana@birch.example", at=o.firm(trade="Steel"))
    p = open_page(o)
    text = csv_text(ANA | {"Industry": "Foods", "Phone": "415-555-0101"}, DEAL | {"Amount": "€5"})
    seen = read(p, text, "salesforce")
    assert "Not loaded" in seen.text
    assert p.app.loads.ready is not None
    assert p.app.loads.ready.changes == 0
    read(p, text, "salesforce", replace_accounts_industry="yes", details="yes", currency=" EUR ", dates="mdy")
    ready = p.app.loads.ready
    assert (ready.changes, ready.answers["opportunities", "add"], p.app.loads.options.dates) == (2, 1, "mdy")
    seen = p.see("/load/confirm")
    assert ["Birch Labs", "Industry", "Steel", "Foods"] in seen.tables[0]
    assert sign(p).status == 303
    after(p)
    assert o.all("accounts")[0]["trade"] == "Foods"


@pytest.mark.parametrize(("fields", "files", "says"), [
    ({"dates": "ymd"}, {"Close Date": "03/04/2026"}, "Choose what such a date means"),
    ({}, {"Close Date": "2026-03-04"}, ""),
])  # fmt: skip
def test_what_a_command_would_say_is_said_for_the_page(tmp_path: Path, fields: dict[str, str], files: dict[str, str],
                                                       says: str) -> None:  # fmt: skip
    p = open_page(Office("hubspot", tmp_path))
    seen = read(p, csv_text(DEAL | files), "hubspot", **fields)
    assert says in seen.text
    assert "--" not in seen.text


def test_with_nothing_to_do_there_is_no_button(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    o.person(email="ana@birch.example", at=o.firm())
    seen = read(open_page(o), csv_text(ANA), "hubspot")
    assert "There is nothing to add or change." in seen.text
    assert "/load/confirm" not in seen.links


def test_someone_who_said_no_and_is_not_loaded_is_pointed_out(tmp_path: Path) -> None:
    o = Office("salesforce", tmp_path)
    o.w.hidden = {"HasOptedOutOfEmail", "DoNotCall"}
    seen = read(open_page(o), csv_text(ANA | {"Do Not Contact": "yes"}), "salesforce")
    assert "1 row(s) that ask to be left alone are not loaded" in seen.text


def test_many_questions_are_pages_and_each_answer_leads_to_the_next(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    at = o.firm()
    rows = []
    for i in range(page.PER_PAGE + 2):
        o.person(f"Bo{i}", "Lee", f"p{i}@birch.example", at)
        rows.append(ANA | {"First Name": f"Al{i}", "Email": f"p{i}@birch.example"})
    p = open_page(o)
    seen = read(p, csv_text(*rows), "hubspot")
    assert "Page 1 of 2" in seen.text
    assert "/load?crm=hubspot&page=2" in seen.links
    seen = p.see("/load?crm=hubspot&page=2")
    first, last = [f for f in seen.forms if f["action"] == "/load/answer" and ("answer", "new", False) in f["buttons"]]
    p.press(first, "new")
    r = p.press(last, "new")
    assert "page=1#" in r.headers["Location"]  # round to the first with no answer
    seen = p.see(r.headers["Location"])
    clear = next(f for f in p.see("/load?crm=hubspot&page=2").forms if ("answer", "", False) in f["buttons"])
    r = p.post("/load/answer", {**clear["fields"], "answer": ""})
    assert "page=2#" in r.headers["Location"]  # not sure is no answer: it stays there
    assert f"(1 of {page.PER_PAGE + 2} answered)" in p.see("/load").text


def test_only_the_shown_list_and_the_approver_s_words_go_through(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    for path in ("/load/confirm", "/load/sure"):  # nothing to look over
        assert p.get(path).headers["Location"] == "/load"
    assert p.post("/load/again", {}).status == 409
    read(p, csv_text(ANA), "hubspot")
    assert p.get("/load/sure").headers["Location"] == "/load/confirm"
    seen = p.see("/load/confirm")
    form = seen.form("/load/approve")
    assert b"not the list you were shown" in p.post("/load/approve", {"digest": "x", "name": APPROVER}).body
    assert b"not the approver" in p.press(form, name="Bo Lee").body
    assert p.post("/load/go", {**form["fields"], "phrase": "ADD 2"}).status == 409  # no name yet
    p.press(form, name=APPROVER)
    go = p.see("/load/sure").form("/load/go")
    assert b"not confirmed" in p.press(go, phrase="add 2").body
    assert o.w.creates == 0
    assert p.press(go, phrase="ADD 2").status == 303
    after(p)
    assert o.w.creates == 2
    assert p.press(go, phrase="ADD 2").status == 409  # once


def test_while_it_works_the_page_says_so_and_takes_nothing_else(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA), "hubspot")
    hold = [True]

    def trouble(what: str, rows: Any) -> None:
        while hold[0]:
            time.sleep(0.001)

    o.w.trouble = trouble
    try:
        sign(p)
        for target in ("/", "/load"):
            seen = p.see(target)
            assert "Adding your files to HubSpot" in seen.text
            assert " of 2 changes done." in seen.text
        assert p.get("/load/confirm").headers["Location"] == "/load"
        assert p.post("/load/again", {}).status == 409
    finally:
        hold[0] = False
    assert "Your files are in HubSpot" in after(p).text


def test_a_cut_off_load_is_checked_before_anything_else(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA), "hubspot")
    o.w.trouble = lambda what, rows: "lost"
    sign(p)
    seen = after(p)
    assert "It stopped early: the CRM did not answer" in seen.text
    assert "need a look" in seen.text
    assert "choose the same files again" in seen.text
    form = seen.form("/load/check")
    assert p.post("/load/check", {**form["fields"], "run": "x"}).status == 400
    p.press(form)
    assert "some records still need a look" in after(p).text
    with o.desk() as d, d.conn:
        d.conn.execute("UPDATE crm_adds SET at = '2026-01-01T00:00:00Z'")
        d.conn.execute("UPDATE crm_loads SET status = 'applying'")
    seen = p.see("/load?crm=hubspot")
    assert "was cut off before it finished" in seen.text
    p.press(seen.form("/load/check"))
    seen = after(p)
    assert "what happened to every record is clear" in seen.text
    o.w.trouble = lambda what, rows: None
    read(p, csv_text(ANA), "hubspot")
    sign(p)
    after(p)
    assert len(o.w.recs["contacts"]) == 1


def test_only_its_own_files_can_be_fetched(tmp_path: Path) -> None:
    p = open_page(Office("hubspot", tmp_path))
    assert p.get("/load/file?crm=hubspot&name=rows.csv").status == 404  # no load yet
    read(p, csv_text(ANA), "hubspot")
    assert p.get("/load/file?crm=hubspot&name=rows.csv").status == 200
    for name in ("plan.json", "../../check.csv", "", "result.csv"):
        assert p.get(f"/load/file?crm=hubspot&name={name}").status == 404


def test_hostile_names_stay_text_and_a_long_list_is_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    o = Office("hubspot", tmp_path)
    evil = '<script>alert(1)</script>"&'
    o.person("Anna", email="ana@birch.example", at=o.firm(), title=evil)
    p = open_page(o)
    seen = read(p, csv_text(ANA | {"Last Name": evil, evil: "x"}, BO | {"Last Name": evil}), "hubspot")
    assert "script" not in {tag for tag, _ in seen.tags}
    assert evil in seen.text
    seen = p.see("/load/confirm")
    assert "script" not in {tag for tag, _ in seen.tags}
    monkeypatch.setattr(view, "CELLS", 2)
    read(p, people(3), "hubspot")
    assert "And 7 more, all in the list below." in p.see("/load/confirm").text


def test_a_crm_that_refuses_the_key_is_said_and_the_files_can_be_chosen_again(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    o.w.answer = lambda *a: Response(401, {}, b"{}")  # type: ignore[method-assign]
    seen = read(p, csv_text(ANA), "hubspot")
    assert "Choose your files" in seen.text
    assert any(a.get("class") == "problem" for _, a in seen.tags)


def test_a_load_that_only_fills_in_says_only_that(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    o.person(email="ana@birch.example", at=o.firm())
    p = open_page(o)
    read(p, csv_text(ANA | {"Job Title": "CEO"}), "hubspot")
    assert "New records" not in p.see("/load/confirm").text
    sign(p)
    assert ["Field changed", "1"] in after(p).tables[-1]


def test_the_words_on_the_ticks_cover_every_column() -> None:
    for c in load_run.columns():
        assert c.split(".")[0] in page_load.SAYS


# --- what the review of the page broke ---


def test_a_load_the_crm_refused_is_not_called_done(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA), "hubspot")
    o.w.trouble = lambda what, rows: Response(400, {}, b"{}") if what == "create" else None
    sign(p)
    seen = after(p)
    assert "It finished, but 2 change(s) were not made." in seen.text
    assert "Your files are in" not in seen.text


def test_a_record_that_needs_a_look_is_not_called_done(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA | {"Job Title": "CEO"}), "hubspot")
    real = o.w.put

    def put(kind: str, values: Any, company: str = "", i: str = "") -> str:
        return real(kind, values | ({"jobtitle": "Boss"} if kind == "contacts" else {}), company, i)

    o.w.put = put  # type: ignore[method-assign]
    sign(p)
    assert "It finished, but some records need a look." in after(p).text


def test_the_same_button_twice_never_says_nothing_changed(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA), "hubspot")
    p.press(p.see("/load/confirm").form("/load/approve"), name=APPROVER)
    go = p.see("/load/sure").form("/load/go")
    p.press(go, phrase="ADD 2")
    after(p)
    said = p.press(go, phrase="ADD 2").body
    assert b"started already" in said and b"Nothing in your CRM changed" not in said
    assert o.w.creates == 2


def test_the_last_load_s_files_are_there_after_the_page_is_reopened(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA), "hubspot")
    sign(p)
    after(p)
    again = open_page(o)
    seen = again.see("/load?crm=hubspot")
    (link,) = [x for x in seen.links if load_run.RESULT_CSV in x]
    assert again.get(link.replace("&amp;", "&")).status == 200
    assert again.get(f"/load/file?crm=salesforce&name={load_run.RESULT_CSV}").status == 404  # not turned on
    assert "Use another key" in seen.text  # a mistyped one is no dead end


def test_a_load_cut_off_on_another_account_is_no_dead_end(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    p = open_page(o)
    read(p, csv_text(ANA), "hubspot")
    o.w.trouble = lambda what, rows: "lost" if what == "create" else None
    sign(p)
    after(p)
    o.w.trouble = lambda what, rows: None
    with o.desk() as d, d.conn:
        d.conn.execute("UPDATE crm_loads SET status = 'applying'")
        d.conn.execute("UPDATE crm_write_runs SET account = '41'")
    assert "Choose your files, if you connected another account since" in p.see("/load?crm=hubspot").text
    assert "Look over every change" in read(p, csv_text(ANA), "hubspot").text
    sign(p)
    assert "Your files are in HubSpot" in after(p).text
