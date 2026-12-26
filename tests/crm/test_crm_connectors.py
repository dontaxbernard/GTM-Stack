"""The read-only CRM connectors, against fake CRMs that answer in each API's real shape. No network, no keys.
Every company, person and address here is made up."""

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import summary_gate

from gtm_stack import core as g
from gtm_stack import crm
from gtm_stack.cli import crm_import
from gtm_stack.core import client as c
from gtm_stack.crm import hubspot, salesforce
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import sample_data, warehouse

TOKEN = "test-access-value"  # made up, so tests can prove it never leaks
SF = "https://acme-dev.my.salesforce.com"


def reply(status: int, body: Any, headers: dict[str, str] | None = None) -> c.Response:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return c.Response(status, headers or {}, raw)


class Fake:
    """A Transport: `route(path, query)` answers each request; every request is kept."""

    def __init__(self, route: Callable[[str, dict[str, str]], c.Response]) -> None:
        self.route = route
        self.sent: list[c.Request] = []

    def send(self, request: c.Request, timeout: float) -> c.Response:
        self.sent.append(request)
        parts = urlsplit(request.url)
        return self.route(parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()})


def hs_page(results: list[Any], after: str | None = None) -> c.Response:
    body: dict[str, Any] = {"results": results}
    if after:
        body["paging"] = {"next": {"after": after, "link": "https://api.hubapi.com/ignored"}}
    return reply(200, body)


def company(i: str, **props: Any) -> dict[str, Any]:
    base = {"name": f"Birch Labs {i}", "domain": f"birch{i}.test", "industry": "COMPUTER_SOFTWARE",
            "numberofemployees": "120", "country": "United States", "hubspot_owner_id": "77"}
    return {"id": i, "properties": base | props, "archived": False}


def linked(i: str, company_id: str | None, **props: Any) -> dict[str, Any]:
    """A contact or deal; its company is listed twice, unlabeled first, as newer portals do."""
    rec: dict[str, Any] = {"id": i, "properties": props}
    if company_id:
        kind = "deal" if "dealstage" in props or "createdate" in props else "contact"
        rec["associations"] = {"companies": {"results": [{"id": "999", "type": f"{kind}_to_company_unlabeled"},
                                                         {"id": company_id, "type": f"{kind}_to_company"}]}}  # fmt: skip
    return rec


def hubspot_crm() -> Fake:
    def route(path: str, q: dict[str, str]) -> c.Response:
        if path == "/crm/v3/objects/companies":
            if q.get("after") is None:
                return hs_page([company("1"), company("2", domain="https://www.Birch2.test/about")], after="c2")
            return hs_page([company("3", industry="", numberofemployees=None, hubspot_owner_id=None), {"properties": {}}])
        if path == "/crm/v3/objects/contacts":
            return hs_page([linked("11", None, email="Ana.Fern@Birch1.test", jobtitle="RevOps Lead",
                                   associatedcompanyid="1"),
                            linked("12", None, email="kit@birch2.test"), linked("13", "2", email=""),
                            linked("14", "2", email="not-an-address")])
        assert path == "/crm/v3/objects/deals"
        two = {"companies": {"results": [{"id": "10", "type": "deal_to_company_unlabeled"},
                                         {"id": "2", "type": "deal_to_company_unlabeled"}]}}
        return hs_page([
            linked("21", "1", dealstage="closedwon", amount="12000.50", createdate="2026-10-01T09:30:00.000Z",
                   closedate="2026-11-02T00:00:00Z", hs_is_closed="true", hs_is_closed_won="true"),
            linked("22", None, dealstage="closedlost", amount="", createdate="2026-09-01T00:00:00Z",
                   closedate="2026-09-20", hs_is_closed="true", hs_is_closed_won="false", closed_lost_reason="price") | {"associations": two},
            linked("23", None, dealstage="appointmentscheduled", createdate="2026-11-20T00:00:00Z",
                   closedate="2026-12-31", hs_is_closed="false", hs_is_closed_won="false", closed_lost_reason="x"),
            linked("24", "1", dealstage="qualifiedtobuy", createdate="yesterday"),
        ])  # fmt: skip

    return Fake(route)


def pull_hs(fake: Fake, **kw: Any) -> tuple[crm.Import, g.ListAudit, c.Monitor]:
    audit, monitor = g.ListAudit(), c.Monitor()
    return hubspot.pull(TOKEN, transport=fake, audit=audit, monitor=monitor, sleep=lambda _: None, **kw), audit, monitor


def test_hubspot_pulls_every_page_and_maps_each_record_to_one_counted_outcome() -> None:
    fake = hubspot_crm()
    imp, audit, monitor = pull_hs(fake)
    assert dict(imp.counts) == {"accounts:loaded": 3, "accounts:skipped:no_id": 1, "contacts:loaded": 2,
                                "contacts:skipped:no_email": 2, "opportunities:loaded": 3,
                                "opportunities:skipped:no_created_at": 1, "leads:skipped:no_create_date": 2,
                                "leads:skipped:no_way_to_reach": 2}  # fmt: skip
    assert [imp.returned(o) for o in ("accounts", "contacts", "opportunities")] == [4, 4, 4]
    a1, a2, a3 = imp.tables["accounts"]
    assert a1 == {"account_id": "hubspot:1", "domain": "birch1.test", "name": "Birch Labs 1",
                  "segment_id": "industry=computer_software", "employees": 120, "region": "United States",
                  "owner_id": "hubspot:owner:77", "source_ids": '{"crm": "hubspot:1"}', "merged_into": None,
                  "deleted_in_crm_at": None, "last_activity_at": None}  # fmt: skip
    assert a2["domain"] == "birch2.test"
    assert (a3["segment_id"], a3["employees"], a3["owner_id"]) == (None, None, None)
    assert imp.tables["segments"] == [{"segment_id": "industry=computer_software", "name": "COMPUTER_SOFTWARE",
                                       "rules": '{"industry": "COMPUTER_SOFTWARE"}', "version": 1}]  # fmt: skip
    k1, k2 = imp.tables["contacts"]
    assert (k1["account_id"], k1["role"], k1["email_hash"]) == ("hubspot:1", "RevOps Lead",
                                                               sample_data.email_hash("ana.fern@birch1.test"))  # fmt: skip
    assert k2["account_id"] == ""  # unlinked: kept, so the referential check counts it
    won, lost, open_ = imp.tables["opportunities"]
    assert (won["outcome"], won["stage"], won["amount"], won["created_at"], won["closed_at"], won["account_id"]) == (
        "won", "closed", 12000, "2026-10-01T09:30:00Z", "2026-11-02T00:00:00Z", "hubspot:1")
    assert (lost["outcome"], lost["loss_reason"], lost["amount"], lost["closed_at"], lost["account_id"]) == (
        "lost", "price", None, "2026-09-20T00:00:00Z", "hubspot:2")  # no primary: the lowest company id
    assert (open_["outcome"], open_["stage"], open_["closed_at"], open_["loss_reason"], open_["account_id"]) == (
        None, "appointmentscheduled", None, None, "")
    # Requests: GET only, 100 a page, the cursor followed, the token only in the header.
    assert [r.method for r in fake.sent] == ["GET"] * 4
    first = parse_qs(urlsplit(fake.sent[0].url).query)
    assert first["limit"] == ["100"] and "after" not in first and "associations" not in first
    assert parse_qs(urlsplit(fake.sent[1].url).query)["after"] == ["c2"]
    assert parse_qs(urlsplit(fake.sent[2].url).query)["associations"] == ["companies"]
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" and TOKEN not in r.url for r in fake.sent)
    assert all(r["decision"] == "allow" and r["rule_id"] == "GG5" for r in audit.records) and len(audit.records) == 4
    assert TOKEN not in json.dumps(audit.records) + json.dumps(monitor.report(0))


def test_hubspot_rides_out_a_rate_limit_window() -> None:
    """Five 429s in a row (one with Retry-After, the rest without) still end in a full import."""
    answers = [reply(429, {}, {"Retry-After": "7"})] + [reply(429, {})] * 4 + [hs_page([company("1")])]
    slept: list[float] = []
    fake = Fake(lambda p, q: answers.pop(0) if answers and p.endswith("companies") else hs_page([]))
    imp = hubspot.pull(TOKEN, transport=fake, audit=g.ListAudit(), monitor=c.Monitor(), sleep=slept.append)
    assert imp.counts["accounts:loaded"] == 1 and slept == [7.0, 4.0, 8.0, 16.0, 30.0]


@pytest.mark.parametrize(("answer", "message"), [
    (reply(401, {"message": "expired"}), "hubspot companies page 1: token expired or invalid"),
    (reply(403, {}), "hubspot companies page 1: token refused"),
    (reply(403, {"status": "error", "category": "MISSING_SCOPES", "message": "needs crm.objects.companies.read"}),
     "hubspot companies page 1: the token is missing a read scope"),
    (reply(403, [{"errorCode": "REQUEST_LIMIT_EXCEEDED", "message": "TotalRequests Limit exceeded."}]),
     "hubspot companies page 1: the CRM's daily API limit is used up"),
    (reply(400, [{"errorCode": "INVALID_FIELD", "message": "No such column 'Secret__c'"}]),
     "hubspot companies page 1: a field is misspelled or hidden from this user (field-level security)"),
    (reply(400, b"[]"), "hubspot companies page 1: HTTP 400"),
    (reply(400, b"oops"), "hubspot companies page 1: HTTP 400"),
    (reply(404, {}), "hubspot companies page 1: HTTP 404"),
    (reply(200, b"<html>"), "hubspot companies page 1: reply is not JSON"),
    (reply(200, {"results": "nope"}), "hubspot companies page 1: reply has no results list"),
    (reply(200, {"results": ["x"]}), "hubspot companies page 1: reply has no results list"),
    (reply(200, ["a list"]), "hubspot companies page 1: reply has no results list"),
    (reply(500, {}), "hubspot companies page 1: HTTP 500"),
])  # fmt: skip
def test_hubspot_failures_name_the_object_and_page_never_the_token(answer: c.Response, message: str) -> None:
    with pytest.raises(crm.ImportFailed) as err:
        pull_hs(Fake(lambda p, q: answer))
    assert str(err.value) == message and TOKEN not in str(err.value) and err.value.__cause__ is None


def test_hubspot_stops_on_a_repeating_cursor_and_on_too_many_pages() -> None:
    with pytest.raises(crm.ImportFailed, match="page 2: the next-page cursor repeats"):
        pull_hs(Fake(lambda p, q: hs_page([], after="same")))
    count = iter(range(10))
    with pytest.raises(crm.ImportFailed, match="hubspot companies: more than 3 pages"):
        pull_hs(Fake(lambda p, q: hs_page([], after=str(next(count)))), max_pages=3)


def test_odd_record_shapes_are_kept_or_skipped_never_crash() -> None:
    def route(path: str, q: dict[str, str]) -> c.Response:
        if path.endswith("companies"):
            return hs_page([{"id": 5, "properties": ["not", "a", "dict"]}])
        if path.endswith("contacts"):
            return hs_page([{"id": "6", "properties": {"email": "a@b.test"}, "associations": {"companies": "x"}},
                            {"id": "7", "properties": {"email": "c@d.test"}, "associations": {"companies": {"results": []}}},
                            {"id": "8", "properties": {"email": "e@f.test"},
                             "associations": {"companies": {"results": ["bare-id"]}}}])  # fmt: skip
        return hs_page([{"properties": {"createdate": "2026-01-01"}}])

    imp, _, _ = pull_hs(Fake(route))
    assert imp.tables["accounts"][0] | {"source_ids": ""} == {
        "account_id": "hubspot:5", "domain": "", "name": "", "segment_id": None, "employees": None, "region": None,
        "owner_id": None, "source_ids": "", "merged_into": None, "deleted_in_crm_at": None,
        "last_activity_at": None}  # fmt: skip
    assert [k["account_id"] for k in imp.tables["contacts"]] == ["", "", ""]
    assert imp.counts["opportunities:skipped:no_id"] == 1


def test_the_connector_can_only_read() -> None:
    """Writes are undeclared (GG3), a read sent as a write is refused (GG4), and so is any other URL (GG7)."""
    fake = Fake(lambda p, q: hs_page([]))
    audit = g.ListAudit()
    cl = crm.read_only_client("hubspot", hubspot.BASE_URL, {"list_companies": "/crm/v3/objects/companies"}, TOKEN,
                              transport=fake, audit=audit, monitor=c.Monitor())  # fmt: skip
    for op, method, path, rule in [("archive_company", "DELETE", "/crm/v3/objects/companies/1", "GG3"),
                                   ("list_companies", "POST", "/crm/v3/objects/companies", "GG4"),
                                   ("list_companies", "PATCH", "/crm/v3/objects/companies/1", "GG4"),
                                   ("list_companies", "GET", "/crm/v3/objects/contacts", "GG7"),
                                   ("list_companies", "GET", "/crm/v3/objects/companies/../contacts", "GG7")]:
        with pytest.raises(g.GuardRefused) as err:
            cl.call(op, method, path, body={"name": "x"} if method != "GET" else None)
        assert err.value.result.rule_id == audit.records[-1]["rule_id"] == rule
    assert fake.sent == []
    with pytest.raises(crm.ImportFailed, match="hubspot: no token given"):
        hubspot.pull("  ", transport=fake, audit=audit, monitor=c.Monitor())


def sf_crm(pages: dict[str, list[dict[str, Any]]], *, next_url: str | None = None) -> Fake:
    def route(path: str, q: dict[str, str]) -> c.Response:
        if path == salesforce.API + "/01gNEXT-2000":
            return reply(200, {"done": True, "records": [sf_account("003")]})
        obj = q["q"].rsplit("FROM ", 1)[1]
        recs = pages[obj]
        if obj == "Account" and next_url:
            return reply(200, {"totalSize": 3, "done": False, "nextRecordsUrl": next_url, "records": recs})
        return reply(200, {"totalSize": len(recs), "done": True, "records": recs})

    return Fake(route)


def sf_account(i: str, **f: Any) -> dict[str, Any]:
    return {"attributes": {"type": "Account"}, "Id": f"001{i}", "Name": f"Cobalt Freight {i}",
            "Website": f"http://www.cobalt{i}.test", "Industry": "Transportation", "NumberOfEmployees": 340,
            "BillingCountry": "DE", "OwnerId": "005AA"} | f  # fmt: skip


SF_PAGES: dict[str, list[dict[str, Any]]] = {
    "Account": [sf_account("001"), sf_account("002", Website=None, Industry=None, OwnerId=None)],
    "Contact": [{"Id": "003A", "AccountId": "001001", "Email": "lee@cobalt001.test", "Title": "CFO"},
                {"Id": "003B", "AccountId": None, "Email": None, "Title": None}],
    "Opportunity": [{"Id": "006A", "AccountId": "001001", "StageName": "Closed Won", "Amount": 5000.0,
                     "CreatedDate": "2026-08-01T10:00:00.000+0000", "CloseDate": "2026-09-01", "IsClosed": True,
                     "IsWon": True},
                    {"Id": "006B", "AccountId": "001002", "StageName": "Prospecting", "Amount": None,
                     "CreatedDate": "2026-11-01T10:00:00.000+0200", "CloseDate": "2027-01-15", "IsClosed": False,
                     "IsWon": False}],
    "Lead": [{"Id": "00QA", "Company": "Aspen Works", "Email": "mo@aspen.test", "Phone": "+1 415 555 0101",
              "Title": "COO", "Status": "Open - Not Contacted", "OwnerId": "005AA", "IsConverted": False,
              "CreatedDate": "2026-11-01T10:00:00.000+0000", "LastActivityDate": None}],
}  # fmt: skip


def pull_sf(fake: Fake, url: str = SF) -> crm.Import:
    return salesforce.pull(url, TOKEN, transport=fake, audit=g.ListAudit(), monitor=c.Monitor(), sleep=lambda _: None)


def test_salesforce_follows_next_records_url_and_maps_each_object() -> None:
    fake = sf_crm(SF_PAGES, next_url=salesforce.API + "/01gNEXT-2000")
    imp = pull_sf(fake, "https://Acme-Dev.my.salesforce.com/")
    assert dict(imp.counts) == {"accounts:loaded": 3, "contacts:loaded": 1, "contacts:skipped:no_email": 1,
                                "opportunities:loaded": 2, "leads:loaded": 1}  # fmt: skip
    a1, a2, a3 = imp.tables["accounts"]
    assert (a1["account_id"], a1["domain"], a1["segment_id"], a1["owner_id"], a1["employees"]) == (
        "salesforce:001001", "cobalt001.test", "industry=transportation", "salesforce:owner:005AA", 340)
    assert (a2["domain"], a2["segment_id"], a2["owner_id"]) == ("", None, None)
    assert a3["account_id"] == "salesforce:001003"
    won, open_ = imp.tables["opportunities"]
    assert (won["outcome"], won["closed_at"], won["created_at"], won["loss_reason"]) == (
        "won", "2026-09-01T00:00:00Z", "2026-08-01T10:00:00Z", None)
    assert (open_["outcome"], open_["closed_at"], open_["created_at"]) == (None, None, "2026-11-01T08:00:00Z")
    assert [urlsplit(r.url).path for r in fake.sent] == [salesforce.API, salesforce.API + "/01gNEXT-2000",
                                                         *[salesforce.API] * 3]  # fmt: skip
    assert all(r.url.startswith(SF + "/") and r.method == "GET" for r in fake.sent)
    assert won["stage"] == "closed" and open_["stage"] == "Prospecting"


@pytest.mark.parametrize("url", ["http://acme.my.salesforce.com", "acme.my.salesforce.com", "https://", "",
                                 "https://acme.my.salesforce.com/services", "https://acme.my.salesforce.com?x=1",
                                 "https://evil.test", "https://acme.my.salesforce.com.evil.test",
                                 "https://acme.my.salesforce.com:8443", "https://u:p@acme.my.salesforce.com"])
def test_salesforce_refuses_an_instance_url_that_is_not_a_bare_https_host(url: str) -> None:
    with pytest.raises(crm.ImportFailed, match="instance URL must be"):
        pull_sf(Fake(lambda p, q: reply(200, {})), url)


@pytest.mark.parametrize(("next_url", "body", "message"), [
    ("https://evil.test/services/data/v61.0/query/x", None, "next-page link is not a query page"),
    ("/services/data/v61.0/sobjects/Account", None, "next-page link is not a query page"),
    (None, {"done": True, "records": {"Id": "1"}}, "reply has no records list"),
    (None, {"done": True}, "reply has no records list"),
    (None, {"done": True, "records": [1]}, "reply has no records list"),
    (None, {"totalSize": 5, "done": True, "records": []}, "got 0 records, the query matched 5"),
])  # fmt: skip
def test_salesforce_refuses_a_bad_page(next_url: str | None, body: Any, message: str) -> None:
    fake = Fake(lambda p, q: reply(200, body)) if body else sf_crm(SF_PAGES, next_url=next_url)
    with pytest.raises(crm.ImportFailed, match=f"salesforce accounts( page 1)?: {message}"):
        pull_sf(fake)


@pytest.mark.parametrize(("value", "want"), [
    ("Acme.COM", "acme.com"), ("https://www.acme.com/about", "acme.com"), ("www.acme.com:443", "acme.com"),
    ("  ", ""), (None, ""), ("http://", ""), ("acme.com.", "acme.com"), ("https://www.Bücher.de./shop", "xn--bcher-kva.de"),
    ("xn--bcher-kva.de", "xn--bcher-kva.de"), ("a..b.com", "a..b.com"),  # an empty label stays as written
])  # fmt: skip
def test_domain(value: Any, want: str) -> None:
    assert crm.domain(value) == want


@pytest.mark.parametrize(("value", "want"), [
    ("12", 12), ("12.9", 12), (7.0, 7), (True, None), ("", None), (None, None), ("many", None), ("inf", None),
])  # fmt: skip
def test_whole(value: Any, want: int | None) -> None:
    assert crm.whole(value) == want


@pytest.mark.parametrize(("value", "want"), [
    ("2026-01-02T03:04:05Z", "2026-01-02T03:04:05Z"), ("2026-01-02T03:04:05", "2026-01-02T03:04:05Z"),
    ("2026-01-02", "2026-01-02T00:00:00Z"), ("2026-01-02T03:04:05-05:00", "2026-01-02T08:04:05Z"),
    ("soon", None), (None, None), ({"a": 1}, None), ("1732060800000", None), (1732060800000, None),
])  # fmt: skip
def test_timestamp(value: Any, want: str | None) -> None:
    assert crm.timestamp(value) == want


@pytest.mark.parametrize(("closed", "won", "want"), [
    ("true", "false", "lost"), (True, True, "won"), ("false", "true", "won"), (False, False, None),
    (None, None, None), ("TRUE ", None, "lost"),
])  # fmt: skip
def test_outcome(closed: Any, won: Any, want: str | None) -> None:
    assert crm.outcome(closed, won) == want


def test_an_import_loads_into_the_warehouse_and_never_stores_an_email(tmp_path: Path) -> None:
    imp, _, _ = pull_hs(hubspot_crm())
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    assert crm.load(conn, imp) == {"segments": 1, "accounts": 3, "contacts": 2, "opportunities": 3, "signals": 0,
                                    "leads": 2}
    conn.close()
    raw = (tmp_path / "w.db").read_bytes().lower()
    assert b"ana.fern" not in raw and b"kit@" not in raw and b"@birch" not in raw


def test_an_account_pointing_at_an_unknown_segment_is_rejected_by_the_warehouse(tmp_path: Path) -> None:
    imp = crm.Import("x")
    crm.add_account(imp, "1", name="n", website="a.test", industry=None, employees=None, region=None, owner=None)
    imp.tables["accounts"][0]["segment_id"] = "industry=missing"
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    with pytest.raises(sqlite3.IntegrityError):
        crm.load(conn, imp)
    conn.close()


def test_import_cli_scores_a_hubspot_pull_and_its_card_passes_the_summary_gate(tmp_path: Path) -> None:
    said: list[str] = []
    code = crm_import.main(["--crm", "hubspot", "--out", str(tmp_path)], env={"HUBSPOT_TOKEN": TOKEN},
                           transport=hubspot_crm(), say=said.append)  # fmt: skip
    assert code == 0
    out = tmp_path / "crm" / "hubspot"
    card = (out / "scorecard.md").read_text(encoding="utf-8")
    assert card.startswith("CRM import: 4 of 8 checks meet target")
    assert "| accounts | 3 | 1 | 4 |" in card and "| contacts | 2 | 2 | 4 |" in card
    assert summary_gate.problems(card) == []
    assert json.loads((out / "scorecard.json").read_text())["passed"] is False and (out / "scorecard.html").exists()
    text = "\n".join(said)
    assert "hubspot: 4 read calls, 0 refused" in text and "accounts: 3 loaded of 4 returned" in text
    assert "FAIL  referential:contacts: 1 of 2 rows point at a missing account_id" in text
    assert TOKEN not in text + card
    assert "proposed merges: 0 to merge, 0 to check first (proposed_merges.csv); records to fix: 3" in text
    fixes = (out / "records_to_fix.csv").read_text(encoding="utf-8-sig").splitlines()
    assert fixes == ["record,record_id,name,contacts,deals,problem",
                     'company,hubspot:3,Birch Labs 3,0,0,"missing: industry, number of employees, owner"',
                     "contact,hubspot:12,,,,not linked to a company that was read",
                     "deal,hubspot:23,,,,not linked to a company that was read"]
    health = json.loads((tmp_path / "health" / "crm-import-hubspot-latest.json").read_text())
    assert health["ok"] is True and health["refused"] == 0 and health["detail"] == "4 of 8 data-quality checks meet target"
    assert sum(c["calls"] for c in health["calls"].values()) == 4 and health["alerts"] == []
    assert TOKEN not in (tmp_path / "health" / "runs.jsonl").read_text()


def test_import_cli_reads_salesforce_settings_from_the_environment_and_a_rerun_starts_fresh(tmp_path: Path) -> None:
    env = {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_ACCESS_TOKEN": TOKEN}
    for _ in range(2):
        assert crm_import.main(["--crm", "salesforce", "--out", str(tmp_path)], env=env, transport=sf_crm(SF_PAGES),
                               say=lambda _: None) == 0  # fmt: skip
    conn = warehouse.connect(tmp_path / "crm" / "salesforce" / "warehouse.db")
    assert len(warehouse.rows(conn, "accounts")) == 2
    conn.close()


def test_import_cli_fails_with_a_clear_message_and_writes_nothing(tmp_path: Path) -> None:
    said: list[str] = []
    assert crm_import.main(["--crm", "hubspot", "--out", str(tmp_path)], env={}, transport=hubspot_crm(),
                           say=said.append) == 1  # fmt: skip
    out = tmp_path / "crm" / "hubspot"
    assert said == ["crm-import: FAILED: hubspot: no token given"]
    assert sorted(p.name for p in out.iterdir()) == ["sync.lock"]  # no warehouse, no scorecard
    health = json.loads((tmp_path / "health" / "crm-import-hubspot-latest.json").read_text())
    assert health["ok"] is False and health["detail"] == "import failed: no_token"  # recorded too, as a code


def test_a_clean_crm_passes_every_check() -> None:
    imp = crm.Import("hubspot")
    crm.add_account(imp, "1", name="A", website="a.test", industry="X", employees=5, region="US", owner="9")
    crm.add_contact(imp, "2", account="1", email="p@a.test", role=None)
    crm.add_deal(imp, "3", account="1", stage="s", amount=1, created="2026-01-01", closed=None, is_closed=None,
                 is_won=None, loss_reason=None)  # fmt: skip
    assert crm_import.suite(imp.tables, crm_import.duplicates(imp.tables)).passed


def test_a_record_sent_twice_is_counted_once_and_ids_are_per_object() -> None:
    imp = crm.Import("hubspot")
    for _ in range(2):
        crm.add_account(imp, "1", name="A", website="a.test", industry=None, employees=None, region=None, owner=None)
        crm.add_contact(imp, "1", account="1", email="p@a.test", role=None)
        crm.add_deal(imp, "1", account="1", stage="s", amount=None, created="2026-01-01", closed=None,
                     is_closed=None, is_won=None, loss_reason=None)  # fmt: skip
    assert dict(imp.counts) == {f"{t}:{k}": 1 for t in ("accounts", "contacts", "opportunities")
                                for k in ("loaded", "skipped:duplicate_id")}  # fmt: skip


def test_salesforce_works_on_sandbox_hosts_and_refuses_other_salesforce_hosts() -> None:
    assert pull_sf(sf_crm(SF_PAGES), "https://acme--uat.sandbox.my.salesforce.com").counts["accounts:loaded"] == 2
    for url in ("https://acme.lightning.force.com", "https://someone.my.site.com", "https://login.salesforce.com"):
        with pytest.raises(crm.ImportFailed, match="instance URL must be"):
            pull_sf(sf_crm(SF_PAGES), url)


def test_import_cli_never_prints_record_text_on_an_unexpected_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> crm.Import:
        raise ValueError("invalid literal for int(): 'Birch Labs 1'")

    monkeypatch.setattr(hubspot, "pull", boom)
    said: list[str] = []
    assert crm_import.main(["--crm", "hubspot", "--out", str(tmp_path)], env={"HUBSPOT_TOKEN": TOKEN},
                           say=said.append) == 1  # fmt: skip
    assert said == ["crm-import: FAILED: unexpected ValueError while reading hubspot"]
    runs = (tmp_path / "health" / "runs.jsonl").read_text()
    assert '"ok": false' in runs and "unexpected ValueError" in runs and "Birch" not in runs


# --- one contact's address, for the one send that needs it ----------------------------------------------------------


def hs_recipients(fake: Fake, *ids: str, mapping: Any = None) -> dict[str, crm.Recipient]:
    return hubspot.recipients(TOKEN, ids, transport=fake, audit=g.ListAudit(), monitor=c.Monitor(), mapping=mapping,
                              sleep=lambda s: None)  # fmt: skip


def test_hubspot_recipients_are_read_now_with_their_opt_out() -> None:
    people = {"1": {"email": " ana@birch.test ", "hs_email_optout": None}, "2": {"email": "bo@birch.test",
              "hs_email_optout": "true"}, "3": {"email": None}}  # fmt: skip
    fake = Fake(lambda path, q: reply(200, {"properties": people[path[-1]]}) if path[-1] in people else reply(404, {}))
    assert hs_recipients(fake, "1", "2", "3", "4") == {
        "1": crm.Recipient("ana@birch.test", False), "2": crm.Recipient("bo@birch.test", True)}
    assert {r.method for r in fake.sent} == {"GET"} and "properties=email%2Chs_email_optout" in fake.sent[0].url


def test_hubspot_recipients_use_the_mapped_email_field() -> None:
    mapped = fieldmap.parse({"hubspot": {"fields": {"email": ["work_email", "email"]}}}, "hubspot")
    fake = Fake(lambda path, q: reply(200, {"properties": {"work_email": "ana@birch.test", "email": "old@birch.test",
                                                                 "hs_email_optout": "false"}}))
    assert hs_recipients(fake, "1", mapping=mapped)["1"].email == "ana@birch.test"


@pytest.mark.parametrize("ident, answer, message", [
    ("1/../2", reply(200, {}), "not letters and digits"),
    ("1", reply(403, {}), "hubspot contacts: token refused"),
    ("1", reply(200, {"properties": {"email": "ana@birch.test"}}), "no readable hs_email_optout"),
    ("1", reply(200, {"properties": {"email": "ana@birch.test", "hs_email_optout": "maybe"}}), "no readable"),
    ("1", reply(200, b"<html>"), "not JSON"),
])  # fmt: skip
def test_hubspot_recipients_refuse_rather_than_guess(ident: str, answer: c.Response, message: str) -> None:
    with pytest.raises(crm.ImportFailed, match=message):
        hs_recipients(Fake(lambda path, q: answer), ident)


SF_ID = "003000000000001AAA"


def sf_recipients(records: list[Any], *ids: str) -> tuple[dict[str, crm.Recipient], Fake]:
    fake = Fake(lambda path, q: reply(200, {"access_token": "at"}) if path.endswith("token") else
                reply(200, {"records": records, "done": True, "totalSize": len(records)}))  # fmt: skip
    env = {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_CLIENT_ID": "i", "SALESFORCE_CLIENT_SECRET": "s"}
    return crm_import.recipients("salesforce", env, ids, fake, g.ListAudit(), c.Monitor(), sleep=lambda s: None), fake


def test_salesforce_recipients_are_read_now_with_their_opt_out() -> None:
    found, fake = sf_recipients([{"Id": SF_ID, "Email": "ana@birch.test", "HasOptedOutOfEmail": True},
                                 {"Id": "x", "Email": None, "HasOptedOutOfEmail": False}], SF_ID)  # fmt: skip
    assert found == {SF_ID: crm.Recipient("ana@birch.test", True)}
    query = parse_qs(urlsplit(fake.sent[-1].url).query)["q"][0]
    assert query == f"SELECT Id, Email, HasOptedOutOfEmail FROM Contact WHERE Id IN ('{SF_ID}')"


def test_salesforce_recipients_are_asked_for_100_at_a_time() -> None:
    _, fake = sf_recipients([], *[f"{n:018d}" for n in range(101)])
    asked = [parse_qs(urlsplit(r.url).query)["q"][0].count("'") // 2 for r in fake.sent if r.method == "GET"]
    assert asked == [100, 1]


def test_salesforce_recipients_refuse_a_bad_id_or_an_unknown_opt_out() -> None:
    with pytest.raises(crm.ImportFailed, match="not 18 letters"):
        sf_recipients([], "1' OR Id != '")
    with pytest.raises(crm.ImportFailed, match="no HasOptedOutOfEmail"):
        sf_recipients([{"Id": SF_ID, "Email": "ana@birch.test"}], SF_ID)


# --- names, numbers and owners, for a list a person works from --------------------------------------------------------

READ: dict[str, Any] = {"audit": g.ListAudit(), "monitor": c.Monitor(), "sleep": lambda s: None}


def test_hubspot_people_come_with_their_name_number_and_do_not_call() -> None:
    mapped = fieldmap.parse({"hubspot": {"fields": {"do_not_call": ["no_calls"]}}}, "hubspot")
    fake = Fake(lambda path, q: reply(200, {"properties": {
        "email": None, "hs_email_optout": None, "firstname": " Ana ", "lastname": "Fern", "phone": "415 555 0101",
        "no_calls": "true"}}))  # fmt: skip
    found = hubspot.recipients(TOKEN, ["1"], transport=fake, mapping=mapped, people=True, **READ)
    assert found == {"1": crm.Recipient("", False, "Ana Fern", "Ana", "415 555 0101", True)}
    assert "no_calls" in fake.sent[0].url


def test_hubspot_owners_are_named_and_one_that_is_gone_is_left_out() -> None:
    who = {"7": {"firstName": "Sam", "lastName": "Reed"}, "8": {"firstName": "", "lastName": None}}
    fake = Fake(lambda path, q: reply(200, who[path[-1]]) if path[-1] in who else reply(404, {}))
    assert hubspot.owners(TOKEN, ["7", "8", "9", "../1"], transport=fake, **READ) == {"7": "Sam Reed"}
    assert [r.method for r in fake.sent] == ["GET"] * 3


@pytest.mark.parametrize("answer, message", [(reply(403, {}), "hubspot owners: token refused"),
                                             (reply(200, b"<html>"), "not JSON")])
def test_hubspot_owners_refuse_with_what_went_wrong(answer: c.Response, message: str) -> None:
    with pytest.raises(crm.ImportFailed, match=message):
        hubspot.owners(TOKEN, ["7"], transport=Fake(lambda path, q: answer), **READ)


def test_salesforce_owners_are_named_and_only_whole_ids_join_the_query() -> None:
    fake = Fake(lambda path, q: reply(200, {"records": [{"Id": SF_ID, "Name": "Sam Reed"}, {"Id": "x", "Name": None}],
                                            "done": True, "totalSize": 2}))  # fmt: skip
    assert salesforce.owners(SF, "at", [SF_ID, "1' OR Id != '"], transport=fake, **READ) == {SF_ID: "Sam Reed"}
    assert parse_qs(urlsplit(fake.sent[0].url).query)["q"] == [f"SELECT Id, Name FROM User WHERE Id IN ('{SF_ID}')"]
    assert salesforce.owners(SF, "at", ["queue"], transport=fake, **READ) == {} and len(fake.sent) == 1


def test_a_lead_is_kept_only_when_someone_could_reach_them_and_see_how_long_they_waited() -> None:
    imp = crm.Import("x")

    def lead(rid: Any, email: Any = None, phone: Any = None, created: Any = "2026-11-01", **kw: Any) -> None:
        crm.add_lead(imp, rid, account=None, email=email, phones=[phone], created=created, **kw)

    lead("1", "no-reply@birch.test", "+1 415 555 0101", activity="last spring", next_activity="someday")
    lead("1", "ana@birch.test")
    lead("2", "no-reply@birch.test")
    lead("3", "none@none.test", "n/a")
    lead("4", "ana@birch.test", created="last week")
    lead(None, "ana@birch.test")
    assert {k: n for k, n in imp.counts.items() if k.startswith("leads")} == {
        "leads:loaded": 1, "leads:skipped:duplicate_id": 1, "leads:skipped:no_way_to_reach": 2,
        "leads:skipped:no_create_date": 1, "leads:skipped:no_id": 1}  # fmt: skip
    row, undated = imp.tables["leads"]
    assert (row["is_lead"], undated["is_lead"], undated["created_at"]) == (1, 0, "")  # kept for what they said
    assert row["email_hash"] is None and len(row["phone_ids"]) == 64  # a mailbox nobody reads is no way to reach them
    assert row["last_activity_at"] == row["next_activity_at"] == crm.UNREADABLE  # never taken for "nothing logged"
    assert "555" not in json.dumps(imp.tables) and "birch" not in json.dumps(imp.tables)


@pytest.mark.parametrize(("value", "said_no"), [
    ("Yes", True), ("true", True), (True, True), ("asked in May", True), ("1", True), ("No", False), (False, False),
    ("false", False), ("0", False), ("", False), (None, False),
])  # fmt: skip
def test_anything_but_a_no_in_a_do_not_call_field_counts(value: Any, said_no: bool) -> None:
    assert crm.refused(value) is said_no
