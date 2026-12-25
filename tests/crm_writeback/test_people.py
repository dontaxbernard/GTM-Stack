"""Finding and merging contacts, leads and deals that are one, against two made-up CRMs (`people_world`): what the
list says of each pair, what is saved, each pair that is refused, and that nobody's "leave me alone" is lost."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any, Generic, TypeVar

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_cleanup as cli
from gtm_stack.core.client import CallFailed, Client, Monitor, Response
from gtm_stack.crm_writeback import cleanup, desk, hubspot, salesforce, twins, worklist
from gtm_stack.data import warehouse
from tests.crm_writeback import people_stress
from tests.crm_writeback.manager import confirmed
from tests.crm_writeback.people_world import Force, Hub, World, closed, named, sf
from tests.crm_writeback.stress import ENV, LATER, _json

ONE, TWO, THREE = (sf("contacts", i) for i in (1, 2, 3))
FIRM, OTHER = sf("accounts", 1), sf("accounts", 2)
LEAD, LEAD2 = sf("leads", 1), sf("leads", 2)
W = TypeVar("W", bound=World)


class Office(Generic[W]):
    """One business's machine and the CRM it is connected to."""

    def __init__(self, world: W, tmp: Path) -> None:
        self.w, self.out, self.db = world, tmp / "out", tmp / "warehouse.db"
        self.on()

    def on(self, **settings: str) -> None:
        conn = warehouse.connect(self.db)
        warehouse.migrate(conn)
        ig.connect(conn, "acme", f"{self.w.crm}-write", {"token": "env:GTM_ACME_HS"},
                   settings={**people_stress.SETTINGS[self.w.crm], **settings})  # fmt: skip
        ok, why = ig.test(conn, "acme", f"{self.w.crm}-write", transport=self.w, audit=guard.ListAudit(),
                          monitor=Monitor(), env=ENV)  # fmt: skip
        assert ok, why
        ig.enable(conn, "acme", f"{self.w.crm}-write")
        conn.close()

    def sync(self) -> None:
        """The synced copy, as the last `make crm-sync` left it."""
        path = self.out / "crm" / self.w.crm / "warehouse.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        conn = warehouse.connect(path)
        warehouse.migrate(conn)
        rows = people_stress.sync(self.w)
        day = "2026-01-01T00:00:00Z"
        warehouse.load(conn, "accounts", rows["accounts"])
        warehouse.load(conn, "contacts", rows["contacts"])
        warehouse.load(conn, "opportunities", [
            {k: v for k, v in r.items() if k != "is_current"} | {"created_at": day} for r in rows["opportunities"]])
        warehouse.load(conn, "leads", [
            r | {"account_id": r["account_id"] or "", "is_lead": 0, "created_at": day, "phone_ids": "[]",
                 "page_ids": "[]", "do_not_call": 0, "email_opt_out": 0, "moved_on": 0} for r in rows["leads"]])  # fmt: skip
        conn.close()

    def open(self) -> AbstractContextManager[desk.Desk]:
        return desk.opened("acme", self.w.crm, db=self.db, out=self.out, env=ENV, transport=self.w,
                           sleep=lambda s: None)  # fmt: skip

    def listed(self) -> dict[tuple[str, str, str], worklist.Proposal]:
        self.sync()
        with self.open() as d:
            d.make_lists()
            return {(p.record, p.record_id.split(":")[1], p.merge_record_id.split(":")[1]): p
                    for p in d.proposals() if p.kind == "merge"}  # fmt: skip

    def plan(self) -> cleanup.Plan:
        """List, say yes to every pair, plan."""
        found = self.listed()
        with self.open() as d:
            d.answer({p.id: worklist.Answer("yes") for p in found.values()})
            return d.plan()

    def apply(self, plan: cleanup.Plan) -> cleanup.Outcome:
        with self.open() as d:
            shown = confirmed(d, plan.run_id)
            return d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")

    def folder(self, plan: cleanup.Plan) -> Path:
        return self.out / "cleanup" / "acme" / self.w.crm / "runs" / plan.run_id

    def client(self) -> Client:
        provider = ig.provider(f"{self.w.crm}-write")
        base = "https://acme.my.salesforce.com" if self.w.crm == "salesforce" else "https://api.hubapi.com"
        return Client(f"{self.w.crm}-write", base, provider.policy(base, {}), transport=self.w, audit=guard.ListAudit(),
                      monitor=Monitor(), attempts=1, sleep=lambda s: None)  # fmt: skip


def person(first: str = "Ana", last: str = "Ruiz", mail: str = "ana@a.example", at: str = "1", **more: str) -> dict[str, str]:
    return {"firstname": first, "lastname": last, "email": mail, "associatedcompanyid": at, **more}


def deal(name: str = "Renewal", stage: str = "demo", amount: str = "100", **more: str) -> dict[str, str]:
    out = {"dealname": name, "dealstage": stage, "amount": amount, "closedate": "2026-01-02T00:00:00Z", **more}
    closed(out)
    return out


def human(first: str = "Ana", mail: str = "ana@a.example", at: str = FIRM, **more: str) -> dict[str, str]:
    out = {"FirstName": first, "LastName": "Ruiz", "Email": mail, "HasOptedOutOfEmail": "false", "DoNotCall": "false",
           "AccountId": at, **more}  # fmt: skip
    return out | {"Name": named(out)}


@pytest.fixture
def hs(tmp_path: Path) -> Iterator[Office[Hub]]:
    """A HubSpot with one person twice and one deal twice, all numbered 1 and 2 like their companies."""
    w = Hub()
    w.recs["accounts"] = {"1": {"name": "Alder Labs", "domain": "a.example"}, "2": {"name": "Birch", "domain": "b.example"}}
    w.recs["contacts"] = {"1": person(jobtitle="COO"), "2": person("ANA", mail="Ana@a.example", phone="212-555-0101", company="Alder")}
    w.recs["opportunities"] = {"1": deal(), "2": deal("renewal", description="second one")}
    for i in ("1", "2"):
        w.tie(("contacts", i), ("accounts", "1"), "Primary")
        w.tie(("opportunities", i), ("accounts", "1"))
        w.tie(("contacts", i), ("notes", f"80{i}"))
        w.tie(("opportunities", i), ("contacts", i), "Decision maker")
    yield Office(w, tmp_path)


@pytest.fixture
def org(tmp_path: Path) -> Iterator[Office[Force]]:
    """A Salesforce org with one contact twice and one lead twice, in the same campaign."""
    w = Force()
    w.recs["accounts"] = {FIRM: {"Name": "Alder Labs"}, OTHER: {"Name": "Birch"}}
    w.recs["contacts"] = {ONE: human(Title="COO", AccountId=""), TWO: human("ANA", Phone="212-555-0101", Number__c="C-2")}
    w.recs["leads"] = {LEAD: human("Bo", "bo@b.example", Company="Birch", IsConverted="false"),
                       LEAD2: human("Bo", "bo@b.example", Company="Birch, Inc.", IsConverted="false")}  # fmt: skip
    for i in (LEAD, LEAD2):
        del w.recs["leads"][i]["AccountId"]
    for obj, i, how in (("contacts", ONE, "Sent"), ("contacts", TWO, "Responded"), ("leads", LEAD2, "Sent")):
        w.row("CampaignMembers", (obj, i), sf("", 900), how)
        w.row("Tasks", (obj, i))
    yield Office(w, tmp_path)


def rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


# --- the whole path ---------------------------------------------------------------------------------------------------


def test_hubspot_contacts_and_deals_are_found_saved_and_merged(hs: Office[Hub]) -> None:
    found = hs.listed()
    assert {k: p.suggestion for k, p in found.items()} == {("contact", "2", "1"): "merge", ("deal", "1", "2"): "merge"}
    about = found["contact", "2", "1"].details
    assert about["keep_about"] == "ana@a.example; 212-555-0101; at Alder Labs"
    assert found["deal", "1", "2"].details["merge_about"] == "at Alder Labs; 100; open; stage demo; closes 2026-01-02"
    plan = hs.plan()
    assert hs.w.writes == 0 and [(p.object, p.keep, p.merge) for p in plan.pairs] == [
        ("contacts", "2", "1"), ("opportunities", "1", "2")]  # fmt: skip
    data = json.loads((hs.folder(plan) / "before.json").read_text())["parts"]
    assert data["contacts"]["records"]["1"]["values"] == hs.w.recs["contacts"]["1"]
    assert data["contacts"]["records"]["1"]["links"] == {
        "companies": ["1"], "companies labelled Primary": ["1"], "deals": ["1"], "deals labelled Decision maker": ["1"],
        "notes": ["801"]}  # fmt: skip
    with hs.open() as d:
        shown = confirmed(d, plan.run_id)
    said = " ".join(shown.warning)
    assert shown.phrase == "MERGE 2" and shown.pairs == {"contacts": 1, "opportunities": 1}
    assert "1 pair(s) of contacts and 1 pair(s) of deals become one record each" in said
    assert "Both email addresses stay on the person" in said and "no longer added up in your reports" in said
    assert "reports on time in a stage start over" in said and "main company may show its new id" in said
    assert shown.merges[1] == (
        "merge deal 'renewal' (at Alder Labs, amount 100, stage demo, closes 2026-01-02, id 2, 1 companies, 1 contacts) "
        "into 'Renewal' (at Alder Labs, amount 100, stage demo, closes 2026-01-02, id 1, 1 companies, 1 contacts). "
        "1 value(s) are left out: dealname 'renewal' (stays 'Renewal').")
    assert hs.apply(plan).status == "applied"
    (rid,), (did,) = hs.w.recs["contacts"], hs.w.recs["opportunities"]
    assert (hs.w.recs["contacts"][rid]["jobtitle"], hs.w.recs["contacts"][rid]["phone"]) == ("COO", "212-555-0101")
    assert hs.w.links("contacts", rid) == {"companies": {"1"}, "deals": {did}, "notes": {"801", "802"}}
    out = rows(hs.folder(plan) / "after.csv")
    assert {r["record"] for r in out} == {"contact", "deal"}
    with hs.open() as d:
        d.save_result(plan.run_id)
    assert [(r["record"], r["name"], r["outcome"]) for r in rows(hs.folder(plan) / "result.csv")] == [
        ("contact", "Ana Ruiz into ANA Ruiz", "merged"), ("deal", "renewal into Renewal", "merged")]  # fmt: skip


def test_salesforce_contacts_and_leads_are_found_saved_and_merged(org: Office[Force]) -> None:
    assert set(org.listed()) == {("contact", TWO, ONE), ("lead", LEAD, LEAD2)}
    plan = org.plan()
    data = json.loads((org.folder(plan) / "before.json").read_text())["parts"]
    assert data["contacts"]["records"][ONE]["links"]["CampaignMembers"] == [sf("", 900)]
    assert data["contacts"]["records"][ONE]["links"]["CampaignMembers labelled Sent"] == [sf("", 900)]
    assert data["contacts"]["links_not_read"] == ["TopicAssignments"]
    with org.open() as d:
        shown = confirmed(d, plan.run_id)
    said = " ".join(shown.warning)
    assert "1 pair(s) of contacts and 1 pair(s) of leads become" in said and "in one campaign" in said
    assert org.apply(plan).status == "applied"
    assert set(org.w.recs["contacts"]) == {TWO} and org.w.recs["contacts"][TWO]["Title"] == "COO"
    assert len(org.w.links("contacts", TWO)["Tasks"]) == 2 and set(org.w.recs["leads"]) == {LEAD}
    kinds = [x.body.decode().split("<o:type>")[1].split("<")[0] for x in org.w.sent if x.body and b"masterRecord" in x.body]
    assert kinds == ["Contact", "Lead"]


@pytest.mark.parametrize("opened", [False, True])
def test_a_lead_nobody_has_opened_is_merged_and_the_run_goes_on(org: Office[Force], opened: bool) -> None:
    """Seen live: Salesforce marks the merged lead as read. That is not a lost value, and nor is an owner opening one
    after the plan was made a change to it."""
    more = {f"9{i}": human("Cy", "cy@c.example", Company="Birch", IsConverted="false") for i in (1, 2)}
    org.w.recs["leads"] |= {sf("leads", int(i)): v for i, v in more.items()}
    for v in org.w.recs["leads"].values():
        v.pop("AccountId", None)
        v["IsUnreadByOwner"] = "true"
    plan = org.plan()
    if opened:
        org.w.recs["leads"][LEAD]["IsUnreadByOwner"] = "false"
    done = org.apply(plan)
    assert (done.status, done.merges["merged"], len(org.w.recs["leads"])) == ("applied", 3, 2), done.reason
    told = [r for r in rows(org.folder(plan) / "after.csv") if r["field"] == "IsUnreadByOwner"]
    assert told and all("sets this field itself" in str(r) for r in told)


def test_a_field_salesforce_does_not_set_still_stops_the_run(org: Office[Force], monkeypatch: pytest.MonkeyPatch) -> None:
    join = org.w.join

    def loses(obj: str, keep: str, gone: str, fill: Any) -> str:
        new = join(obj, keep, gone, fill)
        org.w.recs[obj][new]["Company" if obj == "leads" else "Title"] = "something else"
        return new

    monkeypatch.setattr(org.w, "join", loses)
    done = org.apply(org.plan())
    assert done.status == "stopped" and "1 field(s) and 0 link(s) are not as expected" in done.reason


@pytest.mark.parametrize("obj", ["accounts", "contacts", "opportunities"])
def test_every_kind_of_hubspot_merge_says_the_id_may_be_new(obj: str) -> None:
    hub = cleanup.MERGERS["hubspot"]
    assert hub.decides[obj]["hs_object_id"] == hubspot.NEW_ID and hubspot.ID_TOLD in hub.also_lost[obj]


def test_two_companies_merge_first_and_then_the_people_at_them(org: Office[Force]) -> None:
    org.w.recs["accounts"] = {FIRM: {"Name": "Alder Labs", "Website": "a.example"},
                              OTHER: {"Name": "ALDER LABS", "Website": "a.example"}}  # fmt: skip
    org.w.recs["contacts"][ONE]["AccountId"], org.w.recs["contacts"][TWO]["AccountId"] = FIRM, OTHER
    org.w.row("AccountContactRelations", ("contacts", ONE), FIRM, "Buyer")
    org.w.row("AccountContactRelations", ("contacts", TWO), OTHER)
    plan = org.plan()
    assert [p.object for p in plan.pairs] == ["accounts", "contacts", "leads"], plan.blocked
    done = org.apply(plan)
    assert (done.status, done.merges["merged"]) == ("applied", 3)
    (contact,) = org.w.recs["contacts"].values()
    assert set(org.w.recs["accounts"]) == {contact["AccountId"]}


def test_a_company_with_a_new_id_does_not_stop_its_contacts(hs: Office[Hub]) -> None:
    hs.w.recs["accounts"]["2"] |= {"name": "ALDER LABS", "domain": "a.example"}
    for i in ("3", "4"):
        hs.w.recs["contacts"][i] = person("Zoë", "Oh", "zoe@a.example", "2" if i == "3" else "1")
        hs.w.tie(("contacts", i), ("accounts", "2" if i == "3" else "1"), "Primary")
    plan = hs.plan()
    done = hs.apply(plan)
    assert (done.status, done.merges["merged"]) == ("applied", 4)


# --- which pairs are one ----------------------------------------------------------------------------------------------


def one(i: str, name: str = "Ana Ruiz", mail: str = "", company: str = "1", phone: str = "", **more: Any) -> twins.One:
    return twins.One(i, name, company, emails=frozenset(mail.split()), phones=frozenset(phone.split()), **more)


@pytest.mark.parametrize(("a", "b", "safe", "why"), [
    (one("1", mail="a@x"), one("2", "ana  RUÍZ", "a@x"), True, "same name and same email address"),
    (one("1", mail="a@x"), one("2", "Bo Oh", "a@x"), False, "names differ"),
    (one("1", mail="a@x"), one("2", mail="a@x", company="2"), False, "at two companies"),
    (one("1", mail="a@x", phone="5"), one("2", mail="b@x", phone="5", company="2"), False, "same name and phone"),
    (one("1", mail="a@x"), one("2"), False, "same name at one company"),
    (one("1", mail="a@x"), one("2", company="2"), None, ""),  # a name alone says nothing
    (one("1", "Ana"), one("2", "Ana"), None, ""),  # nor does a first name at one company
    (one("1", "", phone="5"), one("2", "", phone="5"), None, ""),
    (one("1", company=""), one("2", company=""), None, ""),  # two people at no company are not at one
    (one("1", mail="a@x", stage="Open"), one("2", mail="a@x", stage="open"), True, "same name and same email address"),
    (one("1", mail="a@x", stage="Open"), one("2", mail="a@x", stage="Unqualified"), False, "'Open' and the other's 'Unqualified'"),
])  # fmt: skip
def test_what_makes_two_people_one(a: twins.One, b: twins.One, safe: bool | None, why: str) -> None:
    found, _ = twins.people([b, a])
    assert [(t.keep.id, t.merge.id, t.safe) for t in found] == ([] if safe is None else [("1", "2", safe)])
    assert all(why in t.why for t in found)


def test_an_address_many_people_share_still_finds_one_person_twice() -> None:
    some = [one(str(n), f"Person {x}", "info@x", str(n)) for n, x in enumerate("ABCDA")]
    assert [(t.keep.id, t.merge.id) for t in twins.people(some)[0]] == [("0", "4")]


def test_a_no_to_a_weak_match_hides_no_clear_one() -> None:
    a, b, c = one("1", mail="a@x"), one("2", mail="b@x"), one("3", mail="b@x")
    assert [(t.keep.id, t.merge.id) for t in twins.people([a, b, c])[0]] == [("2", "3")]
    asked, no = twins.people([a, b, c], lambda t: "no" if t.safe else None)
    assert [(t.keep.id, t.merge.id) for t in asked] == [("1", "2"), ("1", "3")] and [t.merge.id for t, _ in no] == ["3"]


def test_many_alike_are_compared_with_the_best_ones() -> None:
    some = [one(str(n), mail="a@x") for n in range(twins.MANY + 5)]
    asked, _ = twins.people(some)
    assert len(asked) == twins.MANY + 4 and {t.keep.id for t in asked} == {"0"}


def test_companies_on_the_list_are_two_until_they_are_merged() -> None:
    a, b = one("1", mail="a@x", own="1"), one("2", mail="a@x", own="2")
    [t] = twins.people([a, b])[0]
    assert not t.safe and t.why == f"same name and same email address; {twins.TWO_YET}"


def test_an_address_many_people_share_says_nothing() -> None:
    some = [one(str(n), f"Person {x}", "info@x", str(n)) for n, x in enumerate("ABCD")]
    assert twins.people(some) == ([], []) and len(twins.people(some[:3])[0]) == 2


T = ("100", "USD", "2026-01-02")


@pytest.mark.parametrize(("a", "b", "safe", "why"), [
    (one("1", state="open", terms=T), one("2", "ana ruiz", state="open", terms=T), True, "same name, company, amount"),
    (one("1", state="open", terms=T, stage="demo"), one("2", state="open", terms=T, stage="won"), False, "or the stage differs"),
    (one("1", state="open"), one("2", state="open"), False, "no amount or no close date"),
    (one("1", state="open", terms=("1", "", "")), one("2", state="open", terms=("1", "", "")), False, "no close date"),
    (one("1", state="open", terms=T), one("2", state="lost", terms=T), False, "may be two deals"),
    (one("1", state="open", terms=T), one("2", state="lost", terms=("1", "", "2026-04-02")), False, "may be two deals"),
    (one("1", state="open", terms=T), one("2", state="won", terms=("100", "USD", "2025-01-02")), None, ""),  # last year's
    (one("1", state="open", terms=T), one("2", state="won", terms=("100", "USD", "soon")), False, "may be two deals"),
    (one("1", state="won", terms=T), one("2", state="lost", terms=T), None, ""),
    (one("1", state="won", terms=T), one("2", state="won", terms=T), False, "counts the money once"),
    (one("1", state="won", terms=T), one("2", state="won", terms=("90", "USD", "2025-01-02")), None, ""),
    (one("1", company="", state="open", terms=T), one("2", company="", state="open", terms=T), False, "neither is linked"),
    (one("1", company="", state="open", terms=T), one("2", company="", state="open"), None, ""),
    (one("1", ""), one("2", ""), None, ""), (one("1"), one("2", company="2"), None, ""),
])  # fmt: skip
def test_what_makes_two_deals_one(a: twins.One, b: twins.One, safe: bool | None, why: str) -> None:
    found, _ = twins.deals([b, a])
    assert [(t.keep.id, t.merge.id, t.safe) for t in found] == ([] if safe is None else [("1", "2", safe)])
    assert all(why in t.why for t in found)


def test_the_one_to_keep_is_the_one_that_must_not_go(hs: Office[Hub]) -> None:
    """First someone who asked to be left alone, then one another system knows, then the one with the most deals."""
    c = hs.w.recs["contacts"]
    assert ("contact", "2", "1") in hs.listed()  # it holds more
    c["1"]["num_associated_deals"] = "3"
    assert ("contact", "1", "2") in hs.listed()
    c["2"]["salesforcecontactid"] = "003X"
    assert ("contact", "2", "1") in hs.listed()
    c["1"]["hs_email_optout"] = "true"
    assert ("contact", "1", "2") in hs.listed()
    c["1"]["hs_email_optout"], c["2"]["salesforcecontactid"], c["1"]["jobtitle"] = "", "", "please never call"
    c["2"]["num_associated_deals"] = "9"
    assert ("contact", "1", "2") in hs.listed()
    for field, value in (("do_not_contact", "2026-05-01"), ("marketing_consent", "No")):  # fields of the business's own
        c["1"].pop("jobtitle", None)
        c["1"][field] = value
        assert ("contact", "1", "2") in hs.listed(), field
        del c["1"][field]


def test_deals_and_contacts_are_only_looked_for_once_merging_is_on(hs: Office[Hub]) -> None:
    hs.on(max_merges="0")
    hs.w.sent.clear()
    assert hs.listed() == {} and not any(b"hs_additional_emails" in (r.body or b"") for r in hs.w.sent)
    hs.on(merge_records="opportunities")
    assert set(hs.listed()) == {("deal", "1", "2")}


def test_a_list_that_cant_read_the_people_says_what_to_do(hs: Office[Hub]) -> None:
    hs.w.answers["/objects/contacts/batch/read"] = Response(403, {}, b"{}")
    with pytest.raises(wb.WritebackError, match=r"the contacts could not be read .HTTP 403.*merge_records"):
        hs.listed()


def test_a_kind_the_business_turned_off_is_never_merged(hs: Office[Hub]) -> None:
    hs.listed()
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})
    hs.on(merge_records="accounts,contacts")
    with hs.open() as d, pytest.raises(wb.WritebackError, match="deals are not among the records this business merges"):
        d.plan()


@pytest.mark.parametrize("bad", ["contacts,contacts", "leads", "", "Contacts"])
def test_merge_records_names_each_kind_once(hs: Office[Hub], bad: str) -> None:
    with pytest.raises(ig.IntegrationError, match="merge_records: name each of accounts, contacts, opportunities"):
        hs.on(merge_records=bad)


# --- pairs that are never merged --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("change", "why"), [
    (lambda c: c["1"].update(how_to_reach="Please do not call"), "asks to be left alone (how_to_reach)"),
    (lambda c: c["1"].update(do_not_contact="Yes") or c["2"].update(do_not_contact="No"), "left alone (do_not_contact)"),
    (lambda c: c["1"].update(do_not_contact="2026-05-01") or c["2"].update(do_not_contact="No"), "(do_not_contact)"),
    (lambda c: c["1"].update(marketing_consent="No") or c["2"].update(marketing_consent="Yes"), "(marketing_consent)"),
    (lambda c: c["1"].update(marketing_consent="Asked us to stop") or c["2"].update(marketing_consent="Yes"), "left alone"),
    (lambda c: c["1"].update(lastname="Oh"), "a contact was renamed after the list was made"),
    (lambda c: c["2"].update(lastname="Oh"), "a contact was renamed after the list was made"),
    (lambda c: c["1"].update(email="other@b.example", phone="1") or c["1"].update(associatedcompanyid=""), "no longer holds"),
    (lambda c: c["1"].update(salesforcecontactid="003X") or c["2"].update(salesforcecontactid="003Y"), "syncs with"),
])  # fmt: skip
def test_a_hubspot_contact_that_would_lose_something_is_blocked(hs: Office[Hub], change: Any, why: str) -> None:
    found = hs.listed()
    change(hs.w.recs["contacts"])  # after the list was made, so the same record is still the one to go
    hs.w.recs["contacts"]["2"]["how_to_reach"] = "by email"
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
    assert [p.object for p in plan.pairs] == ["opportunities"] and why in plan.blocked[0][1]


@pytest.mark.parametrize(("change", "why"), [
    (lambda w: w.recs["opportunities"]["2"].update(amount="5000"), "no longer holds"),
    (lambda w: w.recs["opportunities"]["2"].update(amount=""), "no longer holds"),
    (lambda w: w.recs["opportunities"]["2"].update(dealstage="contract"), "no longer holds"),
    (lambda w: w.recs["opportunities"]["2"].update(closedate="2027-01-02T00:00:00Z"), "no longer holds"),
    (lambda w: w.recs["opportunities"]["2"].update(salesforceopportunityid="006X"), "syncs with Salesforce"),
    (lambda w: w.recs["opportunities"]["2"].update(hs_salesforceopportunityid="006X"), "syncs with Salesforce"),
    (lambda w: [w.tie(("opportunities", i), ("line_items", f"70{i}")) for i in "12"], "products listed (line items)"),
])  # fmt: skip
def test_a_hubspot_deal_that_would_lose_something_is_blocked(hs: Office[Hub], change: Any, why: str) -> None:
    found = hs.listed()
    change(hs.w)
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
    assert [p.object for p in plan.pairs] == ["contacts"] and why in plan.blocked[0][1], plan.blocked


def test_the_products_of_one_deal_are_saved_and_move(hs: Office[Hub]) -> None:
    hs.w.tie(("opportunities", "2"), ("line_items", "701"))
    plan = hs.plan()
    data = json.loads((hs.folder(plan) / "before.json").read_text())["parts"]["opportunities"]["records"]
    assert data["2"]["links"]["line_items"] == ["701"] and hs.apply(plan).status == "applied"
    (did,) = hs.w.recs["opportunities"]
    assert hs.w.links("opportunities", did)["line_items"] == {"701"}


def test_a_link_of_a_kind_nobody_told_us_of_is_said_not_to_be_saved(hs: Office[Hub]) -> None:
    hs.w.tie(("contacts", "1"), (hs.w.unknown, "9"))
    plan = hs.plan()
    with hs.open() as d:
        shown = confirmed(d, plan.run_id)
    assert "widgets" not in (hs.folder(plan) / "before.json").read_text()
    assert "A link of a kind we don't know is not in it." in " ".join(shown.warning)


def two_companies(hs: Office[Hub]) -> None:
    """The two contacts and the two deals are each at one of two companies that look like one."""
    hs.w.recs["accounts"]["2"] |= {"name": "ALDER LABS", "domain": "a.example"}
    hs.w.recs["contacts"]["2"] |= {"associatedcompanyid": "2", "email": "other@a.example"}
    hs.w.edges.clear()
    for i in ("1", "2"):
        hs.w.tie(("contacts", i), ("accounts", i), "Primary")
        hs.w.tie(("opportunities", i), ("accounts", i))


def test_people_and_deals_of_two_companies_wait_for_their_companies(hs: Office[Hub]) -> None:
    two_companies(hs)
    found = hs.listed()
    assert all(twins.TWO_YET in p.why and p.suggestion == "check first" for k, p in found.items() if k[0] != "company")
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("no" if k[0] == "company" else "yes") for k, p in found.items()})
        plan = d.plan()
    assert not plan.pairs and [p.object for p, _ in plan.blocked] == ["contacts", "opportunities"]
    assert all("their companies were not merged. Make the list again" in why for _, why in plan.blocked)
    assert {k[0] for k in hs.listed()} == {"company"}  # with that no, the others aren't even asked about
    assert [hs.apply(hs.plan()).merges["merged"] for _ in range(2)] == [1, 2]  # until the companies are one


def test_a_company_merge_skipped_in_the_run_stops_the_merges_that_counted_on_it(hs: Office[Hub]) -> None:
    two_companies(hs)
    plan = hs.plan()
    assert len(plan.pairs) == 3
    hs.w.recs["accounts"]["1"]["city"] = "Reno"  # someone edits it after the plan
    done = hs.apply(plan)
    assert not hs.w.merged and done.merges["skipped_changed"] == 3


def test_a_person_with_a_second_company_is_still_the_one_the_list_asked_about(hs: Office[Hub]) -> None:
    hs.w.recs["contacts"]["2"]["associatedcompanyid"] = ""
    hs.w.edges.pop(frozenset({("contacts", "2"), ("accounts", "1")}))
    hs.w.tie(("contacts", "2"), ("accounts", "2"))
    assert [p.object for p in hs.plan().pairs] == ["contacts", "opportunities"]


def test_a_correction_is_offered_for_what_stays_only(hs: Office[Hub]) -> None:
    def ids() -> set[str]:
        with hs.open() as d:
            return {p.record_id for p in d.proposals() if p.kind == "correct" and p.record == "contact"}

    hs.w.recs["contacts"]["3"] = person("Bo", "Oh", "bo@a.example")
    for i in ("1", "2"):
        hs.w.recs["contacts"][i]["jobtitle"] = ""
    found = hs.listed()
    assert ids() == {"hubspot:2", "hubspot:3"}
    with hs.open() as d:
        d.answer({found["contact", "2", "1"].id: worklist.Answer("no")})
    hs.listed()
    assert ids() == {"hubspot:1", "hubspot:2", "hubspot:3"}


def test_a_no_is_about_its_own_kind_of_record(hs: Office[Hub]) -> None:
    found = hs.listed()
    with hs.open() as d:
        d.answer({found["contact", "2", "1"].id: worklist.Answer("no")})
    assert {k[0]: p.decision for k, p in hs.listed().items()} == {"contact": "no", "deal": ""}


def test_the_pairs_that_look_safe_come_first(hs: Office[Hub]) -> None:
    hs.w.recs["contacts"] |= {"3": person("Cy", "Oh", "cy@a.example"), "4": person("Cy", "Oh", "")}
    hs.w.recs["contacts"] |= {"5": person("Di", "Oh", "di@a.example"), "6": person("Di", "Oh", "di@a.example")}
    said = [p.suggestion for k, p in hs.listed().items() if k[0] == "contact"]
    assert said == ["merge", "merge", "check first"]


def test_a_run_may_only_merge_the_kinds_it_shows(hs: Office[Hub]) -> None:
    found, asked = hs.listed(), list[set[str]]()

    def client(ops: set[str], *a: Any, **kw: Any) -> Client:
        asked.append(ops)
        return real(ops, *a, **kw)

    with hs.open() as d:
        d.answer({found["contact", "2", "1"].id: worklist.Answer("yes")})
        plan = d.plan()
        shown, real = confirmed(d, plan.run_id), d.approved
        d.approved = client
        d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="test")
    assert asked[-1] == {"merge_contacts"}


def test_the_question_names_a_company_by_its_id_once_the_synced_copy_is_gone(hs: Office[Hub]) -> None:
    plan = hs.plan()
    (hs.out / "crm" / "hubspot" / "warehouse.db").unlink()
    with hs.open() as d:
        assert "(at company 1, ana@a.example, id 1," in confirmed(d, plan.run_id).merges[0]


def test_a_long_list_of_values_left_out_is_cut_with_where_the_rest_is() -> None:
    lost = [(f"field{n}", "x" * 80, "y") for n in range(7)] + [("amount", "5", "6")]
    said = desk.disagree(lost)
    assert said.startswith("8 value(s) are left out: amount '5' (stays '6'); field0 '" + "x" * 57 + "...' (stays 'y')")
    assert said.endswith("; and 2 more in after.csv") and desk.disagree([]) == "They disagree on nothing"


def test_two_hubspot_people_linked_to_each_other_stay_two(hs: Office[Hub]) -> None:
    hs.w.tie(("contacts", "1"), ("contacts", "2"), "Colleague")
    assert "the two contacts are linked to each other" in hs.plan().blocked[0][1]


@pytest.mark.parametrize(("obj", "change", "why"), [
    ("contacts", lambda w: w.recs["contacts"][ONE].update(AccountId=OTHER), "two are at different companies"),
    ("contacts", lambda w: w.users.update({sf("", 5): ONE}), "sign in to a Salesforce portal"),
    ("contacts", lambda w: w.recs["contacts"][ONE].update(ReportsToId=TWO), "linked to each other"),
    ("contacts", lambda w: w.recs["contacts"][ONE].update(Locked__c="x"), "may not edit Locked__c"),
    ("contacts", lambda w: w.recs["contacts"][ONE].update(Outside_Id__c="x"), "another system finds the record"),
    ("contacts", lambda w: (w.recs["contacts"][ONE].update(Description="do not contact"),
                            w.recs["contacts"][TWO].update(Description="nice")), "left alone (Description)"),
    ("contacts", lambda w: (w.recs["contacts"][ONE].update(Email_Consent__c="No"),
                            w.recs["contacts"][TWO].update(Email_Consent__c="Yes")), "left alone (Email_Consent__c)"),
    ("contacts", lambda w: (w.recs["contacts"][ONE].update(IndividualId=sf("", 7)),
                            w.recs["contacts"][TWO].update(IndividualId=sf("", 8))), "data privacy record of its own"),
    ("contacts", lambda w: next(iter(w.rows["CampaignMembers"].values())).update(how="Unsubscribed"), "labelled Unsubscribed"),
    ("leads", lambda w: w.recs["leads"][LEAD2].update(IsConverted="true"), "already converted"),
])  # fmt: skip
def test_a_salesforce_person_that_would_lose_something_is_blocked(org: Office[Force], obj: str, change: Any, why: str) -> None:
    found = {k: p for k, p in org.listed().items()}
    change(org.w)  # after the list was made, so the same record is still the one to go
    with org.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
    assert [p.object for p, _ in plan.blocked] == [obj] and why in plan.blocked[0][1], plan.blocked
    assert org.apply(plan).merges["merged"] == 1  # and the other pair goes ahead


def test_a_person_account_is_no_contact_to_merge(org: Office[Force]) -> None:
    refuses = salesforce.ADAPTER.refuses(org.client(), "contacts")
    a, b = cleanup.Snapshot({}, {}), cleanup.Snapshot({"IsPersonAccount": "true"}, {})
    assert refuses(a, b) == "one of them is a person account, which this can't merge"


# --- "leave me alone" --------------------------------------------------------------------------------------------------


def test_a_salesforce_opt_out_goes_over_to_the_one_that_stays(org: Office[Force]) -> None:
    found = org.listed()
    org.w.recs["contacts"][ONE]["DoNotCall"] = "true"
    with org.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
        after = {r["field"]: r["value_after"] for r in d.after(plan.run_id) if r["record_id"] == TWO}
    assert after["DoNotCall"] == "true" and org.apply(plan).status == "applied"
    assert org.w.recs["contacts"][TWO]["DoNotCall"] == "true"


def test_an_opt_out_that_did_not_arrive_stops_the_run(org: Office[Force]) -> None:
    found = org.listed()
    org.w.recs["contacts"][ONE]["DoNotCall"] = "true"
    org.w.on_merge = lambda: org.w.recs["contacts"][TWO].update(DoNotCall="false")
    with org.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
    done = org.apply(plan)
    assert done.status == "stopped" and "no longer says to leave them alone (DoNotCall): mark it by hand" in done.reason
    assert len(org.w.merged) == 1


def test_a_hubspot_opt_out_is_never_merged_into_someone_without_it(hs: Office[Hub]) -> None:
    found = hs.listed()
    hs.w.recs["contacts"]["1"]["hs_email_optout"] = "true"
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
    assert "asks to be left alone (hs_email_optout)" in plan.blocked[0][1]


@pytest.mark.parametrize("words", ["Do not call", "don't email", "never contact her", "DNC", "opted out", "unsubscribe",
                                   "please remove from list", "no more calls", "stop all marketing",
                                   "Asked us to stop", "wants to be removed", "GDPR erasure request", "no longer wants mail"])
def test_words_that_ask_to_be_left_alone(words: str) -> None:
    assert cleanup.says_no(words)
    assert cleanup.said_no(cleanup.Snapshot({"n": "x"}, {}), cleanup.Snapshot({"n": words}, {}))
    assert cleanup.said_no(cleanup.Snapshot({}, {}), cleanup.Snapshot({"n": words}, {})) is None  # it fills the gap


@pytest.mark.parametrize("words", ["", "COO", "donated in May", "call me any time", "no answer yet", "Never Summer Ltd"])
def test_words_that_do_not(words: str) -> None:
    assert not cleanup.says_no(words)


@pytest.mark.parametrize(("field", "value", "says"), [
    ("hs_email_optout_123", "true", True), ("Do_Not_Contact__c", "2026-05-01", True), ("do_not_contact", "No", False),
    ("Subscribed__c", "No", True),
    ("DNC", "unknown", True), ("email_opt_in", "false", True), ("email_opt_in", "true", False), ("marketing_consent", "unknown", True),
    ("marketing_consent", "", False), ("Unsubscribed_On__c", "2026-01-01", True), ("jobtitle", "No", False), ("nocall", "x", True),
])  # fmt: skip
def test_which_values_ask_to_be_left_alone(field: str, value: str, says: bool) -> None:
    assert cleanup.asks(field, value) is says


# --- answers that aren't believed -------------------------------------------------------------------------------------


def test_a_portal_user_answer_that_makes_no_sense_stops_the_read(org: Office[Force]) -> None:
    c, sfa = org.client(), salesforce.ADAPTER
    org.w.users = {sf("", 5): ONE}
    assert sfa.snapshot(c, "contacts", [ONE], ["Name"], [salesforce.USERS])[ONE].links["Users"] == (sf("", 5),)
    org.w.answers["User+WHERE"] = _json({"done": True, "records": [{"Id": "odd", "ContactId": ONE}]})
    with pytest.raises(wb.WritebackError, match="portal users linked to a contact could not be read"):
        sfa.snapshot(c, "contacts", [ONE], ["Name"], [salesforce.USERS])


def test_a_role_without_its_deal_is_not_taken_for_a_link(org: Office[Force]) -> None:
    org.w.row("OpportunityContactRoles", ("contacts", ONE), "odd")
    with pytest.raises(wb.WritebackError, match="OpportunityContactRoles linked to a contact could not be read in full"):
        salesforce.ADAPTER.snapshot(org.client(), "contacts", [ONE], ["Name"], ["OpportunityContactRoles"])


def test_a_boss_is_saved_as_a_link(org: Office[Force]) -> None:
    org.w.recs["contacts"][THREE] = human("Cy")
    org.w.recs["contacts"][ONE]["ReportsToId"] = THREE
    links = salesforce.ADAPTER.snapshot(org.client(), "contacts", [ONE], ["Name", "ReportsToId"])[ONE].links
    assert links == {"contacts labelled Reports To": (THREE,)}


def test_whoever_reports_to_a_person_is_saved_and_follows_the_merge(org: Office[Force]) -> None:
    """Salesforce gives this list no name, so it is asked for by its field, and a merge that dropped one would be told."""
    org.w.recs["contacts"][THREE] = human("Cy") | {"ReportsToId": ONE}
    org.listed()
    plan = org.plan()
    saved = json.loads((org.folder(plan) / "before.json").read_text())["parts"]["contacts"]
    assert saved["records"][ONE]["links"]["people reporting to them"] == [THREE]
    assert "people reporting to them" in saved["links_read"]
    assert org.apply(plan).status == "applied" and org.w.recs["contacts"][THREE]["ReportsToId"] == TWO


BY = [("Order", "BillToContactId", "orders billed to them"), ("Order", "ShipToContactId", "orders shipped to them"),
      ("Order", "CustomerAuthorizedById", "orders they authorized")]  # fmt: skip


@pytest.mark.parametrize(("of", "field", "name"), BY)
def test_a_persons_orders_are_read_by_their_field(org: Office[Force], of: str, field: str, name: str) -> None:
    org.w.answers["/describe"] = _json({"childRelationships": [{"childSObject": of, "field": field}]})
    org.w.answers[f"+WHERE+{field}+IN"] = _json({"done": True, "records": [{"Id": sf("", 7), field: ONE}]})
    c, sfa = org.client(), salesforce.ADAPTER
    assert sfa.kinds(c, "contacts", ONE) == ([name], [])
    assert sfa.kinds(c, "accounts", ONE) == ([], [f"{of}.{field}"])  # a contact's links only
    assert sfa.snapshot(c, "contacts", [ONE, TWO], ["Name"], [name])[ONE].links == {name: (sf("", 7),)}
    org.w.answers[f"+WHERE+{field}+IN"] = _json({"done": True, "records": [{"Id": sf("", 7), field: THREE}]})
    with pytest.raises(wb.WritebackError, match=f"{name} linked to a contact could not be read"):
        sfa.snapshot(c, "contacts", [ONE], ["Name"], [name])


def test_orders_this_user_may_not_read_are_told_of_and_portal_users_must_be_read(org: Office[Force]) -> None:
    no = Response(400, {}, b'[{"errorCode": "INVALID_TYPE"}]')
    c, sfa = org.client(), salesforce.ADAPTER
    org.w.answers["/describe"] = _json({"childRelationships": [{"childSObject": "Order", "field": "BillToContactId"}]})
    org.w.answers["+FROM+Order+"] = no
    assert sfa.kinds(c, "contacts", ONE) == ([], ["orders billed to them"]) and c.monitor.alerts(0) == []
    org.w.answers["+FROM+Order+"] = Response(403, {}, b"[]")
    with pytest.raises(CallFailed, match="403"):
        sfa.kinds(c, "contacts", ONE)
    org.w.answers["/describe"] = _json({"childRelationships": [{"childSObject": "User", "field": "ContactId"}]})
    org.w.answers["+FROM+User+"] = no
    with pytest.raises(CallFailed, match="400"):
        sfa.kinds(c, "contacts", ONE)


def test_the_merge_of_each_kind_needs_its_own_yes(hs: Office[Hub], org: Office[Force]) -> None:
    for office, adapter, a, b in ((hs, hubspot.ADAPTER, "1", "2"), (org, salesforce.ADAPTER, ONE, TWO)):
        for obj, op in adapter.merges.items():
            office.w.writes = 0
            audit = guard.ListAudit()
            c = office.client()
            c.audit = audit
            with pytest.raises(guard.GuardRefused) as err:
                adapter.merge(c, obj, a, b, {})
            assert err.value.result.rule_id == "GG6" and office.w.writes == 0
            assert [(r["operation"], r["outcome"]) for r in audit.records] == [(op, "not_approved")]


# --- the command line, and the records themselves -----------------------------------------------------------------------


def test_the_command_says_salesforce_deals_are_not_looked_for(org: Office[Force], hs: Office[Hub]) -> None:
    for office, told in ((org, True), (hs, False)):
        office.sync()
        lines: list[str] = []
        assert cli.main(["--tenant", "acme", "--crm", office.w.crm, "--db", str(office.db), "--out", str(office.out),
                         "--list"], env=ENV, transport=office.w, say=lines.append) == 0  # fmt: skip
        assert any("no way to merge two deals" in x for x in lines) is told


def test_a_company_and_a_contact_with_one_number_have_nothing_to_do_together(hs: Office[Hub]) -> None:
    """HubSpot numbers each kind on its own, so an answer or a merge of contact 1 says nothing of company 1."""
    hs.w.recs["accounts"]["2"] |= {"name": "ALDER LABS", "domain": "a.example"}
    found = hs.listed()
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("no" if p.record == "company" else "yes") for p in found.values()})
        plan = d.plan()
    assert {p.object for p in plan.pairs} == {"contacts", "opportunities"}
    assert hs.apply(plan).status == "applied"
    assert {k[0]: p.decision for k, p in hs.listed().items()} == {"company": "no"}
    conn = warehouse.connect(hs.db)
    now_id = cleanup.now_ids(conn, "acme", "hubspot")
    assert now_id("contacts", "1") != "1" and now_id("accounts", "1") == "1"
    conn.close()


def test_a_crash_in_a_contact_merge_is_settled_by_a_check(hs: Office[Hub]) -> None:
    plan = hs.plan()
    real, hits = hs.w.answer, list[int]()

    def dark(request: Any) -> Response:
        if hits:
            return Response(401, {}, b"")
        out = real(request)
        if hs.w.merge_asked(request):
            hits.append(1)
            return Response(503, {}, b"")
        return out

    hs.w.answer = dark  # type: ignore[method-assign]
    done = hs.apply(plan)
    assert done.status == "stopped" and "unknown" in done.reason and hits == [1]
    hs.w.answer = real  # type: ignore[method-assign]
    with hs.open() as d:
        after = d.check(plan.run_id, now=LATER)
    assert after.merges == {"merged": 1, "planned": 1}


@pytest.mark.parametrize("attack", people_stress.ATTACKS)
@pytest.mark.parametrize("crm", ["hubspot", "salesforce"])
def test_every_promise_holds_under_each_attack(crm: str, attack: str, tmp_path: Path) -> None:
    for seed in range(12):
        people_stress.run(seed, attack, tmp_path, crm)


def test_the_stress_run_reports_what_broke(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert people_stress.main(["--runs", "9"]) == 0 and "0 broken" in capsys.readouterr().out
    monkeypatch.setattr(cleanup, "said_no", lambda *a: None)
    ends, broken = people_stress.batch((0, 200, "calm", "hubspot"))
    assert ends["calm: BROKEN"] == len(broken) > 0 and any("left alone still does" in x for x in broken)


def test_a_call_that_fails_while_a_kind_is_tried_is_told(hs: Office[Hub]) -> None:
    hs.w.answers["/associations/quotes"] = Response(500, {}, b"{}")
    with pytest.raises(CallFailed):
        hubspot.ADAPTER.kinds(hs.client(), "contacts", "1")


ANA = {"firstname": "Ana", "lastname": "Ruiz", "email": "ana@a.example"}


@pytest.mark.parametrize(("then", "now", "links"), [
    # The kept one was the fuller one, and now the other is: the same reason, told from the other side.
    (({"hs_lead_status": "NEW", "phone": "1"}, {"hs_lead_status": "OPEN"}),
     ({"hs_lead_status": "NEW"}, {"hs_lead_status": "OPEN", "phone": "1", "jobtitle": "CFO"}), ("1", "1")),
    # Their statuses differed and now agree: nothing is in doubt any more.
    (({"hs_lead_status": "NEW"}, {"hs_lead_status": "OPEN"}), ({"hs_lead_status": "NEW"},) * 2, ("1", "1")),
    # Two main companies, as the list said, and a third that both also work with.
    (({"hs_lead_status": "NEW", "associatedcompanyid": "1"}, {"hs_lead_status": "OPEN", "associatedcompanyid": "2"}),
     ({"hs_lead_status": "NEW", "associatedcompanyid": "1"}, {"hs_lead_status": "OPEN", "associatedcompanyid": "2"}),
     ("13", "23")),
])  # fmt: skip
def test_a_yes_still_stands_when_what_changed_is_no_reason_against_it(
    then: tuple[dict[str, str], dict[str, str]], now: tuple[dict[str, str], dict[str, str]], links: tuple[str, str]
) -> None:
    look = twins.LOOKS["hubspot", "contacts"]
    listed = [twins._person_of(i, ANA | v, look, at[0], lambda c: (c, ""), "contacts")
              for i, v, at in zip("12", then, links, strict=True)]  # fmt: skip
    (twin,), _ = twins.people(listed)
    pair = cleanup.Pair(twin.keep.id, twin.merge.id, why=twin.why, object="contacts")
    seen = {i: cleanup.Snapshot(ANA | v, {cleanup.FAMILY: tuple(at)}) for i, v, at in zip("12", now, links, strict=True)}
    assert twins.no_longer("hubspot", pair, seen[pair.keep], seen[pair.merge]) is None
    seen[pair.merge] = cleanup.Snapshot({"firstname": "Bo", "email": "bo@b.example"}, {})
    assert "no longer holds" in str(twins.no_longer("hubspot", pair, seen[pair.keep], seen[pair.merge]))


def test_after_a_no_the_next_best_match_of_each_is_asked(hs: Office[Hub]) -> None:
    found = hs.listed()
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("no") for k, p in found.items() if k[0] == "contact"})
    hs.w.recs["contacts"]["1"]["phone"] = "212-555-0133"
    hs.w.recs["contacts"]["2"]["salesforcecontactid"] = "003X"  # so it is the one of the two that would stay
    hs.w.recs["contacts"]["3"] = person(mail="third@a.example", phone="212-555-0133", at="")
    assert {frozenset(k[1:]): p.decision for k, p in hs.listed().items() if k[0] == "contact"} == {
        frozenset("12"): "no", frozenset("13"): ""}  # fmt: skip


def test_the_older_create_date_is_said_to_stay(hs: Office[Hub]) -> None:
    for kind in ("contacts", "opportunities"):
        hs.w.recs[kind]["1"]["createdate"], hs.w.recs[kind]["2"]["createdate"] = "2024-01-01", "2025-01-01"
    plan = hs.plan()
    said = [r for r in rows(hs.folder(plan) / "after.csv") if r["field"] == "createdate"]
    assert len(said) == 2 and all(hubspot.OLDEST in r["value_after"] for r in said), said


def test_two_open_deals_are_found_among_many_orders_of_one_name() -> None:
    orders = [one(str(n), state="won", terms=(str(n), "USD", "2020-01-02"), rank=(-1,)) for n in range(1, 10)]
    same = [one(str(n), state="open", terms=T, stage="demo", rank=(0,)) for n in (30, 31)]
    more = [one(str(n), state="lost", terms=(str(n), "USD", "2021-01-02"), rank=(0,)) for n in range(40, 60)]
    assert [(t.keep.id, t.merge.id) for t in twins.deals([*orders, *same, *more])[0]] == [("30", "31")]


def test_a_company_our_own_merge_left_is_no_edit_of_the_person() -> None:
    was, blank = (cleanup.Snapshot({"associatedcompanyid": v} if v else {}, {}) for v in ("9", ""))
    assert cleanup.changed(was, blank, {"associatedcompanyid": True})
    assert not cleanup.changed(was, blank, {"associatedcompanyid": True}, merged={"9"})


# --- what this user may not see ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("hides", [("DoNotCall",), ("HasOptedOutOfEmail",), ("DoNotCall", "HasOptedOutOfEmail")])
def test_people_are_not_merged_while_salesforce_hides_who_asked_to_be_left_alone(
        org: Office[Force], hides: tuple[str, ...]) -> None:  # fmt: skip
    org.w.recs["leads"][LEAD2]["DoNotCall"] = "true"  # what a merge would lose without a word
    for i in (FIRM, OTHER):
        org.w.recs["accounts"][i] = {"Name": "Alder Labs", "Website": "alder.example"}
    org.w.hides = frozenset(hides)
    plan = org.plan()
    assert [p.object for p in plan.pairs] == ["accounts"] and org.w.writes == 0  # companies are not held up
    assert {p.object for p, _ in plan.blocked} == {"contacts", "leads"}
    assert all(f"hides {' and '.join(hides)} from" in why and "see and edit" in why for _, why in plan.blocked)
    org.w.hides = frozenset()
    assert {p.object for p in org.plan().pairs} >= {"contacts"}


def read_with(office: Office[Any], gaps: object) -> list[str]:
    """What the lists say they leave out, after a sync that noted `gaps`."""
    office.sync()
    conn = warehouse.connect(office.out / "crm" / office.w.crm / "warehouse.db")
    with conn:
        if gaps != "no row":
            conn.execute("INSERT INTO crm_reads (crm, at, no_calls_read, not_read) VALUES (?, 'x', 1, ?)",
                         (office.w.crm, None if gaps is None else json.dumps(gaps)))  # fmt: skip
    conn.close()
    with office.open() as d:
        d.make_lists()
        return worklist.left_out(d.folder)


@pytest.mark.parametrize(("gaps", "says"), [
    ({}, []),
    ({"accounts": ["LastActivityDate"], "contacts": ["Phone"]}, []),  # nothing a merge needs to know
    ({"leads": []}, ["The leads were NOT looked at"]),
    ({"contacts": ["DoNotCall", "Phone"]}, ["No contacts can be merged yet: Salesforce hides DoNotCall, so"]),
    ({"contacts": ["DoNotCall", "HasOptedOutOfEmail"], "leads": []},
     ["No contacts can be merged yet: Salesforce hides DoNotCall and HasOptedOutOfEmail, so", "The leads were NOT"]),
    (None, ["We can't tell whether every contact and lead was read"]),
    ("no row", ["We can't tell whether every contact and lead was read"])])  # fmt: skip
def test_the_lists_say_what_they_leave_out(org: Office[Force], gaps: object, says: list[str]) -> None:
    told = read_with(org, gaps)
    assert len(told) == len(says) and all(t.startswith(s) and "--mode full" in t for t, s in zip(told, says, strict=True))


def test_only_the_kinds_a_business_merges_are_said_to_be_left_out(org: Office[Force], hs: Office[Hub]) -> None:
    org.on(merge_records="accounts,contacts")
    assert read_with(org, {"leads": []}) == []
    org.on(merge_records="accounts")
    assert read_with(org, None) == []
    org.on(max_merges="0")
    assert read_with(org, {"contacts": ["DoNotCall"], "leads": []}) == []
    assert read_with(hs, None) == []  # HubSpot is read whole or not at all


def test_the_command_says_what_was_left_out_and_so_does_the_plan(org: Office[Force]) -> None:
    read_with(org, {"leads": []})

    def said(step: str) -> str:
        out: list[str] = []
        assert cli.main(["--tenant", "acme", "--crm", "salesforce", "--db", str(org.db), "--out", str(org.out), step],
                        env=ENV, transport=org.w, say=out.append) == 0, out  # fmt: skip
        return "\n".join(out)

    assert "WARNING: The leads were NOT looked at" in said("--list")
    with org.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.kind == "merge"})
        folder = d.folder
    assert "WARNING: The leads were NOT looked at" in said("--plan")
    (folder / worklist.NOTES).unlink()  # a list from before this was kept
    assert "WARNING" not in said("--plan")
