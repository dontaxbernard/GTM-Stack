"""Scheduled sync, incremental reads, Salesforce sign-in and the field mapping, against fake CRMs that answer in each
API's real shape. No network, no keys. Every company, person and address here is made up."""

import contextlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import core as g
from gtm_stack import crm
from gtm_stack.cli import crm_import, crm_sync
from gtm_stack.core import client as c
from gtm_stack.crm import hubspot, salesforce, sync
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import warehouse

TOKEN = "test-access-value"  # made up, so tests can prove it never leaks
SECRET = "test-client-secret"
SF = "https://acme-dev.my.salesforce.com"
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)


def reply(status: int, body: Any) -> c.Response:
    return c.Response(status, {}, body if isinstance(body, bytes) else json.dumps(body).encode())


class Fake:
    """A Transport: `route(method, path, query, body)` answers each request; every request is kept."""

    def __init__(self, route: Callable[[str, str, dict[str, str], Any], c.Response]) -> None:
        self.route = route
        self.sent: list[c.Request] = []

    def send(self, request: c.Request, timeout: float) -> c.Response:
        self.sent.append(request)
        parts = urlsplit(request.url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        body = json.loads(request.body) if request.body and request.body.startswith(b"{") else request.body
        return self.route(request.method, parts.path, query, body)


def page(results: list[Any], after: str | None = None) -> c.Response:
    return reply(200, {"results": results} | ({"paging": {"next": {"after": after}}} if after else {}))


def rec(i: str, **props: Any) -> dict[str, Any]:
    return {"id": i, "properties": props}


def links(*items: tuple[str, list[tuple[int, int]]]) -> c.Response:
    """A v4 batch associations reply: (from id, [(company id, association type id), ...])."""
    return reply(200, {"status": "COMPLETE", "results": [
        {"from": {"id": f}, "to": [{"toObjectId": to, "associationTypes": [{"category": "HUBSPOT_DEFINED",
                                                                            "typeId": t, "label": None}]}
                                   for to, t in tos]} for f, tos in items]})  # fmt: skip


def hubspot_full(companies: list[dict[str, Any]], contacts: list[dict[str, Any]] | None = None,
                 deals: list[dict[str, Any]] | None = None) -> Fake:  # fmt: skip
    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        assert method == "GET"
        obj = path.rsplit("/", 1)[1]
        return page({"companies": companies, "contacts": contacts or [], "deals": deals or []}[obj])

    return Fake(route)


def pull_hs(fake: Fake, **kw: Any) -> crm.Import:
    return hubspot.pull(TOKEN, transport=fake, audit=g.ListAudit(), monitor=c.Monitor(), sleep=lambda _: None, **kw)


# --- HubSpot incremental -----------------------------------------------------------------------------------------


def test_hubspot_incremental_searches_changes_oldest_first_and_reads_companies_from_the_associations_api() -> None:
    since = {"accounts": "2026-11-30T10:00:00Z", "contacts": "2026-11-30T10:00:00Z",
             "opportunities": "2026-11-30T10:00:00Z"}  # fmt: skip

    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        assert method == "POST"
        if path == "/crm/v3/objects/companies/search":
            return page([rec("1", name="Birch Labs", industry="", clay_industry="Software",
                             hs_lastmodifieddate="2026-11-30T11:00:00.000Z")])
        if path == "/crm/v3/objects/contacts/search":
            return page([rec("11", email="ana@birch.test", associatedcompanyid="1", lastmodifieddate="2026-11-30T11:05:00Z"),
                         rec("12", email="kit@birch.test", lastmodifieddate="2026-11-30T11:06:00Z")])  # fmt: skip
        if path == "/crm/v4/associations/contacts/companies/batch/read":
            assert body == {"inputs": [{"id": "12"}]}  # 11 names its own company: no lookup
            return links(("12", [(3, 279), (2, 1)]))
        if path == "/crm/v3/objects/deals/search":
            return page([rec("21", dealstage="appointmentscheduled", createdate="2026-11-01T00:00:00Z",
                             hs_lastmodifieddate="2026-11-30T11:30:00Z"),
                         rec("22", dealstage="x", createdate="2026-11-01T00:00:00Z")])
        assert path == "/crm/v4/associations/deals/companies/batch/read"
        return links(("21", [(9, 341), (4, 5), (2, 341)]), ("22", [(9, 341), (3, 341)]))

    m = fieldmap.parse({"hubspot": {"fields": {"industry": ["industry", "clay_industry"]},
                                    "stages": {"appointmentscheduled": "Discovery"},
                                    "segments": {"Software": "saas"}}}, "hubspot")  # fmt: skip
    fake = Fake(route)
    audit = g.ListAudit()
    imp = hubspot.pull(TOKEN, transport=fake, audit=audit, monitor=c.Monitor(), mapping=m, since=since)
    first = json.loads(fake.sent[0].body or b"")
    assert first["filterGroups"] == [{"filters": [{"propertyName": "hs_lastmodifieddate", "operator": "GTE",
                                                   "value": "1796032800000"}]}]  # fmt: skip
    assert first["sorts"] == [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}]
    assert first["limit"] == 200 and "after" not in first and "clay_industry" in first["properties"]
    assert imp.tables["accounts"][0]["segment_id"] == "vertical=saas"  # the Clay-filled field, mapped
    assert imp.tables["segments"] == [{"segment_id": "vertical=saas", "name": "saas",
                                       "rules": '{"vertical": "saas"}', "version": 1}]  # fmt: skip
    assert [k["account_id"] for k in imp.tables["contacts"]] == ["hubspot:1", "hubspot:2"]  # 2 is primary (type 1)
    d1, d2 = imp.tables["opportunities"]
    assert (d1["account_id"], d1["stage"]) == ("hubspot:4", "Discovery")  # primary (type 5) beats lower ids
    assert d2["account_id"] == "hubspot:3"  # no primary: the lowest id
    assert imp.newest == {"accounts": "2026-11-30T11:00:00Z", "contacts": "2026-11-30T11:06:00Z",
                          "opportunities": "2026-11-30T11:30:00Z"}  # fmt: skip
    assert {r["rule_id"] for r in audit.records} == {"GG8"}  # declared searches taken as POST, nothing else


def test_hubspot_search_starts_each_page_from_the_last_modified_time_read() -> None:
    bodies: list[Any] = []

    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        if not path.endswith("companies/search"):
            return page([])
        bodies.append(body)
        if len(bodies) == 1:
            return page([rec("1", hs_lastmodifieddate="2026-11-30T10:30:00.250Z")], after="200")
        return page([rec("2", hs_lastmodifieddate="2026-11-30T10:40:00Z")])

    imp = pull_hs(Fake(route), since={"accounts": "2026-11-30T10:00:00Z"})
    assert imp.counts["accounts:loaded"] == 2
    assert bodies[1]["filterGroups"][0]["filters"][0]["value"] == "1796034600250" and "after" not in bodies[1]


class LiveIndex:
    """HubSpot search over a live set of companies: filters (GTE / EQ on the modified time, GT on the id), one sort,
    `page` results a page and an offset cursor, the way the API pages. `edit` runs before each page after the
    first, to change records mid-run."""

    def __init__(self, times: dict[str, int], page: int = 2,
                 edit: Callable[[dict[str, int]], None] = lambda t: None) -> None:  # fmt: skip
        self.times, self.size, self.edit = times, page, edit
        self.bodies: list[Any] = []

    def __call__(self, method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        if not path.endswith("companies/search"):
            return page([])
        if self.bodies:
            self.edit(self.times)
        self.bodies.append(body)
        keep = {"GTE": lambda a, b: a >= b, "EQ": lambda a, b: a == b, "GT": lambda a, b: a > b}
        rows = [(t, int(i), i) for i, t in self.times.items()
                if all(keep[f["operator"]](t if f["propertyName"] == "hs_lastmodifieddate" else int(i), int(f["value"]))
                       for f in body["filterGroups"][0]["filters"])]  # fmt: skip
        rows.sort(key=lambda r: (r[1],) if body["sorts"][0]["propertyName"] == "hs_object_id" else (r[0], r[1]))
        after = int(body.get("after", 0))
        chunk = rows[after:after + self.size]
        stamp = [rec(i, hs_lastmodifieddate=datetime.fromtimestamp(t / 1000, UTC).isoformat()) for t, _, i in chunk]
        return page(stamp, after=str(after + self.size) if after + self.size < len(rows) else None)


BASE = 1796032800000  # 2026-11-30T10:00:00Z in epoch milliseconds


def test_hubspot_search_misses_nothing_when_a_record_is_edited_mid_run() -> None:
    """Record 1 is edited after page 1, moving it to the end. Offset paging would then skip record 3."""
    def edit(times: dict[str, int]) -> None:
        times["1"] = BASE + 100_000

    index = LiveIndex({str(i): BASE + i * 1000 for i in range(1, 6)}, edit=edit)
    imp = pull_hs(Fake(index), since={"accounts": "2026-11-30T10:00:00Z"})
    assert {k for t, k in imp.ids if t == "accounts"} == {"1", "2", "3", "4", "5"}
    assert all("after" not in b for b in index.bodies)  # never search's own offset


def test_hubspot_search_reads_every_record_stamped_in_one_millisecond_by_id() -> None:
    """A Clay bulk write: 7 records share one millisecond, more than a page holds, then 2 come later."""
    times = {str(i): BASE + 500 for i in range(10, 17)} | {"3": BASE + 900, "4": BASE + 900}
    index = LiveIndex(times, page=3)
    imp = pull_hs(Fake(index), since={"accounts": "2026-11-30T10:00:00Z"})
    assert {k for t, k in imp.ids if t == "accounts"} == set(times)
    tied = [b for b in index.bodies if b["sorts"][0]["propertyName"] == "hs_object_id"]
    assert tied[0]["filterGroups"][0]["filters"] == [
        {"propertyName": "hs_lastmodifieddate", "operator": "EQ", "value": str(BASE + 500)},
        {"propertyName": "hs_object_id", "operator": "GT", "value": "0"}]
    assert index.bodies[-1]["filterGroups"][0]["filters"][0]["value"] == str(BASE + 501)


def test_hubspot_search_names_a_result_with_no_modified_time() -> None:
    fake = Fake(lambda m, p, q, b: page([rec("1")], after="200") if p.endswith("companies/search") else page([]))
    with pytest.raises(crm.ImportFailed, match="hubspot companies page 1: a result has no readable hs_lastmodified"):
        pull_hs(fake, since={"accounts": "2026-11-30T10:00:00Z"})


def test_hubspot_incremental_rejects_an_unreadable_start_and_tolerates_odd_association_replies() -> None:
    with pytest.raises(crm.ImportFailed, match="the sync start time is unreadable"):
        pull_hs(Fake(lambda m, p, q, b: page([])), since={"accounts": "last tuesday"})

    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        if path.endswith("deals/search"):
            return page([rec("21", createdate="2026-11-01"), rec("22", createdate="2026-11-01"), {"properties": {}}])
        if "associations" in path:
            return reply(200, {"results": ["junk", {"from": {"id": "21"}, "to": "junk"},
                                           {"from": {"id": "22"}, "to": [{"toObjectId": 5}]}]})  # fmt: skip
        return page([])

    imp = pull_hs(Fake(route), since={"opportunities": "2026-11-30T10:00:00Z", "accounts": "2026-11-30T10:00:00Z",
                                      "contacts": "2026-11-30T10:00:00Z"})  # fmt: skip
    assert [d["account_id"] for d in imp.tables["opportunities"]] == ["", "hubspot:5"]
    imp = pull_hs(Fake(lambda m, p, q, b: reply(200, ["x"]) if "associations" in p else route(m, p, q, b)),
                  since={"opportunities": "2026-11-30T10:00:00Z"})  # fmt: skip
    assert [d["account_id"] for d in imp.tables["opportunities"]] == ["", ""]


def test_hubspot_searches_and_the_key_check_are_the_only_reads_allowed_as_post() -> None:
    cl = crm.read_only_client("hubspot", hubspot.BASE_URL, hubspot.OPERATIONS, TOKEN,
                              transport=Fake(lambda m, p, q, b: page([])), audit=g.ListAudit(), monitor=c.Monitor())
    # The literal in read_only_client matches. key_scopes asks what a key may do (crm/key_check.py); it reads no records.
    assert cl.policy.post_reads["hubspot"] == hubspot.POST_READS | {"key_scopes"}
    with pytest.raises(g.GuardRefused) as err:
        cl.call("list_companies", "POST", "/crm/v3/objects/companies", body={})
    assert err.value.result.rule_id == "GG4"
    with pytest.raises(g.GuardRefused) as err:  # a search op aimed at another path
        cl.call("search_companies", "POST", "/crm/v3/objects/companies/batch/archive", body={})
    assert err.value.result.rule_id == "GG7"


def test_a_sink_streams_rows_out_page_by_page() -> None:
    batches: list[int] = []

    def sink(imp: crm.Import) -> None:
        batches.append(sum(map(len, imp.take().values())))

    imp = pull_hs(hubspot_full([rec(str(i), name=f"Co {i}", industry="A") for i in range(5)]), sink=sink, flush_every=3)
    assert batches == [3, 3] and sum(map(len, imp.tables.values())) == 0  # 5 accounts + 1 segment, in two writes
    assert imp.counts["accounts:loaded"] == 5


# --- Salesforce ----------------------------------------------------------------------------------------------------


def sf_route(records: Mapping[str, list[dict[str, Any]]], token_status: int = 200, expire_first: int = 0,
             seen: list[str] | None = None, expire_at: frozenset[int] = frozenset()) -> Fake:  # fmt: skip
    state = {"expire": expire_first, "n": 0, "q": 0}

    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        if path == salesforce.TOKEN_PATH:
            state["n"] += 1
            if token_status != 200:
                return reply(token_status, {"error": "invalid_client"})
            return reply(200, {"access_token": f"fresh-{state['n']}", "instance_url": SF, "token_type": "Bearer"})
        if seen is not None:
            seen.append(q["q"])
        state["q"] += 1
        if state["q"] - 1 in expire_at:
            return reply(401, [{"errorCode": "INVALID_SESSION_ID", "message": "Session expired"}])
        if state["expire"]:
            state["expire"] -= 1
            return reply(401, [{"errorCode": "INVALID_SESSION_ID", "message": "Session expired"}])
        obj = q["q"].split(" FROM ")[1].split()[0]
        rows = records.get(obj, [])
        return reply(200, {"totalSize": len(rows), "done": True, "records": rows})

    return Fake(route)


def test_soql_adds_only_a_checked_time_and_mapped_names() -> None:
    assert salesforce.soql("accounts", ["Id", "Name"], None) == "SELECT Id, Name FROM Account"
    assert salesforce.soql("contacts", ["Id"], "2026-11-30T10:00:00Z") == \
        "SELECT Id FROM Contact WHERE SystemModstamp >= 2026-11-30T10:00:00Z"
    with pytest.raises(crm.ImportFailed, match="sync start time is unreadable"):
        salesforce.soql("contacts", ["Id"], "2026-11-30T10:00:00Z OR Name != null")


def test_salesforce_signs_in_with_client_credentials_and_again_when_the_token_expires() -> None:
    fake = sf_route({"Account": [{"Id": "001", "Name": "Birch", "SystemModstamp": "2026-11-30T10:00:00.000+0000"}],
                     "Opportunity": [{"Id": "006", "AccountId": "001", "CreatedDate": "2026-11-01T00:00:00Z",
                                      "Loss_Reason__c": "budget", "IsClosed": True, "IsWon": False}]},
                    expire_first=1)  # fmt: skip
    env = {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_CLIENT_ID": "test-client-id", "SALESFORCE_CLIENT_SECRET": SECRET}
    m = fieldmap.parse({"salesforce": {"fields": {"loss_reason": ["Loss_Reason__c"]}}}, "salesforce")
    audit = g.ListAudit()
    imp = crm_import.pull("salesforce", env, fake, audit, c.Monitor(), mapping=m, sleep=lambda _: None)
    token_calls = [r for r in fake.sent if r.url.endswith(salesforce.TOKEN_PATH)]
    assert len(token_calls) == 2 and token_calls[0].method == "POST"
    assert b"grant_type=client_credentials" in (token_calls[0].body or b"")
    queries = [r for r in fake.sent if "/query" in r.url]
    assert queries[0].headers["Authorization"] == "Bearer fresh-1" and queries[1].headers["Authorization"] == "Bearer fresh-2"
    assert imp.tables["opportunities"][0]["loss_reason"] == "budget"
    assert imp.newest["accounts"] == "2026-11-30T10:00:00Z"
    assert SECRET not in json.dumps(audit.records) and all(SECRET not in r.url for r in fake.sent)
    assert {r["rule_id"] for r in audit.records if r["system"] == "salesforce-signin"} == {"GG8"}


def test_salesforce_stops_signing_in_after_the_run_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    env = {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_CLIENT_ID": "id", "SALESFORCE_CLIENT_SECRET": SECRET}
    fake = sf_route({}, expire_first=10)  # a new token that is refused at once: one retry, then stop
    with pytest.raises(crm.ImportFailed, match="salesforce accounts page 1: token expired or invalid"):
        crm_import.pull("salesforce", env, fake, g.ListAudit(), c.Monitor(), sleep=lambda _: None)
    assert sum(r.url.endswith(salesforce.TOKEN_PATH) for r in fake.sent) == 2
    monkeypatch.setattr(salesforce, "MAX_SIGN_INS", 2)
    fake = sf_route({}, expire_at=frozenset({0, 2, 4}))  # every object's first page expires once
    with pytest.raises(crm.ImportFailed, match="salesforce opportunities page 1: token expired or invalid"):
        crm_import.pull("salesforce", env, fake, g.ListAudit(), c.Monitor(), sleep=lambda _: None)
    assert sum(r.url.endswith(salesforce.TOKEN_PATH) for r in fake.sent) == 1 + 2


def test_a_ready_salesforce_token_is_not_renewed() -> None:
    fake = sf_route({}, expire_first=1)
    env = {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_ACCESS_TOKEN": TOKEN}
    with pytest.raises(crm.ImportFailed, match="token expired or invalid"):
        crm_import.pull("salesforce", env, fake, g.ListAudit(), c.Monitor())
    assert not any(r.url.endswith(salesforce.TOKEN_PATH) for r in fake.sent)


@pytest.mark.parametrize(("answer", "message"), [
    (reply(400, {"error": "invalid_client"}), "the client id or secret was refused, or the client-credentials flow is off"),
    (reply(503, {}), "HTTP 503"),
    (reply(200, b"<html>"), "reply is not JSON"),
    (reply(200, {"token_type": "Bearer"}), "no access token in the reply"),
    (reply(200, ["x"]), "no access token in the reply"),
])  # fmt: skip
def test_salesforce_sign_in_failures_are_named_without_the_secret(answer: c.Response, message: str) -> None:
    with pytest.raises(crm.ImportFailed) as err:
        salesforce.sign_in(SF, "id", SECRET, transport=Fake(lambda m, p, q, b: answer), audit=g.ListAudit(),
                           monitor=c.Monitor(), sleep=lambda _: None)  # fmt: skip
    assert str(err.value) == f"salesforce sign-in: {message}" and SECRET not in str(err.value)


def test_salesforce_sign_in_needs_both_halves_and_a_salesforce_host() -> None:
    kw: dict[str, Any] = {"transport": Fake(lambda m, p, q, b: reply(200, {})), "audit": g.ListAudit(),
                          "monitor": c.Monitor()}  # fmt: skip
    with pytest.raises(crm.ImportFailed, match="no client id or secret given"):
        salesforce.sign_in(SF, "id", " ", **kw)
    with pytest.raises(crm.ImportFailed, match="instance URL must be"):
        salesforce.sign_in("https://evil.example", "id", SECRET, **kw)


def test_a_lost_salesforce_page_still_fails_when_streaming() -> None:
    fake = Fake(lambda m, p, q, b: reply(200, {"totalSize": 3, "done": True, "records": [{"Id": "1"}]}))
    with pytest.raises(crm.ImportFailed, match="got 1 records, the query matched 3"):
        salesforce.pull(SF, TOKEN, transport=fake, audit=g.ListAudit(), monitor=c.Monitor())


# --- Mapping -----------------------------------------------------------------------------------------------------


def test_the_mapping_file_replaces_a_fields_list_and_keeps_the_rest(tmp_path: Path) -> None:
    path = tmp_path / "crm-mapping.toml"
    path.write_text('[hubspot.fields]\nemployees = ["numberofemployees", "clay_employee_count"]\n'
                    '[salesforce.fields]\nrole = ["Title"]\n', encoding="utf-8")  # fmt: skip
    m = fieldmap.load(path, "hubspot")
    assert m.fields["employees"] == ("numberofemployees", "clay_employee_count") and m.fields["name"] == ("name",)
    assert m.properties("accounts") == ["name", "domain", "industry", "numberofemployees", "clay_employee_count",
                                        "country", "hubspot_owner_id", *m.fields["company_activity"]]  # fmt: skip
    assert m.pick({"numberofemployees": " ", "clay_employee_count": 40}, "employees") == 40
    assert m.pick({}, "employees") is None
    assert fieldmap.load(None, "salesforce") == fieldmap.default("salesforce")
    assert fieldmap.default("other").fields == {}


@pytest.mark.parametrize(("text", "message"), [
    ("[hubspot]\nextra = 1", r"\[hubspot\] may hold only fields, stages and segments"),
    ("hubspot = 3", r"\[hubspot\] may hold only"),
    ("[hubspot]\nfields = 3", r"\[hubspot.fields\] must be a table"),
    ('[hubspot.fields]\nsecret = ["x"]', "secret is not a field that can be mapped"),
    ('[hubspot.fields]\nname = "name"', "name must list 1 to 5 hubspot property names"),
    ('[hubspot.fields]\nname = []', "name must list 1 to 5"),
    ('[hubspot.fields]\nname = ["a","b","c","d","e","f"]', "name must list 1 to 5"),
    ('[hubspot.fields]\nname = ["Name"]', "name must list 1 to 5"),
    ('[hubspot.fields]\nname = ["name, email"]', "name must list 1 to 5"),
    ('[hubspot.fields]\nname = [3]', "name must list 1 to 5"),
    ('[hubspot.stages]\na = ""', r"\[hubspot.stages\] each stage needs a name"),
    ('[hubspot.stages]\na = 3', r"\[hubspot.stages\] each stage needs a name"),
    ('[hubspot.segments]\nA = "SaaS Co"', r"\[hubspot.segments\] each segment must be lower case"),
    ("[hubspot.fields\n", "is not valid TOML"),
])  # fmt: skip
def test_a_bad_mapping_file_is_refused_with_the_key_named(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "m.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(fieldmap.MappingError, match=message):
        fieldmap.load(path, "hubspot")


def test_salesforce_names_must_be_api_names_and_a_missing_file_is_named(tmp_path: Path) -> None:
    with pytest.raises(fieldmap.MappingError, match="salesforce property names"):
        fieldmap.parse({"salesforce": {"fields": {"loss_reason": ["Reason__c FROM User"]}}}, "salesforce")
    assert fieldmap.parse({"salesforce": {"fields": {"loss_reason": ["Reason__c"]}}}, "salesforce").fields[
        "loss_reason"] == ("Reason__c",)
    with pytest.raises(fieldmap.MappingError, match=r"mapping file nope\.toml can.t be read"):
        fieldmap.load(tmp_path / "nope.toml", "hubspot")


# --- Sync engine ---------------------------------------------------------------------------------------------------


def db(tmp_path: Path) -> sqlite3.Connection:
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    return conn


class Script:
    """A pull whose records change between runs; it keeps the `since` each run was given."""

    def __init__(self, companies: list[dict[str, Any]], deals: list[dict[str, Any]] | None = None) -> None:
        self.companies, self.deals = companies, deals or []
        self.since: list[Mapping[str, str] | None] = []
        self.fail: BaseException | None = None

    def __call__(self, since: Mapping[str, str] | None, sink: Callable[[crm.Import], None]) -> crm.Import:
        self.since.append(since)
        if self.fail is not None:
            raise self.fail
        return pull_hs(hubspot_full(self.companies, deals=self.deals), sink=sink, flush_every=2)


def co(i: str, name: str = "Birch", modified: str = "2026-11-30T11:00:00Z") -> dict[str, Any]:
    return rec(i, name=name, domain=f"b{i}.test", industry="A", hubspot_owner_id="7", hs_lastmodifieddate=modified)


def at(hours: float) -> Callable[[], datetime]:
    return lambda: T0 + timedelta(hours=hours)


def marks(conn: sqlite3.Connection) -> dict[str, str]:
    return dict(conn.execute("SELECT object, since FROM crm_sync_state").fetchall())


def test_the_first_run_is_full_the_next_incremental_and_a_day_later_full_again(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co("1"), co("2"), co("3", modified="2026-11-30T12:30:00Z")])
    first = sync.run(conn, "hubspot", script, clock=at(0))
    assert first.mode == "full" and script.since == [None]
    assert len(warehouse.rows(conn, "accounts")) == 3
    # A record modified after the run started (12:30) doesn't move the mark past the start: the next run reads it.
    assert set(marks(conn).values()) == {"2026-11-30T12:00:00Z"}
    second = sync.run(conn, "hubspot", script, clock=at(1))
    assert second.mode == "incremental"
    assert script.since[1] == {o: "2026-11-30T11:50:00Z" for o in sync.OBJECTS}  # the mark minus 10 minutes
    # The newest read (12:30) is older than this run's start minus the overlap: the mark moves on to 12:50.
    assert marks(conn)["accounts"] == "2026-11-30T12:50:00Z"
    assert marks(conn)["contacts"] == "2026-11-30T12:50:00Z"  # nothing read: this run's start minus the overlap
    assert sync.run(conn, "hubspot", script, clock=at(25)).mode == "full"
    assert [r["status"] for r in sync.runs(conn, "hubspot")] == ["ok", "ok", "ok"]
    assert sync.runs(conn, "hubspot")[0]["loaded"] == 3


def test_a_quiet_incremental_run_searches_past_every_record_it_already_read(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co("1", modified="2026-11-30T12:30:00Z")])
    sync.run(conn, "hubspot", script, clock=at(0))
    sync.run(conn, "hubspot", script, mode="incremental", clock=at(1))  # reads the 12:30 record again
    sync.run(conn, "hubspot", script, mode="incremental", clock=at(2))
    # The third run searches from 12:40, after the record's 12:30, so with no new edits the CRM returns nothing.
    assert script.since[2] == {o: "2026-11-30T12:40:00Z" for o in sync.OBJECTS}


def test_a_record_newer_than_the_floor_still_sets_the_mark(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co("1")])
    sync.run(conn, "hubspot", script, clock=at(0))
    script.companies = [co("1", modified="2026-11-30T12:55:00Z")]
    sync.run(conn, "hubspot", script, mode="incremental", clock=at(1))
    assert marks(conn)["accounts"] == "2026-11-30T12:55:00Z"  # newer than 12:50, before the 13:00 start


def test_an_incremental_run_updates_rows_keeps_what_others_filled_and_never_moves_the_mark_back(tmp_path: Path) -> None:
    deal = rec("21", createdate="2026-11-01T00:00:00Z")
    conn, script = db(tmp_path), Script([co("1", modified="2026-11-30T11:00:00Z")], deals=[deal])
    sync.run(conn, "hubspot", script, clock=at(0))
    conn.execute("UPDATE accounts SET merged_into = account_id")  # a merge a person approved
    conn.execute("UPDATE opportunities SET first_touch_id = 'touch-1'")  # attribution from another build
    conn.commit()
    script.companies = [co("1", name="Birch Renamed", modified="2026-11-30T10:00:00Z")]
    sync.run(conn, "hubspot", script, mode="incremental", clock=at(0.1))  # 12:06: its floor 11:56 is behind the mark
    row = warehouse.rows(conn, "accounts")[0]
    assert (row["name"], row["merged_into"]) == ("Birch Renamed", "hubspot:1")  # updated; the merge kept
    assert warehouse.rows(conn, "opportunities")[0]["first_touch_id"] == "touch-1"
    assert marks(conn)["accounts"] == "2026-11-30T12:00:00Z"


def test_a_changed_mapping_or_a_missing_mark_makes_the_run_full(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co("1")])
    assert sync.run(conn, "hubspot", script, mode="incremental", clock=at(0)).mode == "full"  # no mark yet
    assert sync.run(conn, "hubspot", script, mapping_id="a", clock=at(1)).mode == "full"  # mapping "" -> "a"
    assert sync.run(conn, "hubspot", script, mapping_id="a", clock=at(2)).mode == "incremental"


def test_a_refused_full_run_requires_reconciliation(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co(str(i)) for i in range(1, 11)])
    sync.run(conn, "hubspot", script, clock=at(0))
    script.companies = [co("1")]
    with pytest.raises(sync.SyncRefused):
        sync.run(conn, "hubspot", script, clock=at(25))
    assert sync.needs_recovery(conn, "hubspot")
    script.companies = [co(str(i)) for i in range(1, 11)]
    assert sync.run(conn, "hubspot", script, mode="incremental", clock=at(26)).mode == "full"
    assert not sync.needs_recovery(conn, "hubspot")
    assert sync.choose_mode(conn, "hubspot", "auto", now=T0 + timedelta(hours=51), full_every=timedelta(hours=24)) \
        == "full"


def live(conn: sqlite3.Connection, table: str = "accounts") -> dict[str, Any]:
    key = sync.KEYS[table]
    return {r[key]: r["merged_into"] if table == "accounts" else r for r in warehouse.rows(conn, table)
            if r["deleted_in_crm_at"] is None}  # fmt: skip


def test_a_full_run_marks_what_the_crm_no_longer_has_and_a_returning_record_keeps_its_merge(tmp_path: Path) -> None:
    deal = rec("21", createdate="2026-11-01T00:00:00Z")
    conn, script = db(tmp_path), Script([co("1"), co("2"), co("3")], deals=[deal])
    sync.run(conn, "hubspot", script, clock=at(0))
    warehouse.load(conn, "accounts", [{"account_id": "salesforce:9", "domain": "", "name": "", "segment_id": None,
                                       "employees": None, "region": None, "owner_id": None, "source_ids": "{}",
                                       "merged_into": "hubspot:3", "deleted_in_crm_at": None}])  # fmt: skip
    conn.execute("UPDATE accounts SET merged_into = 'hubspot:2' WHERE account_id = 'hubspot:3'")
    conn.commit()
    script.companies, script.deals = [co("1"), co("2")], []
    result = sync.run(conn, "hubspot", script, mode="full", clock=at(1))
    assert result.deleted == {"leads": 0, "opportunities": 1, "contacts": 0, "accounts": 1}
    assert live(conn) == {"hubspot:1": None, "hubspot:2": None, "salesforce:9": "hubspot:3"}  # nothing cleared
    gone = {r["account_id"]: r["deleted_in_crm_at"] for r in warehouse.rows(conn, "accounts")}["hubspot:3"]
    assert gone == "2026-11-30T13:00:00Z" and sync.runs(conn, "hubspot")[-1]["deleted"] == 2
    script.companies = [co("1"), co("2"), co("3")]  # restored in the CRM
    assert sync.run(conn, "hubspot", script, mode="full", clock=at(2)).deleted["accounts"] == 0
    assert {r["account_id"]: r["merged_into"] for r in warehouse.rows(conn, "accounts")}["hubspot:3"] == "hubspot:2"
    assert "hubspot:3" in live(conn)


def test_the_delete_guard_compares_with_what_the_table_held_before_the_run(tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    conn, script = db(tmp_path), Script([co(str(i)) for i in range(1, 11)])
    sync.run(conn, "hubspot", script, clock=at(0))
    script.companies = [co(str(i)) for i in range(11, 21)]  # another portal of the same size
    with pytest.raises(sync.SyncRefused, match="would mark 10 of the 10 rows held before this run as deleted"):
        sync.run(conn, "hubspot", script, mode="full", clock=at(1))
    assert sync.runs(conn, "hubspot")[-1]["status"] == "failed"
    assert len(live(conn)) == 20  # what it read is kept; nothing is marked deleted
    script.companies = [co(str(i)) for i in range(1, 5)]
    sync.run(conn, "hubspot", script, mode="full", allow_large_delete=True, clock=at(2))
    assert len(live(conn)) == 4
    script.companies = []  # four rows: ordinary churn, never refused
    assert sync.run(conn, "hubspot", script, mode="full", clock=at(3)).deleted["accounts"] == 4
    monkeypatch.setattr(sync, "MAX_DELETE_ROWS", 6)  # a large table: the row cap, not the share, refuses
    script.companies = [co(str(i)) for i in range(100, 200)]
    sync.run(conn, "hubspot", script, mode="full", clock=at(4))
    script.companies = script.companies[:93]
    with pytest.raises(sync.SyncRefused, match="would mark 7 of the 100 rows"):
        sync.run(conn, "hubspot", script, mode="full", clock=at(5))


def test_a_full_run_backs_up_the_warehouse_first(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co("1")])
    sync.run(conn, "hubspot", script, clock=at(0), backup_to=tmp_path / "w.db.bak")
    script.companies = [co("1"), co("2")]
    sync.run(conn, "hubspot", script, mode="full", clock=at(1), backup_to=tmp_path / "w.db.bak")
    copy = sqlite3.connect(tmp_path / "w.db.bak")
    assert copy.execute("SELECT count(*) FROM accounts").fetchone()[0] == 1  # as it was before the second run
    copy.close()


def test_a_clock_far_from_the_crms_stops_the_run_before_any_mark_moves(tmp_path: Path) -> None:
    conn, script = db(tmp_path), Script([co("1")])
    with pytest.raises(sync.SyncRefused, match="this computer's clock is 7 minutes off the CRM's"):
        sync.run(conn, "hubspot", script, clock=at(0), server_time=lambda: T0 + timedelta(minutes=7))
    assert marks(conn) == {}
    sync.run(conn, "hubspot", script, clock=at(0), server_time=lambda: T0 - timedelta(minutes=4))
    assert len(marks(conn)) == 4


@pytest.mark.parametrize(("error", "detail"), [(crm.ImportFailed("refused", "hubspot companies page 2: HTTP 500"),
                                                "hubspot companies page 2: HTTP 500"),
                                               (KeyError("x"), "unexpected KeyError"),
                                               (KeyboardInterrupt(), "unexpected KeyboardInterrupt")])  # fmt: skip
def test_a_failed_run_is_recorded_and_leaves_the_mark_where_it_was(tmp_path: Path, error: BaseException,
                                                                   detail: str) -> None:  # fmt: skip
    conn, script = db(tmp_path), Script([co("1")])
    sync.run(conn, "hubspot", script, clock=at(0))
    before = marks(conn)
    script.fail = error
    with pytest.raises(type(error)):
        sync.run(conn, "hubspot", script, clock=at(1))
    last = sync.runs(conn, "hubspot")[-1]
    assert (last["status"], last["detail"]) == ("failed", detail)
    assert marks(conn) == before


def test_a_run_left_running_by_a_killed_process_is_closed_at_the_next_start(tmp_path: Path) -> None:
    conn = db(tmp_path)
    conn.execute("INSERT INTO crm_sync_runs (run_id, crm, mode, started_at, status) "
                 "VALUES ('old', 'hubspot', 'full', '2026-11-30T09:00:00Z', 'running')")  # fmt: skip
    conn.commit()
    sync.run(conn, "hubspot", Script([co("1")]), clock=at(0))
    first = sync.runs(conn, "hubspot")[0]
    assert (first["run_id"], first["status"], first["detail"]) == ("old", "failed", "interrupted")


def test_one_run_at_a_time(tmp_path: Path) -> None:
    path = tmp_path / "sync.lock"
    with sync.lock(path), pytest.raises(sync.Busy, match="another run is using this warehouse"), sync.lock(path):
        pass  # pragma: no cover
    with sync.lock(path):  # released on exit (and by the kernel if the process dies)
        assert path.read_text(encoding="utf-8").strip().isdigit()


def test_history_is_found_only_in_a_warehouse_a_sync_wrote(tmp_path: Path) -> None:
    assert not sync.has_history(tmp_path / "none.db", "hubspot")
    sqlite3.connect(tmp_path / "bare.db").close()
    assert not sync.has_history(tmp_path / "bare.db", "hubspot")
    conn = db(tmp_path)
    sync.run(conn, "hubspot", Script([co("1")]), clock=at(0))
    conn.close()
    assert sync.has_history(tmp_path / "w.db", "hubspot") and not sync.has_history(tmp_path / "w.db", "salesforce")


def test_upsert_updates_keeps_and_checks_names() -> None:
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY, v TEXT, m TEXT)")
    assert warehouse.upsert(conn, "t", [], key="id") == 0
    warehouse.upsert(conn, "t", [{"id": "1", "v": "a", "m": "x"}], key="id", keep=("m",))
    warehouse.upsert(conn, "t", [{"id": "1", "v": "b", "m": None}, {"id": "2", "v": "c", "m": None}], key="id",
                     keep=("m",))  # fmt: skip
    assert conn.execute("SELECT * FROM t ORDER BY id").fetchall() == [("1", "b", "x"), ("2", "c", None)]
    warehouse.upsert(conn, "t", [{"id": "1"}], key="id")  # nothing else to update: left alone
    assert conn.execute("SELECT v FROM t WHERE id = '1'").fetchone() == ("b",)
    for bad in ({"table": "t; --", "key": "id"}, {"table": "t", "key": "v"}, {"table": "t", "key": "id) --"}):
        with pytest.raises(ValueError, match="bad table, column or key"):
            warehouse.upsert(conn, bad["table"], [{"id": "3"}], key=bad["key"])


# --- The command ---------------------------------------------------------------------------------------------------


def run_cli(tmp_path: Path, fake: Fake, *args: str, env: dict[str, str] | None = None,
            at: datetime = T0) -> tuple[int, list[str]]:  # fmt: skip
    lines: list[str] = []
    code = crm_sync.main(["--crm", "hubspot", "--out", str(tmp_path), *args],
                         env={"HUBSPOT_TOKEN": TOKEN} if env is None else env, transport=fake, say=lines.append,
                         clock=lambda: at, sleep=lambda _: None)  # fmt: skip
    return code, lines


def status(tmp_path: Path) -> dict[str, Any]:
    return dict(json.loads((tmp_path / "crm" / "hubspot" / "status.json").read_text(encoding="utf-8")))


def test_the_command_syncs_scores_and_writes_a_status_file(tmp_path: Path) -> None:
    fake = hubspot_full([co("1"), co("2", name="Birch Two")])
    code, lines = run_cli(tmp_path, fake)
    out = tmp_path / "crm" / "hubspot"
    assert code == 0 and lines[0] == "crm-sync: hubspot full: 3 read calls, 0 refused"
    assert lines[1] == "  accounts: 2 loaded of 2 returned, 0 marked deleted"
    assert status(tmp_path) == {"crm": "hubspot", "status": "ok", "at": "2026-11-30T12:00:00Z",
                                "last_ok_at": "2026-11-30T12:00:00Z", "stale": False, "mode": "full",
                                "checks_met": 7, "checks": 8, "silent_properties": [], "unreadable_values": {},
                                "last_full_ok_at": "2026-11-30T12:00:00Z", "deletes_stale": False}  # fmt: skip
    card = (out / "scorecard.md").read_text(encoding="utf-8")
    assert card.startswith("CRM sync (full): ") and (out / "warehouse.db.bak").exists()
    assert TOKEN not in "\n".join(lines) + card and "Birch" not in "\n".join(lines)


def test_the_command_checks_the_crms_clock_from_its_date_header(tmp_path: Path) -> None:
    def dated(m: str, p: str, q: dict[str, str], b: Any) -> c.Response:
        return c.Response(200, {"date": "Mon, 30 Nov 2026 12:20:00 GMT"}, json.dumps({"results": []}).encode())

    code, lines = run_cli(tmp_path, Fake(dated))
    assert code == 1 and lines == ["crm-sync: FAILED: this computer's clock is 20 minutes off the CRM's; set it to "
                                   "update automatically, then run again"]  # fmt: skip
    undated = Fake(lambda m, p, q, b: c.Response(200, {"Date": "not a date"}, json.dumps({"results": []}).encode()))
    assert run_cli(tmp_path, undated)[0] == 0  # no readable Date: the check is skipped, not the run


def test_every_run_says_when_the_last_good_sync_was_and_whether_it_is_stale(tmp_path: Path) -> None:
    down = Fake(lambda m, p, q, b: reply(503, {}))
    code, lines = run_cli(tmp_path, down)
    assert code == 1 and lines == ["crm-sync: FAILED: hubspot companies page 1: HTTP 503"]
    assert status(tmp_path) == {"crm": "hubspot", "status": "failed", "at": "2026-11-30T12:00:00Z",
                                "last_ok_at": None, "stale": True,
                                "detail": "hubspot companies page 1: HTTP 503"}  # fmt: skip
    assert run_cli(tmp_path, hubspot_full([co("1")]))[0] == 0
    assert run_cli(tmp_path, down, "--max-age-hours", "1", at=T0 + timedelta(minutes=30))[0] == 1
    assert status(tmp_path)["last_ok_at"] == "2026-11-30T12:00:00Z" and status(tmp_path)["stale"] is False
    assert run_cli(tmp_path, down, "--max-age-hours", "1", at=T0 + timedelta(hours=2))[0] == 1
    assert status(tmp_path)["stale"] is True
    for unreadable in ("not json", "[]"):
        (tmp_path / "crm" / "hubspot" / "status.json").write_text(unreadable, encoding="utf-8")
        run_cli(tmp_path, down)
        assert status(tmp_path)["last_ok_at"] is None


@pytest.mark.parametrize(("args", "env", "message"), [
    ((), {}, "crm-sync: FAILED: hubspot: no token given"),
    (("--mapping", "missing.toml"), {"HUBSPOT_TOKEN": TOKEN}, "crm-sync: FAILED: mapping file missing.toml can't be read"),
])  # fmt: skip
def test_the_command_fails_with_one_fixed_line_and_a_status_file(tmp_path: Path, args: tuple[str, ...],
                                                                 env: dict[str, str], message: str) -> None:  # fmt: skip
    code, lines = run_cli(tmp_path, hubspot_full([]), *args, env=env)
    assert code == 1 and lines == [message] and status(tmp_path)["status"] == "failed"


def test_the_command_refuses_while_another_run_holds_the_lock_and_leaves_its_status_alone(tmp_path: Path) -> None:
    out = tmp_path / "crm" / "hubspot"
    out.mkdir(parents=True)
    with sync.lock(out / "sync.lock"):
        code, lines = run_cli(tmp_path, hubspot_full([co("1")]))
    assert code == 1 and lines == ["crm-sync: FAILED: another run is using this warehouse (lock sync.lock)"]
    assert not (out / "status.json").exists()


def test_the_command_names_mapped_properties_that_gave_nothing_and_blocked_deletes(tmp_path: Path) -> None:
    mapping = tmp_path / "m.toml"
    mapping.write_text('[hubspot.fields]\nindustry = ["industry", "clay_industri"]\n', encoding="utf-8")
    assert run_cli(tmp_path, hubspot_full([co("1"), co("2")]), "--mapping", str(mapping))[0] == 0
    code, lines = run_cli(tmp_path, Fake(lambda m, p, q, b: page([co("1")])), "--mapping", str(mapping),
                          "--mode", "incremental", at=T0 + timedelta(hours=49))  # fmt: skip
    assert code == 0
    assert "  mapping: industry property clay_industri gave no value in any record; check its name and the " \
           "token's access" in lines
    assert "  deletes: no good full run for two cycles, so records deleted in the CRM are still here; see the " \
           "last failed run" in lines
    assert status(tmp_path)["silent_properties"] == ["clay_industri"] and status(tmp_path)["deletes_stale"] is True


def test_the_command_names_an_unexpected_error_by_type_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> crm.Import:
        raise ZeroDivisionError("secret record value")

    monkeypatch.setattr(crm_import, "pull", boom)
    code, lines = run_cli(tmp_path, hubspot_full([]))
    assert code == 1 and lines == ["crm-sync: FAILED: unexpected ZeroDivisionError while reading hubspot"]


def test_a_fresh_import_will_not_replace_a_synced_warehouse(tmp_path: Path) -> None:
    assert run_cli(tmp_path, hubspot_full([co("1")]))[0] == 0
    said: list[str] = []
    assert crm_import.main(["--crm", "hubspot", "--out", str(tmp_path)], env={"HUBSPOT_TOKEN": TOKEN},
                           transport=hubspot_full([co("1")]), say=said.append) == 1  # fmt: skip
    assert said == ["crm-import: FAILED: warehouse.db is kept by crm-sync (its run history and approved merges); "
                    "use crm-sync --mode full, or another --out"]  # fmt: skip


def test_salesforce_mapped_names_ignore_case_and_never_repeat_a_fixed_field() -> None:
    seen: list[str] = []
    fake = sf_route({"Opportunity": [{"Id": "006A", "AccountId": "001A", "StageName": "Closed Lost",
                                      "CreatedDate": "2026-11-01T00:00:00Z", "Loss_Reason__c": "budget",
                                      "IsClosed": True, "IsWon": False}]}, seen=seen)  # fmt: skip
    m = fieldmap.parse({"salesforce": {"fields": {"loss_reason": ["loss_reason__c"], "role": ["TITLE", "accountid"]}}},
                       "salesforce")  # fmt: skip
    imp = salesforce.pull(SF, TOKEN, transport=fake, audit=g.ListAudit(), monitor=c.Monitor(), mapping=m)
    assert imp.tables["opportunities"][0]["loss_reason"] == "budget"
    assert seen[1] == ("SELECT Id, AccountId, SystemModstamp, Email, TITLE, DoNotCall, "
                       "HasOptedOutOfEmail, Phone, MobilePhone FROM Contact")
    assert m.hits["loss_reason__c"] == 1


def test_the_mapping_digest_changes_with_the_mapping() -> None:
    a = fieldmap.default("hubspot")
    assert a.digest() == fieldmap.default("hubspot").digest()
    assert a.digest() != fieldmap.parse({"hubspot": {"stages": {"x": "Y"}}}, "hubspot").digest()


def test_mapped_signal_and_verified_dates_reach_the_warehouse_and_a_cleared_date_drops_its_signal(
        tmp_path: Path) -> None:  # fmt: skip
    path = tmp_path / "crm-mapping.toml"
    path.write_text('[hubspot.fields]\nfunding_at = ["clay_funding_date"]\nhiring_at = ["clay_hiring_date"]\n'
                    'verified_at = ["clay_verified_at"]\n', encoding="utf-8")  # fmt: skip
    companies = [co("1") | {"properties": co("1")["properties"] | {"clay_funding_date": "2026-11-20",
                                                                  "clay_hiring_date": "2026-11-25T08:00:00Z"}},
                 co("2") | {"properties": co("2")["properties"] | {"clay_funding_date": "soon",
                                                                  "clay_hiring_date": "2099-01-01"}}]  # fmt: skip
    contacts = [rec("11", email="a@b1.test", associatedcompanyid="1", clay_verified_at="2026-11-01"),
                rec("12", email="k@b2.test", associatedcompanyid="2", clay_verified_at="never")]
    code, lines = run_cli(tmp_path, hubspot_full(companies, contacts), "--mapping", str(path))
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    signals = {r["signal_id"]: (r["kind"], r["strength"], r["seen_at"], r["source"])
               for r in warehouse.rows(conn, "signals")}  # fmt: skip
    assert code == 0 and signals == {
        "hubspot:1:funding": ("funding", crm.SIGNAL_STRENGTH, "2026-11-20T00:00:00Z", "hubspot:funding_at"),
        "hubspot:1:hiring": ("hiring", crm.SIGNAL_STRENGTH, "2026-11-25T08:00:00Z", "hubspot:hiring_at")}
    assert "  signals: 2 loaded, 2 skipped (not a date, or a future one)" in lines
    assert {r["contact_id"]: r["last_verified_at"] for r in warehouse.rows(conn, "contacts")} == {
        "hubspot:11": "2026-11-01T00:00:00Z", "hubspot:12": None}
    # The funding date is cleared in the CRM: the re-read account keeps only the signal it still has.
    companies[0]["properties"]["clay_funding_date"] = ""
    assert run_cli(tmp_path, hubspot_full(companies, contacts), "--mapping", str(path), "--mode", "full",
                   at=T0 + timedelta(hours=1))[0] == 0  # fmt: skip
    assert [r["signal_id"] for r in warehouse.rows(conn, "signals")] == ["hubspot:1:hiring"]
    conn.close()


@pytest.mark.parametrize("source, confirmed, kept", [
    ("https://b1.test/news", "", True), ("https://paper.test/b1", "", False), ("https://paper.test/b1", "paper.test", True),
    ("", "", True),
])  # fmt: skip
def test_a_signal_read_elsewhere_waits_for_a_person_in_hubspot_and_salesforce(
        tmp_path: Path, source: str, confirmed: str, kept: bool) -> None:  # fmt: skip
    values = {"funded": "2026-11-20", "hired": "2026-11-21", "page": source, "ok": confirmed}
    wanted = {"funding_at": ["funded"], "hiring_at": ["hired"], "signal_source": ["page"], "signal_confirmed": ["ok"]}
    path = tmp_path / "crm-mapping.toml"
    path.write_text("[hubspot.fields]\n" + "".join(f'{k} = ["{v[0]}"]\n' for k, v in wanted.items()), encoding="utf-8")
    company = co("1")
    company["properties"] |= values | {"domain": "b1.test"}
    code, lines = run_cli(tmp_path, hubspot_full([company], []), "--mapping", str(path))
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    assert code == 0 and len(warehouse.rows(conn, "signals")) == 2 * kept
    conn.close()
    assert any("2 left out until a person checks them" in x and x.endswith("First: hubspot:1") for x in lines) != kept
    for name in ("hubspot", "salesforce"):
        m = fieldmap.parse({name: {"fields": wanted}}, name)
        website = {"domain": "b1.test", "Website": "https://www.b1.test"}
        assert set(crm.unchecked(m, values | website)) == (set() if kept else set(fieldmap.SIGNALS))


def test_signal_and_verified_fields_are_empty_until_a_mapping_names_them() -> None:
    m = fieldmap.default("hubspot")
    assert m.signals({"clay_funding_date": "2026-11-20"}) == dict.fromkeys(fieldmap.SIGNALS)
    assert m.pick({"clay_verified_at": "2026-11-01"}, "verified_at") is None
    assert "clay_funding_date" not in m.properties("accounts")


BAD_VALUES = [
    rec("90", name="Broken site", domain="http://[broken", hs_lastmodifieddate="2026-11-30T11:00:00Z"),
    rec("91", name="Huge", domain="huge.test", numberofemployees="1e30", hs_lastmodifieddate="2026-11-30T11:00:00Z"),
    rec("92", name="Year one", domain="one.test", hs_lastmodifieddate="0001-01-01T00:00:00+05:00"),
]


def test_one_unreadable_value_leaves_that_field_empty_and_the_sync_goes_on(tmp_path: Path) -> None:
    code, lines = run_cli(tmp_path, hubspot_full([co(str(i)) for i in range(1, 8)] + BAD_VALUES))
    assert code == 0 and "  accounts: 10 loaded of 10 returned, 0 marked deleted" in lines
    assert "  unreadable: accounts.domain in 1 record(s), left empty; fix in the CRM: hubspot:90" in lines
    assert "  unreadable: accounts.employees in 1 record(s), left empty; fix in the CRM: hubspot:91" in lines
    assert status(tmp_path)["status"] == "ok"
    assert status(tmp_path)["unreadable_values"] == {
        "accounts.domain": {"records": 1, "first_ids": ["hubspot:90"]},
        "accounts.employees": {"records": 1, "first_ids": ["hubspot:91"]}}
    card = (tmp_path / "crm" / "hubspot" / "scorecard.md").read_text(encoding="utf-8")
    assert "- unreadable: accounts.domain in 1 record(s)" in card and "[broken" not in card
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    got = {r["account_id"]: (r["domain"], r["employees"]) for r in warehouse.rows(conn, "accounts")}
    conn.close()
    assert got["hubspot:90"] == ("", None) and got["hubspot:91"] == ("huge.test", None)
    assert got["hubspot:92"] == ("one.test", None)  # its modified time is simply not a watermark
    assert not any("[broken" in line or "1e30" in line for line in lines)


def test_a_fresh_import_names_unreadable_values_too(tmp_path: Path) -> None:
    said: list[str] = []
    assert crm_import.main(["--crm", "hubspot", "--out", str(tmp_path)], env={"HUBSPOT_TOKEN": TOKEN},
                           transport=hubspot_full([co("1"), BAD_VALUES[0]]), say=said.append) == 0  # fmt: skip
    assert "  unreadable: accounts.domain in 1 record(s), left empty; fix in the CRM: hubspot:90" in said


def test_unreadable_values_are_counted_in_full_and_named_up_to_five() -> None:
    imp = crm.Import("hubspot")
    for i in range(7):
        crm.add_account(imp, str(i), name="X", website="http://[broken", industry=None, employees="1e30",
                        region=None, owner=None)  # fmt: skip
    crm.add_contact(imp, "c1", account="0", email="a@b.example", role=None, verified="9999-12-31T23:59:59-05:00")
    crm.add_deal(imp, "d1", account="0", stage="x", amount="9" * 30, created="2026-11-01", closed="soon",
                 is_closed="true", is_won="false", loss_reason=None)  # fmt: skip
    assert imp.blanked == {"accounts.domain": 7, "accounts.employees": 7, "contacts.last_verified_at": 1,
                           "opportunities.amount": 1, "opportunities.closed_at": 1}  # fmt: skip
    assert imp.blanked_ids["accounts.domain"] == [f"hubspot:{i}" for i in range(5)]
    assert crm_import.blanked_lines(imp)[0] == ("  unreadable: accounts.domain in 7 record(s), left empty; fix in the "
                                                "CRM: first 5 of 7: hubspot:0, hubspot:1, hubspot:2, hubspot:3, hubspot:4")
    assert imp.counts["accounts:loaded"] == 7 and imp.counts["opportunities:loaded"] == 1


@pytest.mark.parametrize(("value", "want"), [
    ("http://[broken", ""), ("https://www.Acme.com/about", "acme.com"),
])  # fmt: skip
def test_a_website_that_is_not_a_host_reads_as_none(value: str, want: str) -> None:
    assert crm.domain(value) == want


@pytest.mark.parametrize("value", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"])
def test_a_time_a_zone_pushes_out_of_range_reads_as_none(value: str) -> None:
    assert crm.timestamp(value) is None


@pytest.mark.parametrize(("value", "want"), [
    ("1e30", None), (2**63, None), (-(2**63) - 1, None), (-(2**63), -(2**63)), (2**63 - 1, 2**63 - 1),
    ("12.5", 12), (0, 0),
])  # fmt: skip
def test_a_number_too_large_to_store_reads_as_none(value: Any, want: int | None) -> None:
    assert crm.whole(value) == want


def test_a_zero_is_a_value_not_a_blank() -> None:
    imp = crm.Import("hubspot")
    crm.add_account(imp, "1", name="X", website="x.test", industry=None, employees="0", region=None, owner=None)
    assert imp.blanked == {} and imp.tables["accounts"][0]["employees"] == 0


# --- fields the integration user may not see ---


def org_that_hides(hidden: set[str], code: str = "INVALID_FIELD", seen: list[str] | None = None) -> Fake:
    """An org with one of each record. It refuses a query for a field in `hidden` ("Lead.DoNotCall"), naming none."""
    rows: dict[str, dict[str, Any]] = {
            "Account": {"Id": "001A", "Name": "Birch"}, "Opportunity": {"Id": "006A", "StageName": "Open"},
            "Contact": {"Id": "003A", "AccountId": "001A", "Phone": "+1 415 555 0101"},
            "Lead": {"Id": "00QA", "Company": "Fern", "Email": "bo@fern.example", "CreatedDate": "2026-11-01T00:00:00Z",
                     "DoNotCall": False, "HasOptedOutOfEmail": False}}  # fmt: skip

    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        fields, rest = q["q"].removeprefix("SELECT ").split(" FROM ")
        obj = rest.split()[0]
        if seen is not None:
            seen.append(q["q"])
        if any(f"{obj}.{f}" in hidden for f in fields.split(", ")):
            return reply(400, [{"errorCode": code if rest.endswith("LIMIT 1") else "INVALID_FIELD"}])
        return reply(200, {"totalSize": 1, "done": True, "records": [
            {f: rows[obj].get(f) for f in fields.split(", ")}]})  # fmt: skip

    return Fake(route)


def pull_sf(fake: Fake) -> crm.Import:
    return salesforce.pull(SF, TOKEN, transport=fake, audit=g.ListAudit(), monitor=c.Monitor(), sleep=lambda _: None)


def test_only_the_fields_that_are_hidden_are_left_out_and_named() -> None:
    seen: list[str] = []
    imp = pull_sf(org_that_hides({"Contact.DoNotCall", "Contact.HasOptedOutOfEmail"}, seen=seen))
    assert imp.partly == {"contacts": ["DoNotCall", "HasOptedOutOfEmail"]} and not imp.no_calls_read
    asked = [q for q in seen if " FROM Contact" in q]
    assert asked[1] == "SELECT Id, DoNotCall FROM Contact LIMIT 1" and len(asked) == 6
    assert "Phone, MobilePhone" in asked[-1] and "DoNotCall" not in asked[-1]
    assert next(p for p in imp.tables["leads"] if not p["is_lead"])["phone_ids"] != "[]"


@pytest.mark.parametrize("field", ["DoNotCall", "HasOptedOutOfEmail"])
def test_leads_are_read_without_a_hidden_opt_out_and_count_as_having_said_no(field: str) -> None:
    def lead(imp: crm.Import) -> tuple[int, int]:
        row = next(p for p in imp.tables["leads"] if p["is_lead"])
        return row["do_not_call"], row["email_opt_out"]

    imp = pull_sf(org_that_hides({f"Lead.{field}"}))
    assert imp.unread == {} and imp.partly == {"leads": [field]} and lead(imp) == (1, 1)
    assert lead(pull_sf(org_that_hides(set()))) == (0, 0)


def test_leads_with_a_hidden_field_they_need_are_not_read() -> None:
    imp = pull_sf(org_that_hides({"Lead.Company", "Lead.DoNotCall"}))
    assert list(imp.unread) == ["leads"] and imp.partly == {} and not any(p["is_lead"] for p in imp.tables["leads"])


def test_a_failure_while_looking_for_the_hidden_field_stops_the_import() -> None:
    with pytest.raises(crm.ImportFailed, match="contacts page 1"):
        pull_sf(org_that_hides({"Contact.DoNotCall"}, code="REQUEST_LIMIT_EXCEEDED"))


def test_what_a_sync_could_not_read_stays_noted_until_a_full_one_reads_it() -> None:
    conn = warehouse.connect(":memory:")
    warehouse.migrate(conn)

    def note(*, whole: bool, calls: bool = True, unread: tuple[str, ...] = (), **partly: list[str]) -> tuple[Any, ...]:
        imp = crm.Import("salesforce", no_calls_read=calls, partly=partly, unread=dict.fromkeys(unread, "why"))
        crm.mark_read(conn, imp, T0, whole=whole)
        calls_read, gaps = conn.execute("SELECT no_calls_read, not_read FROM crm_reads").fetchone()
        return calls_read, gaps and json.loads(gaps)

    assert note(whole=False) == (1, {})  # the first run, with nothing to go by
    assert note(whole=True, calls=False, unread=("leads",), contacts=["DoNotCall"]) == (
        0, {"leads": [], "contacts": ["DoNotCall"]})  # fmt: skip
    # The user may see it all now, but only what changed was read.
    assert note(whole=False) == (0, {"leads": [], "contacts": ["DoNotCall"]})
    assert note(whole=False, leads=["DoNotCall"], contacts=["Phone"]) == (
        0, {"leads": [], "contacts": ["DoNotCall", "Phone"]})  # fmt: skip
    assert note(whole=False, unread=("contacts",)) == (0, {"leads": [], "contacts": []})
    assert note(whole=True) == (1, {})
    with conn:
        conn.execute("UPDATE crm_reads SET not_read = NULL")  # a copy from before this was kept
    assert note(whole=False, unread=("leads",)) == (1, None)
    assert note(whole=True) == (1, {})


def test_a_quick_sync_keeps_the_note_of_the_full_one(tmp_path: Path) -> None:
    def sync_it(fake: Fake, *args: str) -> dict[str, list[str]]:
        said: list[str] = []
        assert crm_sync.main(["--crm", "salesforce", "--out", str(tmp_path), *args], transport=fake, say=said.append,
                             env={"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_ACCESS_TOKEN": TOKEN}) == 0, said  # fmt: skip
        conn = warehouse.connect(tmp_path / "crm" / "salesforce" / "warehouse.db")
        try:
            return dict(json.loads(conn.execute("SELECT not_read FROM crm_reads").fetchone()[0]))
        finally:
            conn.close()

    assert sync_it(org_that_hides({"Lead.Company"})) == {"leads": []}
    assert sync_it(org_that_hides(set()), "--mode", "incremental") == {"leads": []}
    assert sync_it(org_that_hides(set()), "--mode", "full") == {}


def test_a_field_hidden_part_way_through_stops_the_import_instead_of_reading_twice() -> None:
    def route(method: str, path: str, q: dict[str, str], body: Any) -> c.Response:
        asked = q.get("q")
        if asked is None or asked.endswith("LIMIT 1"):  # from the second page on, and when asked for alone
            return reply(400, [{"errorCode": "INVALID_FIELD"}])
        found = [{"Id": "003A"}] if " FROM Contact" in asked else []
        return reply(200, {"totalSize": 2 * len(found), "done": not found, "records": found,
                           "nextRecordsUrl": "/services/data/v61.0/query/01g-1"})  # fmt: skip

    fake = Fake(route)
    with pytest.raises(crm.ImportFailed, match="contacts page 2"):
        pull_sf(fake)
    assert len([r for r in fake.sent if "+FROM+Contact" in r.url or "%20FROM%20Contact" in r.url]) == 1


def merged_by_us(out: Path, *pairs: tuple[str, str, str | None], name: str = "hubspot", obj: str = "accounts") -> None:
    """The cleanup's own record of what it merged: (merged away, kept, the record it is now)."""
    with contextlib.closing(sqlite3.connect(out / "warehouse.db")) as conn, conn:
        warehouse.migrate(conn)
        conn.executemany("INSERT INTO crm_merges (tenant, run_id, crm, object, position, keep_id, merge_id, result_id, "
                         "status, at) VALUES ('acme', '20261224T000000Z-aaaaaa', ?, ?, ?, ?, ?, ?, ?, 'x')",
                         [(name, obj, n, keep, gone, now, "merged" if now else "planned")
                          for n, (gone, keep, now) in enumerate(pairs)])  # fmt: skip


def test_a_full_sync_after_our_own_cleanup_needs_no_override(tmp_path: Path) -> None:
    """Seen live: 6 of 25 leads were our own approved merges, and the sync the cleanup asks for refused to run."""
    assert run_cli(tmp_path, hubspot_full([co(str(i)) for i in range(1, 21)]))[0] == 0
    left = hubspot_full([co(str(i)) for i in range(1, 14)] + [co("900")])
    code, lines = run_cli(tmp_path, left, "--mode", "full")
    assert code == 1 and "would mark 7 of the 20 rows" in lines[0]  # nothing says why they are gone
    # 14 to 19 became the new record 900, as did 20, which they were merged into.
    merged_by_us(tmp_path, *((str(i), "20", "900") for i in range(14, 20)))
    code, lines = run_cli(tmp_path, left, "--mode", "full")
    assert code == 0 and "  accounts: 14 loaded of 14 returned, 7 marked deleted" in lines


@pytest.mark.parametrize("now", [None, "900"])
def test_a_merge_that_was_not_made_or_whose_record_is_gone_too_still_counts(tmp_path: Path, now: str | None) -> None:
    assert run_cli(tmp_path, hubspot_full([co(str(i)) for i in range(1, 21)]))[0] == 0
    merged_by_us(tmp_path, *((str(i), "20", now) for i in range(14, 20)))
    code, lines = run_cli(tmp_path, hubspot_full([co(str(i)) for i in range(1, 14)]), "--mode", "full")
    assert code == 1 and "would mark 7 of the 20 rows" in lines[0]


def test_a_contact_we_merged_is_known_among_the_leads_too(tmp_path: Path) -> None:
    def people(*ids: int) -> Fake:
        return hubspot_full([co("1")], [rec(str(i), email=f"p{i}@birch.test", associatedcompanyid="1") for i in ids])

    assert run_cli(tmp_path, people(*range(1, 21)))[0] == 0
    merged_by_us(tmp_path, *((str(i), "1", "1") for i in range(12, 21)), obj="contacts")
    code, lines = run_cli(tmp_path, people(*range(1, 12)), "--mode", "full")
    assert code == 0, lines
    assert "  contacts: 11 loaded of 11 returned, 9 marked deleted" in lines


def test_merges_that_cant_be_read_leave_the_sync_as_strict_as_before(tmp_path: Path) -> None:
    assert run_cli(tmp_path, hubspot_full([co(str(i)) for i in range(1, 21)]))[0] == 0
    (tmp_path / "warehouse.db").write_bytes(b"not a database at all" * 100)
    code, lines = run_cli(tmp_path, hubspot_full([co(str(i)) for i in range(1, 14)]), "--mode", "full")
    assert code == 1 and "would mark 7 of the 20 rows" in lines[0]
