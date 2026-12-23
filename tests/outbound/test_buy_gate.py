"""The check before paid lookups, on made-up leads: the rules one by one, and how many planted bad leads it stops.

Each kind of bad lead is planted 5 times among leads that are right. `PLANTED` are the mistakes the rules were built
for. `FRESH` was written after the rules, scored once and never tuned on, so its misses stay listed in `MISSED`. Both
counts are in the README, which is checked here.
"""

import csv
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from gtm_stack import crm
from gtm_stack.crm import person_ids
from gtm_stack.outbound import buy_gate as gate

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 23)
N = 5
FIRST = ("Alma", "Boris", "Carmen", "Derek", "Elena", "Farid", "Greta", "Hugo", "Irene", "Jonas")
LAST = ("Alder", "Birch", "Castillo", "Dunmore", "Easton", "Fielding", "Granger", "Holloway", "Iverson", "Jarvis")
Row = dict[str, str]
Change = Callable[[Row, list[Row]], object]


def lead(i: int = 0, more: Row | None = None) -> Row:
    first, last = FIRST[i % 10], LAST[(i * 3 + i // 10) % 10]
    return {"Account": f"{LAST[i % 10]} {FIRST[i // 10]} Freight", "Website": f"https://www.firm{i}.example/",
            "Contact Name": f"{first} {last}", "Contact Title": "VP of Sales",
            "Contact LinkedIn URL": f"https://www.linkedin.com/in/{first}-{last}-{i}a/".lower(), "Work Email": "",
            "Phone": ""} | (more or {})  # fmt: skip


def proof(of: Row, **more: str) -> Row:
    """The person's own profile, opened yesterday."""
    return {"Account": of["Account"], "Contact Name": of["Contact Name"], "Source": "LinkedIn profile",
            "Source URL": of["Contact LinkedIn URL"], "Checked On": "2026-12-22", "Name Seen": of["Contact Name"],
            "Company Seen": of["Account"], "Company Website Seen": of["Website"], "Title Seen": "Vice President, Sales", "Still There": "yes",
            "Started On": "2024-03"} | more  # fmt: skip


def save(path: Path, rows: list[Row]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as f:
        out = csv.DictWriter(f, list(rows[0]))
        out.writeheader()
        out.writerows(rows)
    return path


def lines(rows: list[Row], fields: dict[str, tuple[str, ...]]) -> list[gate.Line]:
    return [gate.Line(n, {name: next((r[h] for h in r if h.replace(" ", "").lower() in wanted and r[h]), "")
                          for name, wanted in fields.items()}) for n, r in enumerate(rows, 2)]  # fmt: skip


def judge(leads: list[Row], proofs: list[Row], *want: str, stopped: frozenset[str] = frozenset()) -> list[gate.Verdict]:
    fields = lines(leads, gate.LEAD), lines(proofs, gate.PROOF)
    return gate.judge(*fields, today=TODAY, want=want or gate.ITEMS, stopped=stopped)[0]


def one(change: Row | None = None, *proofs: Row) -> gate.Verdict:
    """A lead with this change; its proof is these changes to a good row (a good row when none is given)."""
    a = lead(0, change)
    return judge([a], [proof(a, **p) for p in proofs or ({},)])[0]


SEARCH = {"Source": "Clay people search", "Source URL": ""}
PRESS = {"Source": "Trade news", "Source URL": "https://news.example/story"}
SITE = {"Source": "Team page", "Source URL": "https://firm0.example/team", "Company Website Seen": ""}


@pytest.mark.parametrize("proofs", [({},), (SITE,), (SEARCH, PRESS), ({}, SEARCH | {"Still There": "not found"}),
                                    (SEARCH, PRESS | {"Company Website Seen": ""}),
                                    ({}, SITE | {"Still There": "not found"}),
                                    ({}, {"Checked On": "2026-01-01", "Still There": "no"})])  # fmt: skip
def test_a_lead_shown_to_be_real_is_ready_to_buy(proofs: tuple[Row, ...]) -> None:
    v = one({}, *proofs)
    assert (v.call, v.why, v.buy, v.notes) == (gate.BUY, (), ("email", "phone"), ()) and v.proof


@pytest.mark.parametrize(("change", "proofs", "call", "why"), [
    # the proof
    ({}, (SEARCH,), "check", "only one source"),
    ({}, (SEARCH, SEARCH), "check", "only one source"),
    ({}, (PRESS, PRESS | {"Source": ""}), "check", "names no source"),
    ({}, ({"Still There": "not found"},), "check", "not found at this company"),
    ({}, ({"Checked On": "2026-11-20"},), "check", "over 30 days old"),
    ({}, ({"Checked On": "2026-12-26"},), "check", "Checked On"),
    ({}, ({"Checked On": "12/22/2026"},), "check", "Checked On"),
    ({}, ({"Still There": "maybe"},), "check", "Still There"),
    ({}, ({"Still There": "no"},), "stop", "says they left"),
    ({}, ({"Title Seen": "Former VP of Sales"},), "stop", "says they left"),
    ({}, (SITE, {"Still There": "no"}), "check", "another source says they are there"),
    ({}, ({"Name Seen": "Boris Birch"},), "check", "another person"),
    ({}, ({"Name Seen": ""},), "check", "no full name"),
    ({}, ({"Source URL": "https://www.linkedin.com/in/alma-alder-other"},), "check", "different LinkedIn profile"),
    ({}, ({"Company Website Seen": "https://firm0.test"},), "check", "about another company (firm0.test)"),
    ({}, ({"Company Website Seen": ""},), "check", "only one source"),
    ({}, ({"Company Website Seen": "", "Company Seen": "Alder Dental"},), "check", "nor its name as listed"),
    ({}, ({"Company Website Seen": "", "Company Seen": ""},), "check", "nor its name as listed"),
    ({}, tuple(s | {"Company Website Seen": ""} for s in (SEARCH, PRESS)), "check", "may share its name"),
    ({}, (SEARCH, PRESS, SITE | {"Still There": "not found"}), "check", "not on the company's own page"),
    ({}, ({"Title Seen": "Director of Sales"},), "check", "another job title"),
    ({}, ({"Title Seen": ""},), "check", "no source shows the job title"),
    ({}, (SEARCH, PRESS | {"Title Seen": ""}), "check", "only one source shows the job title"),
    ({}, (SEARCH, SEARCH | {"Title Seen": ""}), "check", "only one source shows them there"),
    ({}, ({"Started On": "2027-02"},), "check", "Started On"),
    ({}, ({"Started On": "Aug 2026"},), "check", "Started On"),
    ({}, ({"Title Seen": "VP of Sales (consultant)"},), "check", "says more than the job title"),
    # the lead's own row
    ({"Account": ""}, (), "check", "no company name"),
    ({"Website": "https://linkedin.com/company/x"}, (), "check", "no website"),
    ({"Website": "gmail.com"}, (), "check", "no website"),
    ({"Contact Name": "Alma A."}, (), "check", "hidden surname"),
    ({"Contact Name": "Alma"}, (), "check", "no full name"),
    ({"Contact Name": "Sales Team"}, (), "check", "not a person's"),
    ({"Account": "Alder Freight (acquired)"}, (), "check", "closed or was bought"),
    ({"Contact Title": ""}, (), "check", "no job title"),
    ({"Contact LinkedIn URL": "https://linkedin.com/company/firm"}, (SITE,), "check", "isn't a person's profile"),
    ({"Contact LinkedIn URL": "https://linkedin.com/in/zz-top"}, (SITE,), "check", "doesn't hold this contact's name"),
    ({"Work Email": "alma@other.example"}, (), "check", "they may have moved"),
    ({"Account": "Test Company"}, (), "stop", "test record"),
    ({"Contact Name": "Test User"}, (), "stop", "test record"),
])  # fmt: skip
def test_what_keeps_a_lead_off_the_list(change: Row, proofs: tuple[Row, ...], call: str, why: str) -> None:
    v = one(change, *proofs)
    assert v.call == call and v.buy == () and any(why in w for w in v.why), v.why


def test_no_proof_at_all_is_not_a_pass() -> None:
    v = judge([lead()], [])[0]
    assert (v.call, v.why) == ("check", ("no proof that they work there",))


def test_proof_seen_on_the_profile_settles_an_address_without_the_name() -> None:
    assert one({"Contact LinkedIn URL": "https://linkedin.com/in/zz-top"}).call == gate.BUY


def test_only_what_is_missing_is_bought() -> None:
    mine = {"Work Email": "alma@firm0.example"}
    assert one(mine).buy == ("phone",) and one({"Work Email": "none@none.example"}).buy == ("email", "phone")
    assert one(mine | {"Phone": "(212) 555-0100"}).call == gate.HAVE
    a = lead(0, mine)
    assert judge([a], [proof(a)], "email")[0].call == gate.HAVE
    second = {"Website": "firm0.example; firm0-mail.example", "Work Email": "alma@firm0-mail.example"}
    assert one(second, SITE).buy == ("phone",)  # a company may use two domains


def test_a_new_job_passes_with_a_warning() -> None:
    new, old = one({}, {"Started On": "2026-08"}), one({}, {"Started On": "2026-05-01"})
    assert new.call == gate.BUY and "last employer" in new.notes[0] and old.notes == ()


def test_a_person_is_paid_for_once() -> None:
    a, b = lead(0), lead(1)
    twin = b | {"Contact Name": a["Contact Name"], "Contact LinkedIn URL": a["Contact LinkedIn URL"]}
    slid = b | {"Contact LinkedIn URL": a["Contact LinkedIn URL"]}
    again = judge([a, dict(a)], [proof(a)])
    assert [v.call for v in again] == ["buy", "stop"] and again[1].why == ("the same person as row 2",)
    shared = judge([a, twin], [proof(a), proof(twin)])[1]
    assert shared.call == "check" and shared.why == ("the same LinkedIn profile as row 2",)
    assert "its LinkedIn address has another person's name from the list" in judge([a, slid], [proof(a)])[1].why


def test_someone_who_asked_to_stop_is_never_bought() -> None:
    a = lead(0, {"Phone": "(212) 555-0100"})
    for kind, key in (("linkedin", person_ids.profile_key(a["Contact LinkedIn URL"]) or ""), ("phone", "2125550100")):
        v = judge([a], [proof(a)], stopped=frozenset({person_ids.digest((kind, key))}))[0]
        assert v.call == "stop" and v.why == ("asked not to be contacted",)


@pytest.mark.parametrize(("one_", "other", "same"), [
    ("VP Sales", "Vice President of Sales, West", True), ("Sales Manager (Austin)", "Sales Manager", True),
    ("Vice President of Ecommerce", "VP, E-Commerce", True), ("CRO", "Chief Revenue Officer", True),
    ("VP of Business Development", "Vice President Business Developement", True),
    ("VP Sales Northern Region", "VP Sales Southern Region", False),
    ("President", "Vice President", False), ("Sales Manager", "Assistant Sales Manager", False),
    ("VP Sales", "VP Marketing", False), ("", "VP Sales", False)])  # fmt: skip
def test_the_same_job_in_other_words(one_: str, other: str, same: bool) -> None:
    assert gate.same_job(one_, other) is gate.same_job(other, one_) is same


@pytest.mark.parametrize(("other", "same"), [("Alder Pest & Mosquito Control", True), ("Alder Pest, Inc.", True),
                                             ("Alder", True), ("Alder Foods", False), ("", False)])  # fmt: skip
def test_the_same_company_by_name(other: str, same: bool) -> None:
    assert gate.same_company("Alder Pest", other) is gate.same_company(other, "Alder Pest") is same


def test_the_cost_is_the_most_the_list_can_come_to() -> None:
    a, b = lead(0), lead(1, {"Work Email": "boris@firm1.example"})
    found = judge([a, b], [proof(a), proof(b)])
    assert gate.cost(found, {"email": Decimal("0.02"), "phone": Decimal("0.05")}) == Decimal("0.12")


def test_a_file_is_read_whatever_its_separator_and_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "leads.csv"
    path.write_text("Company;Domain;Full Name;Job Title\n\nAcme;acme.example;Ann Lee;CFO\nBirch;birch.example;Bo Li\n")
    rows = gate.read(path, gate.LEAD)
    assert [(r.number, r["account"], r["title"], r["phone"]) for r in rows] == [(3, "Acme", "CFO", ""),
                                                                               (4, "Birch", "", "")]  # fmt: skip


@pytest.mark.parametrize(("text", "says"), [
    ("Company,Name,Title\nA,B,C\n", "missing column(s): website"),
    ("Company,Website,Name,Title,Title\nA,a.example,B C,D,E\n", "two columns with the same name for title"),
    ("Company,Website,Name,Title\nA,a.example,B C,VP, Sales\n", "row 2 has more cells"),
    ('Company,Website,Name,Title\n"A,a.example,B C,D\n', "broken quote"),
    ("Company,Website,Name,Title\n", "no rows"),
    ("", "missing column(s)"),
])  # fmt: skip
def test_a_file_that_cannot_be_read_for_sure_is_refused(tmp_path: Path, text: str, says: str) -> None:
    path = tmp_path / "leads.csv"
    path.write_text(text)
    with pytest.raises(crm.ImportFailed) as err:
        gate.read(path, gate.LEAD)
    assert says in str(err.value) and "a.example" not in str(err.value)
    with pytest.raises(crm.ImportFailed, match=r"nope\.csv can't be read"):
        gate.read(tmp_path / "nope.csv", gate.LEAD)


# --- planted bad leads ------------------------------------------------------------------------------------------


def put(**values: str) -> Change:
    """Change the lead's row."""
    return lambda a, _: a.update({k.replace("_", " "): v for k, v in values.items()})


def seen(**values: str) -> Change:
    """Change what its proof shows."""
    return lambda _, ps: ps[0].update({k.replace("_", " "): v for k, v in values.items()})


def fill(of: str, value: Callable[[Row], str]) -> Change:
    return lambda a, ps: (a if of in a else ps[0]).update({of: value(a)})


PLANTED: dict[str, Change] = {
    "nobody looked": lambda _, ps: ps.clear(),
    "left the company": seen(Still_There="no"),
    "searched for and not found": seen(Still_There="not found"),
    "one database says so and nothing else": seen(**SEARCH),
    "one database asked twice": lambda _, ps: ps.__setitem__(slice(None), [ps[0] | SEARCH, ps[0] | SEARCH]),
    "looked at last spring": seen(Checked_On="2026-04-02"),
    "a company of the same name elsewhere": seen(Company_Website_Seen="https://firm.test"),
    "matched by the company's name alone": seen(Company_Website_Seen=""),
    "someone else of the same first name": fill("Name Seen", lambda a: a["Contact Name"].split()[0] + " Zimmer"),
    "changed jobs inside the company": seen(Title_Seen="Director of Operations"),
    "former in the title": seen(Title_Seen="Former VP of Sales"),
    "surname hidden": fill("Contact Name", lambda a: a["Contact Name"].split()[0] + " Q."),
    "no website": put(Website=""),
    "a LinkedIn company page for the person": put(Contact_LinkedIn_URL="https://www.linkedin.com/company/firm"),
    "an address we hold is at another company": put(Work_Email="someone@elsewhere.example"),
    "one database under two names": lambda _, ps: ps.__setitem__(
        slice(None), [ps[0] | SEARCH, ps[0] | SEARCH | {"Source": "Clay"}]),
    "on leave or a contractor": seen(Title_Seen="VP of Sales (contract)"),
    "an end year in the title": seen(Title_Seen="VP of Sales (2021 - 2025)"),
    "a team's name for the person": put(Contact_Name="Sales Team"),
    "a company that was bought": lambda a, _: a.update(Account=a["Account"] + " (acquired by Birch)"),
    "a test record": put(Account="Test Account 7"),
}


# Written after the rules above and scored once. Never change a rule because of these: write a third set instead.
FRESH: dict[str, Change] = {
    "seen at the parent company": seen(Company_Website_Seen="https://holdings.example"),
    "the website is a letter off": lambda a, _: a.update(Website=a["Website"].replace("firm", "frim")),
    "the page of a namesake": seen(Source_URL="https://www.linkedin.com/in/alma-alder-dds"),
    "a title from the row above": put(Contact_Title="Warehouse Associate"),
    "two old databases that copy each other": lambda _, ps: ps.__setitem__(
        slice(None), [ps[0] | {"Source": s, "Source URL": f"https://{s}.example/p"} for s in ("rocket", "zoom")]),
    "promoted since the list was made": seen(Title_Seen="Chief Revenue Officer"),
    "a notice that they are leaving": seen(Title_Seen="VP of Sales, last day January 15"),
    "starts next month": seen(Started_On="2027-01-15"),
    "open to work": seen(Title_Seen="VP of Sales | Open to work"),
    "a board seat, not the job": seen(Title_Seen="Board member"),
    "died": seen(Title_Seen="VP of Sales (in memoriam)"),
    "two people in one cell": lambda a, ps: a.update({"Contact Name": a["Contact Name"] + " / Sam Poe"}),
    "a phone number for a name": put(Contact_Name="212 555 0100"),
    "yes with no page to look at": seen(Source_URL=""),
}  # fmt: skip


def score(kinds: dict[str, Change]) -> dict[str, int]:
    """For each kind, how many of 5 stay off the buy list. The 25 right leads around them must all be on it."""
    out = {}
    for kind, change in kinds.items():
        leads = [lead(i) for i in range(30)]
        proofs = []
        for i, a in enumerate(leads):
            mine = [proof(a)]
            if i % 6 == 3:
                change(a, mine)
                for p in mine:  # the proof is filed under the lead as listed
                    p.update({k: a[k] for k in ("Account", "Contact Name")})
            proofs += mine
        found = judge(leads, proofs)
        assert all(v.call == gate.BUY for i, v in enumerate(found) if i % 6 != 3), kind
        out[kind] = sum(v.call in (gate.CHECK, gate.STOP) for i, v in enumerate(found) if i % 6 == 3)
    return out


def test_planted_bad_leads_are_kept_off_the_buy_list() -> None:
    assert score(PLANTED) == dict.fromkeys(PLANTED, N)


# Off the first try, and left that way: the rules read a title's rank, not every remark someone adds to one.
MISSED = {"two old databases that copy each other", "a notice that they are leaving", "open to work", "died",
          "two people in one cell"}  # fmt: skip


def test_fresh_bad_leads_and_the_counts_in_the_readme() -> None:
    fresh = score(FRESH)
    assert fresh == {kind: 0 if kind in MISSED else N for kind in FRESH}
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"{N * len(PLANTED)} of {N * len(PLANTED)} planted bad leads" in readme
    assert f"{sum(fresh.values())} of {N * len(FRESH)} fresh bad leads" in readme
