"""The monthly cleanup of messy fields, from the list to the undo: a value the CRM's own records back up is proposed, a
guess is only ever asked about, the manager answers for each, and just what they said yes to is written."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from gtm_stack import connections as ig
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Request, Response
from gtm_stack.crm_writeback import cleanup, trail, worklist
from gtm_stack.crm_writeback import desk as api
from gtm_stack.data import warehouse
from tests.crm_writeback import manager
from tests.crm_writeback.test_cleanup import SETTINGS, Desk, seed
from tests.crm_writeback.test_writeback import ENV, HS, HSA, SF, SF_SETTINGS, FakeSalesforce, _json, turn_on
from tests.crm_writeback.test_writeback import client as client_for

LISTED = {"fields": "accounts:name,domain,city;contacts:jobtitle,company", "approver": "Ana Ruiz",
          "phones": "contacts:phone"}  # fmt: skip
Fix = dict[tuple[str, str], dict[str, str]]  # (record id, field) -> its row


@pytest.fixture
def desk(tmp_path: Path) -> Desk:
    """One company with four people whose records are a mess, each in a way of its own."""
    d = Desk(tmp_path)
    d.fake.props |= {n: {"type": "string", "fieldType": "text"} for n in ("email", "company", "state")}
    d.fake.props["phone"] = {"type": "string", "fieldType": "phonenumber"}
    d.fake.records = {
        "companies": {"1": {"name": "ALDER RIDGE LABS", "domain": "", "city": "", "country": "United States"}},
        "contacts": {
            "51": {"jobtitle": "SALES MANAGER", "phone": "212.555.0101", "email": "ana@alder.example",
                   "company": "Alder Ridge Labs", "city": "Reno"},
            "52": {"jobtitle": "Sales Manager", "phone": "(212) 555-0102", "email": "bo@alder.example",
                   "company": "Alder Ridge Labs", "city": "Reno"},
            "53": {"jobtitle": "WIDGET WRANGLER", "phone": "(212) 555-0103", "email": "", "company": ""},
            "54": {"jobtitle": "", "phone": "555-0104", "email": ""}},
        "deals": {}}  # fmt: skip
    seed(d.out, "hubspot", d.fake.records["companies"], ("51", "52", "53", "54"))
    return d


def listed(d: Desk) -> Fix:
    assert d.go("--list") == 0, d.lines
    return {(r["record_id"].removeprefix("hubspot:"), r["field"]): r for r in d.rows(d.work / worklist.FIXES)}


def say(d: Desk, **answers: str) -> None:
    """`answers`: r51_phone="" says yes to what is proposed; any other value is typed over it."""

    def one(r: dict[str, str]) -> None:
        value = answers.get(f"r{r['record_id'].removeprefix('hubspot:')}_{r['field']}")
        if value is not None:
            r.update(decision="yes", change_to=value or r["change_to"])

    d.edit(worklist.FIXES, one)


def plan(d: Desk) -> str:
    assert d.go("--plan") == 0, d.lines
    return d.lines[0].split("plan ")[1].split(":")[0]


def test_the_list_has_what_the_records_back_up_and_asks_about_the_rest(desk: Desk) -> None:
    desk.on(LISTED)
    fixes = listed(desk)
    ready = {k: r["change_to"] for k, r in fixes.items() if r["change_to"]}
    assert ready == {("51", "jobtitle"): "Sales Manager", ("51", "phone"): "(212) 555-0101", ("1", "domain"): "alder.example",
                     ("1", "name"): "Alder Ridge Labs"}  # fmt: skip
    guesses = {k: r["guess"] for k, r in fixes.items() if r["guess"]}
    assert guesses == {("53", "jobtitle"): "Widget Wrangler", ("1", "city"): "Reno", ("53", "company"): "Alder Ridge Labs",
                       ("54", "company"): "Alder Ridge Labs"}  # fmt: skip
    assert all("not sure of the guess" in fixes[k]["why"] and not fixes[k]["change_to"] for k in guesses)
    assert "7 digits" in fixes["54", "phone"]["why"] and fixes["54", "jobtitle"]["why"].startswith("empty: type")
    assert [bool(r["change_to"]) for r in fixes.values()] == sorted((bool(r["change_to"]) for r in fixes.values()), reverse=True)
    assert desk.fake.writes() == 0


def test_a_guess_with_a_yes_is_not_written_until_someone_types_it(desk: Desk) -> None:
    desk.on(LISTED)
    listed(desk)
    desk.edit(worklist.FIXES, lambda r: r.update(decision="yes" if r["guess"] else ""))
    assert desk.go("--plan") == 1 and desk.fake.writes() == 0
    say(desk, r1_city="Reno", r51_jobtitle="Head of Sales", r51_phone="")
    desk.edit(worklist.FIXES, lambda r: r.update(decision=r["decision"] if r["change_to"] else ""))
    run = plan(desk)
    saved = json.loads((desk.run_dir(run) / cleanup.BEFORE).read_text())["corrections"]
    assert {x["field"]: (x["sure"], x["why"]) for x in saved} == {
        "city": (False, "a guess from your records, confirmed by whoever answered the list"),
        "jobtitle": (False, "typed by whoever answered the list"),
        "phone": (True, "the same number, written like most of yours")}  # fmt: skip


def test_the_manager_answers_for_each_field_and_only_a_yes_is_written(desk: Desk) -> None:
    desk.on(LISTED)
    listed(desk)
    say(desk, r51_jobtitle="", r51_phone="", r1_domain="", r1_city="Reno")
    was = json.loads(json.dumps(desk.fake.records))
    run = plan(desk)
    folder = desk.run_dir(run)
    with api.opened("acme", "hubspot", db=desk.db, out=desk.out, env=ENV, transport=desk.fake) as d:
        with manager.quick():
            _, page = d.ask(run, "Ray Pike")
        items = manager.shown(page.read_text(encoding="ascii"))["items"]
        skip = {n for n, x in enumerate(items) if x["field"] in ("jobtitle", "domain")}
        assert len(skip) == 2
        heard = d.hear(run, manager.answer(page.read_text(encoding="ascii"), skip=skip))
        assert (heard.said(yes=True), heard.said(yes=False)) == ("2 corrections", "2 corrections")
        c = d.confirmation(run)
        assert {x["field"] for x in c.corrections} == {"phone", "city"} and c.phrase == "CHANGE 2"
        assert any("and skipped 2 corrections. Those are not made." in w for w in c.warning)
    after = {(r["record_id"], r["field"]): r["value_after"] for r in desk.rows(folder / cleanup.AFTER_CSV)}
    assert after["51", "phone"].lstrip("'") == "(212) 555-0101" and ("51", "jobtitle") not in after
    assert desk.go("--apply", run, answers=("Ana Ruiz", "CHANGE 2")) == 0, desk.lines
    want = was
    want["contacts"]["51"]["phone"], want["companies"]["1"]["city"] = "(212) 555-0101", "Reno"
    assert desk.fake.records == want  # nothing else moved
    result = {r["field"]: (r["outcome"], r["detail"]) for r in desk.rows(folder / cleanup.RESULT_CSV)}
    assert result["phone"][0] == result["city"][0] == "changed"
    assert "skipped by Ana Ruiz" in result["jobtitle"][1] and result["jobtitle"][0] != "changed"
    with desk.conn() as conn:
        seen = trail.rows(conn, "acme", "hubspot", desk.work / "runs")
        assert {(r["field"], r["manager_said"], r["outcome"], bool(r["started_by"])) for r in seen if r["field"]} == {
            ("phone", "approved", "changed", True), ("city", "approved", "changed", True),
            ("jobtitle", "skipped", "not tried", False), ("domain", "skipped", "not tried", False)}  # fmt: skip
        u = wb.undo(conn, "acme", HSA, run, client=client_for(conn, "hubspot", desk.fake))
        assert {(r["field"], r["after"]) for r in u.rows} == {("phone", "212.555.0101"), ("city", None)}


def test_phone_numbers_stay_out_until_their_fields_are_listed(desk: Desk) -> None:
    desk.on({k: v for k, v in LISTED.items() if k != "phones"})
    assert not any(field == "phone" for _, field in listed(desk))


def test_only_a_cleanup_may_write_a_listed_phone_field(desk: Desk) -> None:
    desk.on(LISTED)
    change = [wb.Change("contacts", "hubspot:51", "phone", "(212) 555-0101")]
    with desk.conn() as conn:
        client = client_for(conn, "hubspot", desk.fake)
        assert wb.preview(conn, "acme", HSA, change, client=client).rows == []
        assert len(wb.preview(conn, "acme", HSA, change, client=client, cleanup=True).rows) == 1


def test_a_key_that_may_not_see_the_other_fields_gets_a_shorter_list(desk: Desk) -> None:
    desk.on(LISTED)
    send: Callable[[Request, float], Response] = desk.fake.send
    status = 403

    def closed(request: Request, timeout: float) -> Response:
        return _json(status, {}) if request.url.endswith(("/contacts/email", "/companies/state")) else send(request, timeout)

    desk.fake.send = closed  # type: ignore[method-assign]
    fixes = listed(desk)
    assert not fixes["1", "domain"]["change_to"] and fixes["51", "phone"]["change_to"] == "(212) 555-0101"
    status = 400
    assert desk.go("--list") == 1  # anything else that goes wrong stops it


def test_a_cleanup_has_a_limit_of_its_own_on_corrections(desk: Desk) -> None:
    desk.on({**LISTED, "max_fixes": "1"})
    listed(desk)
    say(desk, r51_jobtitle="", r51_phone="")
    assert desk.go("--plan") == 1 and desk.said("2 fields would change, over this business's limit of 1 (setting max_fixes)")
    desk.on({**LISTED, "max_records": "1", "max_fixes": "all"})
    plan(desk)
    desk.on({**LISTED, "max_records": "1"})
    assert desk.go("--plan") == 1 and desk.said("(setting max_records)")


def test_a_list_made_before_there_were_guesses_can_still_be_answered(desk: Desk) -> None:
    desk.on(LISTED)
    listed(desk)
    rows = desk.rows(desk.work / worklist.FIXES)
    old = worklist.FIX_HEADER[:-1]
    lines = [",".join(old), *(",".join(f'"{r[k]}"' for k in old) for r in rows if r["field"] == "jobtitle")]
    (desk.work / worklist.FIXES).write_text("\n".join(lines).replace('"","contact","hubspot:51"', '"yes","contact","hubspot:51"'))
    made = json.loads((desk.work / worklist.MADE).read_text())
    made["fixes"] = [x for x in made["fixes"] if "jobtitle" in json.dumps(x)]
    made.pop("offers")
    (desk.work / worklist.MADE).write_text(json.dumps(made))
    run = plan(desk)
    (x,) = json.loads((desk.run_dir(run) / cleanup.BEFORE).read_text())["corrections"]
    assert (x["field"], x["sure"], x["why"]) == ("jobtitle", False, "typed by whoever answered the list")


@pytest.mark.parametrize(("settings", "why"), [
    ({"phones": "contacts:jobtitle"}, "phones: contacts.jobtitle is not a phone field"),
    ({"phones": "contacts:phone_email"}, "is not a phone field"),
    ({"phones": "contacts"}, "phones: name each of"),
    ({"phones": "contacts:phone,phone"}, "phones: contacts needs at least one field, each named once"),
    ({"phones": "contacts:Bad-Phone"}, "phones: contacts field 'Bad-Phone' is not a valid"),
    ({"max_fixes": "0"}, "max_fixes must be all"), ({"max_fixes": "many"}, "max_fixes must be all"),
    ({"max_fixes": ""}, "max_fixes must be all"), ({"max_fixes": "1" * 10}, "max_fixes must be all"),
    ({"max_fixes": "\u0661"}, "max_fixes must be all"),
])  # fmt: skip
def test_bad_settings_are_refused(tmp_path: Path, settings: dict[str, str], why: str) -> None:
    with warehouse.connect(tmp_path / "w.db") as conn:
        warehouse.migrate(conn)
        with pytest.raises(ig.IntegrationError, match=why):
            ig.connect(conn, "acme", "hubspot-write", HS, settings={**SETTINGS, **settings})


def test_a_yes_or_no_field_named_like_a_phone_is_refused(tmp_path: Path) -> None:
    fake = FakeSalesforce()
    fake.fields += [{"name": "Do_Not_Phone__c", "type": "boolean", "updateable": True},
                    {"name": "Phone", "type": "phone", "updateable": True}]  # fmt: skip
    with warehouse.connect(tmp_path / "w.db") as conn:
        warehouse.migrate(conn)
        ig.connect(conn, "acme", "salesforce-write", SF, settings={**SF_SETTINGS, "phones": "accounts:Do_Not_Phone__c"})
        with pytest.raises(AssertionError, match="does not hold a phone number"):
            turn_on(conn, "salesforce", fake, {**SF_SETTINGS, "phones": "accounts:Do_Not_Phone__c"})
        turn_on(conn, "salesforce", fake, {**SF_SETTINGS, "phones": "accounts:Phone"})


