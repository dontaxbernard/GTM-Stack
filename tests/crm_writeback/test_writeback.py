"""CRM write-back against fake HubSpot and Salesforce accounts: off by default, previewed, allow-listed, applied
once, journaled and undoable. Every record and value here is made up (example ids, made-up scores)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_writeback as cli
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import hubspot, salesforce
from gtm_stack.data import warehouse

ENV = {"GTM_ACME_HUBSPOT_WRITE": "hs-token", "GTM_ACME_SF_WRITE": "sf-token"}
HS = {"token": "env:GTM_ACME_HUBSPOT_WRITE"}
SF = {"token": "env:GTM_ACME_SF_WRITE"}
HS_SETTINGS = {"fields": "accounts:gtm_score,hubspot_owner_id,gtm_tier,gtm_hot;contacts:gtm_lead_score",
               "score_field": "gtm_score", "owner_field": "hubspot_owner_id"}  # fmt: skip
SF_ID = "001" + "A" * 15
SF_ID2 = "001" + "B" * 15
SF_OWNER = "005" + "C" * 15
SF_SETTINGS = {"fields": "accounts:GTM_Score__c,OwnerId,Tier__c,Hot__c", "instance_url": "https://acme.my.salesforce.com"}


class FakeHubSpot:
    """A HubSpot portal in memory. `fail` makes batch updates misbehave: "207", "400", "503", "text", "list",
    "silent" (no answer for a record)."""

    def __init__(self) -> None:
        self.portal: Any = 4242
        self.records: dict[str, dict[str, dict[str, Any]]] = {
            "companies": {"1": {"gtm_score": "10", "hubspot_owner_id": "", "gtm_tier": "b", "gtm_hot": "false"},
                          "2": {"gtm_score": None, "hubspot_owner_id": "77", "gtm_tier": None, "gtm_hot": None}},
            "contacts": {"5": {"gtm_lead_score": "3"}}, "deals": {}}  # fmt: skip
        self.props: dict[str, dict[str, Any]] = {
            "gtm_score": {"type": "number", "fieldType": "number"},
            "hubspot_owner_id": {"type": "enumeration", "fieldType": "select", "externalOptions": True, "options": []},
            "gtm_tier": {"type": "enumeration", "fieldType": "select", "options": [{"value": "a"}, {"value": "b"}]},
            "gtm_hot": {"type": "bool", "fieldType": "booleancheckbox"},
            "gtm_lead_score": {"type": "number", "fieldType": "number"},
        }  # fmt: skip
        self.owners = {"77": False, "88": False, "99": True}  # id -> archived
        self.fail: str | None = None
        self.sent: list[Request] = []
        self.on_read: Callable[[], None] | None = None

    def updates(self) -> list[dict[str, Any]]:
        return [json.loads(r.body or b"{}") for r in self.sent if r.url.endswith("/batch/update")]

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        path = urlsplit(request.url).path
        parts = path.strip("/").split("/")
        if path == "/account-info/v3/details":
            return _json(200, {"portalId": self.portal})
        if parts[:3] == ["crm", "v3", "properties"]:
            prop = self.props.get(parts[4])
            return _json(200, {"name": parts[4], **prop}) if prop is not None else _json(404, {})
        if parts[:3] == ["crm", "v3", "owners"]:
            if parts[3] == "500":
                return _json(500, {})
            return _json(200, {"id": parts[3], "archived": self.owners[parts[3]]}) if parts[3] in self.owners \
                else _json(404, {})
        obj, body = parts[3], json.loads(request.body or b"{}")
        if parts[-1] == "read":
            if self.on_read is not None:
                self.on_read()
            found = [{"id": i["id"], "properties": {p: self.records[obj][i["id"]].get(p) for p in body["properties"]}}
                     for i in body["inputs"] if i["id"] in self.records[obj]]  # fmt: skip
            return _json(200, {"results": [*found, {"id": "999999"}]})
        return self._update(obj, body)

    def _update(self, obj: str, body: dict[str, Any]) -> Response:
        if self.fail == "400":
            return _json(400, {"category": "VALIDATION_ERROR", "message": "a property is bad"})
        if self.fail == "503":
            return _json(503, {})
        if self.fail == "text":
            return Response(200, {}, b"<html>")
        if self.fail == "list":
            return _json(200, [])
        ok, errors = [], []
        for i in body["inputs"]:
            if self.fail == "207" and i["id"] == "2":
                errors.append({"status": "error", "category": "VALIDATION_ERROR", "context": {"ids": ["2"]}})
                continue
            if self.fail == "207-odd" and i["id"] == "2":
                errors.append({"category": "lower case!", "context": {"ids": ["2"]}})
                continue
            if self.fail == "silent" and i["id"] == "2":
                self.records[obj][i["id"]].update(i["properties"])
                continue
            self.records[obj][i["id"]].update(i["properties"])
            ok.append({"id": i["id"]})
        return _json(207 if errors else 200, {"results": [*ok, {"id": "777"}], "errors": errors})


class FakeSalesforce:
    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {
            SF_ID: {"GTM_Score__c": 10.0, "OwnerId": "005" + "D" * 15, "Tier__c": "Gold", "Hot__c": False},
            SF_ID2: {"GTM_Score__c": None, "OwnerId": SF_OWNER, "Tier__c": None, "Hot__c": None}}  # fmt: skip
        self.fields = [{"name": "Id", "type": "id", "updateable": False},
                       {"name": "GTM_Score__c", "type": "double", "updateable": True, "calculated": False},
                       {"name": "OwnerId", "type": "reference", "updateable": True},
                       {"name": "Tier__c", "type": "picklist", "updateable": True,
                        "picklistValues": [{"value": "Gold", "active": True}, {"value": "Old", "active": False}]},
                       {"name": "Hot__c", "type": "boolean", "updateable": True},
                       {"name": "Main_Line__c", "type": "phone", "updateable": True},
                       {"name": "Rollup__c", "type": "double", "updateable": True, "calculated": True}]  # fmt: skip
        self.users = {SF_OWNER}
        self.fail: str | None = None
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        path = urlsplit(request.url).path
        if path.endswith("/describe"):
            return _json(200, {"fields": self.fields})
        if path.endswith("/query"):
            q = parse_qs(urlsplit(request.url).query)["q"][0]
            if self.fail == "partial-query":
                return _json(200, {"records": [], "done": False})
            ids = [i.strip("'") for i in q.split("IN (")[1].rstrip(")").split(", ")]
            if " FROM User " in q:
                return _json(200, {"records": [{"Id": i} for i in ids if i in self.users], "done": True})
            names = q.split("SELECT Id, ")[1].split(" FROM ")[0].split(", ")
            return _json(200, {"done": True, "records": [{"Id": i, **{n.upper(): self.records[i].get(n) for n in names}}
                                                         for i in ids if i in self.records] + [{"Id": None}]})  # fmt: skip
        if "Idempotency-Key" in request.headers:  # as a live org does
            return _json(400, [{"errorCode": "IDEMPOTENCY_NOT_SUPPORTED"}])
        body = json.loads(request.body or b"{}")
        if self.fail == "short":
            return _json(200, [])
        out = []
        for rec in body["records"]:
            if self.fail == "refuse" and rec["id"] == SF_ID2:
                out.append({"id": None, "success": False, "errors": [{"statusCode": "FIELD_CUSTOM_VALIDATION_EXCEPTION"}]})
                continue
            if self.fail == "odd" and rec["id"] == SF_ID2:
                out.append({"success": False, "errors": []})
                continue
            self.records[rec["id"]].update({k: v for k, v in rec.items() if k not in ("attributes", "id")})
            out.append({"id": rec["id"], "success": True, "errors": []})
        return _json(200, out)


def _json(status: int, data: Any) -> Response:
    return Response(status, {}, json.dumps(data).encode())


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def turn_on(conn: sqlite3.Connection, crm: str, fake: Any, settings: dict[str, str] | None = None) -> ig.Connection:
    name, refs = (("hubspot-write", HS), ("salesforce-write", SF))[crm == "salesforce"]
    ig.connect(conn, "acme", name, refs, settings=settings or (HS_SETTINGS if crm == "hubspot" else SF_SETTINGS))
    ok, detail = ig.test(conn, "acme", name, transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None)  # fmt: skip
    assert ok, detail
    return ig.enable(conn, "acme", name)


def client(conn: sqlite3.Connection, crm: str, fake: Any, *, audit: guard.ListAudit | None = None,
           approve: Callable[[guard.Action], bool] | None = None) -> Client:  # fmt: skip
    c = ig.get(conn, "acme", wb.provider_name(crm))
    return ig.client(c, transport=fake, audit=audit or guard.ListAudit(), monitor=Monitor(), env=ENV,
                     sleep=lambda s: None, approve=approve)  # fmt: skip


def yes(conn: sqlite3.Connection, crm: str, fake: Any, audit: guard.ListAudit | None = None) -> Client:
    return client(conn, crm, fake, audit=audit, approve=guard.approver(ig.get(conn, "acme", wb.provider_name(crm))
                                                                    .provider.writes, 99))  # fmt: skip


def ch(rid: str, name: str, value: Any, obj: str = "accounts") -> wb.Change:
    return wb.Change(obj, rid, name, value)


HSA = hubspot.ADAPTER
SFA = salesforce.ADAPTER


# --- off by default, settings and the schema test -----------------------------------------------------------------


def test_write_back_is_off_until_tested_and_enabled_and_disable_turns_it_off(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    ig.connect(conn, "acme", "hubspot-write", HS, settings=HS_SETTINGS)
    with pytest.raises(wb.WritebackError, match="is off for acme"):
        wb.preview(conn, "acme", HSA, [ch("hubspot:1", "gtm_score", 5)], client=client(conn, "hubspot", fake))
    with pytest.raises(ig.IntegrationError, match="passing test"):
        ig.enable(conn, "acme", "hubspot-write")
    c = turn_on(conn, "hubspot", fake)
    assert c.enabled and ig.get(conn, "acme", "hubspot-write").status == "ok"
    p = wb.preview(conn, "acme", HSA, [ch("hubspot:1", "gtm_score", 5)], client=client(conn, "hubspot", fake))
    ig.disable(conn, "acme", "hubspot-write")
    with pytest.raises(wb.WritebackError, match="is off"):
        wb.check_apply(conn, "acme", HSA, p.run_id)
    assert fake.updates() == []


def test_a_write_back_row_never_breaks_commands_that_do_not_load_it(conn: sqlite3.Connection) -> None:
    turn_on(conn, "hubspot", FakeHubSpot())
    conn.execute("UPDATE integrations SET provider = 'gone-write' WHERE provider = 'hubspot-write'")
    assert ig.connections(conn, "acme", "enrichment") == []
    with pytest.raises(ig.IntegrationError, match="unknown provider"):
        ig.connections(conn, "acme")


@pytest.mark.parametrize(("fields", "why"), [
    ("", "name the fields"), ("accounts", "object:field"), ("leads:x", "object:field"),
    ("accounts:a;accounts:b", "object:field"), ("accounts:Bad-Name", "not a valid hubspot field"),
    ("accounts:work_email", "contact detail"), ("contacts:mobilephone", "contact detail"),
    ("accounts:hs_object_id", "record-keeping"), ("accounts:a,a", "each named once"), ("accounts: ,", "at least one"),
])  # fmt: skip
def test_connect_refuses_a_bad_allow_list(conn: sqlite3.Connection, fields: str, why: str) -> None:
    with pytest.raises(ig.IntegrationError, match=why):
        ig.connect(conn, "acme", "hubspot-write", HS, settings={"fields": fields})


@pytest.mark.parametrize(("settings", "why"), [
    ({"fields": "accounts:a", "max_records": "0"}, "max_records"),
    ({"fields": "accounts:a", "max_records": "1001"}, "max_records"),
    ({"fields": "accounts:a", "score_field": "b"}, "score_field must also"),
    ({"fields": "contacts:a", "owner_field": "a"}, "owner_field must also"),
])  # fmt: skip
def test_connect_refuses_bad_limits_and_unlisted_score_or_owner_fields(conn: sqlite3.Connection,
                                                                       settings: dict[str, str], why: str) -> None:
    with pytest.raises(ig.IntegrationError, match=why):
        ig.connect(conn, "acme", "hubspot-write", HS, settings=settings)


@pytest.mark.parametrize(("change", "why"), [
    (lambda f: f.props.pop("gtm_tier"), "gtm_tier does not exist"),
    (lambda f: f.props["gtm_tier"].update(modificationMetadata={"readOnlyValue": True}), "read-only"),
    (lambda f: f.props["gtm_tier"].update(calculated=True), "read-only"),
    (lambda f: f.props["gtm_tier"].update(fieldType="phonenumber"), "contact details"),
    (lambda f: setattr(f, "portal", "x"), "no portal id"),
])  # fmt: skip
def test_the_test_fails_on_a_missing_read_only_or_contact_field(conn: sqlite3.Connection,
                                                                change: Callable[[FakeHubSpot], None],
                                                                why: str) -> None:  # fmt: skip
    fake = FakeHubSpot()
    change(fake)
    ig.connect(conn, "acme", "hubspot-write", HS, settings=HS_SETTINGS)
    ok, detail = ig.test(conn, "acme", "hubspot-write", transport=fake, audit=guard.ListAudit(), monitor=Monitor(),
                         env=ENV, sleep=lambda s: None)  # fmt: skip
    assert not ok and why in detail


def test_the_test_passes_and_names_the_account(conn: sqlite3.Connection) -> None:
    turn_on(conn, "hubspot", FakeHubSpot())
    assert ig.get(conn, "acme", "hubspot-write").status == "ok"
    row = conn.execute("SELECT detail FROM integrations WHERE provider = 'hubspot-write'").fetchone()
    assert row["detail"] == "account 4242: 5 fields writable"


def test_a_schema_read_that_fails_is_not_mistaken_for_a_missing_field(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    fake.send = lambda request, timeout: _json(403, {"category": "MISSING_SCOPES"})  # type: ignore[method-assign]
    with pytest.raises(CallFailed) as err:
        HSA.schema(client(conn, "hubspot", fake), "accounts", ["gtm_score"])
    assert err.value.status == 403


# --- values ---------------------------------------------------------------------------------------------------------


NUM, TXT, BOOL = wb.Field("n", "number", True), wb.Field("t", "text", True), wb.Field("b", "bool", True)
OPT = wb.Field("o", "option", True, options=frozenset({"a"}))
DAY = wb.Field("d", "date", True)


@pytest.mark.parametrize(("value", "f", "want"), [
    (42, NUM, "42"), (42.0, NUM, "42"), ("42", NUM, "42"), ("4.50", NUM, "4.5"), (None, NUM, None), ("", TXT, None),
    (True, BOOL, "true"), ("FALSE", BOOL, "false"), ("hello", TXT, "hello"), (True, TXT, "true"), ("-5", TXT, "-5"),
    ("a", OPT, "a"),
])  # fmt: skip
def test_values_are_checked_into_one_canonical_form(value: Any, f: wb.Field, want: str | None) -> None:
    assert wb.check_value(value, f) == want


@pytest.mark.parametrize(("value", "f", "why"), [
    ([1], TXT, "not text"), ("x", NUM, "not a number"), (True, NUM, "not a number"), (float("inf"), NUM, "number"),
    ("NaN", NUM, "not a number"), ("yes", BOOL, "true/false"), (float("nan"), TXT, "finite"),
    ("x" * 1001, TXT, "too long"), ("a\x07b", TXT, "control"), ("=HYPERLINK()", TXT, "formula"),
    ("@x", TXT, "formula"), ("c", OPT, "one of the field's values"), ("12/31/2026", DAY, "not a date"),
    ("2026-13-01", DAY, "not a date"),
])  # fmt: skip
def test_values_that_cannot_be_written_are_refused(value: Any, f: wb.Field, why: str) -> None:
    with pytest.raises(ValueError, match=why):
        wb.check_value(value, f)


def test_crm_values_compare_canonically() -> None:
    assert wb.canonical("42", NUM) == wb.canonical(42.0, NUM) == "42"
    assert wb.canonical(False, BOOL) == "false" and wb.canonical("", TXT) is None and wb.canonical("x", NUM) == "x"
    assert wb.canonical(7, TXT) == "7" and wb.canonical("maybe", BOOL) == "maybe"


# --- preview ------------------------------------------------------------------------------------------------------


def test_preview_plans_only_real_changes_and_sends_nothing(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = wb.preview(conn, "acme", HSA, [
        ch("hubspot:1", "gtm_score", 10.0),  # already 10: unchanged
        ch("hubspot:1", "gtm_tier", "a"), ch("hubspot:2", "gtm_score", 55), ch("hubspot:1", "gtm_hot", True),
        ch("hubspot:3", "gtm_score", 1),  # the portal has no record 3
        ch("hubspot:5", "gtm_lead_score", 9, "contacts"),
        ch("hubspot:1", "gtm_tier", "a"),  # the same change twice is one change
    ], client=client(conn, "hubspot", fake))  # fmt: skip
    assert [(r["object"], r["record_id"], r["field"], r["before"], r["after"]) for r in p.rows] == [
        ("accounts", "1", "gtm_hot", "false", "true"), ("accounts", "1", "gtm_tier", "b", "a"),
        ("accounts", "2", "gtm_score", None, "55"), ("contacts", "5", "gtm_lead_score", "3", "9")]
    assert (p.counts["unchanged"], p.counts["not_found"], p.counts["planned"], p.dropped) == (1, 1, 4, 0)
    assert fake.updates() == []
    assert len(wb.rows(conn, "acme", p.run_id, "planned")) == 4
    assert wb.run(conn, "acme", p.run_id)["account"] == "4242"
    event = conn.execute("SELECT event, detail FROM integration_events ORDER BY event_id DESC").fetchone()
    assert (event["event"], event["detail"]) == ("write-back previewed", f"write {p.run_id}: 4 planned, 0 dropped")


def test_preview_drops_and_counts_what_it_cannot_write(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = wb.preview(conn, "acme", HSA, [
        ch("hubspot:1", "name", "x"), ch("hubspot:1", "gtm_score", 1, "opportunities"),  # not on the allow-list
        ch("salesforce:1", "gtm_score", 1), ch("hubspot:1x", "gtm_score", 1), ch("1", "gtm_score", 1),  # bad ids
        wb.Change("accounts", 7, "gtm_score", 1),  # type: ignore[arg-type]
        ch("hubspot:1", "gtm_score", "lots"), ch("hubspot:2", "gtm_tier", "z"),  # bad values
        ch("hubspot:1", "hubspot_owner_id", "88"),  # an active owner
        ch("hubspot:2", "hubspot_owner_id", "99"), ch("hubspot:2", "gtm_hot", "x"),
    ], client=client(conn, "hubspot", fake))  # fmt: skip
    assert {k: v for k, v in p.counts.items() if v} == {"not_allowed": 2, "bad_id": 4, "bad_value": 3,
                                                        "bad_owner": 1, "planned": 1}  # fmt: skip
    assert [r["after"] for r in p.rows] == ["88"] and wb.run(conn, "acme", p.run_id)["dropped"] == 10
    with pytest.raises(wb.WritebackError, match="left out 10"):
        wb.check_apply(conn, "acme", HSA, p.run_id)


def test_preview_refuses_two_values_for_one_field_and_too_many_changes(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake, {**HS_SETTINGS, "max_records": "1"})
    cl = client(conn, "hubspot", fake)
    with pytest.raises(wb.WritebackError, match="two different values"):
        wb.preview(conn, "acme", HSA, [ch("hubspot:1", "gtm_score", 1), ch("hubspot:1", "gtm_score", 2)], client=cl)
    with pytest.raises(wb.WritebackError, match="over this business's limit of 1"):
        wb.preview(conn, "acme", HSA, [ch("hubspot:1", "gtm_score", 1), ch("hubspot:2", "gtm_score", 2)], client=cl)
    assert conn.execute("SELECT COUNT(*) FROM crm_write_runs").fetchone()[0] == 0


def test_preview_of_nothing_reads_nothing_but_the_account(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    fake.sent.clear()
    p = wb.preview(conn, "acme", HSA, [], client=client(conn, "hubspot", fake))
    assert p.rows == [] and [urlsplit(r.url).path for r in fake.sent] == ["/account-info/v3/details"]


def test_a_preview_reads_large_runs_in_batches(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    fake.records["companies"] |= {str(i): {"gtm_score": None} for i in range(100, 250)}
    turn_on(conn, "hubspot", fake, {**HS_SETTINGS, "max_records": "1000"})
    p = wb.preview(conn, "acme", HSA, [ch(f"hubspot:{i}", "gtm_score", i) for i in range(100, 250)],
                   client=client(conn, "hubspot", fake))  # fmt: skip
    assert len(p.rows) == 150 and sum(r.url.endswith("/batch/read") for r in fake.sent) == 2
    assert [len(rids) for _, rids in wb.batches(HSA, p.rows)] == [100, 50]


# --- apply ----------------------------------------------------------------------------------------------------------


def _preview(conn: sqlite3.Connection, fake: FakeHubSpot, *changes: wb.Change) -> wb.Preview:
    return wb.preview(conn, "acme", HSA, list(changes) or [ch("hubspot:1", "gtm_score", 50), ch("hubspot:2",
                      "gtm_score", 60), ch("hubspot:1", "gtm_tier", None)], client=client(conn, "hubspot", fake))  # fmt: skip


def test_apply_writes_the_preview_once_and_journals_every_field(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    audit = guard.ListAudit()
    done = wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake, audit), who="ana")
    assert (done.status, done.counts) == ("applied", {"written": 3})
    assert fake.records["companies"]["1"]["gtm_score"] == "50" and fake.records["companies"]["1"]["gtm_tier"] == ""
    assert fake.updates() == [{"inputs": [{"id": "1", "properties": {"gtm_score": "50", "gtm_tier": ""}},
                                          {"id": "2", "properties": {"gtm_score": "60"}}]}]  # fmt: skip
    writes = [r for r in audit.records if r["operation"].startswith("update_")]
    assert [(r["decision"], r["rule_id"], r["outcome"]) for r in writes] == [("allow", "GG6", "allowed")]
    # Values never reach the audit log. The time is left out: it holds "50" itself whenever the clock does.
    assert all("50" not in json.dumps({k: v for k, v in r.items() if k != "ts"}) for r in audit.records)
    r = wb.run(conn, "acme", p.run_id)
    assert (r["status"], r["approved_by"]) == ("applied", "ana")
    with pytest.raises(wb.WritebackError, match="is applied: a preview is applied once"):
        wb.check_apply(conn, "acme", HSA, p.run_id)
    again = _preview(conn, fake)
    assert again.rows == [] and again.counts["unchanged"] == 3  # idempotent: a re-run plans nothing


def test_apply_leaves_alone_a_field_someone_changed_after_the_preview(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    fake.records["companies"]["2"]["gtm_score"] = "61"  # a rep's edit
    del fake.records["companies"]["1"]  # deleted in the CRM since
    done = wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert done.counts == {"skipped_changed": 3} and fake.updates() == []
    assert fake.records["companies"]["2"]["gtm_score"] == "61"


@pytest.mark.parametrize(("fail", "status", "counts", "reason"), [
    ("207", "applied", {"written": 2, "failed": 1}, ""),
    ("207-odd", "applied", {"written": 2, "failed": 1}, ""),
    ("silent", "applied", {"written": 2, "sending": 1}, ""),
    ("400", "stopped", {"failed": 3}, "refused a whole batch (VALIDATION_ERROR)"),
    ("503", "stopped", {"sending": 3}, "did not answer (HTTP 503)"),
    ("text", "stopped", {"sending": 3}, "unreadable"),
    ("list", "stopped", {"sending": 3}, "unreadable"),
])  # fmt: skip
def test_apply_journals_partial_failures_and_unknown_outcomes(conn: sqlite3.Connection, fail: str, status: str,
                                                              counts: dict[str, int], reason: str) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    fake.fail = fail
    done = wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert (done.status, done.counts) == (status, counts) and reason in done.reason
    statuses = sorted(r["status"] for r in wb.rows(conn, "acme", p.run_id, *wb.STATUSES))
    assert statuses == sorted([k for k, n in counts.items() for _ in range(n)])
    details = {r["detail"] for r in wb.rows(conn, "acme", p.run_id, "failed")}
    assert details <= {"VALIDATION_ERROR", "error"}


def test_a_refusal_after_a_retry_is_not_called_failed(conn: sqlite3.Connection) -> None:
    """The first try landed and its answer was lost, so the refusal of the second says nothing about it."""
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    real, tries = fake._update, list[str]()

    def update(obj: str, body: dict[str, Any]) -> Response:
        tries.append(obj)
        real(obj, body)
        return _json(503 if len(tries) == 1 else 400, {"category": "VALIDATION_ERROR"})

    fake._update = update  # type: ignore[method-assign]
    done = wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert len(tries) == 2 and done.counts == {"sending": 3} and "whether the batch landed is unknown" in done.reason


def test_a_dropped_connection_leaves_rows_sending(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    real = fake.send

    def drop(request: Request, timeout: float) -> Response:
        if request.url.endswith("/batch/update"):
            raise CallFailed("hubspot-write", "update_companies", 0, "network")
        return real(request, timeout)

    fake.send = drop  # type: ignore[method-assign]
    done = wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert done.counts == {"sending": 3} and "no answer" in done.reason


def test_apply_without_a_yes_sends_nothing_and_says_why(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    audit = guard.ListAudit()
    done = wb.apply(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake, audit=audit), who="ana")
    assert (done.status, done.counts) == ("stopped", {"failed": 3}) and fake.updates() == []
    assert {r["detail"] for r in wb.rows(conn, "acme", p.run_id, "failed")} == {"GG6"}
    assert [r["outcome"] for r in audit.records if r["operation"] == "update_companies"] == ["not_approved"]


def test_every_write_without_a_yes_is_refused_by_the_guard(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    for approve in (None, lambda a: False, guard.approver({"update_contacts"}, 5), guard.approver({"update_companies"}, 0)):
        audit = guard.ListAudit()
        with pytest.raises(guard.GuardRefused) as err:
            HSA.update(client(conn, "hubspot", fake, audit=audit, approve=approve), "accounts", {"1": {"gtm_score": "1"}},
                       {})  # fmt: skip
        assert err.value.result.rule_id == "GG6" and audit.records[-1]["rule_id"] == "GG6"
    assert fake.updates() == []


def test_the_approver_allows_only_the_runs_own_calls() -> None:
    approve = guard.approver({"update_companies"}, 2)
    act = guard.Action("hubspot-write", "update_companies", "POST", "https://api.hubapi.com/x")
    other = guard.Action("hubspot-write", "update_deals", "POST", "https://api.hubapi.com/x")
    assert [approve(act), approve(other), approve(act), approve(act)] == [True, False, True, False]


def test_turning_write_back_off_stops_a_run_before_its_next_batch(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake, ch("hubspot:1", "gtm_score", 1), ch("hubspot:5", "gtm_lead_score", 2, "contacts"))
    def off() -> None:
        ig.disable(conn, "acme", "hubspot-write")

    fake.on_read = off
    done = wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert (done.status, done.counts["written"]) == ("stopped", 1) and "turned off" in done.reason
    assert fake.records["contacts"]["5"]["gtm_lead_score"] == "3"


def test_apply_refuses_stale_changed_foreign_and_unknown_runs(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    later = datetime.now(UTC) + timedelta(hours=25)
    with pytest.raises(wb.WritebackError, match="older than 24 hours"):
        wb.check_apply(conn, "acme", HSA, p.run_id, now=later)
    with pytest.raises(wb.WritebackError, match="looks like"):
        wb.check_apply(conn, "acme", HSA, "../../etc")
    with pytest.raises(wb.WritebackError, match="no write-back run"):
        wb.check_apply(conn, "acme", HSA, "20261219T120000Z-abcdef")
    turn_on(conn, "salesforce", FakeSalesforce())
    with pytest.raises(wb.WritebackError, match="is a hubspot preview, not salesforce"):
        wb.check_apply(conn, "acme", SFA, p.run_id)
    fake.portal = 5151  # the key now reaches another portal
    with pytest.raises(wb.WritebackError, match="another hubspot account"):
        wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    fake.portal = 4242
    turn_on(conn, "hubspot", fake, {**HS_SETTINGS, "max_records": "50"})  # the allow-list or limits changed
    with pytest.raises(wb.WritebackError, match="settings changed"):
        wb.check_apply(conn, "acme", HSA, p.run_id)
    assert fake.updates() == []


# --- undo -----------------------------------------------------------------------------------------------------------


def test_undo_puts_back_what_was_written_and_can_itself_be_undone(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    fake.records["companies"]["2"]["gtm_score"] = "61"  # a rep changed one since: left alone
    u = wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    assert [(r["record_id"], r["field"], r["before"], r["after"]) for r in u.rows] == [
        ("1", "gtm_score", "50", "10"), ("1", "gtm_tier", None, "b")]
    assert u.counts["changed_since"] == 1 and wb.run(conn, "acme", u.run_id)["undo_of"] == p.run_id
    done = wb.apply(conn, "acme", HSA, u.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert done.counts == {"written": 2}
    assert fake.records["companies"]["1"].items() >= {"gtm_score": "10", "gtm_tier": "b"}.items()
    assert sorted(r["status"] for r in wb.rows(conn, "acme", p.run_id, *wb.STATUSES)) == ["undone", "undone", "written"]
    redo = wb.undo(conn, "acme", HSA, u.run_id, client=client(conn, "hubspot", fake))
    assert [(r["field"], r["after"]) for r in redo.rows] == [("gtm_score", "50"), ("gtm_tier", None)]


def test_undo_settles_rows_whose_outcome_was_unknown(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    fake.fail = "silent"  # record 2 landed but the CRM never said so
    wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    fake.fail = None
    with conn:
        conn.execute("UPDATE crm_writes SET status = 'sending' WHERE field = 'gtm_tier'")  # sent, never landed
    fake.records["companies"]["1"]["gtm_tier"] = "b"
    del fake.records["companies"]["1"]
    u = wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    assert [(r["record_id"], r["after"]) for r in u.rows] == [("2", None)]
    assert (u.counts["not_found"], u.counts["planned"]) == (2, 1)
    fake.records["companies"]["1"] = {"gtm_score": "50", "gtm_tier": "b"}
    u2 = wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    assert (u2.counts["never_landed"], u2.counts["planned"]) == (1, 2)


def test_undo_refuses_unapplied_runs_and_other_accounts_and_keeps_unlisted_fields(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    with pytest.raises(wb.WritebackError, match="nothing to undo"):
        wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    fake.portal = 1
    with pytest.raises(wb.WritebackError, match="another hubspot account"):
        wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    fake.portal = 4242
    turn_on(conn, "hubspot", fake, {"fields": "accounts:gtm_score"})  # gtm_tier taken off the allow-list since
    u = wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    assert (u.dropped, len(u.rows)) == (0, 3)  # undo puts back everything the run wrote
    assert wb.apply(conn, "acme", HSA, u.run_id, client=yes(conn, "hubspot", fake), who="ana").counts == {"written": 3}


def test_undo_works_while_write_back_is_off(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = _preview(conn, fake)
    wb.apply(conn, "acme", HSA, p.run_id, client=yes(conn, "hubspot", fake), who="ana")
    ig.disable(conn, "acme", "hubspot-write")  # the first move after a bad run
    with pytest.raises(wb.WritebackError, match="is off"):
        _preview(conn, fake)
    u = wb.undo(conn, "acme", HSA, p.run_id, client=client(conn, "hubspot", fake))
    done = wb.apply(conn, "acme", HSA, u.run_id, client=yes(conn, "hubspot", fake), who="ana")
    assert (done.status, done.counts) == ("applied", {"written": 3})
    assert fake.records["companies"]["1"]["gtm_score"] == "10"
    conn.execute("UPDATE integrations SET status = 'failed' WHERE provider = 'hubspot-write'")
    with pytest.raises(wb.WritebackError, match="is off"):
        wb.undo(conn, "acme", HSA, u.run_id, client=client(conn, "hubspot", fake))


def test_an_owner_is_only_given_never_taken_away_or_cleared(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    p = wb.preview(conn, "acme", HSA, [ch("hubspot:1", "hubspot_owner_id", "88"),  # no owner yet: given
                                       ch("hubspot:2", "hubspot_owner_id", "88"),  # a rep owns it: kept
                                       ch("hubspot:2", "gtm_score", 3)], client=client(conn, "hubspot", fake))  # fmt: skip
    assert [(r["record_id"], r["field"]) for r in p.rows] == [("1", "hubspot_owner_id"), ("2", "gtm_score")]
    assert p.counts["owner_kept"] == 1 and p.dropped == 0
    p = wb.preview(conn, "acme", HSA, [ch("hubspot:2", "hubspot_owner_id", None)], client=client(conn, "hubspot", fake))
    assert p.counts["bad_owner"] == 1 and p.rows == []


# --- Salesforce -----------------------------------------------------------------------------------------------------


def test_salesforce_preview_apply_and_undo(conn: sqlite3.Connection) -> None:
    fake = FakeSalesforce()
    turn_on(conn, "salesforce", fake)
    cl = client(conn, "salesforce", fake)
    p = wb.preview(conn, "acme", SFA, [
        ch(f"salesforce:{SF_ID}", "GTM_Score__c", 10), ch(f"salesforce:{SF_ID}", "Tier__c", "Old"),
        ch(f"salesforce:{SF_ID2}", "GTM_Score__c", 7.5), ch(f"salesforce:{SF_ID2}", "Hot__c", True),
        ch(f"salesforce:{SF_ID}", "OwnerId", SF_OWNER), ch(f"salesforce:{SF_ID2}", "Tier__c", "Gold"),
        ch(f"salesforce:{SF_ID}", "Hot__c", None), ch("salesforce:001short", "GTM_Score__c", 1),
    ], client=cl)  # fmt: skip
    assert (p.counts["unchanged"], p.counts["bad_value"], p.counts["bad_id"], p.counts["planned"]) == (1, 1, 1, 4)
    assert p.counts["owner_kept"] == 1
    p = wb.preview(conn, "acme", SFA, [ch(f"salesforce:{SF_ID2}", "GTM_Score__c", 7.5),
                                       ch(f"salesforce:{SF_ID2}", "Hot__c", True),
                                       ch(f"salesforce:{SF_ID}", "OwnerId", SF_OWNER),
                                       ch(f"salesforce:{SF_ID2}", "Tier__c", "Gold"),
                                       ch(f"salesforce:{SF_ID2}", "OwnerId", "005" + "E" * 15)], client=cl)  # fmt: skip
    assert p.counts["bad_owner"] == 1
    fake.records[SF_ID]["OwnerId"] = None  # no owner yet, so one may be given
    p = wb.preview(conn, "acme", SFA, [ch(f"salesforce:{SF_ID2}", "GTM_Score__c", 7.5),
                                       ch(f"salesforce:{SF_ID2}", "Hot__c", True),
                                       ch(f"salesforce:{SF_ID}", "OwnerId", SF_OWNER),
                                       ch(f"salesforce:{SF_ID2}", "Tier__c", "Gold")], client=cl)  # fmt: skip
    done = wb.apply(conn, "acme", SFA, p.run_id, client=yes(conn, "salesforce", fake), who="ana")
    assert done.counts == {"written": 4}
    assert fake.records[SF_ID2] == {"GTM_Score__c": 7.5, "OwnerId": SF_OWNER, "Tier__c": "Gold", "Hot__c": True}
    assert wb.run(conn, "acme", p.run_id)["account"] == "acme.my.salesforce.com"
    u = wb.undo(conn, "acme", SFA, p.run_id, client=cl)
    wb.apply(conn, "acme", SFA, u.run_id, client=yes(conn, "salesforce", fake), who="ana")
    assert fake.records[SF_ID2] == {"GTM_Score__c": None, "OwnerId": SF_OWNER, "Tier__c": None, "Hot__c": None}
    assert fake.records[SF_ID]["OwnerId"] is None


@pytest.mark.parametrize(("fail", "counts"), [("refuse", {"written": 1, "failed": 1}),
                                              ("odd", {"written": 1, "failed": 1})])  # fmt: skip
def test_salesforce_answers_each_record_on_its_own(conn: sqlite3.Connection, fail: str, counts: dict[str, int]) -> None:
    fake = FakeSalesforce()
    turn_on(conn, "salesforce", fake)
    p = wb.preview(conn, "acme", SFA, [ch(f"salesforce:{SF_ID}", "GTM_Score__c", 1),
                                       ch(f"salesforce:{SF_ID2}", "GTM_Score__c", 2)],
                   client=client(conn, "salesforce", fake))  # fmt: skip
    fake.fail = fail
    done = wb.apply(conn, "acme", SFA, p.run_id, client=yes(conn, "salesforce", fake), who="ana")
    assert done.counts == counts
    assert {r["detail"] for r in wb.rows(conn, "acme", p.run_id, "failed")} <= {"FIELD_CUSTOM_VALIDATION_EXCEPTION",
                                                                                 "error"}  # fmt: skip


def test_salesforce_short_answer_and_incomplete_lookup(conn: sqlite3.Connection) -> None:
    fake = FakeSalesforce()
    turn_on(conn, "salesforce", fake)
    cl = client(conn, "salesforce", fake)
    p = wb.preview(conn, "acme", SFA, [ch(f"salesforce:{SF_ID}", "GTM_Score__c", 1)], client=cl)
    fake.fail = "short"
    assert wb.apply(conn, "acme", SFA, p.run_id, client=yes(conn, "salesforce", fake), who="ana").counts == {
        "sending": 1}
    fake.fail = "text"
    fake.send = lambda request, timeout: Response(200, {}, b"<html>")  # type: ignore[method-assign]
    with pytest.raises(wb.Unknown):
        SFA.update(yes(conn, "salesforce", fake), "accounts", {SF_ID: {"GTM_Score__c": "1"}},
                   {"GTM_Score__c": wb.Field("GTM_Score__c", "number", True)})  # fmt: skip
    fake2 = FakeSalesforce()
    fake2.fail = "partial-query"
    with pytest.raises(wb.WritebackError, match="no complete records list"):
        SFA.read(client(conn, "salesforce", fake2), "accounts", [SF_ID], ["GTM_Score__c"])
    assert SFA.read(cl, "accounts", ["bad"], ["GTM_Score__c"]) == {} and SFA.active_owners(cl, ["bad"]) == set()


@pytest.mark.parametrize(("fields", "why"), [("accounts:Main_Line__c", "contact details"),
                                             ("accounts:Rollup__c", "read-only"), ("accounts:Nope__c", "not exist")])
def test_salesforce_schema_checks(conn: sqlite3.Connection, fields: str, why: str) -> None:
    ig.connect(conn, "acme", "salesforce-write", SF, settings={**SF_SETTINGS, "fields": fields})
    ok, detail = ig.test(conn, "acme", "salesforce-write", transport=FakeSalesforce(), audit=guard.ListAudit(),
                         monitor=Monitor(), env=ENV)  # fmt: skip
    assert not ok and why in detail


def test_salesforce_needs_a_my_domain_host(conn: sqlite3.Connection) -> None:
    with pytest.raises(ig.IntegrationError, match="instance URL"):
        ig.connect(conn, "acme", "salesforce-write", SF, settings={**SF_SETTINGS, "instance_url": "https://evil.test"})


def test_salesforce_wire_types() -> None:
    num = wb.Field("n", "number", True)
    assert [salesforce.wire(v, num) for v in ("42", "4.5", None)] == [42, 4.5, None]
    assert salesforce.wire("true", wb.Field("b", "bool", True)) is True and salesforce.wire("x", TXT) == "x"


def test_hubspot_owner_lookup_errors_are_loud(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    cl = client(conn, "hubspot", fake)
    assert HSA.active_owners(cl, ["77", "99", "1", "x"]) == {"77"}
    with pytest.raises(CallFailed) as err:
        HSA.active_owners(cl, ["500"])
    assert err.value.status == 500


def test_hubspot_read_refuses_a_reply_with_no_results(conn: sqlite3.Connection) -> None:
    fake = FakeHubSpot()
    turn_on(conn, "hubspot", fake)
    fake.send = lambda request, timeout: _json(200, [])  # type: ignore[method-assign]
    with pytest.raises(wb.WritebackError, match="could not be read"):  # else every record would look deleted
        HSA.read(client(conn, "hubspot", fake), "accounts", ["1"], ["gtm_score"])


def test_error_codes_keep_only_plain_codes() -> None:
    assert wb.error_code(CallFailed("s", "o", 400, "x", b'{"category": "VALIDATION_ERROR"}')) == "VALIDATION_ERROR"
    assert wb.error_code(CallFailed("s", "o", 400, "x", b'{"category": "a message, with text"}')) == "HTTP 400"
    assert wb.error_code(CallFailed("s", "o", 0, "x")) == "no answer"


# --- the command line (make crm-writeback) -----------------------------------------------------------------------


@pytest.fixture
def fake() -> FakeHubSpot:
    return FakeHubSpot()


@pytest.fixture
def db(tmp_path: Path, fake: FakeHubSpot) -> Iterator[Path]:
    path = tmp_path / "warehouse.db"
    conn = warehouse.connect(path)
    warehouse.migrate(conn)
    ig.connect(conn, "acme", "hubspot-write", HS, settings=HS_SETTINGS)
    assert ig.test(conn, "acme", "hubspot-write", transport=fake, audit=guard.ListAudit(), monitor=Monitor(),
                   env=ENV)[0]  # fmt: skip
    ig.enable(conn, "acme", "hubspot-write")
    conn.close()
    yield path


def go(db: Path, fake: FakeHubSpot, *args: str, answer: str = "", tty: bool = True) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = cli.main(["--tenant", "acme", "--crm", "hubspot", "--db", str(db), "--out", str(db.parent / "out"), *args],
                    env=ENV, transport=fake, say=lines.append, ask=lambda q: lines.append(q) or answer,  # type: ignore[func-returns-value]
                    interactive=lambda: tty)  # fmt: skip
    return code, lines


def changes(tmp_path: Path, items: list[dict[str, Any]], crm: str = "hubspot") -> str:
    path = tmp_path / "changes.json"
    path.write_text(json.dumps({"crm": crm, "changes": items}), encoding="utf-8")
    return str(path)


def run_of(lines: list[str]) -> str:
    return next(line.split("preview ")[1].split(":")[0] for line in lines if " preview " in line)


SCORE = {"object": "accounts", "record_id": "hubspot:1", "field": "gtm_score", "value": 50}


def test_preview_then_typed_yes_then_undo(db: Path, fake: FakeHubSpot, tmp_path: Path) -> None:
    code, lines = go(db, fake, "--changes", changes(tmp_path, [SCORE, {**SCORE, "field": "gtm_tier", "value": None}]))
    assert code == 0 and fake.updates() == []
    run = run_of(lines)
    assert "accounts.gtm_score 1, accounts.gtm_tier 1" in lines[1] and "1 field(s) would be cleared" in lines[2]
    folder = db.parent / "out" / "writeback" / "acme" / "hubspot" / "runs" / run
    assert json.loads((folder / "preview.json").read_text())["rows"][0]["after"] == "50"
    assert json.loads((folder / "audit.json").read_text())
    assert any(f"--apply {run}" in line for line in lines)
    code, lines = go(db, fake, "--apply", run, answer="yes")  # not the number: not approved
    assert code == 1 and "not approved" in lines[-1] and fake.updates() == []
    code, lines = go(db, fake, "--apply", run, answer="yes 2")
    assert code == 0 and "2 written" in lines[-1] and lines[-2].startswith("Type yes 2")
    assert fake.records["companies"]["1"]["gtm_score"] == "50"
    health = json.loads((db.parent / "out" / "health" / "crm-writeback-latest.json").read_text())
    assert health["ok"] is True
    code, lines = go(db, fake, "--undo", run)
    assert code == 0 and "undo preview" in lines[0]
    code, lines = go(db, fake, "--apply", run_of(lines), answer="yes 2")
    assert code == 0 and fake.records["companies"]["1"]["gtm_score"] == "10"


def test_apply_needs_a_terminal_and_something_to_write(db: Path, fake: FakeHubSpot, tmp_path: Path) -> None:
    _, lines = go(db, fake, "--changes", changes(tmp_path, [SCORE]))
    code, lines = go(db, fake, "--apply", run_of(lines), answer="yes 1", tty=False)
    assert code == 1 and "at a terminal" in lines[-1]
    _, lines = go(db, fake, "--changes", changes(tmp_path, [{**SCORE, "value": 10}]))
    assert "nothing to change" in lines[1]
    code, lines = go(db, fake, "--apply", run_of(lines), answer="yes 0")
    assert code == 1 and "nothing to write" in lines[-1]


def test_apply_reports_failures_and_unknown_outcomes(db: Path, fake: FakeHubSpot, tmp_path: Path) -> None:
    items = [{**SCORE, "record_id": f"hubspot:{i}"} for i in (1, 2)]
    _, lines = go(db, fake, "--changes", changes(tmp_path, items))
    fake.fail = "503"
    code, lines = go(db, fake, "--apply", run_of(lines), answer="yes 2")
    assert code == 1 and "stopped:" in lines[-2] and "undo settles it" in lines[-1]
    fake.fail = "207"
    fake.records["companies"]["1"]["gtm_score"] = "10"
    _, lines = go(db, fake, "--changes", changes(tmp_path, items))
    code, lines = go(db, fake, "--apply", run_of(lines), answer="yes 2")
    assert code == 1 and "1 written, 1 failed" in lines[-1]


def test_a_long_preview_shows_the_first_rows(db: Path, fake: FakeHubSpot, tmp_path: Path) -> None:
    fake.records["companies"] |= {str(i): {"gtm_score": None} for i in range(100, 125)}
    _, lines = go(db, fake, "--changes", changes(tmp_path, [{**SCORE, "record_id": f"hubspot:{i}"}
                                                            for i in range(100, 125)]))  # fmt: skip
    assert "  ... and 5 more in preview.json" in lines


def test_from_outbound_writes_each_accounts_best_score_and_picked_owner(db: Path, fake: FakeHubSpot,
                                                                         tmp_path: Path) -> None:  # fmt: skip
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"crm": "hubspot", "leads": [
        {"account_id": "hubspot:1", "score": 40, "owner_id": "hubspot:owner:88", "owner_source": "round_robin"},
        {"account_id": "hubspot:1", "score": 70, "owner_id": None, "owner_source": "unassigned"},
        {"account_id": "hubspot:1", "score": 50, "owner_id": "hubspot:owner:5", "owner_source": "crm"},
        {"account_id": "hubspot:2", "score": None, "owner_id": None, "owner_source": "crm"},
    ]}), encoding="utf-8")  # fmt: skip
    code, lines = go(db, fake, "--from-outbound", str(plan))
    assert code == 0, lines
    rows = json.loads((db.parent / "out" / "writeback" / "acme" / "hubspot" / "runs" / run_of(lines) /
                       "preview.json").read_text())["rows"]  # fmt: skip
    assert [(r["record_id"], r["field"], r["after"]) for r in rows] == [("1", "gtm_score", "70"),
                                                                       ("1", "hubspot_owner_id", "88")]  # fmt: skip


def test_from_outbound_and_changes_refusals() -> None:
    with pytest.raises(wb.WritebackError, match="for 'salesforce', not hubspot"):
        cli.from_outbound({"crm": "salesforce"}, "hubspot", HS_SETTINGS)
    with pytest.raises(wb.WritebackError, match="no leads list"):
        cli.from_outbound({"crm": "hubspot", "leads": [1]}, "hubspot", HS_SETTINGS)
    with pytest.raises(wb.WritebackError, match="no account id of this CRM"):
        cli.from_outbound({"crm": "hubspot", "leads": [{"account_id": None, "score": 5}]}, "hubspot", HS_SETTINGS)
    two = [{"account_id": "hubspot:1", "owner_id": f"hubspot:owner:{o}", "owner_source": "round_robin"} for o in (1, 2)]
    with pytest.raises(wb.WritebackError, match="different owners"):
        cli.from_outbound({"crm": "hubspot", "leads": two}, "hubspot", HS_SETTINGS)
    mixed = [{"account_id": "hubspot:1", "score": s} for s in (None, 30, True, 20)]
    assert cli.from_outbound({"crm": "hubspot", "leads": [*mixed, {"account_id": "hubspot:2", "score": None}]},
                             "hubspot", HS_SETTINGS) == [wb.Change("accounts", "hubspot:1", "gtm_score", 30)]
    with pytest.raises(wb.WritebackError, match="score_field or owner_field"):
        cli.from_outbound({"crm": "hubspot", "leads": []}, "hubspot", {"fields": "accounts:x"})
    with pytest.raises(wb.WritebackError, match="for None, not hubspot"):
        cli.from_file({}, "hubspot")
    with pytest.raises(wb.WritebackError, match="must be a list"):
        cli.from_file({"crm": "hubspot", "changes": [{"object": "accounts"}]}, "hubspot")


@pytest.mark.parametrize(("args", "why"), [
    (["--changes", "/nonexistent.json"], "can't be read as JSON"),
    (["--apply", "nope"], "looks like"),
])  # fmt: skip
def test_refusals_exit_1_with_the_reason(db: Path, fake: FakeHubSpot, args: list[str], why: str) -> None:
    code, lines = go(db, fake, *args)
    assert code == 1 and why in lines[-1]


def test_bad_tenant_a_preview_with_dropped_changes_and_a_failed_read(db: Path, fake: FakeHubSpot,
                                                                      tmp_path: Path) -> None:  # fmt: skip
    lines: list[str] = []
    assert cli.main(["--tenant", "../x", "--crm", "hubspot", "--db", str(db), "--out", str(tmp_path / "o"),
                     "--undo", "x"], env=ENV, transport=fake, say=lines.append) == 1  # fmt: skip
    assert "bad tenant id" in lines[-1]
    code, lines = go(db, fake, "--changes", changes(tmp_path, [SCORE, {**SCORE, "field": "name"}]))
    assert code == 0 and "were left out" in lines[-1]
    fake.send = lambda request, timeout: _json(401, {"category": "INVALID_AUTHENTICATION"})  # type: ignore[method-assign]
    code, lines = go(db, fake, "--changes", changes(tmp_path, [SCORE]))
    assert code == 1 and "a CRM read failed (INVALID_AUTHENTICATION)" in lines[-1]


def test_one_run_at_a_time(db: Path, fake: FakeHubSpot, tmp_path: Path) -> None:
    folder = db.parent / "out" / "writeback" / "acme" / "hubspot"
    folder.mkdir(parents=True)
    with sync.lock(folder / "writeback.lock"):
        code, lines = go(db, fake, "--changes", changes(tmp_path, [SCORE]))
    assert code == 1 and "another run" in lines[-1]


def test_the_runs_journal_is_kept_at_disconnect(db: Path, fake: FakeHubSpot, tmp_path: Path) -> None:
    go(db, fake, "--changes", changes(tmp_path, [SCORE]))
    conn = warehouse.connect(db)
    ig.disconnect(conn, "acme", "hubspot-write")
    assert conn.execute("SELECT COUNT(*) FROM crm_writes").fetchone()[0] == 1
    assert isinstance(conn, sqlite3.Connection)
    conn.close()
