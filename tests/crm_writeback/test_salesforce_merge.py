"""Merging two Salesforce accounts, against a made-up org that keeps Salesforce's rules (`stress.Org`): what is saved,
what the one SOAP call holds, each pair that is refused, and each answer that isn't believed. Every record is made up."""

from __future__ import annotations

import csv
import json
import random
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import TOKEN_HERE, CallFailed, Client, Monitor, Request, Response
from gtm_stack.crm_writeback import cleanup, desk, salesforce, worklist
from gtm_stack.data import warehouse
from tests.crm_writeback.manager import confirmed
from tests.crm_writeback.stress import ENV, LATER, SF_SETTINGS, Org, _json, _xml
from tests.crm_writeback.test_cleanup import seed

SFA = salesforce.ADAPTER
A, B, C, D = (f"001{'0' * 14}{x}" for x in "ABCD")
SINCE = "2026-01-02T03:04:05.000+0000"


def link(x: str) -> str:
    return x.rjust(18, "0")


class Shop(Org):
    """An org with two companies that are one, A and B, and two more. `answer` replaces the reply to a matching call."""

    def __init__(self) -> None:
        super().__init__(random.Random(1), "calm")
        empty = {n: "" for n in self.names} | {"Flag__c": "false", "Rollup__c": "1.0", "CurrencyIsoCode": "USD"}
        self.co = {
            A: empty | {"Name": "Alder Labs", "BillingCity": "Reno", "Website": "alder.example"},
            B: empty | {"Name": "ALDER  LABS", "BillingCity": "Sparks", "Description": "US & <Co>\r\n", "Since__c": SINCE,
                        "Score__c": "5.0"},
            C: empty | {"Name": "Cobalt"}, D: empty | {"Name": "Dune"}}  # fmt: skip
        for i in (A, B):
            self.co[i]["Number__c"] = f"CUST-{i[-1]}"
        self.links = {A: {"Contacts": {link("c1")}}, B: {"Contacts": {link("c2")}, "Tasks": {link("t1"), link("t2"),
                                                                                          link("t3")}}, C: {}, D: {}}  # fmt: skip
        self.people, self.closed, self.page, self.family, self.old = {}, {}, 2, set(), {link("t1")}
        self.alone = {"PendingOrderSummaries"}
        self.answers: dict[str, Response] = {}
        self.sent: list[Request] = []
        self.also: list[dict[str, Any]] = []  # more kinds of link this org describes

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        if self.also and request.url.endswith("/Account/describe"):
            said = json.loads(super().send(request, timeout).body)
            return _json(said | {"childRelationships": said["childRelationships"] + self.also})
        for part, reply in self.answers.items():
            if part in request.url:
                return reply
        return super().send(request, timeout)


@pytest.fixture
def shop() -> Shop:
    return Shop()


@pytest.fixture
def work(shop: Shop, tmp_path: Path) -> Callable[[], AbstractContextManager[desk.Desk]]:
    """The cleanup of this org, connected with merging on, and one pair on its list with a yes."""
    db = tmp_path / "warehouse.db"
    conn = warehouse.connect(db)
    warehouse.migrate(conn)
    ig.connect(conn, "acme", "salesforce-write", {"token": "env:GTM_ACME_HS"}, settings=SF_SETTINGS)
    ok, why = ig.test(conn, "acme", "salesforce-write", transport=shop, audit=guard.ListAudit(), monitor=Monitor(),
                      env=ENV)  # fmt: skip
    assert ok, why
    ig.enable(conn, "acme", "salesforce-write")
    conn.close()
    seed(tmp_path / "out", "salesforce", {A: {"name": "Alder Labs", "domain": "alder.example"},
                                          B: {"name": "ALDER  LABS", "domain": "alder.example"}})  # fmt: skip

    def opened() -> AbstractContextManager[desk.Desk]:
        return desk.opened("acme", "salesforce", db=db, out=tmp_path / "out", env=ENV, transport=shop,
                           sleep=lambda s: None)  # fmt: skip

    with opened() as d:
        assert d.make_lists()[0] == 1
        d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})
    return opened


def client(shop: Shop, *, approve: bool = False) -> Client:
    provider = ig.provider("salesforce-write")
    base = "https://acme.my.salesforce.com"
    return Client("salesforce-write", base, provider.policy(base, {}), transport=shop, audit=guard.ListAudit(),
                  monitor=Monitor(), approve=lambda a: approve, attempts=1, sleep=lambda s: None,
                  headers={"Authorization": f"Bearer {ENV['GTM_ACME_HS']}"}, write_key=provider.write_key)  # fmt: skip


def merged(d: desk.Desk) -> cleanup.Outcome:
    plan = d.plan()
    shown = confirmed(d, plan.run_id)
    return d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# --- the whole path --------------------------------------------------------------------------------------------------


def test_a_merge_saves_both_fills_the_gaps_and_moves_everything(shop: Shop, work: Any) -> None:
    keep, gone = A, B
    with work() as d:
        plan = d.plan()
        assert not any(r.method == "POST" for r in shop.sent)  # planning only reads
        assert [(p.keep, p.merge) for p in plan.pairs] == [(keep, gone)], plan
        shown = confirmed(d, plan.run_id)
        said = " ".join(shown.warning)
        assert shown.phrase == "MERGE 1" and "Chatter" in said and "not allowed to see" in said
        assert "Salesforce deletes the other record" in said
        assert "don't read links from companies to Odd.Acc__c, TopicAssignments" in said
        assert "alder.example" in shown.merges[0]
        folder = d.run_folder(plan.run_id)
        saved = json.loads((folder / cleanup.BEFORE).read_text())["parts"]["accounts"]["records"][gone]
        assert (saved["values"]["BillingCity"], saved["values"]["Flag__c"]) == ("Sparks", "false")
        assert saved["links"] == {"Contacts": [link("c2")], "Tasks": [link("t1"), link("t2"), link("t3")]}
        after = {r["field"]: r for r in rows(folder / cleanup.AFTER_CSV) if r["what"] == "field"}
        assert (after["BillingCity"]["value_after"], after["BillingCity"]["value_replaced"]) == ("Reno", "Sparks")
        done = d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")
        assert (done.status, dict(done.merges)) == ("applied", {"merged": 1}), done
        audit = [r for r in d.audit.records if r["operation"] == "merge_companies"]
    assert [(r["rule_id"], r["outcome"]) for r in audit] == [("GG6", "allowed")]
    now = shop.co[keep]
    assert gone not in shop.co and now["BillingCity"] == "Reno"  # the kept value wins
    assert (now["Description"], now["Since__c"], now["Score__c"]) == ("US & <Co>\r\n", SINCE, "5.0")
    assert shop.links[keep]["Contacts"] == {link("c1"), link("c2")} and len(shop.links[keep]["Tasks"]) == 3
    soap = [r for r in shop.sent if "/Soap/" in r.url]
    assert len(soap) == 1 and soap[0].headers["SOAPAction"] == '""'
    assert soap[0].headers["Content-Type"] == "text/xml; charset=utf-8"


def test_a_correction_typed_in_other_capitals_does_not_stop_the_merge(shop: Shop, work: Any) -> None:
    shop.co[A]["BillingCountry"] = ""
    with work() as d:
        d.make_lists()
        fix = next(p for p in d.proposals() if p.kind != "merge" and A in str(p) and "billingcountry" in str(p))
        d.answer({fix.id: worklist.Answer("yes", "Mexico")}
                 | {p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})  # fmt: skip
        done = merged(d)
    assert (done.status, dict(done.merges), done.fixes["written"]) == ("applied", {"merged": 1}, 1), done
    assert shop.co[A]["BillingCountry"] == "Mexico"


def test_the_token_is_put_in_once_and_never_in_a_value(shop: Shop) -> None:
    shop.co[B]["Tier__c"] = TOKEN_HERE
    cl = client(shop, approve=True)
    assert SFA.merge(cl, "accounts", A, B, {"Tier__c": TOKEN_HERE}) == A
    assert shop.co[A]["Tier__c"] == TOKEN_HERE
    assert (shop.sent[-1].body or b"").count(ENV["GTM_ACME_HS"].encode()) == 1
    shop.answers["/Soap/"] = Response(200, {}, b"")
    cl.call("merge_companies", "POST", salesforce.SOAP, xml=f"{TOKEN_HERE} {TOKEN_HERE}")  # a caller that forgot
    assert shop.sent[-1].body == f"{ENV['GTM_ACME_HS']} {TOKEN_HERE}".encode()


def test_a_merge_needs_a_persons_yes(shop: Shop) -> None:
    cl = client(shop)
    with pytest.raises(guard.GuardRefused) as err:
        SFA.merge(cl, "accounts", A, B, {})
    assert err.value.result.rule_id == "GG6" and not shop.sent
    records = cl.audit.records  # type: ignore[attr-defined]
    assert [r["rule_id"] for r in records] == ["GG6"] and TOKEN_HERE not in json.dumps(records)


# --- pairs that are never merged -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("change", "why"), [
    (lambda s: s.co[B].update(Outside_Id__c="X9"), "finds the record merged away by its Outside_Id__c"),
    (lambda s: s.co[B].update(Locked__c="held"), "may not edit Locked__c"),
    (lambda s: (s.co[A].update(ParentId=C), s.co[C].update(ParentId=B)), "make a loop"),
    (lambda s: (s.co[B].update(ParentId=C), s.co[C].update(ParentId=A)), "make a loop"),
    (lambda s: s.co[B].update(ParentId=A), "parent and child"),
    (lambda s: (s.co[A].update(ParentId=C), s.co[B].update(ParentId=D)), "different parent companies"),
    (lambda s: (s.links[A].update(AccountContactRelations={link("r1")}), s.links[B].update(
        AccountContactRelations={link("r2")}), s.who.update({link("r1"): link("p"), link("r2"): link("p")})),
     "a contact is related to both"),
])  # fmt: skip
def test_a_pair_salesforce_would_break_is_blocked(shop: Shop, work: Any, change: Callable[[Shop], Any], why: str) -> None:
    change(shop)
    with work() as d:
        plan = d.plan()
    assert not plan.pairs and why in plan.blocked[0][1], plan.blocked
    assert not any("/Soap/" in r.url for r in shop.sent)


def refusal(shop: Shop, keep: dict[str, str], merge: dict[str, str]) -> str | None:
    return SFA.refuses(client(shop), "accounts")(cleanup.Snapshot(keep, {}), cleanup.Snapshot(merge, {}))


def test_people_and_portals_are_never_merged_as_companies(shop: Shop) -> None:
    assert "person account" in str(refusal(shop, {"IsPersonAccount": "true"}, {}))
    assert "person account" in str(refusal(shop, {}, {"IsPersonAccount": "true"}))
    assert "portal" in str(refusal(shop, {}, {"IsPartner": "true"}))
    assert "portal" in str(refusal(shop, {}, {"IsCustomerPortal": "true"}))
    assert refusal(shop, {"IsPartner": "true"}, {"IsPersonAccount": "false"}) is None


def test_an_encrypted_value_is_never_carried_over_as_asterisks(shop: Shop) -> None:
    shop.answers["/describe"] = _json({"fields": [{"name": "Name", "updateable": True}, {
        "name": "Tax__c", "type": "encryptedstring", "updateable": True}]})  # fmt: skip
    assert SFA.fields(client(shop), "accounts") == {"Name": True, "Tax__c": False}
    same = {"Tax__c": "****1234"}  # two values can end in the same four digits
    assert "may not edit Tax__c" in str(refusal(shop, same, same)) and refusal(shop, same, {}) is None


def test_two_under_the_same_parent_merge(shop: Shop, work: Any) -> None:
    shop.co[A]["ParentId"] = shop.co[B]["ParentId"] = C
    with work() as d:
        assert merged(d).status == "applied"
    assert shop.co[A]["ParentId"] == C


def planned(shop: Shop, work: Any, pairs: list[tuple[str, str]]) -> tuple[cleanup.Plan, cleanup.Outcome]:
    with work() as d:
        yes = [cleanup.Pair(k, m, shop.co[k]["Name"], shop.co[m]["Name"]) for k, m in pairs]
        plan = cleanup.plan(d.conn, "acme", d.adapter, yes, [], [], client=d.client, runs=d.folder / "runs")
        shown = confirmed(d, plan.run_id)
        return plan, d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")


def test_a_parent_merged_earlier_in_the_run_is_no_change_to_its_child(shop: Shop, work: Any) -> None:
    shop.co[C]["ParentId"] = B
    _, done = planned(shop, work, [(A, B), (C, D)])
    assert (done.status, dict(done.merges)) == ("applied", {"merged": 2}), done
    assert shop.co[C]["ParentId"] == A


def test_a_list_of_companies_that_names_the_one_merged_away_is_no_loss(shop: Shop, work: Any) -> None:
    shop.links[A]["Orders"] = {B, D}  # a business's own list of companies beside a company
    real = shop._soap

    def soap(keep: str, gone: str, fill: Any) -> Response:
        out = real(keep, gone, fill)
        shop.links[A]["Orders"] = {D}  # Salesforce deleted B, so no list names it any more
        return out

    shop._soap = soap  # type: ignore[method-assign]
    _, done = planned(shop, work, [(A, B)])
    assert (done.status, dict(done.merges)) == ("applied", {"merged": 1}), done


def test_two_merging_into_the_same_one_are_checked_against_each_other(shop: Shop, work: Any) -> None:
    shop.links[B]["AccountContactRelations"], shop.links[C]["AccountContactRelations"] = {link("r1")}, {link("r2")}
    shop.who = {link("r1"): link("p"), link("r2"): link("p")}
    plan, done = planned(shop, work, [(A, B), (A, C)])
    assert [p.merge for p in plan.pairs] == [B] and "related to both" in plan.blocked[0][1]
    assert done.status == "applied" and not shop.refused


# --- values that only make sense side by side ---------------------------------------------------------------------------


def told(d: desk.Desk, run_id: str, field: str) -> tuple[object, object]:
    (row,) = [x for x in d.after(run_id) if x["field"] == field]
    return row["value_after"], row["value_replaced"]


def test_no_address_is_made_of_two(shop: Shop, work: Any) -> None:
    shop.co[A] |= {"BillingCity": "Reno", "BillingCountry": ""}
    shop.co[B] |= {"BillingCity": "Paris", "BillingCountry": "France"}
    plan, done = planned(shop, work, [(A, B)])
    assert done.status == "applied" and (shop.co[A]["BillingCity"], shop.co[A]["BillingCountry"]) == ("Reno", "")
    with work() as d:
        assert told(d, plan.run_id, "BillingCountry") == ("", "France")
        assert told(d, plan.run_id, "BillingCity") == ("Reno", "Paris")
    assert plan.replaced == 4  # those two, the name's spelling and the customer number


def test_an_address_that_agrees_is_filled(shop: Shop, work: Any) -> None:
    shop.co[A] |= {"BillingCity": "reno", "BillingCountry": ""}
    shop.co[B] |= {"BillingCity": "Reno", "BillingCountry": "US"}
    assert planned(shop, work, [(A, B)])[1].status == "applied" and shop.co[A]["BillingCountry"] == "US"


def test_an_amount_never_changes_currency(shop: Shop, work: Any) -> None:
    shop.co[B]["CurrencyIsoCode"], shop.co[C]["Score__c"] = "JPY", "7.0"
    plan, done = planned(shop, work, [(A, B), (A, C)])
    assert done.merges["merged"] == 2 and shop.co[A]["Score__c"] == "7.0"  # C's, counted in the same money
    with work() as d:
        assert told(d, plan.run_id, "Score__c") == ("7.0", "5.0")


def test_a_customer_number_that_goes_is_told(shop: Shop, work: Any) -> None:
    plan, done = planned(shop, work, [(A, B)])
    with work() as d:
        assert done.status == "applied" and told(d, plan.run_id, "Number__c") == ("CUST-A", "CUST-B")


def test_what_goes_together_is_read_from_the_description(shop: Shop) -> None:
    shop.answers["/describe"] = _json({"fields": [
        {"name": "Name"}, {"name": "BillingCity"}, {"name": "BillingStreet", "compoundFieldName": "BillingAddress"},
        {"name": "BillingAddress", "type": "address"}, {"name": "Site__c", "type": "address"},
        {"name": "Site__City__s", "compoundFieldName": "Site__c"},
        {"name": "Site__Street__s", "compoundFieldName": "Site__c"},
        {"name": "AnnualRevenue", "type": "currency"}, {"name": "No__c", "autoNumber": True}]})  # fmt: skip
    assert SFA.rules(client(shop), "accounts") == {
        "together": [["BillingCity", "BillingStreet"], ["CurrencyIsoCode", "AnnualRevenue"],
                     ["Site__City__s", "Site__Street__s"]], "numbered": ["No__c"], "said_no": []}  # fmt: skip


# --- what changes between the plan and the merge ---------------------------------------------------------------------


@pytest.mark.parametrize(("change", "status", "why"), [
    (lambda s: s.co[B].update(Locked__c="held"), "skipped_changed", "may not edit Locked__c"),
    (lambda s: s.names.update(Locked__c=True), "skipped_changed", "may see or edit in the CRM changed"),
    (lambda s: s.closed.update(Orders=400), "skipped_changed", "may see or edit in the CRM changed"),
])  # fmt: skip
def test_a_change_no_person_made_still_stops_the_merge(shop: Shop, work: Any, change: Callable[[Shop], Any],
                                                       status: str, why: str) -> None:  # fmt: skip
    with work() as d:
        plan = d.plan()
        shown = confirmed(d, plan.run_id)
        change(shop)
        done = d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")
        (row,) = cleanup.merges(d.conn, "acme", plan.run_id)
    assert row["status"] == status and why in f"{row['detail']} {done.reason}", (row, done)
    assert B in shop.co and not any("/Soap/" in r.url for r in shop.sent)


def test_a_merge_someone_else_made_is_not_taken_for_ours(shop: Shop, work: Any) -> None:
    with work() as d:
        plan = d.plan()
        shown = confirmed(d, plan.run_id)
        shop.answers["/Soap/"] = Response(503, {}, b"")
        d.pace.meter = None  # so that it doesn't wait to see what became of it
        d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")
        shop.asked = [(A, B)]
        shop.by_hand(B)
        assert shop.moved == {B: C} and d.check(plan.run_id).merges["sending"] == 1  # ours may still be on its way
        assert d.check(plan.run_id, now=LATER).merges["failed"] == 1
        (row,) = cleanup.merges(d.conn, "acme", plan.run_id)
        assert "someone else merged the record into" in row["detail"] and row["result_id"] is None
        assert cleanup.now_ids(d.conn, "acme", "salesforce")("accounts", A) == A


# --- answers to a merge ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("reply", "status", "why"), [
    (_xml("<success>false</success><errors><statusCode>INSUFFICIENT_ACCESS</statusCode></errors>"), "failed",
     "INSUFFICIENT_ACCESS"),
    (_xml("<success>false</success>"), "failed", "HTTP 400"),
    (Response(500, {}, b"<soapenv:Fault/>"), "sending", "unknown"),
    (_xml(f"<id>{C}</id><success>true</success>"), "sending", "unreadable"),
    (_xml("<success>true</success>"), "sending", "unreadable"),
    (_xml("<success>true</success><success>false</success>"), "sending", "unreadable"),
    (Response(200, {}, b"<html>\xff"), "sending", "unreadable"),
])  # fmt: skip
def test_only_a_clear_answer_is_believed(shop: Shop, work: Any, reply: Response, status: str, why: str) -> None:
    with work() as d:
        plan = d.plan()
        shown = confirmed(d, plan.run_id)
        shop.answers["/Soap/"] = reply
        d.pace.meter = None  # so that it doesn't wait to see what became of it
        done = d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")
        (row,) = cleanup.merges(d.conn, "acme", plan.run_id)
        assert dict(done.merges) == {status: 1} and why in (done.reason or row["detail"]), done
        assert done.status == ("applied" if status == "failed" else "stopped")
        assert sum("/Soap/" in r.url for r in shop.sent) == 1  # never sent twice
        assert d.check(plan.run_id).merges[status] == 1  # not called failed while it may still land


def test_text_xml_cannot_hold_is_not_sent(shop: Shop) -> None:
    with pytest.raises(CallFailed, match="UNSENDABLE_TEXT_IN_Tier__c") as err:
        SFA.merge(client(shop, approve=True), "accounts", A, B, {"Tier__c": "a\x0bb"})
    assert err.value.status == 400 and not shop.sent


def test_what_salesforce_keeps_for_itself_is_counted_and_named_in_the_file(shop: Shop, work: Any) -> None:
    """On a live org the last question named 80 kinds of link, and the few that matter to a business were lost in them."""
    behind = [("FeedItem", "ParentId", None), ("AIInsightValue", "SobjectLookupValueId", None),
              ("DuplicateRecordItem", "RecordId", "DuplicateRecordItems")]  # fmt: skip
    shop.also = [{"childSObject": o, "field": f, "relationshipName": n} for o, f, n in behind]
    with work() as d:
        plan = d.plan()
        said = " ".join(confirmed(d, plan.run_id).warning)
        saved = json.loads((d.run_folder(plan.run_id) / cleanup.BEFORE).read_text())["parts"]["accounts"]["links_not_read"]
    assert "from companies to Odd.Acc__c, TopicAssignments, so the file" in said and "FeedItem" not in said
    assert "Nor do we read 3 kind(s) of record salesforce keeps for itself" in said
    assert {"FeedItem.ParentId", "AIInsightValue.SobjectLookupValueId", "DuplicateRecordItems"} < set(saved)


@pytest.mark.parametrize("name", ["CaseTeamMember.MemberId", "ProcessInstances", "Invoice__c.Contact__c", "Order.BillToContactId",
                                  "XFeedItem.ParentId", "Lead.ConvertedContactId", "ContentVersion"])
def test_a_kind_a_business_uses_is_named_in_the_last_question(name: str) -> None:
    assert not salesforce.BEHIND.fullmatch(name)


# --- answers to a read -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fields", [None, [], ["junk"], [{"name": "Phone"}], [{"name": "Name"}, {"name": "a b"}]])
def test_a_description_that_is_not_whole_stops_the_plan(shop: Shop, fields: Any) -> None:
    shop.answers["/describe"] = _json({"fields": fields})
    with pytest.raises(wb.WritebackError, match="could not be read"):
        SFA.fields(client(shop), "accounts")


def test_a_kind_with_an_odd_name_stops_the_plan(shop: Shop) -> None:
    shop.answers["/describe"] = _json({"childRelationships": [{"childSObject": "X", "relationshipName": "a) b"}]})
    with pytest.raises(wb.WritebackError, match="kinds of link"):
        SFA.kinds(client(shop), "accounts", A)


def test_kinds_name_what_cannot_be_read_and_leave_out_salesforces_own(shop: Shop) -> None:
    shop.closed = {"Orders": 400}
    c = client(shop)
    readable, unread = SFA.kinds(c, "accounts", A)
    assert unread == ["Odd.Acc__c", "Orders", "TopicAssignments"]
    assert c.monitor.alerts(0) == []  # a list this org doesn't have is an answer, not a failed call
    assert "Contacts" in readable and not {"Histories", "ChildAccounts"} & set(readable)


@pytest.mark.parametrize("status", [403, 500])
def test_a_failing_read_is_not_taken_for_a_kind_that_cannot_be_read(shop: Shop, status: int) -> None:
    shop.answers["/query?"] = Response(status, {}, b'[{"errorCode": "REQUEST_LIMIT_EXCEEDED"}]')
    c = client(shop)
    with pytest.raises(CallFailed, match=str(status)):
        SFA.kinds(c, "accounts", A)
    assert "R2 calls_failed" in c.monitor.alerts(0)


@pytest.mark.parametrize("alone", [{"PendingOrderSummaries"}, {"Tasks"}, {"Cases", "Notes"}, {"ChildAccounts", "PendingOrderSummaries", "Tasks"}])
def test_a_list_salesforce_refuses_for_two_records_is_read_for_each(shop: Shop, alone: set[str]) -> None:
    """Seen on a live org: it lists the pending orders of one account and refuses those of two, which stopped the plan."""
    for i, x in ((A, "a"), (B, "b")):
        shop.links[i] |= {k: {link(f"{x}{n}")} for n, k in enumerate(("Cases", "Notes", "PendingOrderSummaries"))}
    shop.co[C]["ParentId"] = A
    c = client(shop)
    more, _ = SFA.kinds(c, "accounts", A)
    shop.alone = set()
    whole = SFA.snapshot(c, "accounts", [A, B, C], ["Name", "ParentId"], more)
    shop.alone = alone
    assert SFA.snapshot(c, "accounts", [A, B, C], ["Name", "ParentId"], more) == whole
    assert list(whole[B].links["PendingOrderSummaries"]) == [link("b2")]
    assert list(whole[A].links[cleanup.FAMILY]) == [C]
    assert c.monitor.alerts(0) == []  # an answer of this kind is not a failed call


def test_a_list_known_to_be_refused_for_two_costs_the_others_nothing(shop: Shop) -> None:
    c = client(shop)
    more, _ = SFA.kinds(c, "accounts", A)
    shop.sent.clear()
    SFA.snapshot(c, "accounts", [A, B], ["Name"], more)
    asked = [r.url for r in shop.sent if "%28SELECT" in r.url]
    assert len(asked) == 5 and sum("PendingOrderSummaries" in u for u in asked) == 3  # together, then one by one


@pytest.mark.parametrize(("status", "calls"), [(400, 4), (403, 1), (500, 1)])
def test_a_list_refused_for_one_record_too_stops_the_plan(shop: Shop, status: int, calls: int) -> None:
    """Halved down to one list of one record, a refusal is an error: a list is never left out of the saved file."""
    shop.answers["%28SELECT"] = Response(status, {}, b'[{"errorCode": "UNSUPPORTED_QUERY"}]')
    c = client(shop)
    with pytest.raises(CallFailed, match=str(status)):
        SFA.snapshot(c, "accounts", [A, B], ["Name"], ["Cases", "Notes", "Orders", "Quotes__r"])
    assert "R2 calls_failed" in c.monitor.alerts(0)
    assert sum("%28SELECT" in r.url for r in shop.sent) == calls


def query(rows: Any, done: bool = True) -> Response:
    return _json({"done": done, "records": rows})


@pytest.mark.parametrize(("reply", "why"), [
    (query([]), "came or went"),
    (query([{"Id": A}]), "in full"),
    (query([{"Id": A, "Contacts": {"records": "x", "done": True}}]), "in full"),
    (query([{"Id": A, "Contacts": {"records": ["x"], "done": True}}]), "in full"),
    (query([{"Id": A, "Contacts": {"records": [{"Id": "short"}], "done": True}}]), "in full"),
    (query([{"Id": A, "Contacts": {"records": [], "done": False, "nextRecordsUrl": "/elsewhere"}}]), "in full"),
])  # fmt: skip
def test_a_short_or_garbled_list_of_links_is_refused(shop: Shop, reply: Response, why: str) -> None:
    shop.answers["/query?"] = reply
    with pytest.raises(wb.WritebackError, match=why):
        SFA._linked(client(shop), "accounts", [A], ["Contacts"])


def test_a_list_that_never_ends_is_refused(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(salesforce, "MAX_LINK_PAGES", 3)
    page = {"records": [], "done": False, "nextRecordsUrl": f"{salesforce.DATA}/query/01g-1"}
    shop.answers["/query"] = _json(page)
    with pytest.raises(wb.WritebackError, match="in full"):
        SFA._all(client(shop), page, "could not be read in full")


def test_an_empty_list_is_no_link(shop: Shop) -> None:
    shop.answers["/query?"] = query([{"Id": A, "Contacts": {"records": [], "done": True}}])
    assert SFA._linked(client(shop), "accounts", [A], ["Contacts"]) == {A: {}}


def test_an_account_that_goes_between_two_reads_is_refused(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(salesforce, "NAMES_PER_QUERY", 1)
    names = ["BillingCity", "Name"]
    assert SFA.snapshot(client(shop), "accounts", [A], names)[A].values == {"BillingCity": "Reno", "Name": "Alder Labs"}
    reads = iter([{A: {"Name": "x"}}, {}])
    monkeypatch.setattr(SFA, "read", lambda *a: next(reads))
    with pytest.raises(wb.WritebackError, match="came or went"):
        SFA.snapshot(client(shop), "accounts", [A], names)


def deleted(rid: str, gone: Any, into: str | None) -> dict[str, Any]:
    return {"Id": rid, "IsDeleted": gone, "MasterRecordId": into}


def test_where_an_account_is_now(shop: Shop) -> None:
    cl = client(shop)
    shop.moved = {B: A}
    assert (SFA.now_at(cl, "accounts", A), SFA.now_at(cl, "accounts", B), SFA.now_at(cl, "accounts", link("zz"))) == (A, A, None)
    shop.answers["/queryAll"] = query([deleted(A, True, None)])
    assert SFA.now_at(cl, "accounts", A) is None


@pytest.mark.parametrize("reply", [
    query([], done=False), query(None), query([deleted(B, False, None)]), query([deleted(A, "no", None)]),
    query([deleted(A, True, "short")]), query([deleted(A, True, A)]),
    query([deleted(A, False, None), deleted(A, False, None)]),
])  # fmt: skip
def test_an_unclear_answer_is_not_a_gone(shop: Shop, reply: Response) -> None:
    shop.answers["/queryAll"] = reply
    with pytest.raises(wb.WritebackError, match="still there could not be read"):
        SFA.now_at(client(shop), "accounts", A)


def test_the_connection_test_reads_what_a_merge_needs(shop: Shop, tmp_path: Path) -> None:
    conn: sqlite3.Connection = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    ig.connect(conn, "acme", "salesforce-write", {"token": "env:GTM_ACME_HS"}, settings=SF_SETTINGS)

    def tried() -> tuple[bool, str]:
        return ig.test(conn, "acme", "salesforce-write", transport=shop, audit=guard.ListAudit(), monitor=Monitor(),
                       env=ENV)  # fmt: skip

    assert tried()[0]
    shop.answers["ChildAccounts"] = query([])
    ok, why = tried()
    assert not ok and "came or went" in why
    conn.close()


APP = {"client_id": "env:GTM_ACME_ID", "client_secret": "env:GTM_ACME_PASS"}
APP_ENV = {"GTM_ACME_ID": "app-id", "GTM_ACME_PASS": "app-pass"}


def app_tried(shop: Shop, db: Path, **settings: str) -> tuple[bool, str]:
    conn = warehouse.connect(db)
    warehouse.migrate(conn)
    try:
        ig.connect(conn, "acme", "salesforce-write", APP, settings=SF_SETTINGS | settings)
        return ig.test(conn, "acme", "salesforce-write", transport=shop, audit=guard.ListAudit(), monitor=Monitor(),
                       env=APP_ENV, sleep=lambda s: None)  # fmt: skip
    finally:
        conn.close()


@pytest.mark.parametrize("url", ["https://acme.my.salesforce.com", " https://acme.my.salesforce.com/ "])
def test_it_signs_in_with_the_same_app_as_the_import(shop: Shop, tmp_path: Path, url: str) -> None:
    """An access token lasts hours and a cleanup comes once a month."""
    shop.answers["/services/oauth2/token"] = _json({"access_token": ENV["GTM_ACME_HS"]})
    assert app_tried(shop, tmp_path / "w.db", instance_url=url)[0]
    asked, *rest = shop.sent
    assert asked.url == "https://acme.my.salesforce.com/services/oauth2/token" and asked.method == "POST"
    assert parse_qs((asked.body or b"").decode()) == {
        "grant_type": ["client_credentials"], "client_id": ["app-id"], "client_secret": ["app-pass"]}  # fmt: skip
    assert rest and all(r.headers["Authorization"] == f"Bearer {ENV['GTM_ACME_HS']}" for r in rest)
    kept = (tmp_path / "w.db").read_bytes()
    assert b"app-pass" not in kept and ENV["GTM_ACME_HS"].encode() not in kept


@pytest.mark.parametrize(("reply", "why"), [
    (Response(400, {}, b'{"error": "invalid_client"}'), "HTTP 400 (the client id or secret was refused, or the client-cred"),
    (_json({}), "gave no access token"),
])  # fmt: skip
def test_a_refused_sign_in_says_why_and_reads_nothing(shop: Shop, tmp_path: Path, reply: Response, why: str) -> None:
    shop.answers["/services/oauth2/token"] = reply
    ok, said = app_tried(shop, tmp_path / "w.db")
    assert not ok and why in said and "app-pass" not in said and "refresh" not in said
    assert {urlsplit(r.url).path for r in shop.sent} == {"/services/oauth2/token"}


@pytest.mark.parametrize("refs", [{"client_id": "env:GTM_ACME_ID"}, APP | {"token": "env:GTM_ACME_HS"}, {}])
def test_half_an_app_or_both_ways_at_once_is_refused(tmp_path: Path, refs: dict[str, str]) -> None:
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    with pytest.raises(ig.IntegrationError, match="needs secrets token or client_id, client_secret"):
        ig.connect(conn, "acme", "salesforce-write", refs, settings=SF_SETTINGS)
    conn.close()


@pytest.mark.parametrize("two", [{"body": {}, "form": {}}, {"form": {}, "xml": ""}, {"body": {}, "xml": ""}])
def test_a_call_has_one_kind_of_body(shop: Shop, two: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="not two of them"):
        client(shop).call("merge_companies", "POST", salesforce.SOAP, **two)
    assert not shop.sent


def test_a_record_is_followed_whichever_plan_was_carried_out_first() -> None:
    """B went into A under the plan made first; C had gone into B before that, under a plan made after it."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE crm_merges (tenant, crm, run_id, position, object, keep_id, merge_id, result_id)")
    conn.executemany("INSERT INTO crm_merges VALUES ('acme', 'salesforce', ?, 0, 'accounts', ?, ?, ?)",
                     [("1", "A", "B", "A"), ("2", "B", "C", "B")])  # fmt: skip
    now_id = cleanup.now_ids(conn, "acme", "salesforce")
    assert [now_id("accounts", i) for i in "ABC"] == ["A", "A", "A"]
    conn.close()


def test_a_long_run_waits_by_a_small_read_and_goes_on(shop: Shop, work: Any) -> None:
    """The org is down to its last calls when the merge is due. The read that looks again shows that there is room."""
    left, real, asked = [5], shop.send, list[str]()

    def send(request: Request, timeout: float) -> Response:
        if "Organization" in request.url:
            asked.append(request.method)
            left[0] = 90
            return query([{"Id": "00D000000000001"}])
        reply = real(request, timeout)
        return Response(reply.status, {"Sforce-Limit-Info": f"api-usage={100 - left[0]}/100"}, reply.body)

    with work() as d:
        plan = d.plan()
        shown = confirmed(d, plan.run_id)
        shop.send = send  # type: ignore[method-assign]
        done = d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")
    assert done.status == "applied" and done.merges["merged"] == 1 and asked == ["GET"]


def test_each_record_has_its_own_page() -> None:
    assert salesforce.ADAPTER.page("acme.my.salesforce.com", "leads", "00Q1") == "https://acme.my.salesforce.com/00Q1"
