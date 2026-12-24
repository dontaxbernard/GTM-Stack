"""`make missed-revenue`, from a fake HubSpot, Salesforce or CSV files through the real import to the files a person opens.
Every company, person and address here is made up."""

import csv
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack import email_sending as mail
from gtm_stack.cli import crm_import, crm_sync, data_ops, missed_revenue
from gtm_stack.core.client import Monitor
from gtm_stack.crm import person_ids, salesforce, sync
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.email_sending import suppression
from gtm_stack.revenue import listed
from tests.crm.test_crm_connectors import Fake, reply
from tests.crm.test_csv_files import files

NOW = datetime.now(UTC)
SF = "https://acme-dev.my.salesforce.com"
ENV = {"HUBSPOT_TOKEN": "t", "SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_ACCESS_TOKEN": "t"}


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def hubspot() -> Fake:
    def deal(i: str, company: str, **props: str) -> dict[str, Any]:
        base = {"dealstage": "proposal", "createdate": ago(200), "notes_last_updated": ago(60), "deal_currency_code": "USD"}
        return {"id": i, "properties": base | props,
                "associations": {"companies": {"results": [{"id": company, "type": "deal_to_company"}]}}}  # fmt: skip

    lost = {"hs_is_closed": "true", "hs_is_closed_won": "false", "closedate": ago(120)}
    pages = {
        "companies": [{"id": str(i), "properties": {"name": name, "domain": f"c{i}.example"}}
                      for i, name in enumerate(("Birch Labs", "=Cobalt Freight", "Dune Foods", "Elm Partners"), 1)],
        "contacts": [{"id": "11", "properties": {"email": "ana@c3.example", "createdate": ago(9),
                                                 "associatedcompanyid": "3", "hubspot_owner_id": "77"}},
                     {"id": "12", "properties": {"email": "ben@c4.example", "phone": "+1 415 555 0102",
                                                 "createdate": ago(9), "notes_last_contacted": ago(1)}}],
        "deals": [deal("21", "1", amount="12000", hubspot_owner_id="77"),
                  deal("22", "2", amount="30000", closed_lost_reason="Price", **lost),
                  deal("23", "4", amount="500", notes_last_updated="soon"), deal("24", "4")],
    }  # fmt: skip
    return Fake(lambda path, q: reply(200, {"results": pages[path.rsplit("/", 1)[1]]}))


def salesforce_org(leads: Any = None) -> Fake:
    pages: dict[str, Any] = {
        "Account": [{"Id": "001A", "Name": "Birch Labs", "Website": "birch.example"}], "Contact": [],
        "Opportunity": [{"Id": "006A", "AccountId": "001A", "StageName": "Proposal", "Amount": 12000.0,
                         "CreatedDate": ago(200), "CloseDate": ago(20)[:10], "IsClosed": False, "IsWon": False,
                         "LastActivityDate": ago(60)[:10], "HasOpenActivity": True, "HasOverdueTask": True}],
        "Lead": [{"Id": "00QA", "Company": "Fern Co", "Phone": "+1 415 555 0103", "Status": "Open - Not Contacted",
                  "CreatedDate": ago(5), "IsConverted": False},
                 {"Id": "00QB", "Company": "Gorse Co", "Phone": "+1 415 555 0104", "Status": "Working - Contacted",
                  "CreatedDate": ago(5), "IsConverted": False, "LastActivityDate": ago(2)[:10]}],
    }  # fmt: skip

    def route(path: str, q: dict[str, str]) -> Any:
        obj = q["q"].rsplit("FROM ", 1)[1].split()[0]
        if obj == "Lead" and leads is not None:
            return leads
        return reply(200, {"totalSize": len(pages[obj]), "done": True, "records": pages[obj]})

    return Fake(route)


def read(out: Path, name: str, transport: Any) -> list[str]:
    said: list[str] = []
    assert crm_import.main(["--crm", name, "--out", str(out)], env=ENV, transport=transport, say=said.append) == 0
    return said


def run(out: Path, name: str = "hubspot", *extra: str, env: Mapping[str, str] | None = None,
        now: datetime = NOW) -> tuple[int, str]:  # fmt: skip
    said: list[str] = []
    code = missed_revenue.main(["--tenant", "acme", "--crm", name, "--out", str(out), *extra], env=env or {},
                               say=said.append, clock=lambda: now)  # fmt: skip
    return code, "\n".join(said)


def rows(out: Path, name: str = "hubspot") -> list[dict[str, str]]:
    with (out / "crm" / name / listed.CALL_LIST).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def kept(out: Path) -> list[tuple[Any, ...]]:
    conn = warehouse.connect(out / "warehouse.db")
    got = [tuple(r) for r in conn.execute("SELECT record_id, kind, listed_at, amount, currency FROM revenue_listed "
                                          "ORDER BY record_id")]  # fmt: skip
    conn.close()
    return got


def test_hubspot_becomes_a_call_list_with_each_deals_value_and_its_record(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    code, said = run(tmp_path, env={"HUBSPOT_PORTAL_ID": "4242"})
    assert code == 0
    got = rows(tmp_path)
    assert [(r["Call Order"], r["Why It Is Here"], r["Company"], r["Value"], r["Currency"], r["Record"]) for r in got] == [
        ("1", "Lost, worth another try", "'=Cobalt Freight", "30000", "USD", "hubspot:22"),  # never a live formula
        ("2", "Deal gone quiet", "Birch Labs", "12000", "USD", "hubspot:21"),
        ("3", "Deal gone quiet", "Elm Partners", "", "USD", "hubspot:24"),
        ("4", "Lead nobody followed up with", "Dune Foods", "", "", "hubspot:11"),
        ("5", "Deal gone quiet", "Elm Partners", "500", "USD", "hubspot:23")]  # fmt: skip
    assert got[0]["What Happened"] == f"lost on {ago(120)[:10]}: Price" and got[0]["Days"] == "120"
    assert (got[1]["Owner"], got[3]["Owner"], got[3]["Reach By"]) == ("77", "77", "email")
    assert got[4]["Check First"] == "its last activity date can't be read" and not any(r["Check First"] for r in got[:4])
    assert got[0]["Open It"] == "https://app.hubspot.com/contacts/4242/record/0-3/22"
    assert got[3]["Open It"] == "https://app.hubspot.com/contacts/4242/record/0-1/11"
    for line in ("open deals gone quiet: 2, worth 12,000 USD", "leads nobody followed up with: 1 (no value",
                 "lost deals worth another try: 1, worth 30,000 USD when they were lost", "not money won",
                 "1 of those deals have no amount", "1 more to check before calling", "4 listed for the first time",
                 "left out: 1 leads: followed up with"):  # fmt: skip
        assert line in said
    assert "Birch" not in said and "HUBSPOT_PORTAL_ID" not in said
    summary = json.loads((tmp_path / "crm" / "hubspot" / listed.SUMMARY).read_text())
    assert summary["ready"] == {"quiet": {"records": 2, "value": {"USD": 12000}},
                                "lost": {"records": 1, "value": {"USD": 30000}},
                                "new_lead": {"records": 1, "value": {}}}  # fmt: skip
    assert summary["check_first"] == 1 and "Birch" not in json.dumps(summary)
    assert not list((tmp_path / "crm" / "hubspot").glob("*.partial"))


def test_the_first_listing_is_kept_as_it_was_and_only_for_ready_rows(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    run(tmp_path)
    first = kept(tmp_path)
    assert [r[0] for r in first] == ["hubspot:11", "hubspot:21", "hubspot:22", "hubspot:24"]
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    with conn:
        conn.execute("UPDATE opportunities SET amount = 1, loss_reason = NULL")
    conn.close()
    code, said = run(tmp_path, now=NOW + timedelta(days=1))
    assert "no lost deal has a reason" in said
    assert code == 0 and "0 listed for the first time" in said and rows(tmp_path)[0]["Value"] == "1"
    assert kept(tmp_path) == first  # the value and the day from the first time


def test_salesforce_reads_its_leads_and_gives_each_record_its_address(tmp_path: Path) -> None:
    read(tmp_path, "salesforce", salesforce_org())
    code, said = run(tmp_path, "salesforce", env={"SALESFORCE_INSTANCE_URL": SF})
    assert code == 0 and "map currency (runbook 3b)" in said and "no Salesforce leads" not in said
    got = rows(tmp_path, "salesforce")
    assert [(r["Record"], r["Company"], r["Value"], r["Open It"]) for r in got] == [
        ("salesforce:006A", "Birch Labs", "12000", f"{SF}/006A"), ("salesforce:00QA", "Fern Co", "", f"{SF}/00QA")]
    assert got[1]["Reach By"] == "phone"
    assert run(tmp_path, "salesforce")[0] == 0 and rows(tmp_path, "salesforce")[0]["Open It"] == ""


@pytest.mark.parametrize("code", ["INVALID_TYPE", "INVALID_FIELD"])
def test_leads_the_salesforce_user_may_not_read_are_named_and_the_rest_still_works(tmp_path: Path, code: str) -> None:
    hidden = reply(400, [{"errorCode": code, "message": "sObject type 'Lead' is not supported"}])
    said = read(tmp_path, "salesforce", salesforce_org(hidden))
    assert any("leads: not read (salesforce leads page 1" in s and "runbook section 1" in s for s in said)
    ok, text = run(tmp_path, "salesforce")
    assert ok == 0 and "no Salesforce leads were read" in text and len(rows(tmp_path, "salesforce")) == 1


def test_any_other_failure_on_leads_still_stops_the_import(tmp_path: Path) -> None:
    down = reply(403, [{"errorCode": "REQUEST_LIMIT_EXCEEDED"}])
    with pytest.raises(crm.ImportFailed, match="leads page 1: the CRM's daily API limit"):
        salesforce.pull(SF, "t", transport=salesforce_org(down), audit=guard.ListAudit(), monitor=Monitor())


SHEETS = {
    "deals": "Deal Name,Company,Stage,Amount,Create Date,Close Date,Last Contacted,Closed Lost Reason,Deal Owner\n"
             f"A,Birch Labs,Proposal,\"$12,000\",{ago(200)},,{ago(60)},,Jo Rep\n"
             f"B,Cobalt Freight,Closed Lost,30000,{ago(300)},{ago(120)},{ago(121)},Price,\n"
             f"C,Dune Foods,Closed Lost,900,{ago(300)},{ago(120)},{ago(121)},Not a fit,\n",
    "people": "First Name,Company,Email,Mobile Phone,LinkedIn,Create Date,Lead Status,Last Contacted,Do Not Call\n"
              f"Ana,Elm Partners,ana@elm.example,+1 415 555 0101,,{ago(9)},,,\n"
              f"Ben,Fern Co,,+1 415 555 0102,,{ago(9)},,,\n"
              f"Cy,Gorse Co,cy@gorse.example,+1 415 555 0103,,{ago(9)},,{ago(3)},\n"
              f"Di,Heath Co,,+1 415 555 0104,,{ago(9)},,,yes\n"
              f"Eve,Iris Co,eve@iris.example,,https://www.linkedin.com/in/eve-made-up/,{ago(9)},,,\n"
              f"Flo,Jute Co,flo@jute.example,,,,,,\n",
}  # fmt: skip


def from_files(out: Path) -> list[str]:
    said: list[str] = []
    paths = [str(p) for p in files(out, **SHEETS)]
    assert crm_import.main(["--crm", "csv", "--out", str(out), "--files", *paths], env={}, say=said.append) == 0
    return said


def test_csv_files_give_the_same_list(tmp_path: Path) -> None:
    said = from_files(tmp_path)
    assert any("1 people have no create date that can be read" in s for s in said)
    code, text = run(tmp_path, "csv")
    assert code == 0 and "gone quiet: 1, worth 12,000\n" in text
    assert [(r["Record"], r["Company"], r["Value"], r["Reach By"], r["Open It"]) for r in rows(tmp_path, "csv")] == [
        ("csv:deals-row-3", "Cobalt Freight", "30000", "", ""), ("csv:deals-row-2", "Birch Labs", "12000", "", ""),
        ("csv:people-row-2", "Elm Partners", "", "phone or email", ""), ("csv:people-row-3", "Fern Co", "", "phone", ""),
        ("csv:people-row-6", "Iris Co", "", "email", "")]  # fmt: skip
    assert rows(tmp_path, "csv")[1]["Owner"] == "jo-rep"


def test_people_who_asked_to_stop_or_were_contacted_by_us_are_left_out(tmp_path: Path) -> None:
    from_files(tmp_path)
    conn = warehouse.connect(tmp_path / "warehouse.db")
    warehouse.migrate(conn)
    ana, page = email_hash("ana@elm.example"), person_ids.digest(("linkedin", "eve-made-up"))
    with conn:
        conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                     "('acme', 'm1', 'gmail', ?, 'live', ?, 'sent')", (ago(2), ana))  # fmt: skip
        for kind, digest in (("phone", person_ids.digest(("phone", "4155550102"))), ("linkedin", page)):
            conn.execute("INSERT INTO stopped_ids (tenant, kind, id_sha256, at) VALUES ('acme', ?, ?, '')", (kind, digest))
    code, said = run(tmp_path, "csv")
    assert code == 0 and [r["Record"] for r in rows(tmp_path, "csv")] == ["csv:deals-row-3", "csv:deals-row-2"]
    assert "left out: 3 leads: asked not to be contacted" in said and "left out: 2 leads: followed up with" in said
    assert listed.contacted(conn, "other") == {}  # another business's sends say nothing here
    conn.close()


def test_an_opt_out_covers_the_address_with_a_tag(tmp_path: Path) -> None:
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    tagged, listed_as = email_hash("ana+news@elm.example"), suppression.email_digest("ana+news@elm.example")
    assert tagged != listed_as
    suppression.put(conn, "acme", suppression.entry(reason="unsubscribe", address="ana@elm.example"))
    with conn:
        conn.execute("INSERT INTO person_ids (tenant, to_sha256, list_sha256, kind, id_sha256) VALUES "
                     "('acme', ?, ?, 'phone', ?)", (tagged, listed_as, "f" * 64))  # fmt: skip
    assert tagged in listed.stopped(conn) and tagged not in mail.stopped_digests(conn)
    conn.close()


def test_it_refuses_with_what_to_do_next_and_leaves_no_old_list(tmp_path: Path) -> None:
    code, said = run(tmp_path)
    assert (code, said) == (1, "missed-revenue: refused: nothing has been read from hubspot yet; run make crm-import "
                               "CRM=hubspot or make crm-sync CRM=hubspot first")  # fmt: skip
    assert "run make csv-import first" in run(tmp_path, "csv")[1]
    read(tmp_path, "hubspot", hubspot())
    assert run(tmp_path)[0] == 0
    folder = tmp_path / "crm" / "hubspot"
    for env, now, why in (({}, NOW + timedelta(days=8), f"last read on {NOW:%Y-%m-%d}, so the list would name deals"),
                          ({"HUBSPOT_PORTAL_ID": "42/../x"}, NOW, "HUBSPOT_PORTAL_ID must be a number")):  # fmt: skip
        code, said = run(tmp_path, env=env, now=now)
        assert code == 1 and why in said and not (folder / listed.CALL_LIST).exists()
        assert run(tmp_path)[0] == 0
    code, said = run(tmp_path, "salesforce", env={"SALESFORCE_INSTANCE_URL": "https://evil.test"})
    assert code == 1 and "instance URL must be" in said
    conn = warehouse.connect(folder / "warehouse.db")
    with conn:
        conn.execute("DELETE FROM crm_reads")
    conn.close()
    assert "read before the list needed activity dates; run make crm-import" in run(tmp_path)[1]
    (folder / "warehouse.db").write_bytes(b"not a database at all" * 99)
    assert run(tmp_path) == (1, "missed-revenue: refused: unexpected DatabaseError; check the files and disk, then run "
                                "it again")  # fmt: skip


def test_it_waits_for_no_import_or_erasure(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    with sync.lock(tmp_path / "crm" / "hubspot" / "sync.lock"):
        assert run(tmp_path)[0] == 1
    (tmp_path / "erasing.json").write_text("[]")
    code, said = run(tmp_path)
    assert code == 1 and "eras" in said


@pytest.mark.parametrize(("extra", "why"), [(["--quiet-days", "0"], "at least 1"), (["--tenant", " "], "names the business"),
                                            (["--quiet-days", "x"], "invalid int")])  # fmt: skip
def test_bad_options_are_refused(tmp_path: Path, extra: list[str], why: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        run(tmp_path, "hubspot", *extra)
    assert why in capsys.readouterr().err


def test_the_options_change_the_rules(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    code, said = run(tmp_path, "hubspot", "--quiet-days", "90", "--lost-after-days", "150", "--lead-days", "10")
    assert code == 0 and re.search(r"gone quiet: 0, worth no amounts", said) and rows(tmp_path) == [
        r for r in rows(tmp_path) if r["Check First"]]  # fmt: skip


def test_erasing_a_person_removes_the_list_and_their_first_listing(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    run(tmp_path)
    said: list[str] = []
    answers = iter(["ana@c3.example"])
    assert data_ops.run(["--out", str(tmp_path), "erase", "--tenant", "acme"], say=said.append,
                        ask=lambda _: next(answers)) == 0  # fmt: skip
    assert not any((tmp_path / "crm" / "hubspot" / f).exists() for f in listed.FILES)
    assert "hubspot:11" not in [r[0] for r in kept(tmp_path)]
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    assert [r["lead_id"] for r in warehouse.rows(conn, "leads")] == ["hubspot:12"]
    conn.close()


def test_a_sync_feeds_the_list_too(tmp_path: Path) -> None:
    said: list[str] = []
    assert crm_sync.main(["--crm", "salesforce", "--out", str(tmp_path)], env=ENV, transport=salesforce_org(),
                         say=said.append) == 0, said  # fmt: skip
    assert run(tmp_path, "salesforce")[0] == 0 and len(rows(tmp_path, "salesforce")) == 2
    hidden = reply(400, [{"errorCode": "INVALID_TYPE"}])
    assert crm_sync.main(["--crm", "salesforce", "--out", str(tmp_path), "--mode", "full"], env=ENV,
                         transport=salesforce_org(hidden), say=said.append) == 0  # fmt: skip
    assert any("leads: not read" in s for s in said)
    assert run(tmp_path, "salesforce")[0] == 0 and len(rows(tmp_path, "salesforce")) == 1  # no old copy of them
