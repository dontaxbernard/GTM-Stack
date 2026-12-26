"""The buy gate (tools/buy-gate): what blocks a purchase, and every way around it. Made-up companies and people."""
import csv
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

GATE = Path(__file__).resolve().parents[2] / "tools" / "buy-gate" / "gate.py"
TODAY = date.today()


def ago(days: int) -> str:
    return (TODAY - timedelta(days=days)).isoformat()


OWN = "https://acme.example/about"


@pytest.fixture
def g(tmp_path: Any, monkeypatch: Any) -> Any:
    monkeypatch.setenv("BUY_GATE_HOME", str(tmp_path / "home"))
    spec = importlib.util.spec_from_file_location("gate", GATE)
    assert spec and spec.loader
    mod: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LOCKED", "")
    (tmp_path / "home/.local/bin").mkdir(parents=True)
    mod.TREG.write_text("#!/bin/sh\necho real \"$@\"\n")
    mod.TREG.chmod(0o755)
    assert mod.install(lambda _: None) == 0
    return mod


WHY = "Orders from the empty territory may be slipping; show Sam who stopped ordering"
SITE = "acme.example"


def ev(check: str, value: str, url: str = OWN, **more: str) -> dict[str, str]:
    return {"Website": SITE, "Check": check, "Contact Name": "", "Value": value, "Quote": "", "Source": "", "Source URL": url,
            "Checked On": ago(0), "Happened On": "", "Cause": "", "Why It Matters": "",
            **{k.replace("_", " "): v for k, v in more.items()}}


def good() -> dict[str, list[dict[str, str]]]:
    """A made-up $30M company with full proof."""
    def lead(name: str, title: str, page: str) -> dict[str, str]:
        return {"Account": "Acme", "Website": SITE, "Contact Name": name, "Contact Title": title,
                "Contact LinkedIn URL": f"https://www.linkedin.com/in/{page}", "Work Email": "", "Phone": ""}

    def seen(name: str, title: str, url: str) -> dict[str, str]:
        return {"Account": "Acme", "Contact Name": name, "Source": "page" if url else "Clay people search",
                "Source URL": url, "Checked On": ago(1), "Name Seen": name, "Company Website Seen": SITE,
                "Title Seen": title, "Still There": "yes"}
    return {
        "companies.csv": [{"Account": "Acme", "Website": SITE}],
        "evidence.csv": [
            ev("owner", "family owned", Quote="owned by the Reed family"),  # 0
            ev("deal search", "none found", "https://news.example/search?q=acme"),
            ev("sales", "30", "https://www.zoominfo.com/c/acme", Source="ZoomInfo"),  # 2
            ev("sales", "20-40", "https://www.leadiq.com/c/acme", Source="LeadIQ"),
            ev("staff", "60", "https://www.zoominfo.com/c/acme", Source="ZoomInfo"),  # 4
            ev("staff", "50-100", "", Source="Clay"),
            ev("sales team", "9", "https://www.zoominfo.com/c/acme"),  # 6
            ev("job titles", "none found", "", Source="Clay"), ev("staff list", "none found"),  # 7, 8
            ev("careers page", "none found", "https://acme.example/jobs"),
            ev("reorders", "yes", Quote="parts for every shop"),  # 10
            ev("head office", "TX"),
            ev("signal", "bought a company", "https://press.example/1", Contact_Name="Sam Reed", Cause="Bolt deal",
               Quote="Acme buys Bolt Supply", Happened_On=ago(80), Why_It_Matters=WHY),  # 12
            ev("signal", "new sales leader from outside", "https://jobs.example/1", Contact_Name="Kim Lott",
               Cause="Kim Lott hired", Quote="Kim Lott joins Acme", Happened_On=ago(80), Why_It_Matters=WHY),  # 13
            ev("crm", "HubSpot", "https://www.leadiq.com/c/acme", Source="LeadIQ"),  # 14
            ev("clay", "none found", "", Source="Clay"), ev("certifications", "none found")],  # 15, 16
        "leads.csv": [lead("Sam Reed", "President", "samreed"), lead("Kim Lott", "VP Sales", "kimlott")],
        "proof.csv": [seen("Sam Reed", "President", OWN), seen("Sam Reed", "President", "https://two.example/s"),
                      seen("Kim Lott", "Vice President of Sales", "https://two.example/k"),
                      seen("Kim Lott", "VP Sales", "")]}


PAGES = {OWN: "owned by reed family parts for every shop", "https://press.example/1": "acme buys bolt supply",
         "https://jobs.example/1": "kim lott joins acme",
         "https://acme.example/jobs": "reps keep every deal in our crm"}


def write(g: Any, folder: Any, data: Any, **council: Any) -> Any:
    folder.mkdir(exist_ok=True)
    (folder / "council").mkdir(exist_ok=True)
    for name, rows in data.items():
        with (folder / name).open("w", newline="") as f:
            out = csv.DictWriter(f, rows[0])
            out.writeheader()
            out.writerows(rows)
    for name in g.COUNCIL:
        (folder / "council" / name).write_text("x" * 300)
    ruling = {"digest": g.load(folder)[1], "finished": True, "chairman": True, "advisors": 5, "reviews": 5,
              "companies": {"acme.example": {"ruling": "buy", "holds": []}}, **council}
    (folder / "council.json").write_text(json.dumps(ruling))
    return folder


def check(g: Any, folder: Any, pages: Any = PAGES) -> tuple[int, str]:
    said: list[str] = []
    return g.check(folder, said.append, pages.get), "\n".join(said)


def test_a_finished_batch_passes_and_names_the_price(g: Any, tmp_path: Any) -> None:
    code, said = check(g, write(g, tmp_path / "b", good()))
    assert code == 0, said
    assert "The most it can cost: $0.52" in said


# One thing wrong at a time: (file, row, column, value, HOLD or FAIL, what must be said)
E, L, P = "evidence.csv", "leads.csv", "proof.csv"
WRONG = [
    (E, 0, "Value", "founder", "HOLD", "no page names"), (E, 0, "Value", "investment firm", "FAIL", "outside owner"),
    (E, 0, "Quote", "owned by someone else", "HOLD", "owner: I opened"), (E, 0, "Quote", "", "HOLD", "at least 3 words"),
    (E, 0, "Source URL", "", "HOLD", "no https page"), (E, 0, "Checked On", ago(9), "HOLD", "over 7 days ago"),
    (E, 0, "Checked On", "", "HOLD", "isn't a past day"), (E, 0, "Check", "vibes", "HOLD", "isn't a check I know"),
    (E, 1, "Value", "venture firm", "FAIL", "outside owner"), (E, 1, "Value", "", "HOLD", "no search from the last 7"),
    (E, 2, "Value", "big", "HOLD", "isn't a size"), (E, 2, "Value", "40-20", "HOLD", "isn't a size"),
    (E, 2, "Source", "LeadIQ", "HOLD", "isn't a size"), (E, 2, "Source", "a friend", "HOLD", "isn't a size"),
    (E, 2, "Happened On", ago(600), "HOLD", "last 18 months"), (E, 2, "Value", "120", "HOLD", "1 different figure(s) inside"),
    (E, 2, "Value", "25-75", "HOLD", "sales not proven"), (E, 4, "Value", "260", "HOLD", "staff not proven"),
    (E, 5, "Value", "150-255", "HOLD", "staff not proven"), (E, 6, "Value", "", "HOLD", "counted by name"),
    (E, 6, "Value", "4-20", "HOLD", "counted by name"), (E, 6, "Value", "2", "FAIL", "sales team isn't"),
    (E, 7, "Value", "one developer", "HOLD", "one developer"), (E, 7, "Value", "two developers", "FAIL", "its own"),
    (E, 8, "Value", "revenue operations manager", "FAIL", "its own developers"),
    (E, 10, "Value", "one-time", "FAIL", "one-time sales"), (E, 10, "Value", "maybe", "HOLD", "again and again"), (E, 6, "Value", "31", "FAIL", "sales team isn't"),
    (E, 11, "Value", "ON", "FAIL", "outside the United States"), (E, 11, "Value", "", "FAIL", "outside the United"),
    (E, 12, "Value", "nice website", "HOLD", "only one buying sign (new leader)"),
    (E, 12, "Value", "hiring a sales leader", "HOLD", "only one"), (E, 12, "Value", "job open 60 days", "HOLD", "only one"),
    (E, 12, "Value", "sales rep left", "HOLD", "only one"), (E, 12, "Value", "new owner", "HOLD", "only one"),
    (E, 12, "Happened On", "", "HOLD", "only one"), (E, 12, "Happened On", ago(400), "HOLD", "only one"),
    (E, 12, "Happened On", ago(-3), "HOLD", "only one"), (E, 12, "Cause", "", "HOLD", "only one"),
    (E, 12, "Source URL", "https://app.clay.com/x", "HOLD", "only one"),
    (E, 13, "Value", "new sales leader", "HOLD", "only one buying sign (growth by buying)"),
    (E, 14, "Value", "none", "FAIL", "it has no CRM"), (E, 14, "Value", "a spreadsheet", "HOLD", "which CRM"),
    (E, 14, "Source URL", "https://app.clay.com/x", "HOLD", "which CRM"),
    (E, 14, "Value", "CRM in its own words", "HOLD", "which CRM"),
    (E, 15, "Value", "job ad asks for it", "FAIL", "already uses Clay"), (E, 15, "Checked On", ago(9), "HOLD", "clay not checked"),
    (E, 16, "Value", "ISO 27001", "FAIL", "enterprise security certification"),
    (E, 12, "Quote", "Acme sells Bolt", "HOLD", "signal 'bought a company': I opened"),
    (E, 12, "Why It Matters", "good fit", "HOLD", "Sam Reed: no signal says why"),
    (E, 12, "Contact Name", "Ann Other", "HOLD", "Sam Reed: no signal says why"),
    (E, 12, "Website", "other.example", "HOLD", "isn't in companies.csv"),
    (L, 0, "Contact Title", "", "HOLD", "no job title"), (L, 0, "Contact Name", "Sam R.", "HOLD", "no full name"),
    (L, 0, "Contact LinkedIn URL", "https://linkedin.com/company/acme", "HOLD", "no LinkedIn link of their own"),
    (L, 1, "Contact LinkedIn URL", "https://linkedin.com/in/SamReed/", "HOLD", "needs 2 different people"),
    (L, 0, "Contact Title", "Vice President", "HOLD", "nobody on it is the owner"),
    (P, 0, "Still There", "no", "FAIL", "says they left"), (P, 0, "Title Seen", "Former President", "FAIL", "they left"),
    (P, 0, "Still There", "", "HOLD", "still working there"), (P, 1, "Title Seen", "Owner", "HOLD", "another job title"),
    (P, 0, "Name Seen", "Sam Reid", "HOLD", "another name"), (P, 0, "Checked On", ago(30), "HOLD", "over 7 days ago"),
    (P, 0, "Company Website Seen", "acme.test", "HOLD", "this company's website"),
    (P, 0, "Source URL", "", "HOLD", "has no page address"),
    (P, 0, "Source URL", "https://www.two.example/x", "HOLD", "isn't proven"),
    (P, 2, "Source URL", "https://linkedin.com/in/kimlott", "HOLD", "never opened"),
    (P, 0, "Contact Name", "Sam Read", "HOLD", "fits nobody"), ("companies.csv", 0, "Website", "", "FAIL", "no website"),
]


@pytest.mark.parametrize("name,row,column,value,verdict,expected", WRONG, ids=range(len(WRONG)))
def test_one_thing_wrong_blocks_the_batch(g: Any, tmp_path: Any, name: str, row: int, column: str, value: str,
                                          verdict: str, expected: str) -> None:
    data = good()
    data[name][row][column] = value
    code, said = check(g, write(g, tmp_path / "b", data))
    assert code == 1 and expected in said and "BLOCKED" in said and said.startswith((verdict, "FAIL  whole")), said
    assert g.passed() == {}


@pytest.mark.parametrize("row", range(17))
def test_leaving_out_any_piece_of_company_research_blocks(g: Any, tmp_path: Any, row: int) -> None:
    data = good()
    del data["evidence.csv"][row]
    assert check(g, write(g, tmp_path / "b", data))[0] == 1


def sized(g: Any, *given: tuple[str, str]) -> str:
    urls = {"company": OWN, "press": "https://press.example/"}
    rows = [ev("sales", v, urls.get(who, f"https://{g.SOURCES.get(who)}/x"), Source=who, Happened_On=ago(90)) for who, v in given]
    found = g.size(rows, SITE, TODAY)
    return str(found[0][0]) if found else "PASS"


@pytest.mark.parametrize("given,expected", [
    ([("company", "30"), ("zoominfo", "200"), ("growjo", "300")], "PASS"),  # a named figure decides alone
    ([("press", "146"), ("zoominfo", "30"), ("growjo", "31")], "FAIL"),
    ([("company", "30"), ("press", "146")], "HOLD"),
    ([("zoominfo", "40.3"), ("contactout", "40.3")], "HOLD"),  # one figure, copied
    ([("zoominfo", "40.3"), ("contactout", "41")], "PASS"),
    ([("zoominfo", "40.3"), ("contactout", "40.3"), ("growjo", "46.4"), ("clay", "10-30"),
      ("leadiq", "100-250")], "PASS"),
    ([("zoominfo", "40.3"), ("growjo", "46.4"), ("leadiq", "100-250")], "HOLD"),
    ([("leadiq", "10-25"), ("clay", "25-75"), ("contactout", "6.4"), ("zoominfo", "62.2")], "HOLD"),
    ([("zoominfo", "30"), ("clay", "25-75")], "PASS"),  # the one exception: an exact figure within a crossing range
    ([("zoominfo", "45"), ("clay", "25-75")], "HOLD"), ([("zoominfo", "20-35"), ("clay", "10-100")], "HOLD"),
    ([("zoominfo", "30"), ("clay", "25-75"), ("growjo", "80")], "HOLD"),
    ([("zoominfo", "80"), ("growjo", "90")], "FAIL"), ([("zoominfo", "30"), ("zoominfo", "31")], "HOLD"),
    ([("zoominfo", "30"), ("clay", "80"), ("growjo", "90"), ("leadiq", "3")], "FAIL"), ([], "HOLD"),
    ([("zoominfo", "6"), ("clay", "5-10")], "PASS"), ([("zoominfo", "4.9"), ("clay", "1-4")], "FAIL")])
def test_the_size_rule(g: Any, given: Any, expected: str) -> None:
    assert sized(g, *given) == expected


def test_the_staff_rule_fails_when_two_sources_are_outside(g: Any) -> None:
    rows = [ev("staff", "900", "https://zoominfo.com/x", Source="ZoomInfo"), ev("staff", "5", "", Source="Clay")]
    assert g.headcount(rows, SITE, TODAY)[0][0] == "FAIL"
    assert g.headcount([ev("staff", "?", "", Source="Clay")], SITE, TODAY)[0][0] == "HOLD"


def signs(g: Any, *given: tuple[str, str, str, str]) -> str:
    """The verdict on some signs: what happened, its cause, the words copied and the page (empty for Clay)."""
    rows = [ev("signal", what, page, Contact_Name="Sam Reed", Cause=cause, Quote=quote, Source="Clay" if not page else "press",
               Happened_On=ago(80), Why_It_Matters=WHY) for what, cause, quote, page in given]
    found = [f"{level} {why}" for level, why in g.judge_signals(rows, good()["leads.csv"][:1], TODAY, SHOWN.get)]
    return found[0] if found else "PASS"


SHOWN = {f"https://p.example/{n}": f"words on page {n}" for n in range(9)}
LEADER_IN = ("new sales leader from outside", "Kim Lott", "words on page 1", "https://p.example/1")
BRANCH = ("new branch", "Reno", "words on page 2", "https://p.example/2")
GONE = [("sales rep left", f"Rep {n}", f"words on page {n}", f"https://p.example/{n}") for n in (3, 4)]
CLAY_GONE = [("sales rep left", f"Rep {n}", f"now at firm {n}", "") for n in (3, 4)]


@pytest.mark.parametrize("given,expected", [
    ([LEADER_IN, BRANCH], "PASS"), ([LEADER_IN, *GONE], "PASS"), ([LEADER_IN, *CLAY_GONE], "PASS"),
    ([BRANCH, *GONE], "PASS"), ([BRANCH, *CLAY_GONE], "HOLD no strong sign is shown by a page outside Clay"),
    ([BRANCH, GONE[0], CLAY_GONE[1]], "HOLD no strong sign is shown by a page outside Clay"),
    ([BRANCH], "FAIL no strong"), ([], "FAIL no strong"), ([LEADER_IN], "HOLD only one"), (GONE, "HOLD only one"),
    ([LEADER_IN, GONE[0]], "HOLD only one"), ([LEADER_IN, CLAY_GONE[0], CLAY_GONE[0]], "HOLD only one"),
    ([LEADER_IN, ("new branch", "Reno", *LEADER_IN[2:])], "HOLD signal 'new branch': the same words"),
    ([(*LEADER_IN[:3], ""), *CLAY_GONE], "HOLD only one")])
def test_tier_1_takes_two_signs_and_one_strong(g: Any, given: Any, expected: str) -> None:
    assert signs(g, *given).startswith(expected)


def test_other_ways_to_fit_the_profile(g: Any, tmp_path: Any) -> None:
    data = good()
    data[E][6]["Value"], data[E][8]["Value"], data[E][11]["Value"] = "30", "client programmers only", "NY"
    data[E][10]["Value"] = "big deals"
    data[E][14].update({"Value": "CRM in its own words", "Quote": "every deal in our CRM", "Source URL": f"https://{SITE}/jobs"})
    code, said = check(g, write(g, tmp_path / "b", data))
    assert code == 0, said


def test_a_hold_fails_after_thirty_days_and_a_pass_clears_it(g: Any, tmp_path: Any) -> None:
    data = good()
    data[E][6]["Value"] = ""
    b = write(g, tmp_path / "b", data)
    assert check(g, b)[1].startswith("HOLD")
    g.save(g.SEEN, {SITE: {"verdict": "HOLD", "held since": ago(31)}})
    assert check(g, b)[1].startswith("FAIL")
    assert check(g, write(g, tmp_path / "c", good()))[0] == 0
    assert json.loads(g.SEEN.read_text())[SITE] == {"verdict": "PASS", "held since": ""}
    g.SEEN.write_text("oops")
    with pytest.raises(g.Refused, match="can't be read"):
        check(g, b)


def test_twenty_companies_with_none_passing_says_stop(g: Any, tmp_path: Any) -> None:
    g.save(g.SEEN, {f"s{n}.example": {"verdict": "FAIL", "held since": ""} for n in range(20)})
    data = good()
    data[E][11]["Value"] = "ON"
    assert "21 researched and none passed: stop" in check(g, write(g, tmp_path / "b", data))[1]


@pytest.mark.parametrize("change,expected", [
    ({"finished": False}, "hasn't finished"), ({"advisors": 4}, "hasn't finished"), ({"digest": "old"}, "changed after"),
    ({"companies": {}}, "no ruling"), ({"companies": {"acme.example": {"ruling": "hold", "holds": []}}}, "'hold'"),
    ({"companies": {"acme.example": {"ruling": "buy", "holds": ["size"]}}}, "1 open hold"),
    ({"companies": []}, "no council verdict"), ({"companies": {"acme.example": {}}}, "no council verdict")])
def test_no_purchase_without_the_councils_final_yes(g: Any, tmp_path: Any, change: Any, expected: Any) -> None:
    code, said = check(g, write(g, tmp_path / "b", good(), **change))
    assert code == 1 and expected in said, said


def test_council_and_batch_files_must_be_there(g: Any, tmp_path: Any) -> None:
    b = write(g, tmp_path / "b", good())
    (b / "council/reviews.md").write_text("done")
    assert "council/reviews.md is missing or empty" in check(g, b)[1]
    (b / "council.json").unlink()
    assert "no council verdict" in check(g, b)[1]
    (b / "proof.csv").write_text("Account\nAcme\n")
    with pytest.raises(g.Refused, match="missing column"):
        check(g, b)
    (b / "proof.csv").write_text("Account\n")
    with pytest.raises(g.Refused, match="no rows"):
        check(g, b)
    (b / "leads.csv").write_text((b / "leads.csv").read_text().replace("Acme,", "Acme,extra,", 1))
    with pytest.raises(g.Refused, match="too many or too few"):
        g.load(b)
    (b / "leads.csv").unlink()
    with pytest.raises(g.Refused, match="missing from the batch"):
        check(g, b)


def test_pages_that_dont_open_block(g: Any, tmp_path: Any) -> None:
    code, said = check(g, write(g, tmp_path / "b", good()), {})
    assert code == 1 and "signal 'bought a company': I couldn't open its page (press.example)" in said
    assert "owner: I couldn't open its page" in said
    changed = {**PAGES, OWN: "parts for every shop"}
    assert 'owner: I opened its page and couldn\'t find "owned by the Reed family"' in check(g, tmp_path / "b", changed)[1]
    assert g.open_page("https://127.0.0.1:9/") is None


def test_a_page_is_read_as_a_person_sees_it(g: Any, monkeypatch: Any) -> None:
    class Page:
        def __enter__(self) -> Any: return self
        def __exit__(self, *_: Any) -> None: return None
        def read(self, _: int) -> bytes: return b"<script>hidden words</script><p>Owned by the <b>Reed</b> family &amp; sons</p>"
    monkeypatch.setattr(g.urllib.request, "urlopen", lambda *_, **__: Page())
    text = g.open_page("https://acme.example/")
    assert g.words("owned by the Reed family") in text and "hidden" not in text


# ---- buying ----
def approved(g: Any, tmp_path: Any) -> tuple[Any, str]:
    b = write(g, tmp_path / "b", good())
    assert check(g, b)[0] == 0
    digest = g.passed()["digest"]
    answer = ask(g, f"python3 {g.SELF} run {b} {digest}")
    assert answer[0] == "ask" and "$0.52" in answer[1] and "Acme" in answer[1] and "Sam Reed" in answer[1]
    assert "as you allowed" not in answer[1]
    return b, digest


def ask(g: Any, command: str, tool: str = "Bash", mode: str = "auto", **given: str) -> Any:
    raw = g.hook(json.dumps({"tool_name": tool, "permission_mode": mode, "cwd": str(g.HOME),
                             "tool_input": {"command": command, **given}}))
    out = json.loads(raw)["hookSpecificOutput"] if raw else None
    return out and (out["permissionDecision"], out["permissionDecisionReason"])


def test_an_approved_batch_is_bought_once(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    calls: list[tuple[str, str]] = []

    def buyer(item: str, x: dict[str, str]) -> tuple[str, float]:
        calls.append((item, x["Contact Name"]))
        return f"{item}-found", 0.02
    assert g.run(b, digest, lambda _: None, buyer) == 0
    assert [c[0] for c in calls] == ["email", "email", "phone", "phone"]
    assert "phone-found" in (b / "bought.csv").read_text()
    with pytest.raises(g.Refused, match="no pass"):
        g.run(b, digest, print, buyer)
    assert "already paid for before" in check(g, b)[1] and len(calls) == 4


def test_no_phones_when_an_email_is_missing(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    calls: list[str] = []

    def buyer(item: str, x: dict[str, str]) -> tuple[None, float]:
        calls.append(item)
        return None, 0.01
    g.run(b, digest, lambda _: None, buyer)
    assert calls == ["email", "email"]


def test_run_refuses_without_dontas_prompt_or_after_a_change(g: Any, tmp_path: Any) -> None:
    b = write(g, tmp_path / "b", good())
    check(g, b)
    digest = g.passed()["digest"]
    with pytest.raises(g.Refused, match="Donta wasn't asked"):
        g.run(b, digest, print, None)
    ask(g, f"python3 {g.SELF} run {b} {digest}")
    data = good()
    data["leads.csv"].append({**data["leads.csv"][0], "Contact Name": "Extra Person"})
    write(g, b, data)
    with pytest.raises(g.Refused, match="changed after it passed"):
        g.run(b, digest, print, None)


def test_spending_stops_at_the_approved_amount(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    with pytest.raises(g.Refused, match="over its"):
        g.run(b, digest, lambda _: None, lambda *_: ("x", 0.50))
    assert g.ledger()[-1]["cost"] == 0.50


def test_the_approved_total_holds_even_when_the_record_is_smaller(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    g.save(g.PASSED, {**g.passed(), "most": 0.10})
    with pytest.raises(g.Refused, match="could pass what Donta approved"):
        g.run(b, digest, lambda _: None, lambda *_: ("x", None))
    assert len([e for e in g.ledger() if e["state"] == "started"]) == 1


def seller(g: Any, answer: Any) -> Any:
    g.REAL.write_text(f"#!/bin/sh\necho \"$@\" >> {g.BASE}/args\ncat <<'X'\n{answer}\nX\n")
    g.REAL.chmod(0o755)


def reply(item: str, verdict: str, cost: Any = 9000, outcome: str = "hit", checked: bool = True, match: bool = True,
          **more: str) -> str:
    return json.dumps({"result": {"output": {item: "it", **more}, "_treg": {"outcome": outcome, "domain_match": match,
                       "verification": {"verdict": verdict, "checked": checked}}}, "_treg": {"charged_micro": cost}})


def test_a_lookup_sends_the_cap_and_keeps_only_checked_answers(g: Any) -> None:
    lead = good()["leads.csv"][0]
    seller(g, reply("email", "valid"))
    assert g.buy("email", lead) == ("it", 0.009)
    assert "X-Treg-Route-Max-Cost: 0.06" in (g.BASE / "args").read_text()
    for bad in (reply("email", "unknown"), reply("email", "valid", outcome="weak"), reply("email", "valid", match=False),
                reply("email", "valid", checked=False)):
        seller(g, bad)
        assert g.buy("email", lead) == (None, 0.009)
    seller(g, reply("phone", "match"))
    assert g.buy("phone", lead)[0] == "it"
    seller(g, reply("phone", "match", line_type="switchboard"))
    assert g.buy("phone", lead)[0] is None
    for broken in ("oops", "{}", "[]", reply("email", "valid", cost=None)):
        seller(g, broken)
        with pytest.raises(g.Refused, match="cost isn't known"):
            g.buy("email", lead)


def test_a_phone_lookup_leaves_out_the_email_only_option(g: Any) -> None:
    seller(g, reply("phone", "match"))
    g.buy("phone", good()["leads.csv"][0])
    assert "Domain-Match" not in (g.BASE / "args").read_text()
    seller(g, reply("email", "valid"))
    g.buy("email", good()["leads.csv"][0])
    assert "X-Treg-Route-Domain-Match: strict" in (g.BASE / "args").read_text()


def test_an_answer_that_cant_be_read_is_saved(g: Any) -> None:
    lead = good()["leads.csv"][0]
    seller(g, "oops")
    with pytest.raises(g.Refused, match="cost isn't known"):
        g.buy("email", lead)
    assert json.loads(g.UNREAD.read_text())["out"] == "oops\n"
    g.REAL.unlink()
    with pytest.raises(g.Refused, match="cost isn't known"):
        g.buy("email", lead)
    assert json.loads(g.UNREAD.read_text().splitlines()[1])["failed"] == "FileNotFoundError"


def test_a_refusal_that_cost_nothing_can_be_tried_again(g: Any, tmp_path: Any) -> None:
    no = {"result": {"message": "unknown option"}, "_treg": {"http_status": 422, "charged_micro": 0}}
    seller(g, json.dumps(no))
    with pytest.raises(g.TurnedDown, match="charged nothing"):
        g.buy("phone", good()["leads.csv"][0])
    assert "unknown option" in g.UNREAD.read_text()
    for unsure in ({**no, "_treg": {"http_status": 422, "charged_micro": None}},
                   {**no, "_treg": {"http_status": 202, "charged_micro": None}},
                   {**no, "_treg": {"http_status": 422, "charged_micro": 9000}}):
        seller(g, json.dumps(unsure))
        with pytest.raises(g.Refused, match="cost isn't known") as err:
            g.buy("phone", good()["leads.csv"][0])
        assert err.type is g.Refused

    b, digest = approved(g, tmp_path)
    calls: list[tuple[str, str]] = []

    def buyer(item: str, x: dict[str, str]) -> tuple[str, float]:
        calls.append((item, x["Contact Name"]))
        if item == "phone" and len(calls) == 3:
            raise g.TurnedDown("charged nothing")
        return f"{item}-found", 0.02
    heard: list[str] = []
    assert g.run(b, digest, heard.append, buyer) == 0
    assert "Sam Reed, phone: charged nothing" in heard and calls[3] == ("phone", "Kim Lott")  # the rest carries on
    code, said = check(g, b)  # only Sam's phone is left, for a smaller amount and with a new prompt
    assert code == 0 and "The most it can cost: $0.20" in said
    line = f"python3 {g.SELF} run {b} {digest}"
    with pytest.raises(g.Refused, match="Donta wasn't asked"):
        g.run(b, digest, print, buyer)
    asked = ask(g, line)
    assert "Sam Reed (Acme): phone." in asked[1] and "Kim" not in asked[1] and "$0.20" in asked[1]
    assert g.run(b, digest, lambda _: None, buyer) == 0
    assert calls[4:] == [("phone", "Sam Reed")]
    assert (b / "bought.csv").read_text().count("email-found,phone-found") == 2
    assert "already paid for before" in check(g, b)[1]


def test_a_lookup_with_an_unknown_cost_is_never_repeated(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    b, digest = approved(g, tmp_path)

    def buyer(item: str, x: dict[str, str]) -> tuple[str, float]:
        if item == "phone":
            raise g.Refused("stopped: cost isn't known")
        return "email-found", 0.02
    with pytest.raises(g.Refused):
        g.run(b, digest, lambda _: None, buyer)
    assert "The most it can cost: $0.20" in check(g, b)[1]  # Kim's phone only: Sam's may have been charged
    monkeypatch.setattr(g, "UNCHARGED", {digest: "2999"})  # the balance showed Sam's wasn't
    assert "The most it can cost: $0.40" in check(g, b)[1]
    monkeypatch.setattr(g, "UNCHARGED", {digest: "2000"})  # a later one isn't covered by it
    assert "The most it can cost: $0.20" in check(g, b)[1]


def test_someone_looked_up_in_another_batch_blocks_this_one(g: Any, tmp_path: Any) -> None:
    g.note(who="samreed", item="email", state="found", batch="another", cost=0.01)
    assert "already paid for before: 1 person(s)" in check(g, write(g, tmp_path / "b", good()))[1]


def test_a_run_stops_when_the_gate_is_out_of_place(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    g.TREG.write_text("#!/bin/sh\necho updated\n")  # what an update of the command would do
    with pytest.raises(g.Refused, match="out of place"):
        g.run(b, digest)
    assert g.ledger() == []


# ---- ways around it ----
BLOCKED = [
    "treg call treg.people.phone.find --data '{}'", "~/.local/bin/treg --json call treg.people.email.find",
    "treg topup", "treg --json topup", "tr''eg call x", "tr\\eg call x", "bash -c 'treg call x'", "T=~/.local/bin/treg; $T call x",
    "treg balance; treg call x", "treg balance && treg call x", "treg balance | sh", "treg balance $(treg call x)",
    "treg balance\ntreg call x", "cd /tmp && treg call x", "env treg call x", "xargs treg call < ids",
    "curl https://treg.to/call/x -d '{}'", "curl -H 'X-Treg-Token: a' https://example.com", "claude mcp call treg call",
    "python3 -c \"import subprocess; subprocess.run(['treg','call'])\"", "python3 - <<E\nimport os\nos.system('treg call')\nE",
    "python3 lookup.py", "./lookup.py", "cd . && python3 -u lookup.py", "python3 ~/lookup.py", "nohup sh lookup.py &",
    "treg call contactout.people.phone.available --query profile=https://x --data '{}'",
    "treg call contactout.people.phone.find --query profile=https://x",
    "grep -r treg . | sh", "echo treg call x > go.sh", "echo treg call x | bash", "ls; treg call x", "rg --pre treg x",
    "python3 fp.py", "python3 indirect.py", "bash orders.csv", "bash -x orders.csv", "xargs -a orders.csv time",
    "python3 fine.py orders.csv", "python3 broken.py", "python3 sneaky.py", "python3 relative.py", "sh note.sh", "bash named.csv",
    "python3 $(pwd)/lookup.py", "python3 $UNKNOWN/lookup.py", "for f in lookup; do python3 $f.py; done", "python3 -m lookup",
    "grep -c Treg batch.csv; python3 lookup.py", "treg balance; python3 lookup.py", "cat treg.csv | python3 lookup.py",
    "grep treg x; python3 -c 'treg'", "bash outer.sh", "cd deep && python3 ../lookup.py", "export W=.\npython3 $W/lookup.py", "python3 look*.py", "bash loop.sh",
]


@pytest.mark.parametrize("command", BLOCKED)
def test_ways_to_pay_are_blocked(g: Any, command: Any) -> None:
    files = {"lookup.py": "import subprocess\nsubprocess.run(['/x/treg', 'call', 'y'])\n", "fine.py": "print('hello')\n",
             "fp.py": "import csv, lookup\nimport fp\n", "indirect.py": "from middle import x\n", "middle.py": "import lookup\n",
             "orders.csv": "treg call x\n", "broken.py": "treg (", "sneaky.py": "import csv\ncsv.sys.modules['os'].system('treg')\n",
             "relative.py": "from . import treg\n", "note.sh": "# treg\n", "named.csv": "Name,treg\n", "outer.sh": "cd .\nbash inner.sh\n",
             "inner.sh": "python3 lookup.py\n", "loop.sh": "bash loop.sh\nbash inner.sh\n"}  # fmt: skip
    for name, text in files.items():
        (g.HOME / name).write_text(text)
    for mode in ("auto", "bypassPermissions", "default"):
        assert ask(g, command, mode=mode)[0] == "deny"


@pytest.mark.parametrize("command", [
    "treg balance", "treg --json balance", "treg catalog search phone | head -5", "treg catalog get treg.people.phone.find",
    "~/.local/bin/treg --json balance 2>/dev/null",
    "treg --json call contactout.people.phone.available --query profile=https://www.linkedin.com/in/samreed",
    "ls -la", "git status", "cat leads/treg-to-clay/README.md", "python3 prepare_batch.py treg.csv out.json", "python3 fine.py",
    "python3 fp.py batch.csv && python3 export.py", "grep -n -i treg fp.py | head -3", "ls ~/.hilkane/buy-gate",
    "cat ~/.hilkane/buy-gate/README.md", "cat ~/.claude/settings.json", "echo treg",
    "python3 fine.py; grep -c Treg batch.csv", "cd . && python3 fp.py && head -2 treg.csv", "treg balance; python3 fine.py",
    "bash quiet.sh", "for f in *.csv; do wc -l $f; done", "python3 -m json.tool batch.csv", "python3 $W/data.csv"])
def test_free_looks_and_other_work_carry_on(g: Any, command: Any) -> None:
    (g.HOME / "fine.py").write_text("print('hello')\n")
    # A script that only edits lists may name the seller: it can't start a program or go online.
    (g.HOME / "fp.py").write_text("import csv, json\nfrom pathlib import Path\nprint('bought in treg')  # treg\n")
    (g.HOME / "quiet.sh").write_text("bash quiet.sh\npython3 fine.py\n")
    (g.HOME / "export.py").write_text("import csv\nSOURCE = 'treg'\n")
    (g.HOME / "batch.csv").write_text("Name,Source\nSam,treg\n")
    (g.HOME / "sup.py").write_text("import subprocess\nsubprocess.run(['treg', 'call'])\n")  # beside them, not used
    assert ask(g, command) is None


def test_looking_at_the_sellers_token_still_asks(g: Any) -> None:
    assert ask(g, "cat ~/.config/treg/token")[0] in ("ask", "deny")
    assert ask(g, "rm -rf ~/.hilkane/buy-gate")[0] == "deny" and ask(g, "ls > ~/.hilkane/buy-gate/x")[0] == "deny"


def test_the_spreadsheet_work_it_once_stopped_carries_on(g: Any) -> None:
    """A real false alarm: an inline edit of a list with the seller's name in a cell, then two scripts found by $W."""
    work, lists = g.HOME / "scratchpad/work", g.HOME / "GTM Stack/lists"
    work.mkdir(parents=True)
    lists.mkdir(parents=True)
    (work / "fp.py").write_text("import csv, hashlib, sys\nprint(1)\n")
    (work / "export.py").write_text("import csv, collections, re\nprint(2)\n")
    (work / "sup.py").write_text("import subprocess\nsubprocess.run(['treg', 'call'])\n")
    for name in ("Play Table (30 accounts).csv", "all-80-accounts.csv"):
        (lists / name).write_text('Name,Contact Notes\nSam,"Treg only had an email at another company, left out."\n')
    command = f"""cd "{lists}"
python3 -I - <<'E'
import csv
rows = list(csv.reader(open("Play Table (30 accounts).csv")))
for name in ["Play Table (30 accounts).csv" ]: print(name)
E
W={work}; python3 -I $W/fp.py|head -1; python3 -I $W/export.py|head -2; grep -c "Not workable" all-80-accounts.csv"""
    assert ask(g, command) is None and ask(g, command.replace("cd ", "true "), cwd=str(lists)) is None
    assert ask(g, "grep -il treg *.csv") is None and ask(g, f"ls -la {g.BASE}") is None
    for bad in ("$W/sup.py", "${W}/sup.py"):
        assert ask(g, command.replace("$W/fp.py", bad))[0] == "deny"
    assert ask(g, f"cd {work} && python3 sup.py")[0] == "deny"


def test_the_guide_is_put_beside_the_gate(g: Any) -> None:
    assert (g.BASE / "README.md").read_text().startswith("# The buy gate")


def test_the_gate_installs_without_its_guide(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    alone = tmp_path / "alone.py"
    alone.write_bytes(GATE.read_bytes())
    monkeypatch.setattr(g, "__file__", str(alone))
    assert g.install(lambda _: None) == 0


def test_the_gate_cannot_be_edited_around(g: Any) -> None:
    for command in (f"rm -rf {g.BASE}", "echo '{}' > ~/.hilkane/buy-gate/passed.json", f"{g.REAL} call x",
                    f"python3 {g.SELF} uninstall; ls", f"python3 {g.SELF} run a b; ls", f"python3 {g.SELF} run a"):
        assert ask(g, command)[0] == "deny"
    for command in (f"python3 {g.SELF} uninstall", "python3 '/x/GTM Stack/gate.py' install"):
        assert ask(g, command)[0] == "ask" and ask(g, command, mode="bypassPermissions")[0] == "deny"
    for path in (g.SELF, g.PASSED, g.TREG):
        assert ask(g, "", "Write", file_path=str(path))[0] == "deny"
    assert ask(g, "", "Edit", file_path=str(g.SETTINGS))[0] == "ask"
    assert ask(g, "sed -i '' s/a/b/ ~/.claude/settings.json")[0] == "ask"
    assert ask(g, "", "Edit", file_path=str(g.HOME / "notes.md")) is None


def test_connected_tools(g: Any) -> None:
    for name in ("mcp__treg__call", "mcp__treg__call_media", "mcp__claude_ai_Treg__call", "mcp__treg__new_thing",
                 "mcp__Clay__add-contact-data-points", "mcp__claude_ai_Clay__run_subroutine"):
        assert ask(g, "", name)[0] == "deny"
    for name in ("mcp__treg__balance", "mcp__treg__call_result", "mcp__treg__catalog_get", "mcp__Clay__search-contacts", "mcp__github__call"):
        assert ask(g, "", name) is None
    assert ask(g, "", "WebFetch", url="https://treg.to/call/x")[0] == "deny"
    assert ask(g, "", "WebFetch", url="https://treg.to/llms.txt") is None


def test_run_needs_a_pass_and_a_session_that_can_ask(g: Any, tmp_path: Any) -> None:
    assert "hasn't passed" in ask(g, f"python3 {g.SELF} run b 123")[1]
    b = write(g, tmp_path / "b", good())
    check(g, b)
    line = f"python3 {g.SELF} run {b} {g.passed()['digest']}"
    for mode in ("bypassPermissions", "dontAsk", ""):
        assert ask(g, line, mode=mode)[0] == "deny"
    g.save(g.PASSED, {**g.passed(), "at": time.time() - 90000})
    assert ask(g, line)[0] == "deny"
    assert ask(g, f"python3 {g.SELF} check {b}") is None


def test_a_broken_gate_stays_shut_only_around_buying(g: Any) -> None:
    assert '"deny"' in g.hook("{not json treg")
    assert g.hook("{not json") == ""


# ---- on and off ----
def test_install_keeps_other_settings_and_uninstall_puts_everything_back(g: Any) -> None:
    g.uninstall(lambda _: None)
    assert g.TREG.read_text().startswith("#!/bin/sh\necho real")
    mine = {"model": "x", "hooks": {"Stop": [1], "PreToolUse": [{"matcher": "Read", "hooks": []}]}}
    g.SETTINGS.write_text(json.dumps(mine))
    for _ in range(2):
        assert g.install(lambda _: None) == 0
    now = json.loads(g.SETTINGS.read_text())
    assert now["model"] == "x" and now["hooks"]["Stop"] == [1] and len(now["hooks"]["PreToolUse"]) == 2
    g.uninstall(lambda _: None)
    assert json.loads(g.SETTINGS.read_text()) == mine


def test_an_update_of_the_command_is_seen_and_install_repairs_it(g: Any) -> None:
    g.TREG.write_text("#!/bin/sh\necho newer \"$@\"\n")
    said: list[str] = []
    assert g.status(said.append) == 1 and "may have replaced it" in said[0]
    assert g.install(lambda _: None) == 0 and "newer" in g.REAL.read_text()


def test_unreadable_settings_are_left_alone(g: Any) -> None:
    g.SETTINGS.write_text("{oops")
    with pytest.raises(g.Refused, match="nothing was changed"):
        g.install()
    assert g.SETTINGS.read_text() == "{oops"
    g.SETTINGS.write_text(json.dumps({"disableAllHooks": True}))
    assert g.status(lambda _: None) == 1


def test_a_linked_command_goes_behind_the_gate_and_back(g: Any, tmp_path: Any) -> None:
    g.uninstall(lambda _: None)
    target = tmp_path / "elsewhere"
    g.TREG.rename(target)
    g.TREG.symlink_to(target)
    assert g.install(lambda _: None) == 0 and "echo real" in target.read_text()
    g.uninstall(lambda _: None)
    assert g.TREG.is_symlink() and g.TREG.resolve() == target


def test_the_stand_in_blocks_scripts_the_hook_never_saw(g: Any) -> None:
    env = {**os.environ, "BUY_GATE_HOME": str(g.HOME)}
    ran = subprocess.run([str(g.TREG), "--json", "call", "x"], capture_output=True, text=True, env=env)
    assert ran.returncode == 1 and "blocked" in ran.stderr and "real" not in ran.stdout
    ran = subprocess.run([str(g.TREG), "balance"], capture_output=True, text=True, env=env)
    assert ran.stdout.strip() == "real balance"


def test_command_line(g: Any, tmp_path: Any, capsys: Any, monkeypatch: Any) -> None:
    b = write(g, tmp_path / "b", good())
    monkeypatch.setattr(g, "open_page", PAGES.get)
    assert g.main(["check", str(tmp_path / "none")]) == 1 and "REFUSED" in capsys.readouterr().err
    assert g.main(["run", str(b), "x"]) == 1 and g.main(["log"]) == 0 and g.main(["status"]) == 0 and g.main([]) == 2
    g.note(who="a", item="email")
    assert g.main(["log"]) == 0 and '"who": "a"' in capsys.readouterr().out
    g.LEDGER.write_text("oops")
    assert g.main(["log"]) == 1


def test_a_batch_over_the_limit_or_with_nothing_to_buy(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    data = good()
    for lead in data["leads.csv"]:
        lead.update({"Work Email": "a@acme.example", "Phone": "713-555-0100"})
    code, said = check(g, write(g, tmp_path / "b", data))
    assert code == 1 and "Nothing to buy" in said
    monkeypatch.setattr(g, "BATCH_MAX", 0.40)
    assert "one batch may not pass $0.40" in check(g, write(g, tmp_path / "c", good()))[1]


def test_check_works_where_the_gate_is_not_installed(g: Any, tmp_path: Any) -> None:
    g.SELF.unlink()
    code, said = check(g, write(g, tmp_path / "b", good()))
    assert code == 0 and "nothing can be bought from here" in said and not g.PASSED.exists()


def test_only_missing_details_are_bought(g: Any, tmp_path: Any) -> None:
    data = good()
    data["leads.csv"][0]["Work Email"] = "sam@acme.example"
    b = write(g, tmp_path / "b", data)
    check(g, b)
    digest = g.passed()["digest"]
    ask(g, f"python3 {g.SELF} run {b} {digest}")
    calls: list[tuple[str, str]] = []

    def buyer(item: str, x: dict[str, str]) -> tuple[str, float]:
        calls.append((item, x["Contact Name"]))
        return "v", 0.01
    g.run(b, digest, lambda _: None, buyer)
    assert calls == [("email", "Kim Lott"), ("phone", "Sam Reed"), ("phone", "Kim Lott")]


def test_odd_commands_and_files(g: Any, monkeypatch: Any) -> None:
    assert ask(g, "treg balance 'oops")[0] == "deny"
    assert ask(g, "echo 'oops") is None and ask(g, f"python3 {g.SELF} 'oops")[0] == "deny"
    (g.HOME / "data.bin").write_bytes(b"\0treg call")
    assert ask(g, "python3 data.bin") is None
    monkeypatch.setattr(g.Path, "is_file", lambda _: (_ for _ in ()).throw(OSError()))
    assert g.bad_script("python3 x.py", None) == ""


def test_hook_from_the_command_line_and_a_hook_that_fails_open(g: Any, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"tool_name": "mcp__treg__call"}'))
    assert g.main(["hook"]) == 0 and '"deny"' in capsys.readouterr().out
    g.SELF.write_text("print('')")
    assert any("trial purchase" in w for w in g.faults())


def test_uninstall_when_nothing_is_there(g: Any) -> None:
    g.uninstall(lambda _: None)
    g.SETTINGS.unlink()
    g.TREG.unlink()
    assert g.uninstall(lambda _: None) == 0 and g.head(g.TREG) == ""
    g.SETTINGS.write_text('{"hooks": {"PreToolUse": 5}}')
    with pytest.raises(g.Refused):
        g.settings()


def test_nothing_is_bought_while_the_gate_is_locked(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    b, digest = approved(g, tmp_path)
    monkeypatch.setattr(g, "LOCKED", "locked for now")
    assert ask(g, f"python3 {g.SELF} run {b} {digest}")[0] == "deny"
    with pytest.raises(g.Refused, match="locked for now"):
        g.run(b, digest)


@pytest.mark.parametrize("title,yes", [
    ("Owner", True), ("CEO, Founder", True), ("President", True), ("VP, Sales", True), ("Senior Vice President of Sales", True),
    ("Sales Director", True), ("Chief Revenue Officer", True), ("VP of Sales and Marketing", True), ("Head of Sales", True),
    ("Vice President", False), ("VP Finance", False), ("Regional Sales Director", False), ("Account Executive", False),
    ("Assistant to the VP of Sales", False), ("Assistant to the President", False), ("", False)])
def test_only_people_who_can_move_a_deal_are_paid_for(g: Any, title: str, yes: bool) -> None:
    lead = {**good()["leads.csv"][0], "Contact Title": title}
    assert g.needs(lead) == (["email", "phone"] if yes else [])


def test_a_batch_donta_opened_once_may_rest_on_two_databases(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    data = good()
    data["leads.csv"].append({**data["leads.csv"][1], "Contact Name": "Al Day", "Contact Title": "Account Manager",
                              "Contact LinkedIn URL": "https://www.linkedin.com/in/alday"})
    data["proof.csv"] += [{**p, "Contact Name": "Al Day", "Name Seen": "Al Day", "Title Seen": "Account Manager"}
                          for p in data["proof.csv"][2:]]
    data[E].append({**data[E][12], "Contact Name": "Al Day"})
    data[E].append({**data[E][13], "Source": "Clay", "Source URL": "", "Quote": "now VP Sales at Acme"})
    b, pages = write(g, tmp_path / "b", data), {k: v for k, v in PAGES.items() if "jobs.example" not in k}
    monkeypatch.setattr(g, "LOCKED", "locked for now")
    assert "new sales leader from outside': I couldn't open" in check(g, b, pages)[1]
    digest = g.load(b)[1]
    monkeypatch.setattr(g, "ONCE", {digest})
    assert check(g, b, pages)[0] == 0
    answer = ask(g, f"python3 {g.SELF} run {b} {digest}")
    assert answer[0] == "ask" and "two databases agreeing, as you allowed" in answer[1]
    assert "Kim Lott" in answer[1] and "Al Day" not in answer[1] and "$0.52" in answer[1]
    assert g.run(b, digest, lambda _: None, lambda *_: ("x", 0.01)) == 0
    alone = [r for r in data[E] if r["Quote"] != "now VP Sales at Acme"]  # Clay doesn't agree: still held
    monkeypatch.setattr(g, "ONCE", {g.load(write(g, tmp_path / "c", {**data, E: alone}))[1]})
    assert "new sales leader from outside': I couldn't open" in check(g, tmp_path / "c", pages)[1]
    with pytest.raises(g.Refused, match="locked for now"):  # any other batch stays closed
        g.run(b, digest)


# The kinds of company that got through before there was a gate. Everything else about each one is perfect.
STAKE = {"Value": "investment firm"}
SLIPPED = {
    "software company with an investor and its own engineers": [(1, STAKE), (8, {"Value": "software engineers"})],
    "about $100 million a year, by the press": [(2, {"Value": "100", "Source": "press", "Happened On": ago(200),
                                                    "Source URL": "https://news.example/a"})],
    "$146 million in its own press release": [(2, {"Value": "146", "Source": "press", "Happened On": ago(200),
                                                  "Source URL": "https://wire.example/a"})],
    "mostly bought by an investment firm, sales under $5 million": [(0, STAKE), (2, {"Value": "4"}), (3, {"Value": "3-5"})],
    "sold to a bigger supplier": [(1, {"Value": "another company"})],
    "a holding of an investment firm, date and size unknown": [(1, STAKE)],
}  # fmt: skip


@pytest.mark.parametrize("story", SLIPPED)
def test_companies_that_slipped_through_before_now_fail(g: Any, tmp_path: Any, story: str) -> None:
    data = good()
    for row, changes in SLIPPED[story]:
        data[E][row].update(changes)
    code, said = check(g, write(g, tmp_path / "b", data))
    assert code == 1 and said.startswith("FAIL  Acme"), said


def test_the_stand_in_lets_only_free_looks_through(g: Any, monkeypatch: Any) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(g.os, "execv", lambda *a: ran.append(a))
    g.main(["stand-in", "balance"])
    assert ran == [(str(g.REAL), ["treg", "balance"])]
    assert g.main(["stand-in", "call", "treg.people.email.find"]) == 1 and len(ran) == 1


def test_install_works_where_the_command_was_never_installed(g: Any) -> None:
    g.uninstall(lambda _: None)
    g.TREG.unlink()
    said: list[str] = []
    assert g.install(said.append) == 1 and "isn't behind the gate" in said[0]
    assert not g.TREG.exists() and g.profile("https://acme.example/in/sam") == ""


def test_installing_again_from_the_installed_copy(g: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(g, "__file__", str(g.SELF))
    assert g.install(lambda _: None) == 0
    assert ask(g, f"/tmp/python9 {g.SELF} status")[0] == "deny"  # only python3 may start the gate


# ---- free email lookups for one list ----
def email_list(folder: Any, people: int = 2) -> Any:
    path = folder / "people.csv"
    with path.open("w", newline="") as f:
        out = csv.writer(f)
        out.writerow(["Account", "Website", "Contact Name", "Contact Title", "Contact LinkedIn URL"])
        out.writerows([f"Shop {n}", f"https://shop{n}.example/", f"Pat Number{n}", "Office Manager",
                       "" if n else "https://www.linkedin.com/in/pat0/"] for n in range(people))
    return path


def found_in(folder: Any) -> list[tuple[str, str, str]]:
    rows = csv.DictReader((folder / "people-found.csv").open())
    return [(r["Contact Name"], r["Work Email"], r["Email Check"]) for r in rows]


NOTHING = json.dumps({"result": {"output": {"email": None}, "_treg": {}}, "_treg": {"charged_micro": 0}})
TURNED_DOWN = json.dumps({"result": {}, "_treg": {"http_status": 402, "charged_micro": 0}})
VALID = "valid, on the company's domain"


@pytest.fixture
def on(g: Any, monkeypatch: Any) -> Any:
    monkeypatch.setattr(g, "faults", list)
    return g


def test_free_emails_need_no_research_and_no_yes(on: Any, tmp_path: Any) -> None:
    path, heard = email_list(tmp_path), list[str]()
    seller(on, reply("email", "valid", cost=0))
    assert ask(on, f"python3 {on.SELF} free {path}") is None
    assert on.main(["free", str(path)]) == 0
    sent = (on.BASE / "args").read_text()
    assert sent.count("treg.people.email.find:free") == sent.count("--json call") == 2 and "phone" not in sent
    assert "X-Treg-Route" not in sent  # the free lookup may turn down an option it doesn't know
    assert sent.count("linkedin_url") == 1  # left out for the person whose link we don't have
    assert found_in(tmp_path) == [("Pat Number0", "it", VALID), ("Pat Number1", "it", VALID)]
    assert on.emails(path, say=heard.append) == 0 and "Pat Number0: already done" in heard
    assert (on.BASE / "args").read_text() == sent  # nobody is asked about twice
    assert ask(on, f"python3 {on.SELF} emails {path}")[0] == "deny"  # and nobody is paid for after a free find


def test_free_emails_stop_at_30_a_day(on: Any, tmp_path: Any, monkeypatch: Any) -> None:
    path, heard = email_list(tmp_path, 32), list[str]()
    seller(on, reply("email", "valid", cost=0))
    assert on.emails(path, say=heard.append) == 0
    assert "2 people are left: run this again tomorrow" in heard[-2]
    assert (on.BASE / "args").read_text().count("--json call") == 30
    monkeypatch.setattr(on, "timedelta", lambda days: on.date(2030, 1, 2) - on.date(2030, 1, 2))  # a day later
    assert on.emails(path, say=heard.append) == 0 and len(found_in(tmp_path)) == 32


def test_paid_emails_ask_for_the_price_once_and_only_buy_what_is_missing(on: Any, tmp_path: Any) -> None:
    path = email_list(tmp_path, 3)
    with path.open("a") as f:
        f.write("Shop 9,shop9.example,Held Already,Owner,\n")
    path.write_text(path.read_text().replace("LinkedIn URL", "LinkedIn URL,Work Email", 1).replace(
        "Held Already,Owner,", "Held Already,Owner,,held@shop9.example"))  # fmt: skip
    seller(on, reply("email", "unknown", cost=0))
    on.emails(path, say=print)
    assert found_in(tmp_path)[1] == ("Pat Number1", "it", "don't send")  # the free check gave no verdict
    command = f"python3 {on.SELF} emails {path}"
    with pytest.raises(on.Refused, match="wasn't asked about this price"):
        on.emails(path, paid=True)
    kind, why = ask(on, command)
    assert kind == "ask" and "BUY 3 EMAILS? The most it can cost: $0.18. Only emails" in why and "Held" not in why
    seller(on, reply("email", "valid", cost=7000))
    heard: list[str] = []
    assert on.emails(path, paid=True, say=heard.append) == 0 and heard[-1].startswith("Done, for $0.02")
    assert [x[2] for x in found_in(tmp_path)] == [VALID] * 3
    bought = (on.BASE / "args").read_text().split("--json call")[7:]
    assert len(bought) == 3 and all("Max-Cost: 0.06" in b and ":free" not in b for b in bought)
    with pytest.raises(on.Refused, match="wasn't asked"):  # one yes, one run
        on.emails(path, paid=True)
    assert ask(on, command)[0] == "deny"


def test_paid_emails_never_pass_the_price_allowed(on: Any, tmp_path: Any) -> None:
    path = email_list(tmp_path, 2)
    ask(on, f"python3 {on.SELF} emails {path}")
    on.save(on.PASSED, {**on.passed(), "most": 0.06})
    seller(on, reply("email", "valid", cost=7000))
    with pytest.raises(on.Refused, match="could pass what Donta approved"):
        on.emails(path, paid=True)
    ask(on, f"python3 {on.SELF} emails {path}")
    path.write_text(path.read_text() + "Shop 9,shop9.example,Extra Person,Owner,\n")  # changed after the yes
    with pytest.raises(on.Refused, match="wasn't asked"):
        on.emails(path, paid=True)
    assert ask(on, f"python3 {on.SELF} emails {path}", mode="bypassPermissions")[0] == "deny"
    assert ask(on, f"python3 {on.SELF} emails {tmp_path}/none.csv")[0] == "deny"


def test_emails_refuse_a_list_they_cant_use(on: Any, tmp_path: Any, monkeypatch: Any) -> None:
    with pytest.raises(on.Refused, match="names nobody"):
        on.emails(tmp_path / "none.csv")
    path = tmp_path / "people.csv"
    path.write_text("Website,Contact Name\nshop1.example,Pat One\n")
    with pytest.raises(on.Refused, match="LinkedIn column is missing"):
        on.emails(path)
    monkeypatch.setattr(on, "faults", lambda: ["the command"])
    with pytest.raises(on.Refused, match="out of place"):
        on.emails(email_list(tmp_path))
    assert on.ledger() == []


def test_free_emails_stop_at_a_charge_or_refusals(on: Any, tmp_path: Any) -> None:
    path, heard = email_list(tmp_path), list[str]()
    seller(on, TURNED_DOWN)
    assert on.emails(path, say=heard.append) == 0
    assert "Pat Number0: the seller turned down this lookup and charged nothing" in heard[0] and on.free_left("free email", "x") == 30
    with pytest.raises(on.Refused, match="3 in a row"):
        on.emails(email_list(tmp_path, 9))
    seller(on, NOTHING)
    on.emails(email_list(tmp_path, 1), say=heard.append)
    assert heard[-2] == "Pat Number0: nothing found"
    seller(on, reply("email", "valid", cost=7000))
    with pytest.raises(on.Refused, match=r"charged \$0.0070, more than"):
        on.emails(email_list(tmp_path))


def test_phones_and_raw_paid_calls_stay_blocked(on: Any, tmp_path: Any) -> None:
    for paid in ("treg call treg.people.email.find --data '{}'", "treg call treg.people.phone.find --data '{}'",
                 f"python3 {on.SELF} free {tmp_path}/a.csv; treg call x"):
        assert ask(on, paid)[0] == "deny"


def checked(valid: bool, status: str, cost: int = 0) -> str:
    return json.dumps({"result": {"output": {"valid": valid, "status": status}}, "_treg": {"charged_micro": cost}})


def found_before(g: Any, folder: Any, people: int = 1, email: str = "pat@shop0.example") -> Any:
    """A list whose emails an earlier run found but nobody checked."""
    path = email_list(folder, people)
    for n, x in enumerate(g.people(path)[0]):
        g.note(who=g.who_is(x), item="free email", state="found", batch="b", cost=0)
        g.write_found(path, {**x, "Work Email": email.replace("0", str(n)), "Email Check": "not confirmed: don't send"})
    return path


@pytest.mark.parametrize("valid,status,email,want", [
    (True, "deliverable", "pat@shop0.example", VALID),
    (True, "valid", "pat@other.example", "valid, but not on the company's domain: look twice"),
    (True, "accept_all", "pat@shop0.example", "don't send"), (False, "invalid", "pat@shop0.example", "don't send")])  # fmt: skip
def test_found_emails_get_the_free_check(on: Any, tmp_path: Any, valid: bool, status: str, email: str, want: str) -> None:
    path = found_before(on, tmp_path, email=email)
    seller(on, checked(valid, status))
    assert on.emails(path, say=print) == 0
    sent = (on.BASE / "args").read_text()
    assert "treg.people.email.verify:free" in sent and email in sent and "full_name" not in sent
    assert found_in(tmp_path) == [("Pat Number0", email, want)]
    assert next(csv.DictReader((tmp_path / "people-found.csv").open()))["Check Verdict"] == status
    assert on.emails(path, say=print) == 0 and (on.BASE / "args").read_text() == sent  # checked once
    assert ask(on, f"python3 {on.SELF} emails {path}")[0] == ("ask" if want == "don't send" else "deny")


def test_free_checks_stop_at_a_charge_30_a_day_or_an_unreadable_answer(on: Any, tmp_path: Any) -> None:
    path = found_before(on, tmp_path, 32, "pat@shop0.example")
    seller(on, "not json")
    with pytest.raises(on.Refused, match="couldn't be read"):
        on.emails(path, say=print)
    seller(on, checked(True, "valid", cost=4000))
    with pytest.raises(on.Refused, match=r"charged \$0.0040 for a check"):  # the unreadable one can be tried again
        on.emails(path, say=print)
    seller(on, checked(True, "valid"))
    heard: list[str] = []
    assert on.emails(path, say=heard.append) == 0 and "free checks are used" in heard[-2]
    assert (on.BASE / "args").read_text().count("--json call") == 30


def test_the_sellers_own_count_of_free_lookups_wins(on: Any, tmp_path: Any) -> None:
    seller(on, json.dumps({"tool": {"daily_free": {"left": 5, "limit": 30}}}))
    assert on.free_left("free email", "treg.people.email.find:free") == 5
    on.note(who="x", item="free email", state="started", batch="b", most=0)
    seller(on, "no count here")
    assert on.free_left("free email", "treg.people.email.find:free") == 29


def test_phones_only_for_an_opened_list_at_the_price_allowed(on: Any, tmp_path: Any, monkeypatch: Any) -> None:
    path = email_list(tmp_path, 3)
    command = f"python3 {on.SELF} phones {path}"
    assert "hasn't opened this list" in ask(on, command)[1]
    with pytest.raises(on.Refused, match="hasn't opened this list"):
        on.phones(path)
    monkeypatch.setattr(on, "PHONE_LISTS", {on.people(path)[1]})
    kind, why = ask(on, command)
    assert kind == "ask" and "BUY 3 PHONES? The most it can cost: $0.60. Only phones" in why
    with pytest.raises(on.Refused, match="wasn't asked"):  # a yes to phones isn't a yes to emails
        on.emails(path, paid=True)
    seller(on, reply("phone", "match", cost=50000))
    assert on.main(["phones", str(path)]) == 0
    sent = (on.BASE / "args").read_text()
    assert sent.count("treg.people.phone.find") == 3 and "email" not in sent and "Domain-Match" not in sent
    rows = list(csv.DictReader((tmp_path / "people-phones.csv").open()))
    assert [r["Work Phone"] for r in rows] == ["it"] * 3
    with pytest.raises(on.Refused, match="wasn't asked"):  # one yes, one run
        on.phones(path)
    assert "already" in ask(on, command)[1]
    path.write_text(path.read_text() + "Shop 9,shop9.example,Extra Person,Owner,\n")
    assert "hasn't opened this list" in ask(on, command)[1]


def test_phones_stop_at_the_price_or_the_cap(on: Any, tmp_path: Any, monkeypatch: Any) -> None:
    path = email_list(tmp_path, 4)
    monkeypatch.setattr(on, "PHONE_LISTS", {on.people(path)[1]})
    command, heard = f"python3 {on.SELF} phones {path}", list[str]()
    ask(on, command)
    seller(on, TURNED_DOWN)
    assert on.phones(path, heard.append) == 0 and "turned down" in heard[0] and "Spent $0.00" in heard[-1]
    ask(on, command)
    on.save(on.PASSED, {**on.passed(), "most": 0.30})
    seller(on, NOTHING.replace('"charged_micro": 0', '"charged_micro": 150000'))
    with pytest.raises(on.Refused, match=r"stopped at \$0.15"):
        on.phones(path, heard.append)
    assert "Pat Number0: nothing usable found" in heard
    ask(on, command)
    seller(on, reply("phone", "match", cost=900000))
    with pytest.raises(on.Refused, match=r"one phone cost \$0.90"):
        on.phones(path, heard.append)
    ask(on, command)
    monkeypatch.setattr(on, "faults", lambda: ["the command"])
    with pytest.raises(on.Refused, match="out of place"):
        on.phones(path)
