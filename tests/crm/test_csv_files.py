"""CSV files as a CRM: each exporter's layout, how rows find their company, and what is refused rather than guessed.
Every company, person and address here is made up."""

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm
from gtm_stack.cli import crm_import
from gtm_stack.crm import csv_files
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data.sample_data import email_hash

HS_COMPANIES = """Record ID,Company name,Company owner,Create Date,Country/Region,Industry,Company Domain Name,Number of Employees
9001,Birch Labs,Jo Rep (jo@seller.example),2026-01-02 10:00,United States,COMPUTER_SOFTWARE,birch.example,120
9002,"Birch Labs, Inc.",Jo Rep,2026-01-03 10:00,,,www.birch.example,
9002,Again,,,,,,
,,,2026-01-03 10:00,,,,
"""
HS_CONTACTS = """Record ID,First Name,Last Name,Email,Job Title,Associated Company,Associated Company IDs
51,Ana,Ruiz,ana@birch.example,CFO,Birch Labs,9001
52,Ben,Ode,,CTO,Birch Labs,9001;9002
53,Cy,Poe,cy@gone.example,CEO,Gone Co,777
"""
HS_DEALS = """Record ID,Deal Name,Deal Stage,Amount,Close Date,Create Date,Associated Company IDs,Closed Lost Reason,Is Closed Won
71,A,Closed Won (Sales Pipeline),1200.50,2026-02-01 09:00,2026-01-05 09:00,9001,,true
72,B,Closed Lost (Sales Pipeline),,2026-02-01 09:00,2026-01-05 09:00,9002,Price,false
73,C,Discovery,500,2027-02-01 09:00,2026-01-05 09:00,9001;9002,,false
"""


def files(folder: Path, **contents: str | bytes) -> list[Path]:
    out = []
    for name, body in contents.items():
        path = folder / f"{name}.csv"
        path.write_bytes(body if isinstance(body, bytes) else body.encode())
        out.append(path)
    return out


def pull(folder: Path, *, mapping: dict[str, Any] | None = None, dates: str | None = None,
         **contents: str | bytes) -> tuple[crm.Import, list[str]]:  # fmt: skip
    fields = fieldmap.parse({"csv": mapping or {}}, "csv")
    return csv_files.pull(files(folder, **contents), mapping=fields, dates=dates)


def by_id(imp: crm.Import, table: str) -> dict[str, dict[str, Any]]:
    key = {"accounts": "account_id", "contacts": "contact_id", "opportunities": "opp_id"}[table]
    return {r[key].removeprefix("csv:"): r for r in imp.tables[table]}


def refused(folder: Path, **kw: Any) -> str:
    with pytest.raises(crm.ImportFailed) as err:
        pull(folder, **kw)
    assert err.value.kind == "bad_file"
    return str(err.value)


def test_hubspot_exports_link_by_id_and_keep_every_listed_company(tmp_path: Path) -> None:
    imp, notes = pull(tmp_path, companies=HS_COMPANIES, contacts=HS_CONTACTS, deals=HS_DEALS)
    accounts = by_id(imp, "accounts")
    assert set(accounts) == {"9001", "9002", "777"}  # 777 is in no companies file: made from the contact's row
    assert accounts["9001"] | {"source_ids": ""} == {
        "account_id": "csv:9001", "domain": "birch.example", "name": "Birch Labs",
        "segment_id": "industry=computer_software", "employees": 120, "region": "United States",
        "owner_id": "csv:owner:jo-rep", "source_ids": "", "merged_into": None, "deleted_in_crm_at": None}  # fmt: skip
    contacts = by_id(imp, "contacts")
    assert contacts["51"]["account_id"] == "csv:9001" and contacts["51"]["role"] == "CFO"
    assert contacts["51"]["email_hash"] == email_hash("ana@birch.example") and contacts["53"]["account_id"] == "csv:777"
    deals = by_id(imp, "opportunities")
    assert [(d["stage"], d["outcome"], d["amount"], d["account_id"]) for d in deals.values()] == [
        ("closed", "won", 1200, "csv:9001"), ("closed", "lost", None, "csv:9002"), ("Discovery", None, 500, "csv:9001")]
    assert deals["72"]["loss_reason"] == "Price" and deals["73"]["closed_at"] is None
    assert deals["71"]["created_at"] == "2026-01-05T09:00:00Z"
    assert "  accounts left out: 1 (duplicate id)" in notes and "  accounts left out: 1 (no name or website)" in notes
    assert "  contacts left out: 1 (no email)" in notes


def test_contacts_and_deals_alone_make_their_companies_by_id(tmp_path: Path) -> None:
    imp, notes = pull(tmp_path, contacts=HS_CONTACTS, deals=HS_DEALS)
    accounts = by_id(imp, "accounts")
    assert {k: (a["name"], a["domain"]) for k, a in accounts.items()} == {
        "9001": ("Birch Labs", "birch.example"), "777": ("Gone Co", "gone.example"), "9002": ("", "")}
    assert "  3 companies made from people's or deals' rows, because no companies file lists them" in notes
    assert "  2 of them took their website from a contact's work email" in notes


def test_salesforce_report_and_data_loader_exports(tmp_path: Path) -> None:
    report = ('"Account ID","Account Name","Website","Employees","Account Owner"\n'
              '"001A0000012AbCd","Café Birch","birch.example","1,200","Jo Rep"\n\n\n'
              '"Confidential Information - Do Not Distribute"\n"Copyright (c) 2000-2026 salesforce.com, inc."\n'
              '"Grand Totals (1 record)","","","",""\n').encode("cp1252")  # fmt: skip
    loader = ('"ID","ACCOUNTID","NAME","STAGENAME","AMOUNT","ISCLOSED","ISWON","CREATEDDATE","CLOSEDATE"\n'
              '"006A0000012AbCdIAK","001A0000012AbCdIAK","Big","Signed","10","true","true",'
              '"2026-01-05T09:00:00.000Z","2026-02-01"\n')  # fmt: skip
    imp, notes = pull(tmp_path, accounts=report, opps=loader)
    assert by_id(imp, "accounts")["001A0000012AbCd"]["name"] == "Café Birch"
    assert by_id(imp, "accounts")["001A0000012AbCd"]["employees"] == 1200
    deal = by_id(imp, "opportunities")["006A0000012AbCd"]
    assert (deal["account_id"], deal["outcome"]) == ("csv:001A0000012AbCd", "won")
    assert any("accounts.csv: 3 rows left out" in n and "first at row 5" in n for n in notes)
    assert any("accounts.csv: not UTF-8" in n for n in notes)


def test_clay_tables_carry_size_bands_and_signal_dates(tmp_path: Path) -> None:
    companies = "Name,Domain,Industry,Size,Country,Funding Date\nBirch,birch.example,Software,51-200,US,2026-11-02\n"
    people = ("First Name,Full Name,Job Title,Company Domain,Work Email,Verified\n"
              "Ana,Ana Ruiz,CFO,birch.example,ana@birch.example,2026-12-01\n")  # fmt: skip
    imp, _ = pull(tmp_path, companies=companies, people=people,
                  mapping={"fields": {"funding_at": ["Funding Date"], "verified_at": ["Verified"]}})  # fmt: skip
    account = by_id(imp, "accounts")["companies-row-2"]
    assert (account["name"], account["employees"]) == ("Birch", 51)
    assert imp.tables["signals"][0]["seen_at"] == "2026-11-02T00:00:00Z"
    contact = by_id(imp, "contacts")["people-row-2"]
    assert contact["account_id"] == "csv:companies-row-2" and contact["last_verified_at"] == "2026-12-01T00:00:00Z"


def test_a_plain_lead_list_with_a_title_row_makes_companies_and_drops_a_repeated_person(tmp_path: Path) -> None:
    leads = ("Q4 leads;;;;\nContact;Company;Email;Website;Phone\n"
             "Di;Cobalt;;n/a;\n"
             "Ana;Birch Labs;ana@birch.example;https://www.birch.example;\n"
             "Ben;Birch Labs, Inc.;ben@birch.example, b2@birch.example;;\n"
             "Cy;Cobalt;cy@gmail.com;facebook.com/cobalt;\n"
             "Cy;Cobalt;CY@gmail.com;;\n"
             ";;;;\n"
             "Ed;;ed@drift.example;;\n"
             "Fay;;fay@gmail.com;;\n")  # fmt: skip
    imp, notes = pull(tmp_path, leads=leads)
    assert {k: (a["name"], a["domain"]) for k, a in by_id(imp, "accounts").items()} == {
        "leads-row-4": ("Birch Labs", "birch.example"), "leads-row-3": ("Cobalt", ""),
        "leads-row-9": ("", "drift.example")}  # fmt: skip
    assert {k: c["account_id"] for k, c in by_id(imp, "contacts").items()} == {
        "leads-row-4": "csv:leads-row-4", "leads-row-5": "csv:leads-row-4", "leads-row-6": "csv:leads-row-3",
        "leads-row-9": "csv:leads-row-9", "leads-row-10": ""}  # fmt: skip
    assert "  contacts left out: 1 (same email)" in notes and "  contacts left out: 1 (no email)" in notes


def test_a_crm_export_wins_over_a_lead_lists_copy_of_the_same_person(tmp_path: Path) -> None:
    imp, _ = pull(tmp_path, a_list="Email,Company\nana@birch.example,Birch Labs\n", contacts=HS_CONTACTS)
    assert set(by_id(imp, "contacts")) == {"51", "53"}


def test_a_row_that_fits_two_companies_is_left_unlinked(tmp_path: Path) -> None:
    companies = "Company,Website\nBirch,birch.example\nBirch,birch.example\nCobalt,cobalt.example\nCobalt,cobalt2.example\n"
    people = ("Email,Company,Website\na@x.example,Birch,birch.example\nb@cobalt2.example,Cobalt,\n"
              "c@gmail.com,Cobalt,\nd@cobalt.example,Other Name,\n")  # fmt: skip
    imp, notes = pull(tmp_path, companies=companies, people=people)
    assert [c["account_id"] for c in by_id(imp, "contacts").values()] == [
        "csv:companies-row-2", "csv:companies-row-5", "", "csv:people-row-5"]
    assert "  1 rows fit more than one company, or name one id with another company's address, so they were left unlinked (records_to_fix.csv)" in notes


def test_one_name_at_two_domains_stays_two_companies(tmp_path: Path) -> None:
    people = ("Email,Company,Website\na@summit.example,Summit,\nb@summithealth.example,Summit,\n"
              "c@gmail.com,Peak,peak.example\nd@gmail.com,Peak,peak.test\ne@gmail.com,Vale,\nf@vale.example,Vale,\n")  # fmt: skip
    imp, _ = pull(tmp_path, people=people)
    assert sorted((a["name"], a["domain"]) for a in by_id(imp, "accounts").values()) == [
        ("Peak", "peak.example"), ("Peak", "peak.test"), ("Summit", "summit.example"),
        ("Summit", "summithealth.example"), ("Vale", "vale.example")]  # fmt: skip


def test_a_lead_list_with_deals_gives_all_three_records(tmp_path: Path) -> None:
    rows = ("Company,Email,Stage,Amount,Close Date\nBirch,ana@birch.example,Won,$1.5M,\n"
            "Cobalt,cy@cobalt.example,Signed,USD 200,\nDrift,di@drift.example,,,\n")  # fmt: skip
    imp, _ = pull(tmp_path, leads=rows, mapping={"stages": {"Signed": "Closed Won"}})
    deals = by_id(imp, "opportunities")
    assert [d["outcome"] for d in deals.values()] == ["won", "won"] and deals["leads-row-3"]["amount"] == 200
    assert deals["leads-row-2"]["created_at"] == ""  # kept: a dropped deal would make a customer look like a prospect
    assert imp.blanked["opportunities.amount"] == 1 and len(imp.tables["contacts"]) == 3


def test_closed_without_saying_won_or_lost_stays_open_and_is_reported(tmp_path: Path) -> None:
    deals = ("Deal,Company,Stage,Closed\nA,Birch,Signed (EU (West)),1\nB,Birch,6 - Closed Won,1\n"
             "C,Birch,Closed Lost - Price,1\n")  # fmt: skip
    imp, notes = pull(tmp_path, deals=deals)
    assert [d["outcome"] for d in imp.tables["opportunities"]] == [None, "won", "lost"]
    assert any(n.startswith("  1 deals are marked closed but not won or lost") for n in notes)
    imp, _ = pull(tmp_path, deals=deals, mapping={"stages": {"Signed": "Closed Won"}})
    assert imp.tables["opportunities"][0]["outcome"] == "won"


@pytest.mark.parametrize(("header", "has"), [
    ("Id,AccountId,Name,StageName,CloseDate,ContactId", ("companies", "deals")),  # Data Loader, no Amount
    ("Company,Stage,Close Date,Owner", ("companies", "deals")), ("Company,Stage", ("companies",)),
    ("Name,Job Title,Company,Phone", ("companies", "contacts")), ("Name,Job Title,Website", ("companies", "contacts")),
    ("Name,Company,Phone", ("companies", "contacts")), ("Name,Phone", ("companies",)),
    ("Account: Account Name,Account: Website,Contact: Email", ("companies", "contacts"))])  # fmt: skip
def test_the_header_decides_what_rows_hold(header: str, has: tuple[str, ...]) -> None:
    cols, got = csv_files.columns(header.split(","), fieldmap.default("csv"))
    assert got == has
    if "Name,Job Title,Website" in header or "StageName" in header:
        assert "name" not in cols  # a person's or a deal's name is never a company's


def test_a_clay_company_table_with_contacts_added_keeps_the_company_name(tmp_path: Path) -> None:
    imp, _ = pull(tmp_path, t="Name,Domain,Full Name,Find Work Email,Final Email\n"
                  "Birch,birch.example,Ana Ruiz,No email found,Ana <ana@birch.example>\n")  # fmt: skip
    assert imp.tables["accounts"][0]["name"] == "Birch"
    assert imp.tables["contacts"][0]["email_hash"] == email_hash("ana@birch.example")


def test_another_tools_company_ids_link_by_what_the_row_says(tmp_path: Path) -> None:
    people = ("Email,Company,Company ID\na@birch.example,Birch Labs,1441\nb@gmail.com,,1441\n"
              "c@cedar.example,Cedar,9001\nd@gmail.com,,555\n")  # fmt: skip
    imp, _ = pull(tmp_path, companies=HS_COMPANIES, people=people)
    assert [c["account_id"] for c in by_id(imp, "contacts").values()] == [
        "csv:9001", "csv:9001", "csv:people-row-4", "csv:555"]  # 555 is nowhere, so the checks count it
    assert set(by_id(imp, "accounts")) == {"9001", "9002", "people-row-4"}
    listed = "Company,Website\nBirch Labs,birch.example\n"  # no ids, beside a CRM's contacts that have them
    imp, _ = pull(tmp_path, listed=listed, contacts=HS_CONTACTS)
    assert set(by_id(imp, "accounts")) == {"listed-row-2", "777"}


LISTED = "Record ID,Company name,Company Domain Name\n1,Birch,birch.example\n2,Cobalt,cobalt.example\n"


def test_an_id_no_companies_file_lists_never_moves_people_to_another_company(tmp_path: Path) -> None:
    head = "Email,Associated Company IDs\n"
    # One company behind the id: a webmail address goes with the others, an address at another domain is left for a person.
    imp, notes = pull(tmp_path, companies=LISTED, people=head + "a@birch.example,999\nb@gmail.com,999\nc@strange.example,999\n")
    at = [c["account_id"] for c in by_id(imp, "contacts").values()]
    assert at == ["csv:1", "csv:1", ""] and any(n.startswith("  1 rows fit more than one company, or name") for n in notes)
    # Two companies: the id says nothing.
    imp, _ = pull(tmp_path, companies=LISTED, people=head + "b@gmail.com,999\na@birch.example,999\nc@cobalt.example,999\n")
    assert [c["account_id"] for c in by_id(imp, "contacts").values()] == ["", "csv:1", "csv:2"]
    # Nobody's company is listed: the first makes it, and another domain is not joined to it.
    imp, _ = pull(tmp_path, companies=LISTED, people=head + "x@new.example,999\ny@new.example,999\nz@other.example,999\n")
    assert [c["account_id"] for c in by_id(imp, "contacts").values()] == ["csv:999", "csv:999", ""]


@pytest.mark.parametrize(("cell", "want"), [
    ("ana p1@birch.example", None), ("ana\u00a0p1@birch.example", None), ("ana p1@birch.example, x@birch.example", None),
    ("Ana Ruiz <ana@birch.example>", "ana@birch.example"), ("mailto:ana@birch.example", "ana@birch.example"),
    (" ana@birch.example (valid)", "ana@birch.example"), ("Work: ana@birch.example", "ana@birch.example"),
    ("ana@birch.example ben@birch.example", "ana@birch.example")])  # fmt: skip
def test_words_run_into_an_address_give_no_address(tmp_path: Path, cell: str, want: str | None) -> None:
    imp, _ = pull(tmp_path, people=f'Company,Email\nBirch,"{cell}"\n')
    assert [c["email_hash"] for c in imp.tables["contacts"]] == ([email_hash(want)] if want else [])


def test_a_signal_counts_only_with_a_source_that_is_about_the_company(tmp_path: Path) -> None:
    rows = ("Company,Website,Raised,Source URL,Confirmed Source Domain\n"
            "Birch,birch.example,2026-11-02,https://news.birch.example/a https://birch.example/b,\n"
            "Cobalt,cobalt.example,2026-11-02,https://cobalt.test/news,\n"
            "Drift,drift.example,2026-11-02,https://paper.example/drift,paper.example\n"
            "Elm,elm.example,2026-11-02,https://paper.example/elm,other.example\n"
            "Fern,fern.example,2026-11-02,,\n"
            "Iris,iris.example,2026-11-02,https://iris.example/a https://iris.test/b,\n")  # fmt: skip
    imp, notes = pull(tmp_path, t=rows, mapping={"fields": {"funding_at": ["Raised"]}})
    names = {a["account_id"]: a["name"] for a in imp.tables["accounts"]}
    assert [names[s["account_id"]] for s in imp.tables["signals"]] == ["Birch", "Drift", "Fern"]
    note = next(n for n in notes if "signals were left out" in n)
    assert note.startswith("  3 rows'") and "t-row-3, t-row-5, t-row-7." in note
    _, notes = pull(tmp_path, t="Company,Raised\nBirch,2026-11-02\n", mapping={"fields": {"funding_at": ["Raised"]}})
    assert any(n.startswith("  signals have no source column") for n in notes)


def test_two_signals_in_one_row_are_left_out_as_one_row(tmp_path: Path) -> None:
    rows = "Company,Website,Raised,Hired,Source URL\nBirch,birch.example,2026-11-02,2026-11-03,https://birch.test/a\n"
    imp, notes = pull(tmp_path, t=rows, mapping={"fields": {"funding_at": ["Raised"], "hiring_at": ["Hired"]}})
    assert imp.tables["signals"] == [] and any(n.startswith("  1 rows' signals") for n in notes)


@pytest.mark.parametrize(("website", "source", "confirmed", "fits"), [
    ("https://www.birch.example", "https://birch.example/x", None, True), ("birch.example", None, None, True),
    ("birch.example", "https://birch.test/x", None, False), ("birch.example", "https://birch.co.uk/x", None, False),
    (None, "https://birch.example/x", None, False), ("birch.example", "a news story", None, False),
    # A site many companies share is nobody's own, and a yes covers only the domain it names.
    ("linkedin.com/company/birch", "https://linkedin.com/company/other", None, False),
    ("birch.example", "https://birch.test/x", "https://birch.test", True),
    ("birch.example", "https://birch.example@birch.test/x", None, False)])  # fmt: skip
def test_what_makes_a_source_fit(website: str | None, source: str | None, confirmed: str | None, fits: bool) -> None:
    assert crm.source_fits(website, source, confirmed) is fits


def test_two_names_on_one_domain_stay_two_companies(tmp_path: Path) -> None:
    imp, _ = pull(tmp_path, leads="Company,Email,Website\nBirch Dental,a@group.example,\nCedar Dental,b@group.example,\n"
                  "Joe Pizza,c@gmail.com,tiktok.com/@joe\nAnn Florist,d@gmail.com,tiktok.com/@ann\n")  # fmt: skip
    assert {(a["name"], a["domain"]) for a in imp.tables["accounts"]} == {
        ("Birch Dental", "group.example"), ("Cedar Dental", "group.example"), ("Joe Pizza", ""), ("Ann Florist", "")}


def test_two_files_that_number_their_rows_the_same_keep_both_records(tmp_path: Path) -> None:
    a = "ID,Company,Website\n1,Birch,birch.example\n1,Birch,birch.example\n"
    imp, _ = pull(tmp_path, a=a, b="ID,Company,Website\n1,Cedar,cedar.example\n2,Birch,\n",
                  p="ID,Email\n1,x@birch.example\n", q="ID,Email\n1,y@birch.example\n", r="ID,Email\n1,x@birch.example\n")  # fmt: skip
    assert set(by_id(imp, "accounts")) == {"1", "b-row-2", "2"} and set(by_id(imp, "contacts")) == {"1", "q-row-2"}
    assert imp.counts["accounts:skipped:duplicate_id"] == 1 and imp.counts["contacts:skipped:duplicate_id"] == 1


def test_an_address_used_as_an_id_is_hashed(tmp_path: Path) -> None:
    imp, _ = pull(tmp_path, c="ID,Company Name,Employees\nbob@solo.example,Solo,many\n")
    assert imp.tables["accounts"][0]["account_id"] == f"csv:{email_hash('bob@solo.example')[:16]}"
    assert imp.blanked["accounts.employees"] == 1 and "bob" not in str(imp.blanked_ids)


def test_unused_columns_and_a_missing_email_column_are_named(tmp_path: Path) -> None:
    extra = ",".join(f"Extra {i}" for i in range(17))
    _, notes = pull(tmp_path, p=f"First Name,Company,Stage,{extra}\nAna,Birch,Cold\n")
    assert notes[0] == "  p.csv: 1 rows of companies and contacts; read name"
    assert "First Name, Extra 0" in notes[1] and notes[1].endswith("Extra 13 and 3 more")
    assert "no email column found" in notes[2]


@pytest.mark.parametrize(("raw", "order", "want"), [
    ("12/22/2026", "mdy", "2026-12-22T00:00:00Z"), ("22.12.26", "dmy", "2026-12-22T00:00:00Z"),
    ("12/22/2026, 2:41 PM", "mdy", "2026-12-22T14:41:00Z"), ("12/22/2026 12:05:09 am", "mdy", "2026-12-22T00:05:09Z"),
    ("12/22/2026 14:41 PM", "mdy", None), ("22/12/2026", "mdy", None), ("Dec 22, 2026", None, "2026-12-22T00:00:00Z"),
    ("2026/12/22", None, "2026-12-22T00:00:00Z"), ("next week", None, None)])  # fmt: skip
def test_dates(raw: str, order: str | None, want: str | None) -> None:
    assert csv_files.read_date(raw, order) == want


def test_a_files_own_dates_settle_the_order_and_an_unclear_file_is_refused(tmp_path: Path) -> None:
    head = "Deal Name,Company,Create Date\n"
    clear = head + "A,Birch,03/04/2026\nB,Birch,22/04/2026\nC,Birch,05/05/2026\n"
    imp, _ = pull(tmp_path, deals=clear)
    assert by_id(imp, "opportunities")["deals-row-2"]["created_at"] == "2026-04-03T00:00:00Z"
    unclear = head + "A,Birch,03/04/2026\n"
    assert refused(tmp_path, deals=unclear) == ("deals.csv: its dates (like 03/04/2026) could be month first or day "
                                                "first; add --dates mdy or --dates dmy")  # fmt: skip
    assert "add --dates" in refused(tmp_path, deals=clear + "D,Birch,04/22/2026\n")
    imp, _ = pull(tmp_path, deals=unclear, dates="mdy")
    assert by_id(imp, "opportunities")["deals-row-2"]["created_at"] == "2026-03-04T00:00:00Z"
    # What a file shows wins over --dates, which is only for a file that shows nothing.
    imp, _ = pull(tmp_path, deals=clear, dates="mdy")
    assert by_id(imp, "opportunities")["deals-row-2"]["created_at"] == "2026-04-03T00:00:00Z"
    imp, _ = pull(tmp_path, people="Email,Created\na@b.example,03/04/2026\n")  # a date nothing reads is no question
    assert len(imp.tables["contacts"]) == 1


@pytest.mark.parametrize(("raw", "want"), [("$1,200.50", "1200.50"), ("1.200,50 €", "1200.50"), ("1 200", "1200"),
                                           ("EUR 12,5", "12.5"), ("1.200", "1200"), ("0.125", "0.125"),
                                           ("1.5M", "1.5M"), ("1.250,000", "1.250,000"), ("-40", "-40"), ("tbd", "tbd")])  # fmt: skip
def test_money(raw: str, want: str) -> None:
    assert csv_files.money(raw) == want


@pytest.mark.parametrize(("raw", "want"), [("51-200", "51"), ("10,001+", "10001"), ("11-50 employees", "11"),
                                           ("1,001 to 5,000", "1001"), ("many", "many")])  # fmt: skip
def test_headcount(raw: str, want: str) -> None:
    assert csv_files.headcount(raw) == want


def test_an_owner_is_a_name_never_an_address() -> None:
    assert [csv_files.owner_key(o) for o in ("Jane Doe", "jane@acme.example", "(jo)", "!!", None)] == [
        "jane-doe", "jane", "jo", None, None]  # fmt: skip


def test_rows_with_more_cells_than_the_header_are_left_out(tmp_path: Path) -> None:
    imp, notes = pull(tmp_path, c="Company,Website\nBirch,Inc.,birch.example\nCobalt,cobalt.example,\n")
    assert set(by_id(imp, "accounts")) == {"c-row-3"}
    assert any("1 rows left out" in n and "first at row 2" in n for n in notes)


def test_utf16_tab_files_read(tmp_path: Path) -> None:
    imp, _ = pull(tmp_path, c="Company\tWebsite\nBücher\tbirch.example\n".encode("utf-16"))
    assert by_id(imp, "accounts")["c-row-2"]["name"] == "Bücher"


@pytest.mark.parametrize(("body", "says"), [
    (b"PK\x03\x04", "is an Excel or zip file"), (b"\x81\x8d", "is not a text file"),
    (b"", "has no column this import knows"), (b"Kessel Bakery,Springfield\n", "has no column this import knows"),
    (b'Company,Website\n"Birch,birch.example\n', "has a broken quote"),
    (b"Record ID,Company\n1.23457E+11,Birch\n", "a spreadsheet rounded its record ids"),
    (b"Company,Website\n" + b'"' + b"x" * 1_000_001 + b'",\n', "has a broken quote")])  # fmt: skip
def test_a_file_that_cant_be_read_safely_is_refused(tmp_path: Path, body: bytes, says: str) -> None:
    message = refused(tmp_path, c=body)
    assert says in message and "Kessel" not in message


def test_a_bad_file_list_is_refused(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    for paths, says in (([], "no CSV files given"), ([tmp_path / "sub"], "no CSV files given"),
                        ([tmp_path / "gone.csv"], "can't be read"),
                        ([tmp_path / "a.csv", tmp_path / "sub" / "a.csv"], "two files are both named a.csv")):  # fmt: skip
        with pytest.raises(crm.ImportFailed, match=says):
            csv_files.pull(paths)


def test_a_mapped_column_no_file_has_is_refused(tmp_path: Path) -> None:
    assert refused(tmp_path, c="Company\nBirch\n", mapping={"fields": {"email": ["Mail 2"]}}) == (
        "no file has a column the mapping file names for email")


def test_csv_import_scores_a_folder_and_shows_no_record_text(tmp_path: Path) -> None:
    drop = tmp_path / "drop"
    drop.mkdir()
    files(drop, companies=HS_COMPANIES, contacts=HS_CONTACTS, deals=HS_DEALS + "74,D,Won,abc,,2026-01-05,9001,,\n",
          more="Email,Company ID\nzed@gmail.com,888\n")
    said: list[str] = []
    args = ["--crm", "csv", "--out", str(tmp_path / "out"), "--files", str(drop)]
    assert crm_import.main(args, say=said.append) == 0
    out = tmp_path / "out" / "crm" / "csv"
    merges = (out / "proposed_merges.csv").read_text(encoding="utf-8-sig")
    assert ",merge,csv:9001," in merges and "csv:9002" in merges
    assert "contact,csv:more-row-2,,,,not linked to a company that was read" in (out / "records_to_fix.csv").read_text("utf-8-sig")
    assert (out / "scorecard.md").read_text(encoding="utf-8").startswith("CSV import: ")
    text = "\n".join(said)
    assert "opportunities.amount in 1 record(s), left empty; fix in the file: csv:74" in text
    assert not any(x in text for x in ("Birch", "ana@", "Ruiz", "birch.example"))
    assert json.loads((tmp_path / "out/health/crm-import-csv-latest.json").read_text())["ok"] is True
    raw = (out / "warehouse.db").read_bytes()
    assert b"ana@birch.example" not in raw and b"Ruiz" not in raw
    conn = sqlite3.connect(out / "warehouse.db")
    assert conn.execute("SELECT count(*) FROM accounts").fetchone()[0] == 3
    conn.close()


def test_a_refused_import_keeps_the_last_one_and_says_why(tmp_path: Path) -> None:
    good, bad = files(tmp_path, good="Company\nBirch\n", bad="x\ny\n")
    said: list[str] = []
    args = ["--crm", "csv", "--out", str(tmp_path / "out"), "--files"]
    assert crm_import.main([*args, str(good)], say=said.append) == 0
    before = (tmp_path / "out/crm/csv/warehouse.db").read_bytes()
    assert crm_import.main([*args, str(bad)], say=said.append) == 1
    assert said[-1].startswith("crm-import: FAILED: bad.csv has no column")
    assert (tmp_path / "out/crm/csv/warehouse.db").read_bytes() == before
    health = json.loads((tmp_path / "out/health/crm-import-csv-latest.json").read_text())
    assert health["ok"] is False and health["detail"] == "import failed: bad_file"
    assert crm_import.main(["--mapping", str(tmp_path / "none.toml"), *args, str(good)], say=said.append) == 1
    assert said[-1] == "crm-import: FAILED: mapping file none.toml can't be read"


def test_files_go_only_with_csv(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        crm_import.main(["--crm", "hubspot", "--out", str(tmp_path), "--files", "a.csv"])
