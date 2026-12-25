"""The trigger list, on made-up companies: the rules one by one, and how many planted traps it falls for."""

import csv
import html
import sqlite3
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm
from gtm_stack.crm import person_ids
from gtm_stack.data import lifecycle, warehouse
from gtm_stack.outbound import triggers as t

ROOT = Path(__file__).resolve().parents[2]
TODAY = date(2026, 12, 25)
NOW = datetime(2026, 12, 25, 18, tzinfo=UTC)
N = 5
Row = dict[str, str]


def row(kind: str = "bought a company", **more: str) -> Row:
    return {"Account": "Alder Supply", "Website": "https://www.alder.example/", "Trigger": kind,
            "Happened On": "2026-10-02", "Seen On": "2026-12-20", "Source URL": "https://news.example/1",
            "What We Saw": "It bought Birch Parts.", "Who": "outside sales, Tucson" if kind == "rep left" else "", "Ruled Out": "", "Cause": ""} | more  # fmt: skip


def two(kind: str = "bought a company", **more: str) -> list[Row]:
    """One change, on pages of two websites."""
    return [row(kind, **{"Source URL": f"https://{site}.example/1"} | more) for site in ("news", "paper")]


def save(path: Path, rows: list[Row]) -> Path:
    with path.open("w", newline="", encoding="utf-8") as f:
        out = csv.DictWriter(f, list(rows[0]))
        out.writeheader()
        out.writerows(rows)
    return path


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(tmp_path / "warehouse.db")
    warehouse.migrate(c)
    yield c
    c.close()


def put(conn: sqlite3.Connection, tmp_path: Path, *rows: Row, now: datetime = NOW, tenant: str = "acme") -> tuple[int, int]:
    with conn:
        return t.add(conn, tenant, t.read(save(tmp_path / "seen.csv", list(rows)), TODAY), now)


def one(conn: sqlite3.Connection, tmp_path: Path, *rows: Row, today: date = TODAY) -> t.Company:
    put(conn, tmp_path, *rows)
    (c,), _ = t.rank(conn, "acme", today)
    return c


def kinds(c: t.Company) -> list[str]:
    return [x.kind for x in c.changes]


# --- the file ---


@pytest.mark.parametrize("bad, why", [
    ({"Account": ""}, "no company name"),
    ({"Website": ""}, "no website of the company's own"),
    ({"Website": "https://www.linkedin.com/company/alder"}, "no website of the company's own"),
    ({"Trigger": "reps left"}, "Trigger must be one of: bought a company, new leader"),
    ({"Trigger": "price increase"}, "Trigger must be one of"),
    ({"Trigger": "moved"}, "Trigger must be one of"),
    ({"Seen On": ""}, "Seen On isn't a past day"),
    ({"Seen On": "2026-12"}, "Seen On isn't a past day"),
    ({"Seen On": "2026-12-27"}, "Seen On isn't a past day"),
    ({"Happened On": "last week"}, "Happened On isn't a day or month before Seen On"),
    ({"Happened On": "2026-12-21"}, "Happened On isn't a day or month before Seen On"),
    ({"Source URL": "news.example/1"}, "Source URL isn't a page's address"),
    ({"Source URL": "javascript://alert.example/1"}, "Source URL isn't a page's address"),
    ({"What We Saw": ""}, "What We Saw is empty"),
    ({"Trigger": "rep left"}, "Who is empty: give the job"),
])  # fmt: skip
def test_a_bad_row_refuses_the_file_and_names_the_row_not_the_value(tmp_path: Path, bad: Row, why: str) -> None:
    with pytest.raises(crm.ImportFailed) as err:
        t.read(save(tmp_path / "seen.csv", [row(), row("new leader", **bad)]), TODAY)
    assert f"seen.csv: nothing was added. row 3: {why}" in str(err.value) and "Alder" not in str(err.value)


def test_many_bad_rows_are_cut_short_and_the_same_change_twice_is_refused(tmp_path: Path) -> None:
    with pytest.raises(crm.ImportFailed, match=r"row 11: no company name; and 2 more\Z"):
        t.read(save(tmp_path / "seen.csv", [row(Account="") for _ in range(12)]), TODAY)
    with pytest.raises(crm.ImportFailed, match="row 3: the same company, trigger, page and Who as row 2; keep one"):
        t.read(save(tmp_path / "seen.csv", [row(), row(Website="alder.example")]), TODAY)


def test_columns_a_file_may_leave_out_and_ones_it_may_not(tmp_path: Path) -> None:
    short = {k: v for k, v in row().items() if k not in ("Who", "Ruled Out", "Cause")}
    (got,) = t.read(save(tmp_path / "seen.csv", [short]), TODAY)
    assert (got["site"], got["who"], got["ruled_out"], got["cause"]) == ("alder.example", "", "", "")
    del short["Seen On"]
    with pytest.raises(crm.ImportFailed, match=r"missing column\(s\): seenon"):
        t.read(save(tmp_path / "seen.csv", [short]), TODAY)


def test_a_day_may_be_written_by_someone_a_time_zone_ahead(tmp_path: Path) -> None:
    assert t.read(save(tmp_path / "seen.csv", [row(**{"Seen On": "2026-12-26"})]), TODAY)


def test_span() -> None:
    assert t.span("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))
    assert t.span("2026-02-03") == (date(2026, 2, 3), date(2026, 2, 3)) and t.span("soon") is None


# --- what earns points ---


@pytest.mark.parametrize("kind, points", [
    ("bought a company", 3), ("new leader", 3), ("system switch", 3), ("new branch", 2), ("hiring a sales leader", 1)])
def test_a_dated_change_on_two_websites_earns_its_points(conn: sqlite3.Connection, tmp_path: Path, kind: str,
                                                          points: int) -> None:  # fmt: skip
    c = one(conn, tmp_path, *two(kind))
    assert c.points == points and kinds(c) == [kind] and c.check == []


@pytest.mark.parametrize("second", [
    "https://news.example/2", "https://www.news.example/1", "https://jobs.news.example/1", "https://localhost/1"])
def test_one_website_is_not_proof_however_many_of_its_pages(conn: sqlite3.Connection, tmp_path: Path, second: str) -> None:
    c = one(conn, tmp_path, row(), row(**{"Source URL": second}))
    assert (c.points, c.could, c.group) == (0, 3, t.CHECK)
    assert c.check == ["It bought Birch Parts: find it on a second website"]


def test_the_companys_own_page_and_one_other_are_proof(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row(**{"Source URL": "https://www.alder.example/news"}), row(**{"Happened On": "2026-11"}))
    assert c.points == 3 and c.latest == "2026-11"


def test_a_kind_of_change_counts_once_and_who_tells_two_apart(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row(Who="Birch"), row(Who="Cedar", **{"Source URL": "https://paper.example/2"}))
    assert (c.points, c.could, len(c.check)) == (0, 3, 2)  # two purchases, each on one website
    c = one(conn, tmp_path, *two(Who="birch "), *two(Who="Cedar", **{"Happened On": "2026-11-01"}))
    assert (c.points, c.latest, c.check) == (3, "2026-11-01", [])


def test_changes_with_one_cause_count_once(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, *two("system switch", Cause="The sale"), row("new branch", Cause=" the  sale "),
            row("new branch", **{"Source URL": "https://paper.example/1"}))  # fmt: skip
    assert kinds(c) == ["system switch"] and (c.points, c.group) == (3, t.CHECK)  # said on one of its pages is enough
    c = one(conn, tmp_path, *two("new leader", Cause="retired"))
    assert (c.points, c.group) == (6, t.FIRST)


def test_only_less_than_12_months_counts(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, *two(**{"Happened On": "2025-12-26"}), *two("system switch", **{"Happened On": "2025-12-25"}),
            *two("new leader", **{"Happened On": "2025-12"}))  # fmt: skip  # some of its days are too old, so all are
    assert kinds(c) == ["bought a company"] and c.check == []


def test_no_date_or_no_page_is_listed_to_check_and_earns_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row(**{"Happened On": ""}), row("new branch", **{"Source URL": "", "Happened On": ""}))
    assert (c.points, c.could, c.group) == (0, 5, t.CHECK)
    assert c.check == ["It bought Birch Parts: find the date", "It bought Birch Parts: find the date and a page that shows it"]
    # Two pages that have the date settle it, whatever the first one lacks.
    c = one(conn, tmp_path, row(**{"Source URL": "https://a.example/2"}), row(**{"Source URL": "https://b.example/2"}))
    assert (c.points, c.could, len(c.check)) == (3, 2, 1)


def test_a_page_opened_over_7_days_ago_has_to_be_opened_again(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, *two(**{"Seen On": "2026-12-18"}))
    assert c.points == 3
    (c,), _ = t.rank(conn, "acme", date(2026, 12, 26))
    assert (c.points, c.could, c.group) == (0, 3, t.CHECK)
    assert c.check == ["It bought Birch Parts: open the page again, last opened on December 18, 2026"]
    c = one(conn, tmp_path, row("new leader", **{"Seen On": "2026-12-01", "Happened On": ""}))
    assert c.check == ["It bought Birch Parts: find the date and open the page again, last opened on December 1, 2026"]


def test_a_change_ruled_out_or_a_look_that_found_nothing_earns_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, *two(**{"Ruled Out": "only a building"}),
            row("none", **{"What We Saw": "", "Happened On": "", "Seen On": "2026-12-24"}))
    assert (c.points, c.could, c.group, c.looked) == (0, 0, t.WAIT, "2026-12-24") and t.notes(c) == []


def test_a_sales_job_earns_nothing_however_long_and_wherever_it_is_open(conn: sqlite3.Connection, tmp_path: Path) -> None:
    jobs = [r for who in ("Mesa", "Yuma") for r in two("sales job open", Who=who, **{
        "Happened On": "2026-03-01", "What We Saw": "An outside sales job is open."})]  # fmt: skip
    c = one(conn, tmp_path, *jobs)
    assert (c.points, c.could, c.group) == (0, 0, t.WAIT)
    assert t.notes(c) == ["ask about the sales job seen open on December 20, 2026, which earns no points: An outside sales job is open"]


def left(who: str, day: str = "2026-02-01", **more: str) -> list[Row]:
    return two("rep left", **{"Who": who, "Happened On": day, "What We Saw": f"The {who} rep left."} | more)


def test_two_reps_leaving_is_strong_and_one_is_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, *left("Tucson"))
    assert (c.points, c.could, c.check) == (0, 0, ["reps leaving count from 2; proven so far: 1"])
    c = one(conn, tmp_path, left("Yuma")[0])
    assert (c.points, c.could) == (0, 3) and "Yuma: The Yuma rep left: find it on a second website" in c.check
    c = one(conn, tmp_path, *left("Mesa", "2026-03-01"))
    assert (kinds(c), c.points, c.latest, len(c.check)) == (["reps left"], 3, "2026-03-01", 1)


def test_reps_who_left_because_of_the_sale_are_not_a_second_change(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, *two(Cause="the sale"), *left("Mesa"), *left("Yuma", Cause="The sale"))
    assert (c.points, c.group) == (3, t.CHECK)


# --- the order ---


def test_groups_and_order(conn: sqlite3.Connection, tmp_path: Path) -> None:
    def at(name: str, *of: str, **more: str) -> list[Row]:
        return [r for k in of for r in two(k, **{"Account": name, "Website": f"{name.lower()}.example"} | more)]

    put(conn, tmp_path, *at("Zinc", "none"), *at("Amber", "none"), *at("Weak", "new branch", "hiring a sales leader"),
        *at("Hiring", "hiring a sales leader"), *at("Six", "system switch", "new leader"),
        *at("Five", "bought a company", "new branch"), *at("Four", "new leader", "hiring a sales leader"),
        *at("Early", "bought a company", **{"Happened On": "2026-03-01"}), *at("Recent", "bought a company"),
        *at("Undated", "system switch", **{"Happened On": ""}))
    found, _ = t.rank(conn, "acme", TODAY)
    assert [(c.account, c.points, c.group) for c in found] == [
        ("Six", 6, t.FIRST), ("Five", 5, t.FIRST), ("Four", 4, t.CHECK), ("Recent", 3, t.CHECK), ("Weak", 3, t.CHECK),
        ("Early", 3, t.CHECK), ("Undated", 0, t.CHECK), ("Hiring", 1, t.WAIT), ("Amber", 0, t.WAIT), ("Zinc", 0, t.WAIT)]
    assert t.rank(conn, "another business", TODAY) == ([], 0)


def test_the_bar_needs_two_changes_whatever_the_points_are_set_to(conn: sqlite3.Connection, tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setattr(t, "PASS_AT", 3)
    assert one(conn, tmp_path, *two()).group == t.CHECK
    assert one(conn, tmp_path, *two("hiring a sales leader")).group == t.FIRST


def test_the_guide_gives_the_points_and_the_settings_in_use() -> None:
    guide = " ".join((ROOT / "docs/triggers.md").read_text(encoding="utf-8").split())
    for kind in t.KINDS.values():
        assert f"| {kind.label} | {kind.points} |" in guide
    for said in (t.BAR, f"less than {t.LATELY.days // 30} months", f"last {t.LOOKED.days} days", f"{ {2: 'two'}[t.SOURCES]} different websites",
                 f"from {t.REPS} reps", f"{t.CLOSE_AT} points or more"):  # fmt: skip
        assert said in guide, said


# --- keeping it up to date ---


def test_a_later_look_replaces_the_row_and_an_earlier_one_is_left_out(conn: sqlite3.Connection, tmp_path: Path) -> None:
    assert put(conn, tmp_path, *two()) == (2, 0) == put(conn, tmp_path, *two())
    assert put(conn, tmp_path, row(**{"Seen On": "2026-12-01", "Ruled Out": "old look"})) == (0, 1)
    assert put(conn, tmp_path, row(**{"Seen On": "2026-12-21", "Account": "Alder Supply Co"})) == (1, 0)
    (c,), _ = t.rank(conn, "acme", TODAY)
    assert (c.account, c.points, c.looked) == ("Alder Supply Co", 3, "2026-12-21")


def test_someone_contacted_comes_back_only_for_something_new_that_counts(conn: sqlite3.Connection, tmp_path: Path) -> None:
    def later(day: int, *rows: Row) -> t.Company:
        put(conn, tmp_path, *rows, now=datetime(2026, 12, day, 18, tzinfo=UTC))
        (c,), _ = t.rank(conn, "acme", TODAY)
        return c

    put(conn, tmp_path, *two(), *two("new leader"))
    t.mark(conn, "acme", "www.alder.example", NOW, contacted=TODAY)
    assert later(26, *two(**{"Seen On": "2026-12-21"}), row(**{"Source URL": "https://third.example/1"})).group == t.DONE  # the same change
    assert later(26, row("new branch")).group == t.DONE  # nothing that counts yet
    c = later(27, row("new branch", **{"Source URL": "https://paper.example/1"}))  # now it is proven
    assert c.group == t.FIRST and t.notes(c)[0] == "new since you contacted them on December 25, 2026"
    t.mark(conn, "acme", "alder.example", datetime(2026, 12, 27, 19, tzinfo=UTC), contacted=date(2026, 12, 27))
    assert t.rank(conn, "acme", TODAY)[0][0].group == t.DONE


def test_what_was_already_on_the_list_is_not_new_to_someone_called_before_that(conn: sqlite3.Connection,
                                                                               tmp_path: Path) -> None:  # fmt: skip
    put(conn, tmp_path, *two())
    t.mark(conn, "acme", "alder.example", NOW, contacted=date(2026, 12, 1))
    assert t.rank(conn, "acme", TODAY)[0][0].group == t.DONE


def test_left_alone_and_put_back(conn: sqlite3.Connection, tmp_path: Path) -> None:
    put(conn, tmp_path, *two())
    t.mark(conn, "acme", "alder.example", NOW, contacted=TODAY)
    t.mark(conn, "acme", "https://alder.example/about", NOW, alone=TODAY)
    assert t.rank(conn, "acme", TODAY) == ([], 1)
    t.mark(conn, "acme", "alder.example", NOW)
    (c,), alone = t.rank(conn, "acme", TODAY)
    assert (c.contacted, c.group, alone) == ("", t.CHECK, 0)
    for site in ("birch.example", "", "not a site"):
        with pytest.raises(t.UnknownCompany, match="is in the trigger database"):
            t.mark(conn, "acme", site, NOW, contacted=TODAY)


def test_one_on_hold_is_to_check_whatever_its_points_until_put_back(conn: sqlite3.Connection, tmp_path: Path) -> None:
    put(conn, tmp_path, *two(), *two("new leader"))
    t.mark(conn, "acme", "alder.example", NOW, held="confirm their size")
    (c,), _ = t.rank(conn, "acme", TODAY)
    assert (c.points, c.group, t.notes(c)) == (6, t.CHECK, ["on hold: confirm their size"])
    t.mark(conn, "acme", "alder.example", NOW, contacted=TODAY)
    (c,), _ = t.rank(conn, "acme", TODAY)
    assert (c.group, c.held) == (t.DONE, "confirm their size")
    t.mark(conn, "acme", "alder.example", NOW)
    assert t.rank(conn, "acme", TODAY)[0][0].group == t.FIRST


def test_an_erased_persons_own_page_is_forgotten_and_nothing_else(conn: sqlite3.Connection, tmp_path: Path) -> None:
    url = "https://www.linkedin.com/in/ann-alder-1/"
    rows = [row("rep left", Who=who, **{"Source URL": u}) for who, u in (("Tucson", url), ("Mesa", "https://www.linkedin.com/in/bo-birch-2"))]
    put(conn, tmp_path, *rows)
    put(conn, tmp_path, *rows, tenant="other")
    assert t.forget(conn, "acme") == 0
    with conn:
        lifecycle.stop_ids(conn, "acme", {(k, person_ids.digest((k, v))) for k, v in person_ids.of([("linkedin", url)])})
    assert t.forget(conn, "acme") == 1
    assert [tuple(r) for r in conn.execute("SELECT tenant, who FROM trigger_sightings ORDER BY 1, 2")] == [
        ("acme", "mesa"), ("other", "mesa"), ("other", "tucson")]


# --- the page ---


def test_the_page_shows_why_and_escapes_what_a_file_says(conn: sqlite3.Connection, tmp_path: Path) -> None:
    bad = {"Account": "<b>Alder</b>", "What We Saw": "<script>x</script>."}
    c = one(conn, tmp_path, *two(**bad, **{"Happened On": "2026-10-01"}), row(**bad, **{"Source URL": 'https://news.example/"><i>'}),
            row("sales job open", **bad))
    page = t.to_html([c], TODAY, made_up=True)
    assert "<script" not in page and "<i>" not in page and "&lt;b&gt;Alder&lt;/b&gt;" in page
    assert "Made-up companies" in page and "Made-up" not in t.to_html([c], TODAY)
    assert "Check first (1)" in page and "October 2, 2026" in page and "3 points" in page and "Contact first (" not in page
    assert "Ask about the sales job seen open on December 20, 2026" in page
    assert "1 companies watched" not in page and "1 company watched" in page


def test_a_long_group_is_cut_short_on_the_page(conn: sqlite3.Connection, tmp_path: Path) -> None:
    put(conn, tmp_path, *(r for n in range(t.SHOWN + 2)
                          for k in ("bought a company", "hiring a sales leader") for r in two(k, Account=f"Firm {n}", Website=f"{k[:3]}{n}.example")))  # fmt: skip
    page = t.to_html(t.rank(conn, "acme", TODAY)[0], TODAY)
    assert page.count('class="co"') == t.SHOWN and page.count("And 2 more in the CSV file.") == 2
    assert "Firm 1 (1)" in page and html.escape("company's own invoices", quote=False) in page


# --- planted traps: rows that look like enough and aren't --------------------------------------------------------
# Each company also has a real strong change, so one trap that counted would put it on the contact list.

Seen = tuple[str, Row]


def on(kind: str, *sites: str, **more: str) -> list[Seen]:
    return [(kind, {"Source URL": f"https://{s}.example/1"} | more) for s in sites or ("news", "paper")]


B, L, W, NEW, R = "bought a company", "new leader", "system switch", "new branch", "rep left"
LEADER, BIRCH = on(L), on(B)
TRAPS: dict[str, list[Seen]] = {
    "bought someone over a year ago": [*LEADER, *on(B, **{"Happened On": "2025-10-01"})],
    "a month that started over a year ago": [*LEADER, *on(B, **{"Happened On": "2025-12"})],
    "a purchase with no date": [*LEADER, *on(B, **{"Happened On": ""})],
    "a purchase only a people database shows": [*LEADER, (B, {"Source URL": ""})],
    "a purchase on one website": [*LEADER, *on(B, "news")],
    "a purchase on two pages of one website": [*LEADER, *on(B, "news", "www.news")],
    "two purchases, each on one website": [*LEADER, *on(B, "news", Who="Birch"), *on(B, "paper", Who="Cedar")],
    "pages nobody opened again": [*LEADER, *on(B, **{"Seen On": "2026-12-10"})],
    "one page of two opened again": [*LEADER, *on(B, "news"), *on(B, "paper", **{"Seen On": "2026-12-10"})],
    "a new website, not a new order system": [*LEADER, *on(W, **{"Ruled Out": "only a new look"})],
    "a sale that brought a new owner and a new system": [*on(L, Cause="the sale"), *on(W, Cause="The sale")],
    "a purchase and the branch that came with it": [*on(B, Cause="Birch"), *on(NEW, Cause="birch")],
    "a sales job open for months": [*BIRCH, *on("sales job open", **{"Happened On": "2026-03-01"})],
    "sales jobs open in three territories": [*BIRCH, *(x for w in ("Mesa", "Yuma", "Reno") for x in on("sales job open", Who=w))],
    "one rep gone": [*BIRCH, *on(R, Who="Mesa")],
    "one rep gone, written twice": [*BIRCH, *on(R, Who="Mesa"), *on(R, "third", "fourth", Who=" mesa")],
    "two reps gone, one of them on one website": [*BIRCH, *on(R, Who="Mesa"), *on(R, "news", Who="Yuma")],
    "hiring a sales leader": [*BIRCH, *on("hiring a sales leader")],
    "a new branch and hiring, nothing strong": [*on(NEW), *on("hiring a sales leader")],
}  # fmt: skip
REAL: dict[str, list[Seen]] = {
    "a purchase and a new leader": [*LEADER, *BIRCH],
    "a month inside the year": [*LEADER, *on(W, **{"Happened On": "2026-01"})],
    "a new branch beside a strong change": [*BIRCH, *on(NEW)],
    "two reps gone": [*BIRCH, *on(R, Who="Mesa"), *on(R, Who="Yuma")],
    "the company's own page and one other": [*LEADER, (B, {"Source URL": "https://www.{site}/news"}), *on(B, "news")],
}  # fmt: skip


def test_planted_traps_never_reach_the_contact_list_and_real_changes_do(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rows: list[Row] = []
    for sort, some in (("trap", TRAPS), ("real", REAL)):
        for k, seen in enumerate(some.values()):
            for n in range(N):
                who: dict[str, Any] = {"Account": f"{sort} {k} {n}", "Website": f"{sort}{k}-{n}.example"}
                rows += [row(kind, **who, **more | {"Source URL": more["Source URL"].replace("{site}", who["Website"])})
                         for kind, more in seen]  # fmt: skip
    put(conn, tmp_path, *rows)
    found, _ = t.rank(conn, "acme", TODAY)
    call = {c.account for c in found if c.group == t.FIRST}
    fell = sorted({a.rsplit(" ", 1)[0] for a in call if a.startswith("trap")})
    assert not fell and sum(a.startswith("real") for a in call) == N * len(REAL)
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert f"{N * len(TRAPS)} of {N * len(TRAPS)} planted traps" in readme and f"{N * len(REAL)} of {N * len(REAL)} real changes" in readme
