"""The stress run of `run`, on a small CRM with the same mess: it finds nothing wrong, and it notices planted mistakes.
The 40,000-lead run itself is `make stress-lists`, and CI runs one on every pull request."""

from collections import Counter
from datetime import timedelta
from typing import Any

import pytest

from gtm_stack.cli.outbound_send import still_good
from gtm_stack.crm_writeback import load, tidy
from gtm_stack.crm_writeback.twins import Twin
from gtm_stack.outbound import in_a_deal
from gtm_stack.quality.dedupe import split_name
from tests.scale import old_crm, run

SMALL = 1500


def test_every_part_gets_a_small_old_crm_right() -> None:
    t = run.trial(5, SMALL)
    assert t.wrong == [] and len(t.times) > 30


def _written_over(w: load.World, items: Any, *_: Any) -> list[load.Diff]:
    """Every value of the file goes into the CRM."""
    out = {(x.object, x.id, n): load.Diff(x, n, n, w.found[x.object][x.id].values.get(n, ""), v, True) for x in items
           if x.answer == "fill" for n, v in x.values.items()}  # fmt: skip
    return list(out.values())


@pytest.mark.parametrize("at, bad, parts, seen", [
    # What the first 40,000-lead runs found.
    ("cli.outbound_send.AT_ONCE", 10**6, ["hubspot"], "only the day's addresses are read"),
    ("email_sending.health.MAX_PAGES", 1, ["opt-outs"], "was not read to its end"),
    ("outbound.names.SLID_SHARE", 10**9, ["hand"], "don't stop the whole list"),
    ("cli.inbound_run.loss_reason", lambda written: {"price": "price"}[written], ["hubspot", "sign-ups"], "route the sign-ups"),
    ("cli.outbound_send.still_good", lambda leads, tables, skip: still_good(leads, {**tables, "leads": []}, skip),
     ["hubspot"], "nobody who opted out is emailed"),
    ("cli.outbound_send._answered", lambda *a: False, ["hubspot"], "nobody who answered gets a follow-up"),
    ("cli.connect.SENDS_LISTED", 10**6, ["hubspot"], "list what was sent: fits on a screen"),
    ("cli.outbound_send.outbound.in_a_deal", lambda deals, accounts=(): in_a_deal(deals), ["hubspot"],
     "nobody at a customer or an open deal is emailed"),
    # Limits and promises any of the parts could break.
    ("email_sending.DAILY_LIMIT", 70, ["outreach"], "a day's limit is sent"),
    ("email_sending.DOMAIN_DAILY_LIMIT", 100, ["outreach"], "at most three people"),
    ("revenue._Finder.no_call", lambda self, person: False, [], "nobody is to be reached the way they said no to"),
    ("cli.page_results._found", lambda t, kind: (len(t.found.get(kind, ())) + 1, []), ["hubspot"],
     "the results screen says what the call list says"),
    ("cli.crm_sync.sync.sweep", lambda *a, **k: Counter(), ["salesforce"], "deleted people are gone"),
    ("crm.refused", lambda v: False, ["hubspot"], "nobody is to be reached the way they said no to"),
    ("crm_writeback.load.refusals", lambda r: set(), ["load"], "load: everyone who said no is marked"),
    ("crm_writeback.load.Sorter._company_of", lambda self, x, r: next((i for i in self.known.firms), ""), ["load"],
     "load: everyone is at their own company"),
    ("crm_writeback.load.Known.near", lambda *a: [], ["load"], "load: nobody is added twice"),
    ("crm_writeback.load.differences", _written_over, ["load"], "load: what the CRM had stays as it was"),
    ("outbound.triggers.LATELY", timedelta(days=500), ["changed"], "each company is in its group"),
    ("cli.data_ops._erase", lambda *a: {"action": "erase", "deleted": {}}, ["hubspot", "erase"], "the person is gone"),
    ("crm_writeback.tidy.titles", lambda values: {}, ["fields"], "a mess with one right answer is on the list with it"),
    ("crm_writeback.tidy.Idea", lambda value, why, sure=True, real=tidy.Idea: real(value, why), ["fields"],
     "only a sure answer is ready to approve"),
    ("crm_writeback.tidy.HOME", tidy.HOME | {"mexico"}, ["fields"], "only a sure answer is ready to approve"),
    ("crm_writeback.tidy.phone", lambda value, *a: tidy.Idea(value.replace("555", "556"), "tidied"), ["fields"],
     "no digit changes"),
    ("crm_writeback.tidy.one_case", lambda text: False, ["fields"],
     "a mess with one right answer is on the list with it"),
    ("crm_writeback.cleanup.skip", lambda *a: None, ["fields"], "each skipped correction leaves the plan"),
    ("cli.slipping.slipping._alike", lambda rows, everyone: {}, ["invoices"], "every customer is where their invoices put"),
    ("cli.slipping.slipping._less", lambda *a: None, ["invoices"], "every customer is where their invoices put"),
    ("cli.slipping.slipping.LOOK_BACK", 60, ["invoices"], "every customer is where their invoices put"),
    ("revenue.win_back.Crm.named", lambda self, spelled: dict.fromkeys(sorted(  # the first of two with one name
        {k for s in spelled for k in self.f.companies.named.get(split_name(s)[0], ())})[:1], True), ["win-back"],
     "a customer is matched to their own company"),
    ("revenue.win_back._Finder.reach", lambda self, p: ("email", "phone"), ["win-back"], "nobody who opted out is given for email"),
    ("revenue.win_back._group", lambda role: 0, ["win-back"], "whoever buys there comes first"),
    ("revenue.win_back.write", lambda *a, **k: ("Hi", "Hi {first}"), ["win-back"], "only who is ready has an email"),
])  # fmt: skip
def test_a_planted_mistake_is_noticed(at: str, bad: Any, parts: list[str], seen: str,
                                      monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(f"gtm_stack.{at}", bad)
    wrong = run.trial(5, SMALL, ["files", *parts]).wrong
    assert any(seen in w for w in wrong), wrong


def test_a_cleanup_that_goes_by_the_name_alone_is_noticed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gtm_stack.crm_writeback.twins._person", lambda a, b: Twin(a, b, True, "one name"))
    assert run.trial(5, SMALL, ["files", "cleanup"]).wrong == []  # the second check, cell by cell, still holds
    monkeypatch.setattr("gtm_stack.crm_writeback.csv_twins.Twins.apart", lambda *a: None)
    wrong = run.trial(5, SMALL, ["files", "cleanup"]).wrong
    assert any("a merge called safe joins one company or person" in w for w in wrong), wrong


def test_a_slow_or_wordy_part_is_noticed(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    t = run.Trial(5, SMALL, tmp_path)
    monkeypatch.setattr(run, "SLOW", -1.0)
    monkeypatch.setattr(run, "SCREEN", 0)
    t.step("talk", lambda say: say("line\n" * 600), code=None)
    assert [w.split(": ")[2] for w in t.wrong] == ["takes under -1 seconds", "fits on a screen"]


def test_a_part_that_stops_is_reported_and_the_rest_still_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("gtm_stack.cli.missed_revenue.main", lambda *a, **k: int("planted"))
    monkeypatch.setattr("gtm_stack.cli.lead_check.main", lambda *a, **k: 2)
    t = run.trial(5, 200, ["files", "paid", "opt-outs"])
    assert [w.split(": ", 1)[1] for w in t.wrong] == [
        "csv: missed revenue: stopped: ValueError: invalid literal for int() with base 10: 'planted'",
        "check leads before paying: stopped: []"]  # fmt: skip
    assert t.times[-1][0] == "read them again the next day"


def test_the_made_up_company_is_the_same_every_time_and_has_every_kind_of_mess() -> None:
    a, b = old_crm.make(3, SMALL), old_crm.make(3, SMALL)
    assert a.tables == b.tables and a.tables != old_crm.make(4, SMALL).tables
    levels = {p.level for p in a.people if p.email}
    assert levels == set(old_crm.LEVELS)
    assert Counter(p.level for p in a.people).most_common(1)[0][0] == "individual"
    for mess in ("company copy", "contact copy", "deal copy", "junk company", "asked for no email", "row with no address",
                 "shared inbox row", "company with no website", "namesake company", "namesake person"):  # fmt: skip
        assert a.planted[mess] > 0, mess
    assert 7 <= a.planted["years"] <= 15
    assert run.LEADS == 40_000


def test_the_command_says_how_long_each_part_took_and_fails_when_something_is_wrong(
        monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    assert run.main(["--leads", "200", "--only", "files"]) == 0
    assert "1 run(s) of 200 leads, 0 thing(s) wrong" in capsys.readouterr().out
    monkeypatch.setattr(run, "SLOW", 0.0)
    assert run.main(["--leads", "200", "--only", "files"]) == 1
    assert "WRONG: seed 1: read the files: takes under 0 seconds" in capsys.readouterr().out
