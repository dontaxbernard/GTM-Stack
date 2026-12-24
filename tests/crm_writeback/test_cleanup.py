"""The monthly cleanup against a made-up HubSpot account that can really lose data: saved before and after, a yes on
every change, two confirmations, one merge at a time. Every record and value here is made up."""

from __future__ import annotations

import csv
import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_cleanup as cli
from gtm_stack.cli import crm_writeback as writeback_cli
from gtm_stack.core.client import CallFailed, Monitor, Request, Response
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import cleanup, hubspot, worklist
from gtm_stack.crm_writeback import desk as api
from gtm_stack.data import lifecycle, warehouse
from gtm_stack.quality import review_lists
from tests.crm_writeback.test_writeback import ENV, HS, SF, SF_ID, SF_SETTINGS, FakeHubSpot, FakeSalesforce, _json
from tests.crm_writeback.test_writeback import client as client_for

HSA = hubspot.ADAPTER
SETTINGS = {"fields": "accounts:city,country,gtm_score;contacts:jobtitle", "score_field": "gtm_score",
            "max_merges": "10", "approver": "Ana Ruiz"}  # fmt: skip
CONFIRM = ("Ana Ruiz", "MERGE 2")


class Portal(FakeHubSpot):
    """Adds whole companies, their links and the merge. `new_ids`: a merge makes a new record id, as HubSpot does until
    March 2027. `trouble` makes merges misbehave."""

    def __init__(self) -> None:
        super().__init__()
        self.records = {"companies": {
            "1": {"name": "Alder Labs", "domain": "alder.example", "city": "Reno", "country": "United States",
                  "phone": "", "tier": "gold", "hs_score": "9"},
            "2": {"name": "ALDER  LABS", "domain": "www.alder.example", "city": "Sparks", "country": "USA",
                  "phone": "555-0100", "tier": "gold", "hs_score": "4"},
            "3": {"name": "Birch Works", "domain": "birch.example", "city": "", "country": "United States"},
            "4": {"name": "Birch Works", "domain": "eu.birch.example", "city": "Napa", "country": ""},
            "5": {"name": "Cobalt Foods", "domain": "cobalt.example", "city": " Las  Vegas", "country": "US"},
        }, "contacts": {"51": {"jobtitle": ""}}, "deals": {}}  # fmt: skip
        self.links: dict[str, dict[str, list[str]]] = {
            "1": {"contacts": ["51", "52"], "deals": ["71"]}, "2": {"contacts": ["53"], "notes": ["91", "92"]},
            "3": {}, "4": {"tickets": ["81"]}, "5": {}}  # fmt: skip
        text = {"type": "string", "fieldType": "text"}
        self.props = {**dict.fromkeys(("name", "domain", "city", "country", "phone", "tier", "jobtitle", SYNC), text),
                      "gtm_score": {"type": "number", "fieldType": "number"},
                      "hs_score": {"type": "number", "calculated": True},
                      "createdate": {"type": "datetime", "modificationMetadata": {"readOnlyValue": True}}}  # fmt: skip
        self.gone: dict[str, str] = {}  # a merged id -> the record it is now
        self.new_ids = True
        self.trouble: str | None = None
        self.page = 100
        self.merges = 0
        self.on_merge: Callable[[], None] | None = None

    def send(self, request: Request, timeout: float) -> Response:
        path = urlsplit(request.url).path
        body = json.loads(request.body or b"{}")
        parts = path.strip("/").split("/")
        if path == "/crm/v3/properties/companies":
            self.sent.append(request)
            return _json(200, {"results": [{"name": n, **p} for n, p in self.props.items()] + ["junk"]})
        if path.startswith("/crm/v4/associations/companies/"):
            self.sent.append(request)
            return self._links(parts[4], body)
        if path == "/crm/objects/2026-09/companies/merge":
            self.sent.append(request)
            return self._merge(body["primaryObjectId"], body["objectIdToMerge"])
        if parts[:4] == ["crm", "v3", "objects", "companies"] and len(parts) == 5:
            self.sent.append(request)
            rid = parts[4]
            while rid in self.gone:
                rid = self.gone[rid]
            return _json(200, {"id": rid}) if rid in self.records["companies"] else _json(404, {})
        return super().send(request, timeout)

    def _links(self, kind: str, body: dict[str, Any]) -> Response:
        results, errors = [], []
        for i in body["inputs"]:
            ids, start = self.links.get(i["id"], {}).get(kind, []), int(i.get("after", "0"))
            if not ids:
                errors.append({"subCategory": "crm.associations.NO_ASSOCIATIONS_FOUND", "context": {}})
                continue
            row: dict[str, Any] = {"from": {"id": i["id"]}, "to": [{"toObjectId": int(x)} for x in
                                                                    ids[start:start + self.page]]}  # fmt: skip
            if start + self.page < len(ids):
                row["paging"] = {"next": {"after": str(start + self.page)}}
            results.append(row)
        return _json(207 if errors else 200, {"results": results, **({"errors": errors} if errors else {})})

    def _merge(self, keep: str, gone: str) -> Response:
        if self.trouble == "400":
            return _json(400, {"category": "VALIDATION_ERROR"})
        if self.trouble == "503":
            return _json(503, {})
        a, b = self.records["companies"].pop(keep), self.records["companies"].pop(gone)
        la, lb = self.links.pop(keep), self.links.pop(gone)
        self.merges += 1
        new = str(1000 + self.merges) if self.new_ids else keep
        merged = {n: a.get(n) or b.get(n) for n in {*a, *b}}
        links = {k: [*la.get(k, []), *lb.get(k, [])] for k in {*la, *lb}}
        if self.trouble == "loses":
            merged["phone"], links["notes"] = "", []
        self.records["companies"][new], self.links[new] = merged, links
        self.gone |= {i: new for i in (keep, gone) if i != new}
        if self.on_merge is not None:
            self.on_merge()
        if self.trouble == "503-landed":
            return _json(503, {})
        if self.trouble == "text":
            return Response(200, {}, b"<html>")
        return _json(200, {"id": None if self.trouble == "no-id" else new})

    def writes(self) -> int:
        return sum(r.url.endswith(("/batch/update", "/merge")) for r in self.sent)


SYNC = cleanup.SYNCED


def _always(reply: Any) -> Callable[[str, dict[str, Any]], Response]:
    return lambda kind, body: _json(200, reply)


def seed(out: Path, crm: str, companies: dict[str, dict[str, Any]], contacts: tuple[str, ...] = ()) -> None:
    """The synced copy of the CRM that --list reads."""
    path = out / "crm" / crm / "warehouse.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(path)
    warehouse.migrate(conn)
    warehouse.load(conn, "accounts", [
        {"account_id": f"{crm}:{i}", "domain": c.get("domain", ""), "name": c["name"], "segment_id": None,
         "employees": None, "region": None, "owner_id": None, "source_ids": json.dumps({crm: i}), "merged_into": None,  "deleted_in_crm_at": None} for i, c in companies.items()])  # fmt: skip
    warehouse.load(conn, "contacts", [
        {"contact_id": f"{crm}:{i}", "account_id": f"{crm}:1", "email_hash": i.zfill(64), "role": None, "seniority": None,
         "last_verified_at": None, "deleted_in_crm_at": None} for i in contacts])  # fmt: skip
    conn.close()


class Desk:
    """One business's machine: the command line, its files, and answers typed at the terminal."""

    def __init__(self, tmp: Path) -> None:
        self.out, self.db, self.fake = tmp / "out", tmp / "warehouse.db", Portal()
        self.lines: list[str] = []
        self.work = self.out / "cleanup" / "acme" / "hubspot"
        self.waited: list[float] = []

    def on(self, settings: dict[str, str] | None = None) -> None:
        with self.conn() as conn:
            ig.connect(conn, "acme", "hubspot-write", HS, settings=settings or SETTINGS)
            ok, detail = ig.test(conn, "acme", "hubspot-write", transport=self.fake, audit=guard.ListAudit(),
                                 monitor=Monitor(), env=ENV)  # fmt: skip
            assert ok, detail
            ig.enable(conn, "acme", "hubspot-write")

    def conn(self) -> sqlite3.Connection:
        conn = warehouse.connect(self.db)
        warehouse.migrate(conn)
        return conn

    def go(self, *args: str, answers: tuple[str, ...] = (), tty: bool = True, crm: str = "hubspot",
           fake: Any = None) -> int:  # fmt: skip
        left = list(answers)
        self.lines = []

        def ask(question: str) -> str:
            self.lines.append(question)
            return left.pop(0)

        return cli.main(["--tenant", "acme", "--crm", crm, "--db", str(self.db), "--out", str(self.out), *args],
                        env=ENV, transport=fake or self.fake, say=self.lines.append, ask=ask,
                        interactive=lambda: tty, sleep=self.waited.append)  # fmt: skip

    def said(self, text: str) -> bool:
        return any(text in line for line in self.lines)

    def rows(self, path: Path) -> list[dict[str, str]]:
        with path.open(encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))

    def edit(self, name: str, change: Callable[[dict[str, str]], None]) -> None:
        rows = self.rows(self.work / name)
        header = worklist.FIX_HEADER if name == worklist.FIXES else review_lists.MERGE_HEADER
        for r in rows:
            change(r)
        with (self.work / name).open("w", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, header)
            w.writeheader()
            w.writerows(rows)

    def planned(self, merges: str = "yes", **fixes: str) -> str:
        """List, answer, plan; returns the run. `fixes`: record id -> its new city."""
        assert self.go("--list") == 0, self.lines
        self.edit(worklist.MERGES, lambda r: r.update(decision=merges))

        def fix(r: dict[str, str]) -> None:
            value = fixes.get("c" + r["record_id"].removeprefix("hubspot:"))
            if value and r["field"] == "city":
                r.update(decision="yes", change_to=value)

        self.edit(worklist.FIXES, fix)
        assert self.go("--plan") == 0, self.lines
        return self.lines[0].split("plan ")[1].split(":")[0]

    def run_dir(self, run: str) -> Path:
        return self.work / "runs" / run


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    d = Desk(tmp_path)
    d.on()
    seed(d.out, "hubspot", d.fake.records["companies"], ("51",))
    yield d


# --- the whole path -------------------------------------------------------------------------------------------------


def test_a_cleanup_saves_before_and_after_confirms_twice_and_loses_nothing(desk: Desk) -> None:
    fake = desk.fake
    before = json.loads(json.dumps(fake.records["companies"]))
    run = desk.planned(c3="Fresno")
    assert fake.writes() == 0  # listing and planning only read
    folder = desk.run_dir(run)
    saved = json.loads((folder / "before.json").read_text())
    assert saved["records"]["2"]["values"] == {k: v for k, v in before["2"].items() if v}
    assert saved["records"]["2"]["links"] == {"contacts": ["53"], "notes": ["91", "92"]}
    after = desk.rows(folder / "after.csv")
    city = next(r for r in after if r["record_id"] == "1" and r["field"] == "city")
    assert (city["value_after"], city["value_replaced"], city["from_record_id"]) == ("Reno", "Sparks", "2")
    assert next(r["value_after"] for r in after if r["record_id"] == "3" and r["field"] == "city") == "Fresno"
    assert desk.go("--apply", run, answers=CONFIRM) == 0, desk.lines
    # The last question says what is permanent and where the old data is, before the phrase is asked for.
    text = "\n".join(desk.lines)
    assert text.index("ARE YOU SURE?") < text.index("MERGES ARE PERMANENT") < text.index("type MERGE 2")
    assert "before.csv" in text[text.index("ARE YOU SURE?"):] and "Nothing has changed yet" in text
    merged = fake.records["companies"]["1001"]
    assert (merged["city"], merged["phone"]) == ("Reno", "555-0100")  # the kept value wins, a gap is filled
    assert fake.links["1001"] == {"contacts": ["51", "52", "53"], "deals": ["71"], "notes": ["91", "92"]}
    assert fake.records["companies"]["1002"]["city"] == "Fresno"
    outcomes = {(r["change"], r["record_id"]): r["outcome"] for r in desk.rows(folder / "result.csv")}
    assert outcomes == {("correct", "3"): "changed", ("merge", "1"): "merged", ("merge", "3"): "merged"}
    live = desk.rows(folder / "after-live.csv")
    assert {r["value"] for r in live if r["record_id"] == "1001" and r["what"] == "linked"} == {
        "51", "52", "53", "71", "91", "92"}  # fmt: skip
    with desk.conn() as conn:
        assert wb.run(conn, "acme", run)["approved_by"].startswith("Ana Ruiz (")
    assert desk.go("--apply", run, answers=CONFIRM) == 1 and desk.said("is applied")
    audit = [json.loads(line) for line in (folder / "audit.jsonl").read_text().splitlines()]
    sent = [r for r in audit if r["operation"] == "merge_companies"]
    assert [(r["rule_id"], r["outcome"]) for r in sent] == [("GG6", "allowed")] * 2
    assert not any("Reno" in json.dumps(r) for r in audit)  # values stay out of the audit


def test_a_record_id_kept_by_the_merge_works_too(desk: Desk) -> None:
    desk.fake.new_ids = False
    run = desk.planned()
    assert desk.go("--apply", run, answers=CONFIRM) == 0, desk.lines
    assert set(desk.fake.records["companies"]) == {"1", "3", "5"}


def test_three_of_one_company_merge_one_after_another(desk: Desk) -> None:
    desk.fake.records["companies"]["6"] = {"name": "Alder Labs", "domain": "alder.example", "city": "Elko"}
    desk.fake.links["6"] = {"deals": ["72"]}
    with warehouse.connect(desk.out / "crm" / "hubspot" / "warehouse.db") as conn:
        warehouse.load(conn, "accounts", [{"account_id": "hubspot:6", "domain": "alder.example", "name": "Alder Labs",
                                           "segment_id": None, "employees": None, "region": None, "owner_id": None,
                                           "source_ids": '{"hubspot": "6"}', "merged_into": None,  "deleted_in_crm_at": None}])  # fmt: skip
    run = desk.planned()
    assert desk.go("--apply", run, answers=("ana  ruiz", "MERGE 3")) == 0, desk.lines
    whole = next(r for i, r in desk.fake.links.items() if "72" in r.get("deals", []))
    assert set(whole["contacts"]) == {"51", "52", "53"} and set(whole["deals"]) == {"71", "72"}


# --- nothing changes without a person ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("answers", "why"), [
    (("Someone Else",), "not the approver"), (("",), "not the approver"), (("Ana Ruiz", ""), "not confirmed"),
    (("Ana Ruiz", "yes"), "not confirmed"), (("Ana Ruiz", "merge 2"), "not confirmed"),
    (("Ana Ruiz", "MERGE 1"), "not confirmed"),
])  # fmt: skip
def test_a_wrong_name_or_phrase_changes_nothing(desk: Desk, answers: tuple[str, ...], why: str) -> None:
    run = desk.planned()
    assert desk.go("--apply", run, answers=answers) == 1 and desk.said(why)
    assert desk.fake.writes() == 0
    assert desk.go("--apply", run, answers=CONFIRM) == 0  # and it can still be confirmed later


def test_a_pipe_cannot_confirm(desk: Desk) -> None:
    run = desk.planned()
    assert desk.go("--apply", run, answers=CONFIRM, tty=False) == 1 and desk.said("at a terminal")
    assert desk.fake.writes() == 0


@pytest.mark.parametrize("name", ["before.json", "before.csv", "after.csv"])
@pytest.mark.parametrize("harm", ["gone", "edited"])
def test_nothing_is_sent_when_a_saved_file_is_gone_or_edited(desk: Desk, name: str, harm: str) -> None:
    run = desk.planned()
    path = desk.run_dir(run) / name
    path.unlink() if harm == "gone" else path.write_text(path.read_text() + " ")
    assert desk.go("--apply", run, answers=CONFIRM) == 1
    assert desk.said("is missing" if harm == "gone" else "changed after it was saved") and desk.fake.writes() == 0


def test_an_empty_decision_is_a_no_and_a_typed_no_is_remembered(desk: Desk) -> None:
    assert desk.go("--list") == 0
    assert desk.go("--plan") == 1 and desk.said("no row says yes")
    desk.planned(merges="no", c5="Ely")
    assert desk.go("--list") == 0
    assert {r["decision"] for r in desk.rows(desk.work / worklist.MERGES)} == {"no"}
    assert (desk.work / "earlier" / "2" / worklist.FIXES).is_file()  # an answered list is never written over


def test_merging_is_off_until_a_limit_is_set_and_never_passes_it(desk: Desk) -> None:
    for limit in (None, "1"):
        settings = {k: v for k, v in SETTINGS.items() if k != "max_merges"} | ({"max_merges": limit} if limit else {})
        desk.on(settings)
        assert desk.go("--list") == 0
        desk.edit(worklist.MERGES, lambda r: r.update(decision="y"))
        assert desk.go("--plan") == 1 and desk.said(f"over this business's limit of {limit or 0}")
    for bad in ("101", "-1", "x"):
        with desk.conn() as conn, pytest.raises(ig.IntegrationError, match="max_merges"):
            ig.connect(conn, "acme", "hubspot-write", HS, settings={**SETTINGS, "max_merges": bad})


def test_no_approver_no_plan(desk: Desk) -> None:
    desk.on({**SETTINGS, "approver": " "})
    assert desk.go("--list") == 0
    desk.edit(worklist.MERGES, lambda r: r.update(decision="yes"))
    assert desk.go("--plan") == 1 and desk.said("name who may approve")


def test_a_merge_without_a_yes_is_refused_by_the_guard(desk: Desk) -> None:
    with desk.conn() as conn:
        for approve in (None, lambda a: False, guard.approver({"update_companies"}, 5), guard.approver({"merge_companies"}, 0)):
            audit = guard.ListAudit()
            with pytest.raises(guard.GuardRefused) as err:
                HSA.merge(client_for(conn, "hubspot", desk.fake, audit=audit, approve=approve), "1", "2")
            assert err.value.result.rule_id == "GG6"
            assert [(r["rule_id"], r["outcome"]) for r in audit.records] == [("GG6", "not_approved")]
    assert desk.fake.merges == 0


def test_a_refused_approval_stops_the_run(desk: Desk) -> None:
    run = desk.planned()
    with desk.conn() as conn:
        c = client_for(conn, "hubspot", desk.fake)
        done = cleanup.apply(conn, "acme", HSA, run, client=c, once=c, folder=desk.run_dir(run), who="x")
        assert (done.status, done.reason) == ("stopped", "not approved by a person") and desk.fake.merges == 0
        assert [m["detail"] for m in cleanup.merges(conn, "acme", run)] == ["GG6", None]


def test_a_cleanup_cannot_be_applied_around_its_confirmation(desk: Desk) -> None:
    run = desk.planned(c5="Ely")
    lines: list[str] = []
    code = writeback_cli.main(["--tenant", "acme", "--crm", "hubspot", "--db", str(desk.db), "--out", str(desk.out),
                               "--apply", run], env=ENV, transport=desk.fake, say=lines.append, ask=lambda q: "yes 1",
                              interactive=lambda: True)  # fmt: skip
    assert code == 1 and "apply it with make crm-cleanup" in lines[-1] and desk.fake.writes() == 0


# --- pairs that must not be merged ----------------------------------------------------------------------------------


def _parent(p: Portal) -> None:
    p.links["1"]["companies"] = ["2"]


def _child(p: Portal) -> None:
    p.links["2"]["companies"] = ["1"]


@pytest.mark.parametrize(("change", "why"), [
    (_parent, "parent and child"), (_child, "parent and child"),
    (lambda p: p.records["companies"]["2"].update({SYNC: "001A"}), "syncs with Salesforce"),
    (lambda p: p.records["companies"]["2"].update(name="Other Co"), "renamed"),
    (lambda p: p.records["companies"]["1"].update(name=""), "renamed"),
    (lambda p: p.records["companies"].pop("2"), "no longer in the CRM"),
])  # fmt: skip
def test_a_pair_that_would_do_harm_is_blocked_whatever_was_typed(desk: Desk, change: Callable[[Portal], None],
                                                                 why: str) -> None:  # fmt: skip
    change(desk.fake)
    run = desk.planned()
    assert desk.said("not merging 2 into 1: ") and desk.said(why)
    assert desk.go("--apply", run, answers=("Ana Ruiz", "MERGE 1")) == 0, desk.lines
    assert desk.fake.merges == 1 and "1" in desk.fake.records["companies"]
    result = desk.rows(desk.run_dir(run) / "result.csv")
    assert [r["outcome"] for r in result if r["record_id"] == "1"] == ["not tried"]


def test_when_every_pair_is_blocked_there_is_nothing_to_apply(desk: Desk) -> None:
    desk.fake.records["companies"] = {}
    run = desk.planned()
    assert desk.go("--apply", run, answers=CONFIRM) == 1 and desk.said("nothing to change")


P = cleanup.Pair


def test_two_companies_called_different_never_end_up_as_one(desk: Desk) -> None:
    with desk.conn() as conn, pytest.raises(wb.WritebackError, match="companies 2 and 3 got a no, but the yeses would"):
        cleanup.plan(conn, "acme", HSA, [P("1", "2"), P("1", "3")], [P("2", "3")], [],
                     client=client_for(conn, "hubspot", desk.fake), runs=desk.work / "runs")  # fmt: skip


def test_a_parent_and_child_never_meet_through_a_third_record(desk: Desk) -> None:
    desk.fake.links["2"]["companies"] = ["3"]
    with desk.conn() as conn:
        p = cleanup.plan(conn, "acme", HSA, [P("1", "2", "Alder Labs", "Alder Labs"), P("1", "3", "Alder Labs", "Birch Works")],
                         [], [], client=client_for(conn, "hubspot", desk.fake), runs=desk.work / "runs")  # fmt: skip
    assert [x.merge for x in p.pairs] == ["2"] and "parent and child" in p.blocked[0][1]


@pytest.mark.parametrize("body", [b"<html>", b"[]", b"\xff"])
def test_an_answer_that_is_not_the_crm_s_is_refused_without_a_traceback(desk: Desk, body: bytes) -> None:
    with desk.conn() as conn:
        c = client_for(conn, "hubspot", desk.fake)
        desk.fake.send = lambda request, timeout: Response(200, {}, body)  # type: ignore[method-assign]
        with pytest.raises(wb.WritebackError):
            HSA.account(c, SETTINGS)
        with pytest.raises(wb.WritebackError):
            HSA.schema(c, "accounts", ["city"])
        with pytest.raises(wb.WritebackError):
            HSA.read(c, "accounts", ["1"], ["city"])
        with pytest.raises(wb.WritebackError):
            HSA.fields(c)


@pytest.mark.parametrize(("pairs", "changes", "why"), [
    ([P("1", "2"), P("3", "2")], [], "merged into two others"),
    ([P("1", "2"), P("2", "3")], [], "kept in one merge and merged away in another"),
    ([P("1", "x")], [], "not one of hubspot's"),
    ([P("1", "2")], [wb.Change("accounts", "hubspot:2", "city", "Reno")], "corrected and then merged away"),
    ([], [wb.Change("accounts", "hubspot:5", "city", None)], "never empties a field"),
    ([], [wb.Change("accounts", "hubspot:5", "city", " ")], "never empties a field"),
    ([], [wb.Change("accounts", "hubspot:5", "city", "=1+1")], "bad_value 1"),
])  # fmt: skip
def test_yeses_that_cannot_be_carried_out_refuse_the_plan(desk: Desk, pairs: list[cleanup.Pair],
                                                          changes: list[wb.Change], why: str) -> None:  # fmt: skip
    with desk.conn() as conn, pytest.raises(wb.WritebackError, match=why):
        cleanup.plan(conn, "acme", HSA, pairs, [], changes, client=client_for(conn, "hubspot", desk.fake),
                     runs=desk.work / "runs")  # fmt: skip


# --- people keep working while we do ----------------------------------------------------------------------------------


@pytest.mark.parametrize("change", [
    lambda p: p.records["companies"]["2"].update(phone="555-0101"),
    lambda p: p.records["companies"]["1"].update(tier="silver"),
    lambda p: p.links["1"]["deals"].append("73"),
    lambda p: p.records["companies"].pop("2"),
])  # fmt: skip
def test_a_pair_someone_changed_since_the_plan_is_left_alone(desk: Desk, change: Callable[[Portal], None]) -> None:
    run = desk.planned()
    change(desk.fake)
    assert desk.go("--apply", run, answers=CONFIRM) == 0, desk.lines
    assert desk.said("1 merged, 1 skipped") and "1" in desk.fake.records["companies"]


def test_a_field_the_crm_works_out_itself_does_not_count_as_a_change(desk: Desk) -> None:
    run = desk.planned()
    desk.fake.records["companies"]["1"]["hs_score"] = "10"
    assert desk.go("--apply", run, answers=CONFIRM) == 0 and desk.said("2 merged")


def test_turning_write_back_off_stops_before_the_next_merge(desk: Desk) -> None:
    run = desk.planned()

    def off() -> None:
        with desk.conn() as conn:
            ig.disable(conn, "acme", "hubspot-write")

    desk.fake.on_merge = off
    assert desk.go("--apply", run, answers=CONFIRM) == 1 and desk.said("turned off during the run")
    assert desk.fake.merges == 1 and desk.said("1 not reached")


# --- when the CRM misbehaves ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(("trouble", "why", "merges"), [
    ("400", "refused a merge (VALIDATION_ERROR)", 0), ("503", "whether it landed is unknown", 0),
    ("503-landed", "whether it landed is unknown", 1), ("text", "unreadable", 1), ("no-id", "unreadable", 1),
    ("loses", "1 field(s) and 2 link(s) not found", 1),
])  # fmt: skip
def test_the_first_merge_that_goes_wrong_stops_the_run_and_is_sent_once(desk: Desk, trouble: str, why: str,
                                                                        merges: int) -> None:  # fmt: skip
    run = desk.planned()
    desk.fake.trouble = trouble
    assert desk.go("--apply", run, answers=CONFIRM) == 1 and desk.said(why), desk.lines
    assert desk.fake.merges == merges
    assert sum(r.url.endswith("/merge") for r in desk.fake.sent) == 1  # never retried, and the second never tried
    desk.fake.trouble = None
    code = desk.go("--check", run)
    result = {r["record_id"]: r for r in desk.rows(desk.run_dir(run) / "result.csv")}
    assert result["3"]["outcome"] == "not reached"
    want = {"400": "failed", "503": "failed", "loses": "merged, needs a look"}.get(trouble, "merged")
    assert result["1"]["outcome"] == want and code == 1  # a run that stopped never reads as finished
    assert desk.go("--apply", run, answers=CONFIRM) == 1 and desk.fake.merges == merges


def test_a_merged_record_that_shows_up_late_is_waited_for(desk: Desk) -> None:
    run = desk.planned()
    fake, slow, real = desk.fake, [3], desk.fake._links

    def late(kind: str, body: dict[str, Any]) -> Response:
        if fake.merges and kind == "contacts" and slow[0]:
            slow[0] -= 1
            return _json(200, {"results": []})
        return real(kind, body)

    fake._links = late  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=CONFIRM) == 0, desk.lines
    assert desk.waited[-3:] == [2.0, 5.0, 10.0]


def test_a_result_that_cannot_be_read_stops_the_run_and_check_settles_it(desk: Desk) -> None:
    run = desk.planned()
    real = desk.fake.send

    def dark(request: Request, timeout: float) -> Response:
        return _json(403, {}) if desk.fake.merges and not request.url.endswith("details") else real(request, timeout)

    desk.fake.send = dark  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=CONFIRM) == 1
    assert desk.said("the result could not be read (HTTP 403)") and desk.said("could not be read for after-live.csv")
    assert (desk.run_dir(run) / "result.csv").is_file()
    desk.fake.send = real  # type: ignore[method-assign]
    desk.go("--check", run)
    assert desk.said("1 merged") and not desk.said("need a look")


def test_a_record_that_cannot_be_read_before_its_merge_is_not_merged(desk: Desk) -> None:
    run = desk.planned()
    desk.fake._links = lambda kind, body: _json(200, {"errors": [{"subCategory": "x"}], "results": []})  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=CONFIRM) == 1
    assert desk.said("could not be read before its merge") and desk.fake.merges == 0


def test_corrections_that_fail_stop_the_run_before_any_merge(desk: Desk) -> None:
    for fail, why in (("400", "refused a whole batch"), ("207", "a correction was not written")):
        run = desk.planned(c5="Ely")
        desk.fake.fail = fail
        if fail == "207":  # this fake refuses record 2 only, so make the correction land on it
            real = desk.fake._update
            desk.fake._update = lambda obj, body, real=real: _json(207, {"errors": [  # type: ignore[method-assign,misc]
                {"category": "VALIDATION_ERROR", "context": {"ids": ["5"]}}]})  # fmt: skip
        assert desk.go("--apply", run, answers=CONFIRM) == 1 and desk.said(why), desk.lines
        assert desk.fake.merges == 0


@pytest.mark.parametrize("portal", [None, 7])
def test_a_run_whose_first_reads_fail_can_be_tried_again(desk: Desk, portal: int | None) -> None:
    run = desk.planned()
    real, mine = desk.fake.send, desk.fake.portal

    def down(request: Request, timeout: float) -> Response:
        return _json(401, {}) if portal is None else real(request, timeout)

    desk.fake.send, desk.fake.portal = down, portal or mine  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=CONFIRM) == 1
    assert desk.said("another hubspot account" if portal else "could not be read (HTTP 401)")
    if portal:
        assert desk.go("--check", run) == 1 and desk.said("changed another hubspot account")
    desk.fake.send, desk.fake.portal = real, mine  # type: ignore[method-assign]
    assert desk.fake.writes() == 0 and desk.go("--apply", run, answers=CONFIRM) == 0


def test_check_settles_a_run_whose_process_died(desk: Desk) -> None:
    run = desk.planned(c5="Ely")
    assert desk.go("--check", run) == 1 and desk.said("was not applied")

    def die() -> None:
        raise KeyboardInterrupt

    desk.fake.on_merge = die
    with pytest.raises(KeyboardInterrupt):
        desk.go("--apply", run, answers=CONFIRM)
    desk.fake.on_merge = None
    assert desk.go("--check", run) == 1 and desk.said("stopped") and desk.said("1 corrected, 1 merged")
    with desk.conn() as conn:
        assert cleanup._cleanup(conn, "acme", run)["status"] == "stopped"


def test_a_merge_that_vanished_stays_unknown(desk: Desk) -> None:
    run = desk.planned()
    desk.fake.trouble = "503"
    desk.go("--apply", run, answers=CONFIRM)
    del desk.fake.records["companies"]["2"]
    assert desk.go("--check", run) == 1 and desk.said("1 change(s) need a look")


def test_a_correction_in_a_cleanup_can_be_put_back(desk: Desk) -> None:
    run = desk.planned(merges="", c5="Ely")
    assert desk.go("--apply", run, answers=("Ana Ruiz", "CHANGE 1")) == 0, desk.lines
    assert not desk.said("PERMANENT") and desk.fake.records["companies"]["5"]["city"] == "Ely"
    with desk.conn() as conn:
        u = wb.undo(conn, "acme", HSA, run, client=client_for(conn, "hubspot", desk.fake))
    assert [(r["record_id"], r["before"], r["after"]) for r in u.rows] == [("5", "Ely", " Las  Vegas")]


def test_a_write_back_that_loses_its_reads_part_way_stops_and_can_be_undone(desk: Desk) -> None:
    desk.fake.records["contacts"]["51"]["jobtitle"] = "CFO"
    changes = [wb.Change("accounts", "hubspot:5", "city", "Ely"), wb.Change("contacts", "hubspot:51", "jobtitle", "CEO")]
    real = desk.fake.send
    with desk.conn() as conn:
        p = wb.preview(conn, "acme", HSA, changes, client=client_for(conn, "hubspot", desk.fake))

        def dark(request: Request, timeout: float) -> Response:
            return _json(403, {}) if request.url.endswith("contacts/batch/read") else real(request, timeout)

        desk.fake.send = dark  # type: ignore[method-assign]
        yes = client_for(conn, "hubspot", desk.fake, approve=lambda a: True)
        done = wb.apply(conn, "acme", HSA, p.run_id, client=yes, who="x")
        assert (done.status, done.counts) == ("stopped", {"written": 1}) and "HTTP 403" in done.reason
        desk.fake.send = real  # type: ignore[method-assign]
        assert len(wb.undo(conn, "acme", HSA, p.run_id, client=yes).rows) == 1


# --- the lists --------------------------------------------------------------------------------------------------------


def test_the_list_proposes_merges_gaps_and_one_spelling(desk: Desk) -> None:
    for i in ("7", "8"):
        desk.fake.records["companies"][i] = {"name": f"Elm {i}", "city": "Las Vegas", "country": "United States"}
    with warehouse.connect(desk.out / "crm" / "hubspot" / "warehouse.db") as conn:
        warehouse.load(conn, "accounts", [
            {"account_id": f"hubspot:{i}", "domain": f"elm{i}.example", "name": f"Elm {i}", "segment_id": None,
             "employees": None, "region": None, "owner_id": None, "source_ids": "{}", "merged_into": None,  "deleted_in_crm_at": None} for i in ("7", "8")])  # fmt: skip
    assert desk.go("--list") == 0
    merges = desk.rows(desk.work / worklist.MERGES)
    assert [(r["keep_record_id"], r["merge_record_id"], r["decision"]) for r in merges] == [
        ("hubspot:1", "hubspot:2", ""), ("hubspot:3", "hubspot:4", "")]  # fmt: skip
    fixes = {(r["record"], r["record_id"], r["field"]): (r["value_now"], r["change_to"]) for r in
             desk.rows(desk.work / worklist.FIXES)}  # fmt: skip
    assert fixes == {("company", "hubspot:3", "city"): ("", ""),
                     ("company", "hubspot:5", "city"): (" Las  Vegas", "Las Vegas"),
                     ("company", "hubspot:5", "country"): ("US", "United States"),
                     ("contact", "hubspot:51", "jobtitle"): ("", "")}  # fmt: skip
    assert desk.fake.writes() == 0  # the score field is GTM Stack's own, so it is on no list


def test_spellings_need_a_clear_majority_and_leave_names_alone() -> None:
    assert worklist.spellings("city", {"1": "St. Louis", "2": "St Louis"}) == {}
    assert worklist.spellings("city", {"1": "St. Louis", "2": "St Louis", "3": "St Louis"}) == {
        "1": ("St Louis", "2 other record(s) spell it this way")}
    assert worklist.spellings("name", {"1": "ACME", "2": "Acme", "3": "Acme", "4": "Acme "}) == {
        "4": ("Acme", "stray spaces")}
    assert worklist.spellings("city", {"1": "  ", "2": "+Plus  Town"}) == {}  # a formula start is never written


def _slide(r: dict[str, str]) -> None:
    r.update(decision="yes", merge_name="Birch Works" if "LABS" in r["merge_name"] else "ALDER  LABS")


@pytest.mark.parametrize(("name", "change", "why"), [
    (worklist.MERGES, _slide, "merges.csv row 2: the ids and names don't match"),
    (worklist.MERGES, lambda r: r.update(decision="maybe"), "row 2: the decision must be yes, no or empty"),
    (worklist.MERGES, lambda r: r.update(decision="yes", keep_record_id="hubspot:1", keep_name="Alder Labs",
                                         merge_record_id="hubspot:2", merge_name="ALDER  LABS"), "on two rows"),
    (worklist.FIXES, lambda r: r.update(decision="yes", change_to="x", name="Someone"), "fixes.csv row 2: the record"),
    (worklist.FIXES, lambda r: r.update(decision="yes", change_to=" "), "change_to is empty"),
    (worklist.MERGES, lambda r: r.update(decision="not sure"), "no row says yes"),
])  # fmt: skip
def test_a_list_that_came_back_wrong_is_refused(desk: Desk, name: str, change: Callable[[dict[str, str]], None],
                                                why: str) -> None:  # fmt: skip
    assert desk.go("--list") == 0
    desk.edit(name, change)
    assert desk.go("--plan") == 1 and desk.said(why), desk.lines


@pytest.mark.parametrize(("text", "why"), [
    ("", "column headings"), ("a,b\n", "column headings"), ("\xff", "can't be read"),
    (",".join(review_lists.MERGE_HEADER) + "\nyes\n", "row 2: it has too many or too few"),
])  # fmt: skip
def test_a_broken_list_file_is_refused(desk: Desk, text: str, why: str) -> None:
    assert desk.go("--list") == 0
    (desk.work / worklist.MERGES).write_bytes(text.encode("latin-1"))
    assert desk.go("--plan") == 1 and desk.said(why)


def test_a_person_can_keep_the_other_record_of_a_pair(desk: Desk) -> None:
    assert desk.go("--list") == 0

    def swap(r: dict[str, str]) -> None:
        if r["keep_record_id"] == "hubspot:1":
            r["keep_record_id"], r["merge_record_id"] = r["merge_record_id"], r["keep_record_id"]
            r["keep_name"], r["merge_name"] = r["merge_name"], r["keep_name"]
            r["decision"] = "YES"

    desk.edit(worklist.MERGES, swap)
    assert desk.go("--plan") == 0
    run = desk.lines[0].split("plan ")[1].split(":")[0]
    assert desk.go("--apply", run, answers=("Ana Ruiz", "MERGE 1")) == 0
    assert desk.fake.records["companies"]["1001"]["city"] == "Sparks"


def test_a_name_that_looks_like_a_formula_survives_the_spreadsheet(tmp_path: Path) -> None:
    row = ("yes", "merge", "hubspot:1", "+Plus", "", 0, 0, "hubspot:2", "@Plus", "", 0, 0, "w")
    worklist.save(tmp_path, [row], [])
    yes, no, _ = worklist.read(tmp_path, "hubspot")
    assert yes == [P("1", "2", "+Plus", "@Plus")] and no == []


def test_a_value_quoted_for_the_spreadsheet_is_read_back_without_the_quote(tmp_path: Path) -> None:
    row = ("yes", "company", "hubspot:1", "Alder", "city", "", "+Plus", "w")
    worklist.save(tmp_path, [], [row])
    assert worklist.read(tmp_path, "hubspot")[2] == [wb.Change("accounts", "hubspot:1", "city", "+Plus")]


def test_an_earlier_list_with_a_file_missing_is_still_put_aside(tmp_path: Path) -> None:
    worklist.save(tmp_path, [], [])
    (tmp_path / worklist.FIXES).unlink()
    worklist.save(tmp_path, [], [])
    assert not (tmp_path / "earlier" / "1" / worklist.FIXES).exists() and (tmp_path / worklist.FIXES).is_file()


def test_plan_and_list_refuse_without_their_inputs(desk: Desk) -> None:
    assert desk.go("--plan") == 1 and desk.said("make one with --list")
    warehouse.remove(desk.out / "crm" / "hubspot" / "warehouse.db")
    assert desk.go("--list") == 1 and desk.said("run make crm-sync")
    assert cli.main(["--tenant", "../x", "--crm", "hubspot", "--db", str(desk.db), "--out", str(desk.out), "--list"],
                    env=ENV, transport=desk.fake, say=desk.lines.append) == 1  # fmt: skip
    assert desk.said("bad tenant id")


def test_a_failed_read_and_a_second_run_are_refused(desk: Desk) -> None:
    desk.fake.send = lambda request, timeout: _json(401, {})  # type: ignore[method-assign]
    assert desk.go("--list") == 1 and desk.said("a CRM read failed (HTTP 401)")
    with sync.lock(desk.out / "writeback" / "acme" / "hubspot" / "writeback.lock"):
        assert desk.go("--list") == 1 and desk.said("another run")


def test_a_long_plan_shows_the_first_corrections_and_every_merge(desk: Desk) -> None:
    more = {str(i): {"name": f"Fir {i}", "domain": f"fir{i}.example", "city": ""} for i in range(100, 125)}
    desk.fake.records["companies"] |= more
    warehouse.remove(desk.out / "crm" / "hubspot" / "warehouse.db")
    seed(desk.out, "hubspot", desk.fake.records["companies"])
    run = desk.planned(**{f"c{i}": "Ely" for i in more})
    desk.go("--apply", run, answers=("",))
    assert desk.said("... and 5 more in after.csv") and sum(" into " in line for line in desk.lines) == 2


def test_corrections_the_crm_already_has_are_counted(desk: Desk) -> None:
    assert desk.go("--list") == 0
    desk.edit(worklist.FIXES, lambda r: r.update(decision="yes", change_to="Ely") if r["record_id"] == "hubspot:5"
              and r["field"] == "city" else None)  # fmt: skip
    desk.fake.records["companies"]["5"]["city"] = "Ely"
    assert desk.go("--plan") == 0 and desk.said("unchanged 1") and not desk.said("--apply")


# --- the same steps as plain functions, for a page ----------------------------------------------------------------------


def test_a_page_can_do_every_step_without_a_file_or_a_terminal(desk: Desk) -> None:
    A = worklist.Answer
    at = {"db": desk.db, "out": desk.out, "env": ENV, "transport": desk.fake, "sleep": desk.waited.append}
    with api.opened("acme", "hubspot", **at) as d:  # type: ignore[arg-type]
        with pytest.raises(wb.WritebackError, match="no list"):
            d.proposals()
        assert d.make_lists() == (2, 4)
        first = {p.id: p for p in d.proposals()}
        pair = first["merge hubspot:1 hubspot:2"]
        assert (pair.kind, pair.record_id, pair.merge_name, pair.decision, pair.details["keep_contacts"]) == (
            "merge", "hubspot:1", "ALDER  LABS", "", "1")  # fmt: skip
        d.answer({pair.id: A("yes", swap=True), "merge hubspot:3 hubspot:4": A("no"),
                  "correct company hubspot:5 city": A("yes"),
                  "correct company hubspot:3 city": A("yes", " Fresno ")})  # fmt: skip
        now = {p.id: p for p in d.proposals()}  # the same ids after a swap, and every answer kept
        assert list(now) == list(first) and now[pair.id].record_id == "hubspot:2"
        assert [p.decision for p in now.values()].count("yes") == 3
        for answers, why in (({"merge hubspot:8 hubspot:9": A("yes")}, "not on the list"), ({pair.id: A("ok")}, "must be yes"),
                             ({"correct contact hubspot:51 jobtitle": A("yes")}, "needs the right value")):  # fmt: skip
            with pytest.raises(wb.WritebackError, match=why):
                d.answer(answers)
        assert {p.id: p for p in d.proposals()} == now  # a refused answer changes nothing
        d.answer({"correct contact hubspot:51 jobtitle": A("not sure")})
        assert {p.id: p.decision for p in d.proposals()}["correct contact hubspot:51 jobtitle"] == "not sure"
        run = d.plan().run_id
        c = d.confirmation(run)
        assert c.phrase == "MERGE 1" and c.before.is_file() and c.after.is_file() and len(c.corrections) == 2
        gone = [(r["field"], r["value_after"], r["value_replaced"]) for r in d.after(run) if r["value_replaced"]]
        assert ("city", "Sparks", "Reno") in gone and d.folder.stat().st_mode & 0o077 == 0
        assert "PERMANENT" in " ".join(c.warning) and api.progress(desk.db, "acme", run)[0] == "planned"
        for name, phrase, digest, why in (("Ana", c.phrase, c.digest, "not the approver"), (c.approver, "", c.digest, "not confirmed"),
                                          (c.approver, c.phrase, "0" * 64, "not what the approver was shown")):  # fmt: skip
            with pytest.raises(wb.WritebackError, match=why):
                d.apply(run, name=name, phrase=phrase, digest=digest, user="page")
        assert desk.fake.writes() == 0
        seen: list[tuple[str, dict[str, int]]] = []
        desk.fake.on_merge = lambda: seen.append((lambda p: (p[0], dict(p[2])))(api.progress(desk.db, "acme", run)))
        done = d.apply(run, name="ana ruiz", phrase=c.phrase, digest=c.digest, user="page")
        assert (done.status, done.merges["merged"]) == ("applied", 1) and seen == [("applying", {"sending": 1, "declined": 1})]
        with pytest.raises(wb.WritebackError, match="run id looks like"):
            d.confirmation("..")
    assert api.progress(desk.db, "acme", run) == ("applied", {"written": 2}, {"merged": 1, "declined": 1})
    for tenant, crm in (("..", "hubspot"), ("acme", "other")):
        with pytest.raises(wb.WritebackError), api.opened(tenant, crm, db=desk.db, out=desk.out):
            raise AssertionError("never opened")
    with pytest.raises(wb.WritebackError, match="not connected"), api.opened("else", "hubspot", db=desk.db, out=desk.out):
        raise AssertionError("never opened")


def test_no_change_to_the_records_shown_can_slip_under_the_confirmation(desk: Desk) -> None:
    """Two plans never share a digest, and one plan's stays the same until something in it changes."""
    a, b = desk.planned(), desk.planned(merges="", c5="Ely")
    with api.opened("acme", "hubspot", db=desk.db, out=desk.out, env=ENV, transport=desk.fake) as d:
        one, two = d.confirmation(a), d.confirmation(b)
        assert one.digest == d.confirmation(a).digest != two.digest
        with pytest.raises(wb.WritebackError, match="not what the approver was shown"):
            d.apply(b, name=one.approver, phrase=two.phrase, digest=one.digest, user="page")


# --- HubSpot's replies ------------------------------------------------------------------------------------------------


def test_every_page_of_links_is_read_and_anything_unclear_is_an_error(desk: Desk) -> None:
    fake = desk.fake
    fake.links["1"]["notes"], fake.page = [str(n) for n in range(300, 307)], 3
    with desk.conn() as conn:
        c = client_for(conn, "hubspot", fake)
        found = HSA.snapshot(c, ["1", "404"], ["name"])
        assert found["1"].links["notes"] == tuple(str(n) for n in range(300, 307)) and set(found) == {"1"}
        assert HSA.snapshot(c, ["404"], ["name"]) == {}
        one: dict[str, Any] = {"from": {"id": "1"}, "to": [{"toObjectId": 5}]}
        replies: list[Any] = [
                      {}, [], {"results": [], "errors": [{"subCategory": "crm.associations.RATE"}]},
                      {"results": [{**one, "to": None}]}, {"results": [{**one, "from": {"id": "9"}}]},
                      {"results": [{**one, "to": [{"toObjectId": "x"}]}]},
                      {"results": [{**one, "paging": {"next": {"after": "1"}}}]}]  # fmt: skip
        for reply in replies:
            fake._links = _always(reply)  # type: ignore[method-assign, assignment]
            with pytest.raises(wb.WritebackError, match="contacts linked to a company could not be read"):
                HSA.snapshot(c, ["1"], ["name"])


def test_company_fields_and_merged_ids_are_read_or_refused(desk: Desk) -> None:
    with desk.conn() as conn:
        c = client_for(conn, "hubspot", desk.fake)
        fields = HSA.fields(c)
        assert (fields["city"], fields["hs_score"], fields["createdate"]) == (True, False, False)
        desk.fake.send = lambda request, timeout: _json(200, {"id": "odd"})  # type: ignore[method-assign]
        with pytest.raises(wb.WritebackError, match="company fields could not be read"):
            HSA.fields(c)
        assert HSA.now_at(c, "1") is None
        desk.fake.send = lambda request, timeout: _json(403, {})  # type: ignore[method-assign]
        with pytest.raises(CallFailed) as err:
            HSA.now_at(c, "1")
        assert err.value.status == 403


def test_only_the_named_link_reads_and_the_merge_are_allowed(desk: Desk) -> None:
    """A read that goes as POST is allowed at its own address only, so it can't be used to change or remove a link."""
    with desk.conn() as conn:
        c = client_for(conn, "hubspot", desk.fake, approve=lambda a: True)
        for op, path, rule in (("links_contacts", "/crm/v4/associations/companies/contacts/batch/archive", "GG7"),
                               ("company", "/crm/v3/objects/companies/1", "GG4"),
                               ("delete_company", "/crm/v3/objects/companies/1", "GG3")):  # fmt: skip
            with pytest.raises(guard.GuardRefused) as err:
                c.call(op, "DELETE" if op != "links_contacts" else "POST", path)
            assert err.value.result.rule_id == rule
    assert desk.fake.writes() == 0


# --- the saved files and the journal ------------------------------------------------------------------------------------


def test_a_before_file_that_did_not_save_right_stops_the_plan(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cleanup, "load", lambda folder: ({}, {}))
    with desk.conn() as conn:
        with pytest.raises(wb.WritebackError, match="could not be read back"):
            cleanup.plan(conn, "acme", HSA, [P("1", "2", "Alder Labs", "Alder Labs")], [], [],
                         client=client_for(conn, "hubspot", desk.fake), runs=desk.work / "runs")  # fmt: skip
        assert conn.execute("SELECT COUNT(*) FROM crm_cleanups").fetchone()[0] == 0


def test_unreadable_before_files_unknown_runs_and_old_plans_are_refused(desk: Desk, tmp_path: Path) -> None:
    for text in ("{", "{}", '{"records": {"1": {}}}', '{"records": []}'):
        (tmp_path / "before.json").write_text(text)
        with pytest.raises(wb.WritebackError, match="missing or can't be read"):
            cleanup.load(tmp_path)
    run = desk.planned()
    with desk.conn() as conn:
        p = wb.preview(conn, "acme", HSA, [], client=client_for(conn, "hubspot", desk.fake))
        with pytest.raises(wb.WritebackError, match="is not a cleanup"):
            cleanup.check_files(conn, "acme", p.run_id, tmp_path)
        with pytest.raises(wb.WritebackError, match="older than 24 hours"):
            cleanup.check_apply(conn, "acme", HSA, run, desk.run_dir(run), now=datetime.now(UTC) + timedelta(hours=25))
    assert desk.go("--apply", "../../etc", answers=CONFIRM) == 1 and desk.said("looks like")
    assert desk.go("--apply", "20260101T000000Z-abcdef", answers=CONFIRM) == 1 and desk.said("no write-back run")


def test_what_is_missing_from_a_merged_record_is_counted() -> None:
    a = cleanup.Snapshot({"city": "Reno"}, {"deals": ("1",)})
    b = cleanup.Snapshot({"phone": "555-0100"}, {"deals": ("2",)})
    edit = {"city": True, "phone": True}
    whole = cleanup.Snapshot({"city": "Reno", "phone": "555-0100"}, {"deals": ("1", "2")})
    assert cleanup.missing([a, b], whole, edit, ()) is None
    odd = cleanup.Snapshot({"city": "Elko", "phone": "555-0100"}, {"deals": ("1", "2")})
    assert cleanup.missing([a, b], odd, edit, ()) == "1 field(s) and 0 link(s) not found on the merged record"
    assert cleanup.missing([a, b], odd, edit, (), strict=False) is None  # edited since: not a loss
    assert cleanup.missing([a, b], None, edit, ()) == "the merged record was not found"


def test_offboarding_deletes_the_cleanup_files_and_the_journal(desk: Desk) -> None:
    desk.planned(c5="Ely")
    with desk.conn() as conn:
        rec = lifecycle.purge_tenant(conn, "acme")
    assert rec["deleted"]["crm_merges"] == 2 and not any(rec["remaining"].values())


# --- Salesforce: corrections, with merges still by hand ----------------------------------------------------------------


def test_salesforce_takes_corrections_and_refuses_merges(tmp_path: Path) -> None:
    desk, fake = Desk(tmp_path), FakeSalesforce()
    fake.records[SF_ID]["Tier__c"] = None
    desk.work = desk.out / "cleanup" / "acme" / "salesforce"
    with desk.conn() as conn:
        ig.connect(conn, "acme", "salesforce-write", SF, settings={**SF_SETTINGS, "fields": "accounts:Tier__c",
                                                                   "approver": "Ana Ruiz"})  # fmt: skip
        assert ig.test(conn, "acme", "salesforce-write", transport=fake, audit=guard.ListAudit(),
                       monitor=Monitor(), env=ENV)[0]  # fmt: skip
        ig.enable(conn, "acme", "salesforce-write")
    twin = SF_ID[:-1] + "B"
    seed(desk.out, "salesforce", {SF_ID: {"name": "Alder", "domain": "alder.example"},
                                  twin: {"name": "Alder", "domain": "alder.example"},
                                  "short": {"name": "Elm", "domain": "elm.example"}})  # fmt: skip
    assert desk.go("--list", crm="salesforce", fake=fake) == 0, desk.lines
    desk.edit(worklist.MERGES, lambda r: r.update(decision="yes"))
    assert desk.go("--plan", crm="salesforce", fake=fake) == 1 and desk.said("can't merge salesforce records yet")
    desk.edit(worklist.MERGES, lambda r: r.update(decision=""))
    desk.edit(worklist.FIXES, lambda r: r.update(decision="yes", change_to="Gold"))
    assert desk.go("--plan", crm="salesforce", fake=fake) == 0, desk.lines
    run = desk.lines[0].split("plan ")[1].split(":")[0]
    assert desk.go("--apply", run, answers=("Ana Ruiz", "CHANGE 1"), crm="salesforce", fake=fake) == 0, desk.lines
    assert fake.records[SF_ID]["Tier__c"] == "Gold"
