"""The page's results screen, as the person who opens it reads it. Made-up records only."""

from __future__ import annotations

import contextlib
import csv
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.cli import missed_revenue, page, page_results, totals
from gtm_stack.cli.page_work import Work
from gtm_stack.data import warehouse
from gtm_stack.outbound.monthly import Deal, Fix, Fixes
from gtm_stack.revenue import listed
from tests.cli.page_browser import Person, Seen
from tests.cli.test_missed_revenue import hubspot, read
from tests.cli.test_page_clean import Business, refused
from tests.cli.test_page_files import brought
from tests.outbound.monthly_world import at


def person(out: Path) -> Person:
    return Person(page.App(Work("acme", out, out / "warehouse.db", {})))


def tiles(seen_html: bytes) -> dict[str, tuple[str, str]]:
    """Each tile's number and the line under it, by its label."""
    out = {}
    for one in re.findall(r'<div class="tile(?: [a-z]+)?">(.*?)</div>', seen_html.decode()):
        label, rest = one.split("<b>")
        number, more = rest.split("</b>")
        out[label] = number, Seen(more).text
    return out


def shown(p: Person) -> dict[str, tuple[str, str]]:
    r = p.get("/results")
    assert r.status == 200
    Seen(r.body.decode())  # every tag is closed
    return tiles(r.body)


def one(t: totals.Totals) -> str:
    return page_results.screen([t], ["hubspot"])


# --- from the first read to a cleaned CRM ----------------------------------------------------------------------------


def test_before_anything_is_read_it_says_so(tmp_path: Path) -> None:
    p = person(tmp_path)
    assert "/results" not in p.see().links
    assert "Nothing yet. Bring in your customers first." in p.see("/results").text
    assert refused(p.post("/results/look", {"crm": "hubspot"}), 400, "Bring in your customers first")


def test_the_button_finds_the_deals_and_the_screen_says_what_they_are_worth(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    p = person(tmp_path)
    assert refused(p.get("/results/list?crm=hubspot"), 404, "no list yet")
    assert shown(p) == {"Duplicates merged": ("No cleanup yet", ""), "Deals nobody is working": ("Not looked for yet", "")}
    form = p.see("/results").form("/results/look")
    assert form["fields"] == {"crm": "hubspot"}
    r = p.press(form)
    assert (r.status, r.headers["Location"]) == (303, "/results")
    p.wait()
    r = p.get("/results")
    got = tiles(r.body)
    assert got["Lost deals worth another try"] == ("1", "$30,000")
    assert got["Open deals gone quiet"] == ("2", "$12,000, and 1 with no amount in the CRM")
    assert got["Leads nobody followed up with"] == ("1", "")
    today = page_results.day(datetime.now().astimezone())
    assert got["Of those deals, won since"] == ("0", f"HubSpot as read on {today}")
    seen = Seen(r.body.decode())
    assert "1 lost deal worth another try: $30,000." in seen.text and "duplicates merged." not in seen.text
    assert f"The newest list, from {today}, has 4 to call. 1 more to check first." in seen.text
    assert "check each record before you call" in seen.text  # no "do not call" field was read
    assert seen.tables[0][1] == [f"{datetime.now():%B %Y}", *["No cleanup"] * 3, "1 ($30,000)",
                                 "2 ($12,000)", "1"]  # fmt: skip
    r = p.get("/results/list?crm=hubspot")
    assert r.headers["Content-Disposition"].startswith('attachment; filename="missed_revenue.csv"')
    assert len(list(csv.DictReader(r.body.decode("utf-8-sig").splitlines()))) == 5
    again = p.see("/results").form("/results/look")  # looking twice counts nothing twice
    p.press(again)
    p.wait()
    assert shown(p) == got


def test_it_says_that_it_is_done_and_that_it_is_working(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    read(tmp_path, "hubspot", hubspot())
    p, hold, real = person(tmp_path), threading.Event(), missed_revenue.main

    def slow(*a: Any, **kw: Any) -> int:
        hold.wait(10)
        return real(*a, **kw)

    monkeypatch.setattr(missed_revenue, "main", slow)
    p.press(p.see("/results").form("/results/look"))
    try:
        seen = p.see("/results")
        assert "Looking for deals nobody is working" in seen.text and any(t == "meta" and "http-equiv" in a for t, a in seen.tags)
        assert refused(p.post("/results/look", {"crm": "hubspot"}), 409, "still working")
    finally:
        hold.set()
    while p.app.work.running():
        time.sleep(0.001)
    assert "Done looking." in p.see("/results").text and "Done looking." not in p.see("/results").text


@pytest.mark.parametrize(("sql", "says"), [
    ("UPDATE crm_reads SET at = '2020-01-01T00:00:00Z'",
     "since. Read HubSpot again on the first page, then look again."),
    ("DROP TABLE crm_reads", "check the files and disk")])  # fmt: skip
def test_a_look_that_is_refused_says_why_in_the_pages_words(tmp_path: Path, sql: str, says: str) -> None:
    read(tmp_path, "hubspot", hubspot())
    p = person(tmp_path)
    with contextlib.closing(warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")) as conn:
        conn.execute(sql)
        conn.commit()
    p.post("/results/look", {"crm": "hubspot"})
    while p.app.work.running():
        time.sleep(0.001)
    if "DROP" in sql:
        assert p.app.work.bad and says in p.app.work.said
        return
    text = p.see("/results").text
    assert says in text and "make " not in text and "Not looked for yet" in text


@pytest.mark.parametrize("crm", ["", "acme", "../hubspot", "../crm/hubspot", "salesforce"])
def test_only_a_crm_that_was_read_can_be_asked_for(tmp_path: Path, crm: str) -> None:
    read(tmp_path, "hubspot", hubspot())
    for folder in ("crm", "crm/hubspot"):
        (tmp_path / folder / "missed_revenue.csv").write_text("secret", encoding="utf-8")
    p = person(tmp_path)
    assert refused(p.post("/results/look", {"crm": crm}), 400, "Bring in your customers first")
    assert refused(p.get(f"/results/list?crm={crm}"), 404, "no list yet")
    assert refused(p.get("/results/list"), 404, "no list yet")


def test_a_real_cleanup_shows_what_it_did(tmp_path: Path) -> None:
    biz = Business(tmp_path)
    assert "/results" in biz.p.see().links
    biz.ready("yes", "yes", c5="Las Vegas")
    assert shown(biz.p)["Duplicates merged"] == ("No cleanup yet", "")  # ready is not done
    biz.p.press(biz.sure().form("/clean"), phrase="MERGE 2 AND CHANGE 1")
    biz.p.wait()
    got = shown(biz.p)
    assert got["Duplicates merged"] == ("2", "2 companies")
    assert (got["Blanks filled in"], got["Values corrected"]) == (("0", ""), ("1", ""))
    assert "2 duplicates merged." in biz.p.see("/results").text


def test_cleaned_files_are_called_copies_and_have_no_deals_to_follow(tmp_path: Path) -> None:
    p = brought(tmp_path)
    text = p.see("/results").text
    assert "What was cleaned in the clean copies of your files" in text and "Results: your files" in text
    p.press(p.see("/results").form("/results/look"))
    p.wait()
    seen = p.see("/results")
    assert "Deals in files can't be followed" in seen.text and "won since" not in seen.text and "Not looked" not in seen.text


# --- the words, one case at a time -----------------------------------------------------------------------------------


def day(text: str) -> Any:
    return datetime.fromisoformat(at(text)).date()


def test_what_is_not_known_is_not_a_zero() -> None:
    fixes = Fixes([Fix(day("12-05"), "merged", "accounts", "1")], why="write-back was disconnected")
    got = tiles(one(totals.Totals("hubspot", fixes)).encode())
    assert got["Duplicates merged"] == ("1", "1 company")
    assert got["Blanks filled in"][0] == got["Values corrected"][0] == "Not measured"
    seen = Seen(one(totals.Totals("hubspot", fixes)))
    assert "Not measured: write-back was disconnected." in seen.text and "1 duplicate merged." in seen.text
    assert seen.tables[0][1][:4] == ["December 2026", "1", "Not measured", "Not measured"] and seen.tables[0][1][4:] == ["Not looked"] * 3


def test_a_change_nobody_checked_is_named_and_not_counted() -> None:
    fixes = Fixes([Fix(day("12-05"), "unsure", "accounts", str(i)) for i in range(2)])
    html = one(totals.Totals("hubspot", fixes))
    assert tiles(html.encode())["Duplicates merged"] == ("0", "")
    assert "2 more changes still to be checked in the CRM, so not counted here." in Seen(html).text


def test_the_kinds_merged_and_the_deals_won_are_named() -> None:
    fixes = Fixes([Fix(day("12-05"), "merged", o, str(i)) for i, o in enumerate(
        ("contacts", "contacts", "opportunities", "accounts", "leads"))])  # fmt: skip
    t = totals.Totals("salesforce", fixes, looked=True, won=[Deal("1", "", 1200, "won", "EUR"), Deal("2", "", 5, "won")],
                      read=datetime.fromisoformat("2026-12-20T20:00:00+00:00"))  # fmt: skip
    got = tiles(one(t).encode())
    assert got["Duplicates merged"] == ("5", "1 company, 2 contacts, 1 lead, 1 deal")
    assert got["Of those deals, won since"] == ("2", "EUR 1,200 + $5. Salesforce as read on December 20, 2026")
    assert got["Lost deals worth another try"] == ("0", "")


def test_a_list_from_files_shows_its_own_sums() -> None:
    n = totals.Newest(datetime.fromisoformat("2026-12-20T20:00:00+00:00"), {"quiet": 3, "lost": 2, "new_lead": 1500},
                      {"quiet": {"USD": 1000, "EUR": 7}, "lost": {}, "new_lead": {}}, 0, True)  # fmt: skip
    html = one(totals.Totals("csv", Fixes(none="x"), looked=True, newest=n))
    got = tiles(html.encode())
    assert got["Open deals gone quiet"] == ("3", "EUR 7 + $1,000")
    assert got["Lost deals worth another try"] == ("2", "no amount in the CRM")
    assert got["Leads nobody followed up with"] == ("1,500", "")
    text = Seen(html).text
    assert "2 lost deals worth another try." in text  # and no sum, since none is known
    assert "has 1,505 to call. Download" in text and "check first" not in text and "check each record" not in text
    assert "Month by month" not in text and "/results/look" not in html


def test_each_month_has_only_its_own() -> None:
    fixes = Fixes([Fix(day("12-05"), "merged", "accounts", "1"), Fix(day("11-05"), "blank", "accounts", "2")])
    found = {"lost": [(day("11-05"), Deal("1", "", 10, "")), (day("12-05"), Deal("2", "", 20, ""))]}
    seen = Seen(one(totals.Totals("hubspot", fixes, found, looked=True)))
    assert seen.tables[0] == [
        ["Month", "Duplicates merged", "Blanks filled in", "Values corrected", "Lost deals worth another try",
         "Open deals gone quiet", "Leads nobody followed up with"],
        ["December 2026", "1", "0", "0", "1 ($20)", "0", "0"], ["November 2026", "0", "1", "0", "1 ($10)", "0", "0"]]  # fmt: skip
    assert "2 lost deals worth another try: $30." in seen.text


def test_a_currency_from_the_crm_can_put_nothing_on_the_page() -> None:
    found = {"lost": [(day("12-05"), Deal("1", "", 10, "", "<script>"))]}
    html = one(totals.Totals("hubspot", Fixes(none="x"), found, looked=True))
    assert "<script>" not in html and "&lt;script&gt; 10" in html


def test_both_crms_have_their_own_results_and_a_first_look_changes_nothing(tmp_path: Path) -> None:
    read(tmp_path, "hubspot", hubspot())
    p = person(tmp_path)
    p.get("/results")
    folder = tmp_path / "crm" / "hubspot"
    assert not (folder / listed.SUMMARY).exists()
    (tmp_path / "crm" / "salesforce").mkdir()
    (tmp_path / "crm" / "salesforce" / listed.SUMMARY).write_text(json.dumps({
        "made_at": at("12-20"), "ready": {k: {"records": 0, "value": {}} for k in ("quiet", "lost", "new_lead")},
        "check_first": 0, "do_not_call_read": True}), encoding="utf-8")  # fmt: skip
    seen = p.see("/results")
    assert "Results: HubSpot" in seen.text and "Results: Salesforce" in seen.text and "Results: your files" not in seen.text
    assert [f["fields"]["crm"] for f in seen.forms if f["action"] == "/results/look"] == ["hubspot"]  # no copy to look in


