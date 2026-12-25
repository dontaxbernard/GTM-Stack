"""Loading a file into a simulated CRM (`crm_writeback.load_run`): what is saved and asked, what is sent, and what
happens when the CRM refuses, hangs up or changes meanwhile. Every company and person here is made up."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import connections as ig
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Response
from gtm_stack.crm_writeback import desk, load, load_run
from tests.crm_writeback.load_desk import NAMES, Office, csv_text, table
from tests.crm_writeback.load_world import Hub, reply
from tests.crm_writeback.test_load_matching import ANA, BOTH, DEAL

LATER = datetime.now(UTC) + timedelta(days=1)  # far enough that a slow run never catches up with it


def people(n: int, start: int = 0) -> str:
    """n people at n companies, each with a deal."""
    return csv_text(*({"Company": f"Firm {i:03}", "Website": f"firm{i:03}.example", "First Name": f"First{i:03}",
                       "Last Name": f"Last{i:03}", "Email": f"p{i:03}@firm{i:03}.example", "Deal Name": f"Deal {i:03}",
                       "Deal Stage": "Proposal", "Amount": str(100 + i), "Close Date": "2026-03-31"}
                      for i in range(start, start + n)))  # fmt: skip


def once(o: Office, what: str, said: Any, when: Callable[[Any], bool] = lambda rows: True) -> list[int]:
    """Trouble on the first call of a kind that fits, and none after."""
    done: list[int] = []

    def trouble(kind: str, rows: Any) -> Any:
        if done or kind != what or not when(rows):
            return None
        done.append(1)
        return said

    o.w.trouble = trouble
    return done


def whole(o: Office, n: int) -> None:
    """Each of the n companies, people and deals is there once, with its own values and links."""
    assert Counter(x["name"] for x in o.all("accounts")) == Counter(f"Firm {i:03}" for i in range(n))
    assert sorted((x["first"], x["email"], x["at"]) for x in o.all("contacts")) == [
        (f"First{i:03}", f"p{i:03}@firm{i:03}.example", f"Firm {i:03}") for i in range(n)]  # fmt: skip
    assert sorted((x["deal"], str(x["amount"]), x["at"]) for x in o.all("opportunities")) == [
        (f"Deal {i:03}", str(100 + i), f"Firm {i:03}") for i in range(n)]  # fmt: skip


@pytest.fixture(params=["hubspot", "salesforce"])
def o(request: pytest.FixtureRequest, tmp_path: Path) -> Office:
    return Office(request.param, tmp_path)


@pytest.fixture
def hub(tmp_path: Path) -> Office:
    return Office("hubspot", tmp_path)


# --- the plan ------------------------------------------------------------------------------------------------------


def test_a_plan_changes_nothing_and_saves_everything_first(o: Office) -> None:
    at = o.firm(trade="Steel")
    o.person(email="ana@birch.example", at=at, title="Owner")
    before = json.dumps([o.w.recs, o.w.at])
    p = o.plan(csv_text(ANA | {"Country": "Peru", "Phone": "415-555-0101"},
                        ANA | {"First Name": "Bo", "Email": "bo@birch.example"}, DEAL), details=True)  # fmt: skip
    assert (json.dumps([o.w.recs, o.w.at]), o.w.creates, o.w.updated) == (before, 0, [])
    old = {(r["record"], r["value"]) for r in o.table(p, load_run.BEFORE_CSV)}
    assert {("company", "Steel"), ("contact", "Owner"), ("contact", "ana@birch.example")} <= old
    assert [(r["record"], r["name"], r["value_before"], r["value_after"]) for r in
            o.table(p, load_run.AFTER_CSV)] == [("company", "Birch Labs", "", "Peru"),
                                                ("contact", "Ana Ruiz", "", "415-555-0101")]  # fmt: skip
    assert [(r["record"], r["name"], r["company"]) for r in o.table(p, load_run.ADD_CSV)] == [
        ("contact", "Bo Ruiz", "Birch Labs"), ("deal", "Birch renewal", "Birch Labs")]  # fmt: skip


def test_a_plan_reads_only(o: Office) -> None:
    o.w.calls.clear()
    o.plan(people(3))
    assert not [c for c in o.w.calls if c[0] not in ("GET", "POST") or "create" in c[1] or "update" in c[1]]


@pytest.mark.parametrize(("settings", "why"), [
    ({"max_adds": ""}, "loading files is off for this business"), ({"max_adds": "0"}, "loading files is off"),
    ({"max_adds": "8"}, r"9 record\(s\) to add and 0 to change are over this business's limit of 8"),
    ({"approver": ""}, "approver"),
])  # fmt: skip
def test_loading_is_off_until_a_business_turns_it_on_and_never_over_its_limit(
        hub: Office, settings: dict[str, str], why: str) -> None:  # fmt: skip
    hub.set(**settings)
    with pytest.raises(wb.WritebackError, match=why):
        hub.plan(people(3))
    assert hub.w.creates == 0
    assert not (hub.checks.parent / "runs").exists()


@pytest.mark.parametrize("bad", ["-1", "many", "100001", "²"])
def test_an_odd_limit_is_refused(hub: Office, bad: str) -> None:
    with pytest.raises(ig.IntegrationError, match="max_adds must be a whole number from 0 to 100000"):
        hub.set(max_adds=bad)


def test_a_file_that_cannot_be_read_is_refused_in_words(hub: Office) -> None:
    with pytest.raises(wb.WritebackError, match="nothing"), hub.desk() as d:
        load_run.plan(d, [hub.home / "nothing.csv"])
    with pytest.raises(wb.WritebackError, match="dates"):
        hub.plan(csv_text(DEAL | {"Close Date": "03/04/2026"}))
    assert hub.plan(csv_text(DEAL | {"Close Date": "03/04/2026"}), dates="dmy").answers["opportunities", "add"] == 1


def test_a_footer_is_listed_as_left_out(hub: Office) -> None:
    p = hub.plan(csv_text(ANA) + "one,two,three,four,five,six,seven,eight\n")
    assert ("leads-row-3", "skip", "not a record: a footer, or more cells than the header") in [
        (r["row"], r["answer"], r["why"]) for r in hub.table(p, load_run.ROWS_CSV)]  # fmt: skip


@pytest.mark.parametrize("name", [load_run.ADD_CSV, load_run.PLAN])
def test_a_copy_that_does_not_read_back_stops_the_plan(hub: Office, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    if name == load_run.PLAN:
        monkeypatch.setattr(load_run, "_load", lambda folder: {})
    else:
        real = load_run._read
        monkeypatch.setattr(load_run, "_read", lambda p: [] if p.name == name else real(p))
    with pytest.raises(wb.WritebackError, match=f"{name} could not be read back as it was saved: nothing was stored"):
        hub.plan(csv_text(ANA))
    with hub.desk() as d:
        assert d.conn.execute("SELECT count(*) FROM crm_loads").fetchone()[0] == 0


def test_a_formula_or_a_line_break_in_a_cell_is_saved_whole(hub: Office) -> None:
    p = hub.plan(csv_text(ANA | {"Job Title": "=HYPERLINK(1)", "First Name": "Ana\nMaria", "Phone": "+1 4155550101"}))
    assert hub.table(p, load_run.ADD_CSV)[1]["phone"] == "'+1 4155550101"  # safe in a spreadsheet
    assert hub.table(p, load_run.ROWS_CSV)[1]["not_loaded"] == "job title: starts like a spreadsheet formula"
    hub.go(p)
    (one,) = hub.all("contacts")
    assert (one["phone"], one["first"], "title" in one) == ("+1 4155550101", "Ana Maria", False)


# --- the last question ---------------------------------------------------------------------------------------------


def test_the_question_says_what_it_does_and_wants_the_exact_words(o: Office) -> None:
    o.firm(trade="")
    p = o.plan(csv_text(ANA | {"Industry": "Steel"}, DEAL))
    with o.desk() as d:
        c = load_run.confirmation(d, p.run_id)
    assert (c.phrase, c.approver, dict(c.adds)) == (
        "ADD 2 AND CHANGE 1", "Ana Diaz", {"contacts": 1, "opportunities": 1})  # fmt: skip
    said = " ".join(c.warning)
    for words in ("live CRM", "1 new contact and 1 new deal will be added", "Nothing is deleted or merged",
                  "no button to take them out", "Any workflow", "1 empty field(s) are filled", "can be undone"):
        assert words in said
    for typed, why in (({"name": "Bo Lee"}, "not the approver"), ({"phrase": "add 2 and change 1"}, "not confirmed"),
                       ({"phrase": ""}, "not confirmed"), ({"digest": "x"}, "not what the approver was shown")):
        with pytest.raises(wb.WritebackError, match=why):
            o.go(p, **typed)
    assert (o.w.creates, o.w.updated) == (0, [])


def test_only_changes_or_only_new_records_ask_for_only_that(o: Office) -> None:
    o.person(email="ana@birch.example", at=o.firm(trade="Steel"))
    p = o.plan(csv_text(ANA | {"Industry": "Foods"}), replace=("accounts.industry",))
    with o.desk() as d:
        c = load_run.confirmation(d, p.run_id)
    assert c.phrase == "CHANGE 1"
    assert "1 field(s) are written over with the file's value." in c.warning
    assert not any("added" in line for line in c.warning)
    q = o.plan(csv_text(ANA | {"First Name": "Bo", "Email": "bo@birch.example"}))
    with o.desk() as d:
        assert load_run.confirmation(d, q.run_id).phrase == "ADD 1"


@pytest.mark.parametrize("name", [load_run.PLAN, load_run.BEFORE_CSV, load_run.ADD_CSV])
@pytest.mark.parametrize("how", ["changed", "gone"])
def test_a_saved_file_someone_touched_stops_it(hub: Office, name: str, how: str) -> None:
    p = hub.plan(csv_text(ANA))
    path = hub.folder(p) / name
    path.unlink() if how == "gone" else path.write_text("x")
    with pytest.raises(wb.WritebackError, match="missing or changed after it was saved, so nothing was sent"):
        hub.go(p)
    assert hub.w.creates == 0


def test_an_answer_changed_after_the_plan_stops_it(hub: Office) -> None:
    hub.person("Anna", email="ana@birch.example", at=hub.firm())
    p = hub.plan(csv_text(ANA, ANA | {"First Name": "Bo", "Email": "bo@birch.example"}))
    (q,) = load_run.questions(hub.checks.parent)
    load_run.answer(hub.checks.parent, q.id, "new")
    with pytest.raises(wb.WritebackError, match=r"an answer in check\.csv changed after this plan was made"):
        hub.go(p)
    load_run.answer(hub.checks.parent, q.id, "")
    assert hub.go(p).status == "applied"


def test_a_plan_is_applied_once_and_only_by_its_own_command(hub: Office) -> None:
    text = csv_text(ANA)
    p = hub.plan(text)
    with hub.desk() as d, pytest.raises(wb.WritebackError, match="loads a file: apply it with make crm-load"):
        wb.check_apply(d.conn, d.tenant, d.adapter, p.run_id)
    hub.go(p)
    with pytest.raises(wb.WritebackError, match="applied once"):
        hub.go(p)
    with pytest.raises(wb.WritebackError, match="nothing to add or change"):
        hub.go(hub.plan(text))
    assert hub.w.creates == 2


def test_a_write_back_run_is_not_a_load(hub: Office) -> None:
    hub.person(email="ana@birch.example", at=hub.firm())
    p = hub.plan(csv_text(ANA | {"Job Title": "CEO"}))
    hub.go(p)
    with hub.desk() as d:
        back = wb.undo(d.conn, d.tenant, d.adapter, p.run_id, client=d.client)
        with pytest.raises(wb.WritebackError, match="loads no file"):
            load_run.confirmation(d, back.run_id)


def test_a_load_that_died_before_it_sent_anything_is_not_started_again(hub: Office) -> None:
    p = hub.plan(csv_text(ANA))
    with hub.desk() as d, d.conn:
        d.conn.execute("UPDATE crm_loads SET status = 'applying'")
    with pytest.raises(wb.WritebackError, match="is applying: a plan is applied once"):
        hub.go(p)


def test_another_account_is_never_written_to(hub: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    p = hub.plan(csv_text(ANA))
    hub.go(hub.plan(csv_text(ANA | {"First Name": "Bo", "Email": "bo@birch.example"})))
    done = hub.w.creates
    monkeypatch.setattr(type(wb.ADAPTERS["hubspot"]), "account", lambda *a: "43")
    with pytest.raises(wb.WritebackError, match="planned on another hubspot account"):
        hub.go(p)
    with hub.desk() as d:
        run = d.conn.execute("SELECT run_id FROM crm_loads WHERE status = 'applied'").fetchone()[0]
        with pytest.raises(wb.WritebackError, match="went to another hubspot account"):
            load_run.check(d, run)
    assert hub.w.creates == done


# --- sending -------------------------------------------------------------------------------------------------------


def test_every_record_arrives_once_whole_and_linked(o: Office) -> None:
    out = o.load(people(230))
    assert (out.status, out.reason, dict(out.adds)) == ("applied", "", {"checked": 690})
    whole(o, 230)
    p = o.plan(people(230))
    assert not [a for (_, a), n in p.answers.items() if a in ("add", "check") and n]
    assert p.changes == 0


def test_who_said_yes_is_kept_and_every_write_was_asked_for(o: Office) -> None:
    out = o.load(people(2))
    with o.desk() as d:
        r = wb.run(d.conn, "acme", out.run_id)
        assert (r["approved_by"], r["status"]) == ("Ana Diaz (ana)", "applied")
        assert load_run.progress(d.conn, "acme", out.run_id) == ("applied", {"checked": 6}, {})
    asked = [r for r in o.audit.records if "create" in str(r.get("operation", r))]
    assert asked


def test_a_batch_with_one_bad_row_loses_only_that_row(o: Office) -> None:
    """HubSpot refuses the whole call for one row, and Salesforce answers for each."""
    bad = Response(400, {}, b'{"category": "VALIDATION_ERROR"}')

    def trouble(what: str, rows: Any) -> Any:
        return bad if what == "create" and "Firm 007" in json.dumps(rows) else None

    o.w.trouble = trouble
    out = o.load(people(20))
    # Its company was refused, so its person and its deal wait for it: they would be linked to nobody.
    assert out.status == "applied"
    assert dict(out.adds) == {"checked": 57, "failed": 1, "blocked": 2}
    with o.desk() as d:
        result, added = load_run.save_result(d, out.run_id)
    rows = {(r["row"], r["record"]): r for r in table(result)}
    assert rows["leads-row-9", "company"]["outcome"] == "not added: refused, or it never arrived"
    assert rows["leads-row-9", "contact"]["why"] == "its company was not added, or is no longer there"
    assert len(table(added)) == 57
    o.w.trouble = lambda what, rows: None
    assert dict(o.load(people(20)).adds) == {"checked": 3}
    whole(o, 20)


def test_a_row_the_crm_refuses_on_its_own_is_said_with_its_code(o: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    p = o.plan(csv_text(ANA, DEAL))
    if o.crm == "hubspot":
        o.person("Zed", "Oak", "ana@birch.example", at="")  # came in after the plan
        o.w.recs["contacts"].popitem()
        monkeypatch.setattr(load, "like_it", lambda *a: set())
        o.person("Zed", "Oak", "ana@birch.example", at="")
    else:  # a duplicate rule of the org's own
        once(o, "create", reply([{"success": False, "errors": [{"statusCode": "DUPLICATES_DETECTED"}]}]),
             lambda rows: "Email" in rows[0])  # fmt: skip
    out = o.go(p)
    with o.desk() as d:
        said = {a["object"]: (a["status"], a["detail"]) for a in load_run.adds_of(d.conn, "acme", out.run_id)}
    assert said["contacts"] == ("failed", "CONFLICT" if o.crm == "hubspot" else "DUPLICATES_DETECTED")
    assert said["accounts"][0] == said["opportunities"][0] == "checked"


@pytest.mark.parametrize(("lost", "there"), [("landed", True), ("lost", False), ("garbled", True), ("cut", True)])
@pytest.mark.parametrize("call", [1, 2, 3])
def test_a_lost_answer_never_makes_a_second_record(o: Office, lost: str, there: bool, call: int) -> None:
    calls = [0]

    def trouble(what: str, rows: Any) -> Any:
        calls[0] += what == "create"
        return lost if what == "create" and calls[0] == call else None

    o.w.trouble = trouble
    out = o.load(people(5))
    assert (out.status, "is unknown" in out.reason) == ("stopped", True)
    if there:  # found by reading the CRM right after
        assert out.adds["sending"] == 0
    else:
        assert out.adds["sending"] == 5
        with pytest.raises(wb.WritebackError, match="was cut off, and some of its records may be in the CRM"):
            o.plan(people(5))
        with o.desk() as d:
            assert load_run.check(d, out.run_id).adds["sending"] == 5  # too early to say that it never landed
            done = load_run.check(d, out.run_id, now=LATER)
            assert (done.adds["sending"], done.adds["failed"]) == (0, 5)
    o.w.trouble = lambda what, rows: None
    if not (there and call == 3):  # else all of it is in
        assert o.load(people(5)).status == "applied"
    whole(o, 5)
    assert not o.plan(people(5)).changes


def test_an_answer_for_only_some_stops_and_is_settled(hub: Office) -> None:
    real = hub.w.create  # type: ignore[attr-defined]

    def create(kind: str, rows: Any) -> Response:
        said = json.loads(real(kind, rows).body)
        return reply({"results": said["results"][1:], "errors": ["odd", {"category": "no good code!", "context": {
            "objectWriteTraceId": ["someone else's"]}}]}, 201)  # fmt: skip

    hub.w.create = create  # type: ignore[attr-defined]
    out = hub.load(people(3))
    assert (out.status, out.reason) == ("stopped", "the CRM did not say what became of every record it was sent")
    assert dict(out.adds) == {"checked": 3, "planned": 6}
    del hub.w.create  # type: ignore[attr-defined]
    hub.load(people(3))
    whole(hub, 3)


@pytest.mark.parametrize("body", [[], {}, {"results": [{"id": "x"}]}])
def test_an_answer_that_makes_no_sense_stops_the_run(o: Office, body: Any) -> None:
    once(o, "create", reply(body, 201))
    out = o.load(people(3))
    assert out.status == "stopped"
    assert o.w.creates == 0


def test_an_id_that_is_no_id_is_unknown(tmp_path: Path) -> None:
    o = Office("salesforce", tmp_path)
    once(o, "create", reply([{"success": True, "id": "nope"}, {"success": False, "errors": []}]))
    out = o.load(people(2))
    assert (out.status, out.adds["failed"]) == ("stopped", 1)


def test_hubspot_s_answer_is_told_apart_without_our_mark(hub: Office) -> None:
    hub.w.no_trace = True
    assert hub.load(people(30)).status == "applied"
    whole(hub, 30)


def test_two_alike_without_our_mark_are_settled_by_reading(hub: Office) -> None:
    hub.w.no_trace = True
    hub.firm()
    zed = {"Company": "Birch Labs", "Website": "birch.example", "First Name": "Zed", "Last Name": "Oak"}
    text = csv_text(zed | {"Phone": "415-555-0101"}, zed | {"Phone": "415-555-0102"})
    hub.plan(text)
    (q,) = load_run.questions(hub.checks.parent)
    load_run.answer(hub.checks.parent, q.id, "new")
    out = hub.load(text)
    assert (out.status, dict(out.adds)) == ("stopped", {"checked": 2})
    assert sorted(x["phone"] for x in hub.all("contacts")) == ["415-555-0101", "415-555-0102"]


def test_a_busy_crm_is_waited_for_and_then_left(o: Office) -> None:
    busy = Response(429, {}, b"{}")
    once(o, "create", busy)
    assert o.load(people(2)).status == "applied"
    assert o.naps
    o.w.trouble = lambda what, rows: busy if what == "create" else None
    out = o.load(people(3))
    assert (out.status, out.reason) == ("stopped", "the CRM is taking no more calls for now: plan the rest later")
    assert dict(out.adds) == {"planned": 3}
    o.w.trouble = lambda what, rows: None
    o.load(people(3))
    whole(o, 3)


def test_a_key_that_lost_its_right_stops_it_with_nothing_unknown(o: Office) -> None:
    o.w.trouble = lambda what, rows: Response(403, {}, b"{}") if what == "create" else None
    out = o.load(people(3))
    assert (out.status, dict(out.adds)) == ("stopped", {"planned": 9})
    assert out.reason.startswith("the CRM no longer lets us add records")


def test_a_refused_half_that_is_cut_off_leaves_the_rest_planned(hub: Office) -> None:
    calls = [0]

    def trouble(what: str, rows: Any) -> Any:
        calls[0] += what == "create"
        return {1: Response(400, {}, b"{}"), 2: "lost"}.get(calls[0]) if what == "create" else None

    hub.w.trouble = trouble
    out = hub.load(people(4))
    assert (out.adds["sending"], out.adds["planned"]) == (2, 10)


def test_the_switch_turned_off_stops_it(o: Office) -> None:
    p = o.plan(people(2))

    def trouble(what: str, rows: Any) -> None:
        from gtm_stack.data import warehouse

        conn = warehouse.connect(o.home / "warehouse.db")
        ig.disable(conn, "acme", f"{o.crm}-write")
        conn.commit()
        conn.close()

    o.w.trouble = trouble
    out = o.go(p)
    assert (out.status, out.reason) == ("stopped", "write-back was turned off during the run")
    assert (out.adds["checked"], out.adds["planned"]) == (2, 4)


def test_without_a_person_s_yes_the_guard_sends_nothing(o: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    p = o.plan(people(2))
    monkeypatch.setattr(desk.Desk, "approved", None, raising=False)
    with o.desk() as d:
        c = load_run.confirmation(d, p.run_id)
        d.approved = lambda ops, calls, **kw: d.client  # a client nobody said yes to
        out = load_run.apply(d, p.run_id, name=c.approver, phrase=c.phrase, digest=c.digest, user="ana")
    assert (out.status, out.reason, dict(out.adds)) == ("stopped", "not approved by a person", {"planned": 6})
    assert o.w.creates == 0


def test_a_field_locked_after_the_plan_is_never_left_out_quietly(o: Office) -> None:
    p = o.plan(csv_text(ANA))
    o.w.locked = {"email", "Email"}
    out = o.go(p)
    assert dict(out.adds) == {"checked": 1, "blocked": 1}
    with o.desk() as d:
        (a,) = [a for a in load_run.adds_of(d.conn, "acme", out.run_id) if a["status"] == "blocked"]
    assert a["detail"].lower() == "your crm no longer lets us write email"


# --- a CRM that changes meanwhile ----------------------------------------------------------------------------------


def test_someone_added_after_the_plan_is_not_added_again(o: Office) -> None:
    p = o.plan(csv_text(ANA, DEAL))
    o.person(email="ana@birch.example", at=o.firm())
    out = o.go(p)
    assert dict(out.adds) == {"skipped_changed": 2, "blocked": 1} or out.adds["skipped_changed"] >= 1
    assert len(o.w.recs["accounts"]) == len(o.w.recs["contacts"]) == 1


def test_a_company_that_went_away_holds_its_people_back(o: Office) -> None:
    at = o.firm()
    p = o.plan(csv_text(ANA))
    del o.w.recs["accounts"][at]
    assert dict(o.go(p).adds) == {"blocked": 1}
    assert o.w.recs["contacts"] == {}


def test_a_crm_that_cannot_be_read_again_stops_before_the_next_records(o: Office) -> None:
    p = o.plan(people(2))

    def trouble(what: str, rows: Any) -> None:
        o.w.hidden |= {"name", "Name"}

    o.w.trouble = trouble
    real, calls = o.w.answer, [0]

    def answer(method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if o.w.creates and ("Contact" in str(query) or path.endswith("/objects/contacts")):
            calls[0] += 1
            return Response(400, {}, b"{}")
        return real(method, path, query, body)

    o.w.hidden = set()
    o.w.trouble = lambda what, rows: None
    o.w.answer = answer  # type: ignore[method-assign]
    out = o.go(p)
    assert (out.status, "could not be read before the next records" in out.reason) == ("stopped", True)
    assert (out.adds["checked"], out.adds["planned"], calls[0] > 0) == (2, 4, True)


def test_new_records_that_cannot_be_read_back_are_said_to_be_unchecked(o: Office) -> None:
    p = o.plan(csv_text(ANA | {"Website": "birch.example"}))
    real = o.w.answer

    def answer(method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if len(o.w.recs["contacts"]) and method == "GET":
            return Response(400, {}, b"{}")
        return real(method, path, query, body)

    o.w.answer = answer  # type: ignore[method-assign]
    out = o.go(p)
    assert "could not be read back" in out.reason
    assert out.adds["added"] == 2
    del o.w.answer
    with o.desk() as d:
        assert dict(load_run.check(d, out.run_id).adds) == {"checked": 2}


def test_a_record_the_crm_holds_another_way_needs_a_look(o: Office) -> None:
    p = o.plan(csv_text(ANA | {"Job Title": "CEO"}))
    title = "jobtitle" if o.crm == "hubspot" else "Title"
    real = o.w.put

    def put(kind: str, values: dict[str, Any], company: str = "", i: str = "") -> str:
        return real(kind, values | ({title: "Boss"} if kind == "contacts" else {}), "", i)

    o.w.put = put  # type: ignore[method-assign]
    out = o.go(p)
    assert out.adds["added_check"] == 1
    with o.desk() as d:
        (a,) = [a for a in load_run.adds_of(d.conn, "acme", out.run_id) if a["object"] == "contacts"]
    assert a["detail"] == "not as sent: job title, company"


def test_a_new_record_that_is_gone_again_needs_a_look(hub: Office) -> None:
    p = hub.plan(csv_text(ANA))
    real = hub.w.create  # type: ignore[attr-defined]

    def create(kind: str, rows: Any) -> Response:
        said: Response = real(kind, rows)
        if kind == "contacts":
            hub.w.recs["contacts"].clear()
        return said

    hub.w.create = create  # type: ignore[attr-defined]
    out = hub.go(p)
    assert (out.adds["added_check"], out.adds["checked"]) == (1, 1)


# --- fields of records that are there ------------------------------------------------------------------------------


def test_fills_go_last_and_can_be_undone_contact_details_too(o: Office) -> None:
    at = o.firm(trade="Steel")
    who = o.person(email="ana@birch.example", at=at)
    before = json.dumps(o.w.recs)
    p = o.plan(csv_text(ANA | {"Job Title": "CEO", "Phone": "415-555-0101", "Industry": "Foods"}), details=True,
               replace=("accounts.industry",))  # fmt: skip
    out = o.go(p)
    assert dict(out.fixes) == {"written": 3}
    assert [(k, i) for k, i, *_ in o.w.updated] == [("accounts", at), ("contacts", who), ("contacts", who)]
    with o.desk() as d:
        load_run.save_result(d, out.run_id)
        back = wb.undo(d.conn, d.tenant, d.adapter, p.run_id, client=d.client)
        wb.apply(d.conn, d.tenant, d.adapter, back.run_id, client=d.approved(
            {op for op in d.connection.provider.writes if op.startswith("update")}, 5), who="ana")  # fmt: skip
    after = {k: {i: {n: v for n, v in x.items() if v not in ("", None)} for i, x in some.items()}
             for k, some in o.w.recs.items()}  # fmt: skip
    assert after == json.loads(before)
    rows = o.table(p, load_run.RESULT_CSV)
    assert [r["outcome"] for r in rows] == ["already there: 1 field(s) changed", "already there: 2 field(s) changed"]


def test_a_value_changed_since_the_plan_is_left(o: Office) -> None:
    at = o.firm()
    p = o.plan(csv_text(ANA | {"Industry": "Foods"}))
    o.w.recs["accounts"][at]["industry" if o.crm == "hubspot" else "Industry"] = "Steel"
    out = o.go(p)
    assert dict(out.fixes) == {"skipped_changed": 1}
    assert o.all("accounts")[0]["trade"] == "Steel"


def test_fills_refused_by_the_first_read_say_so(o: Office) -> None:
    o.firm()
    p = o.plan(csv_text(ANA | {"Industry": "Foods"}))
    o.w.trouble = lambda what, rows: o.w.locked.update({"industry", "Industry"})
    out = o.go(p)
    assert (out.status, "nothing was changed" in out.reason) == ("stopped", True)


# --- afterwards ----------------------------------------------------------------------------------------------------


def test_only_a_load_that_was_started_can_be_checked(hub: Office) -> None:
    p = hub.plan(csv_text(ANA))
    with hub.desk() as d, pytest.raises(wb.WritebackError, match="was not applied, so there is nothing to check"):
        load_run.check(d, p.run_id)


def test_a_process_that_died_is_settled_from_the_journal(o: Office) -> None:
    p = o.plan(people(3))

    class Died(BaseException):
        pass

    def trouble(what: str, rows: Any) -> None:
        if o.w.creates == 1:
            raise Died

    o.w.trouble = trouble
    with pytest.raises(Died):
        o.go(p)
    with pytest.raises(wb.WritebackError, match="was cut off"):
        o.plan(people(3))
    o.w.trouble = lambda what, rows: None
    with o.desk() as d:
        out = load_run.check(d, p.run_id, now=LATER)
    assert (out.status, dict(out.adds)) == ("stopped", {"checked": 3, "failed": 3, "planned": 3})
    o.load(people(3))
    whole(o, 3)


def test_the_list_of_what_became_of_each_row(hub: Office) -> None:
    hub.person("Anna", email="ana@birch.example", at=hub.firm())
    out = hub.load(csv_text(ANA, ANA | {"First Name": "Bo", "Email": "bo@birch.example"},
                            ANA | {"First Name": "Bo", "Email": "bo@birch.example"},
                            {"Company": "", "Website": "", "Job Title": "x"}))  # fmt: skip
    with hub.desk() as d:
        result, added = load_run.save_result(d, out.run_id)
    assert [(r["row"], r["record"], r["outcome"]) for r in table(result) if r["record"] != "company"] == [
        ("leads-row-2", "contact", "needs your answer"), ("leads-row-3", "contact", "added"),
        ("leads-row-4", "contact", "added"), ("leads-row-5", "contact", "not loaded")]  # fmt: skip
    ((only),) = [table(added)]
    assert [r["name"] for r in only] == ["Bo Ruiz"]
    assert [r["outcome"] for r in table(result) if r["record"] == "company"][:1] == ["already there: nothing to fill"]


def test_a_missing_plan_file_is_refused(hub: Office) -> None:
    out = hub.load(csv_text(ANA))
    (hub.home / "load/acme/hubspot/runs" / out.run_id / load_run.PLAN).unlink()
    with hub.desk() as d, pytest.raises(wb.WritebackError, match="is missing or can't be read: plan the load again"):
        load_run.save_result(d, out.run_id)


def test_an_answer_to_a_question_that_is_gone_is_refused(hub: Office) -> None:
    hub.person("Anna", email="ana@birch.example", at=hub.firm())
    hub.plan(csv_text(ANA))
    folder = hub.checks.parent
    (q,) = load_run.questions(folder)
    for which, said, rid in (("x", "new", ""), (q.id, "same", "999"), (q.id, "maybe", "")):
        with pytest.raises(wb.WritebackError, match="this question changed"):
            load_run.answer(folder, which, said, rid)
    load_run.answer(folder, q.id, "same", q.near[0][0])
    (q,) = load_run.questions(folder)
    assert (q.said, q.crm_id) == ("same", q.near[0][0])


# --- what a CRM's own words mean -----------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("bad", [{"results": "x"}, {}])
def test_deal_stages_that_cannot_be_read_stop_the_plan(crm: str, tmp_path: Path, bad: Any) -> None:
    o = Office(crm, tmp_path)
    real = o.w.answer

    def answer(method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if path == "/crm/v3/pipelines/deals":
            return reply(bad)
        if "OpportunityStage" in query.get("q", ""):
            return reply({"done": True, "records": []})
        return real(method, path, query, body)

    o.w.answer = answer  # type: ignore[method-assign]
    with pytest.raises(wb.WritebackError, match="deal stages could not be read"):
        o.plan(csv_text(DEAL))


@BOTH
def test_a_list_with_an_odd_id_stops_the_plan(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.w.put("accounts", {"name": "x", "Name": "x"}, i="../1")
    with pytest.raises(wb.WritebackError, match="could not be read"):
        o.plan(csv_text(ANA))


def test_a_long_salesforce_list_is_read_to_its_end(tmp_path: Path) -> None:
    o = Office("salesforce", tmp_path)
    o.w.page = 2  # type: ignore[attr-defined]
    o.load(people(5))
    assert not o.plan(people(5)).answers["accounts", "add"]


def test_a_lost_answer_never_claims_the_record_someone_called_another(o: Office) -> None:
    o.firm("Birch Labs", "")
    text = "Company,Website\nBirch Labs,\n"
    o.plan(text)
    (q,) = load_run.questions(o.checks.parent)
    load_run.answer(o.checks.parent, q.id, "new")
    p = o.plan(text)
    o.w.trouble = lambda what, rows: "lost"
    assert o.go(p).status == "stopped"
    with o.desk() as d:
        later = datetime.now(UTC) + timedelta(minutes=wb.SETTLE_MINUTES + 1)
        assert load_run.check(d, p.run_id, now=later).adds == {"failed": 1}


# --- what the review of the load broke ---


def changed_on_arrival(o: Office, kind: str, word: str, value: str) -> None:
    """The CRM's own workflow writes something else on each new record the moment it comes in."""
    real, f = o.w.put, NAMES[o.crm][word]

    def put(kind_: str, values: Any, company: str = "", i: str = "") -> str:
        return real(kind_, values | ({f: value} if kind_ == kind else {}), company, i)

    o.w.put = put  # type: ignore[method-assign, assignment]


@pytest.mark.parametrize(("kind", "word", "value"), [
    ("contacts", "title", "Chief Executive"), ("opportunities", "deal", "Birch Labs - Renewal"),
    ("accounts", "name", "BIRCH LABS (new)")])  # fmt: skip
def test_a_lost_record_the_crm_changed_on_arrival_is_found(o: Office, kind: str, word: str, value: str) -> None:
    text = csv_text(DEAL | ANA | {"Job Title": "CEO"})
    changed_on_arrival(o, kind, word, value)
    p = o.plan(text)
    o.w.trouble = lambda what, rows: "landed" if what == "create" and len(o.w.added) == list(wb.OBJECTS).index(
        kind) else None  # fmt: skip
    o.go(p)
    o.w.trouble = lambda what, rows: None
    with o.desk() as d:
        out = load_run.check(d, p.run_id, now=LATER)
        _, added = load_run.save_result(d, p.run_id)
    assert (out.adds["added_check"], out.adds["failed"]) == (1, 0)
    assert len(table(added)) == len(o.w.added)
    if (p := o.plan(text)).answers["opportunities", "add"]:
        o.go(p)
    assert [len(o.w.recs[k]) for k in wb.OBJECTS] == [1, 1, 1]


def test_a_stranger_who_came_in_meanwhile_is_not_taken_for_the_lost_one(o: Office) -> None:
    more = {"Industry": "Steel", "Country": "Peru", "Employees": "50"}
    p = o.plan(csv_text(ANA | more))
    o.w.trouble = lambda what, rows: "lost" if what == "create" else None
    o.go(p)
    o.firm("Cedar Meals", "cedar.example", trade="Steel", country="Peru", staff="50")
    with o.desk() as d:
        assert dict(load_run.check(d, p.run_id, now=LATER).adds) == {"failed": 1, "planned": 1}


@pytest.mark.parametrize("sparse_first", [True, False])
def test_two_lost_people_of_one_name_each_get_their_own_record(o: Office, sparse_first: bool) -> None:
    """The row that says less must not take the record of the one that says more: that one would read as never added."""
    phone = {"First Name": "Ana", "Last Name": "Ruiz", "Phone": "(415) 555-0102"}
    rows = [phone, {"Company": "Birch Labs", "Website": "birch.example", "Job Title": "CEO"} | phone]
    text = csv_text(*(rows if sparse_first else rows[::-1]))
    o.plan(text)
    (q,) = load_run.questions(o.checks.parent)
    load_run.answer(o.checks.parent, q.id, "new")
    p = o.plan(text)
    real, title = o.w.put, NAMES[o.crm]["title"]
    o.w.put = lambda kind, v, company="", i="": real(  # type: ignore[method-assign, assignment]
        kind, v | {title: "Chief Executive"} if title in v else v, company, i)  # fmt: skip
    o.w.trouble = lambda what, rows: "landed" if what == "create" and o.w.added else None
    o.go(p)
    assert len(o.w.recs["contacts"]) == 2
    o.w.trouble = lambda what, rows: None
    with o.desk() as d:
        assert dict(load_run.check(d, p.run_id, now=LATER).adds) == {"checked": 2, "added_check": 1}
        ids = {a["item"]: a["record_id"] for a in load_run.adds_of(d.conn, "acme", p.run_id)}
    sparse, full = ("leads-row-2", "leads-row-3")[:: 1 if sparse_first else -1]
    assert not o.w.at["contacts"][ids[sparse]] and o.w.at["contacts"][ids[full]]


def test_never_landed_is_counted_from_the_last_call(o: Office) -> None:
    """Fifteen minutes of "not now" and then no answer: it may still land in the next ten."""
    p = o.plan(csv_text(ANA))
    said: list[Any] = [Response(429, {}, b"{}"), Response(429, {}, b"{}"), "lost"]
    o.w.trouble = lambda what, rows: said.pop(0) if what == "create" and said else None

    class Naps(list[float]):
        def append(self, s: float) -> None:
            conn = sqlite3.connect(o.home / "warehouse.db", timeout=10)
            with conn:
                conn.execute("UPDATE crm_adds SET at = '2026-01-01T00:00:00Z'")  # as if it took that long
            conn.close()

    o.naps = Naps()
    o.go(p)
    with o.desk() as d:
        assert load_run.check(d, p.run_id).adds["sending"] == 1


@pytest.mark.parametrize("by_now", [None, "Foods"])
def test_a_change_the_crm_only_said_yes_to_is_told(o: Office, by_now: str | None) -> None:
    rid, f = o.firm(trade=""), NAMES[o.crm]["trade"]
    p = o.plan(csv_text(ANA | {"Industry": "Steel"}))
    real = o.w.answer

    def answer(method: str, path: str, query: dict[str, str], body: Any) -> Response:
        out = real(method, path, query, body)
        if o.w.updated:
            o.w.recs["accounts"][rid] |= {f: by_now} if by_now else {}
            if not by_now:
                o.w.recs["accounts"][rid].pop(f, None)
        return out

    o.w.answer = answer  # type: ignore[method-assign]
    out = o.go(p)
    assert dict(out.fixes) == ({"written": 1} if by_now else {"failed": 1})
    with o.desk() as d:
        ((detail,),) = [tuple(r) for r in d.conn.execute("SELECT detail FROM crm_writes")]
        assert dict(load_run.check(d, p.run_id).fixes) == dict(out.fixes)
    assert detail == ("holds something else by now" if by_now else "your CRM said yes, and still holds the old value")


def test_changes_that_can_t_be_read_back_are_not_called_read(o: Office) -> None:
    o.person(email="ana@birch.example", at=o.firm(trade=""))
    p = o.plan(csv_text(ANA | {"Industry": "Steel"}))
    real = o.w.answer

    def answer(method: str, path: str, query: dict[str, str], body: Any) -> Response:
        return Response(403, {}, b"{}") if o.w.updated else real(method, path, query, body)

    o.w.answer = answer  # type: ignore[method-assign]
    assert "could not be read back" in o.go(p).reason


def test_a_field_that_is_gone_holds_up_no_later_load(o: Office) -> None:
    o.firm(trade="")
    text = csv_text(ANA | {"Industry": "Steel"})
    p = o.plan(text)
    o.w.trouble = lambda what, rows: "lost" if what == "update" else None
    o.go(p)
    with o.desk() as d, d.conn:
        d.conn.execute("UPDATE crm_loads SET status = 'applying'")
    o.w.trouble = lambda what, rows: None
    o.w.hidden = {NAMES[o.crm]["trade"]}
    with o.desk() as d:
        assert "can't be read any more" in load_run.check(d, p.run_id, now=LATER).reason
    assert o.plan(text).answers["contacts", "fill"] == 1


def cut_off(o: Office, text: str) -> load_run.Plan:
    """A load whose answer was lost, and whose program then died."""
    p = o.plan(text)
    o.w.trouble = lambda what, rows: "landed" if what == "create" else None
    o.go(p)
    o.w.trouble = lambda what, rows: None
    with o.desk() as d, d.conn:
        d.conn.execute("UPDATE crm_adds SET status = 'sending', record_id = NULL WHERE object = 'accounts'")
        d.conn.execute("UPDATE crm_loads SET status = 'applying'")
    return p


def test_a_plan_file_that_is_gone_holds_up_no_later_load(o: Office) -> None:
    p = cut_off(o, csv_text(ANA))
    (o.folder(p) / load_run.PLAN).unlink()
    with o.desk() as d, pytest.raises(wb.WritebackError, match="is gone, so nobody can tell"):
        load_run.check(d, p.run_id)
    with pytest.raises(wb.WritebackError, match="was cut off"):  # too early: it may still land
        o.plan(csv_text(ANA))
    with o.desk() as d, pytest.raises(wb.WritebackError, match="plan the files again"):
        load_run.check(d, p.run_id, now=LATER)
    o.load(csv_text(ANA))
    assert (len(o.w.recs["accounts"]), len(o.w.recs["contacts"])) == (1, 1)


def test_a_load_cut_off_on_a_test_account_doesn_t_stop_the_live_one(hub: Office) -> None:
    p = cut_off(hub, csv_text(ANA))
    hub.w, real = Hub(), Hub.answer

    def live(self: Hub, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        return reply({"portalId": 43}) if path == "/account-info/v3/details" else real(self, method, path, query, body)

    hub.w.answer = live.__get__(hub.w)  # type: ignore[method-assign]
    hub.set()
    assert hub.load(csv_text(ANA)).status == "applied"
    with hub.desk() as d, pytest.raises(wb.WritebackError, match="another hubspot account"):
        load_run.check(d, p.run_id)


def test_half_an_emoji_in_the_crm_stops_nothing(o: Office) -> None:
    rid = o.firm(trade="", country="Peru \ud83d")
    assert o.load(csv_text(ANA | {"Industry": "Steel", "Country": "Peru"})).status == "applied"
    assert o.w.recs["accounts"][rid][NAMES[o.crm]["trade"]] == "Steel"


def test_long_notes_are_saved_a_few_records_at_a_time(o: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    text = csv_text(*(ANA | {"Company": f"Firm {n}", "Website": f"firm{n}.example", "Industry": "Steel",
                             "Email": f"a@firm{n}.example"} for n in range(6)))  # fmt: skip
    for n in range(6):
        o.firm(f"Firm {n}", f"firm{n}.example", country="x" * 200)
    loader, limit = load.LOADERS[o.crm], [2]
    real = loader.read

    def read(client: Any, obj: str, rids: Any, names: Any) -> Any:
        if len(rids) > limit[0]:
            raise ValueError("response larger than 10 MB")
        return real(client, obj, rids, names)

    monkeypatch.setattr(loader, "read", read)
    p = o.plan(text)
    assert sum(r["value"] == "x" * 200 for r in o.table(p, load_run.BEFORE_CSV)) == 6
    limit[0] = 0
    with pytest.raises(wb.WritebackError, match="holds more than can be saved first"):
        o.plan(text)


def test_someone_typed_in_between_two_batches_is_not_added_again(o: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_run, "LOOK_EVERY", 1)
    monkeypatch.setattr(load.LOADERS[o.crm], "batch", 1)
    p = o.plan(people(2))

    def trouble(what: str, rows: Any) -> None:
        if what == "create" and len(o.w.added) == 0:
            o.firm("Firm 001", "firm001.example")

    o.w.trouble = trouble
    out = o.go(p)
    assert out.adds["skipped_changed"] == 1
    o.w.trouble = lambda what, rows: None
    assert sorted(x["name"] for x in o.all("accounts")) == ["Firm 000", "Firm 001"]
