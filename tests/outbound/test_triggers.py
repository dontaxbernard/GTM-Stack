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
            "What We Saw": "It bought Birch Parts.", "Who": "outside sales, Tucson" if kind == "rep left" else "",
            "Years There": "", "Ruled Out": ""} | more  # fmt: skip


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
    ({"Trigger": "empty territory"}, "Trigger must be one of: bought a company, system switch"),
    ({"Trigger": "moved"}, "Trigger must be one of"),
    ({"Seen On": ""}, "Seen On isn't a past day"),
    ({"Seen On": "2026-12"}, "Seen On isn't a past day"),
    ({"Seen On": "2026-12-27"}, "Seen On isn't a past day"),
    ({"Happened On": "last week"}, "Happened On isn't a day or month before Seen On"),
    ({"Happened On": "2026-12-21"}, "Happened On isn't a day or month before Seen On"),
    ({"Source URL": "news.example/1"}, "Source URL isn't a page's address"),
    ({"Source URL": "javascript://alert.example/1"}, "Source URL isn't a page's address"),
    ({"What We Saw": ""}, "What We Saw is empty"),
    ({"Trigger": "rep left"}, "Who is empty"),
    ({"Years There": "about 5"}, "Years There isn't a whole number"),
    ({"Years There": "2019"}, "Years There isn't a whole number"),
])  # fmt: skip
def test_a_bad_row_refuses_the_file_and_names_the_row_not_the_value(tmp_path: Path, bad: Row, why: str) -> None:
    with pytest.raises(crm.ImportFailed) as err:
        t.read(save(tmp_path / "seen.csv", [row(), row("price increase", **bad)]), TODAY)
    assert f"seen.csv: nothing was added. row 3: {why}" in str(err.value) and "Alder" not in str(err.value)


def test_many_bad_rows_are_cut_short_and_the_same_change_twice_is_refused(tmp_path: Path) -> None:
    with pytest.raises(crm.ImportFailed, match=r"row 11: no company name; and 2 more\Z"):
        t.read(save(tmp_path / "seen.csv", [row(Account="") for _ in range(12)]), TODAY)
    with pytest.raises(crm.ImportFailed, match="row 3: the same company, trigger, page and rep as row 2; keep one"):
        t.read(save(tmp_path / "seen.csv", [row(), row(Website="alder.example")]), TODAY)


def test_columns_a_file_may_leave_out_and_ones_it_may_not(tmp_path: Path) -> None:
    short = {k: v for k, v in row().items() if k not in ("Who", "Years There", "Ruled Out")}
    (got,) = t.read(save(tmp_path / "seen.csv", [short]), TODAY)
    assert (got["site"], got["who"], got["years_there"], got["ruled_out"]) == ("alder.example", "", None, "")
    del short["Seen On"]
    with pytest.raises(crm.ImportFailed, match=r"missing column\(s\): seenon"):
        t.read(save(tmp_path / "seen.csv", [short]), TODAY)


def test_a_day_may_be_written_by_someone_a_time_zone_ahead(tmp_path: Path) -> None:
    assert t.read(save(tmp_path / "seen.csv", [row(**{"Seen On": "2026-12-26"})]), TODAY)


def test_span() -> None:
    assert t.span("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))
    assert t.span("2026-02-03") == (date(2026, 2, 3), date(2026, 2, 3)) and t.span("soon") is None


# --- what earns points ---


@pytest.mark.parametrize("kind, points", [("bought a company", 3), ("system switch", 3), ("new leader", 2),
                                          ("service trouble", 2), ("price increase", 1)])
def test_a_dated_change_with_a_page_earns_its_points(conn: sqlite3.Connection, tmp_path: Path, kind: str,
                                                     points: int) -> None:  # fmt: skip
    c = one(conn, tmp_path, row(kind))
    assert c.points == points and kinds(c) == [kind] and c.check == []


def test_two_pages_about_one_change_count_once_and_the_later_one_is_shown(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row(), row(**{"Source URL": "https://news.example/2", "Happened On": "2026-11"}))
    assert c.points == 3 and c.changes[0].url == "https://news.example/2" and c.latest == "2026-11"


def test_only_the_last_12_months_count(conn: sqlite3.Connection, tmp_path: Path) -> None:
    on_the_day = row(**{"Happened On": "2025-12-25"})
    late = row("system switch", **{"Happened On": "2025-12-24"})
    month = row("new leader", **{"Happened On": "2025-12"})  # some of its days are too old, so all are
    c = one(conn, tmp_path, on_the_day, late, month)
    assert kinds(c) == ["bought a company"] and c.check == []


def test_no_date_or_no_page_is_listed_to_check_and_earns_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row(**{"Happened On": ""}), row("price increase", **{"Source URL": "", "Happened On": ""}))
    assert (c.points, c.could, c.group) == (0, 4, t.CHECK)
    assert c.check == ["It bought Birch Parts: find the date", "It bought Birch Parts: find the date and a page that shows it"]
    # A second page that has the date settles it.
    c = one(conn, tmp_path, row(**{"Source URL": "https://news.example/2"}))
    assert (c.points, c.group) == (3, t.NEXT) and len(c.check) == 1


def test_a_change_ruled_out_or_a_look_that_found_nothing_earns_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row(**{"Ruled Out": "only a new website"}),
            row("none", **{"What We Saw": "", "Happened On": "", "Seen On": "2026-12-24"}))
    assert (c.points, c.could, c.group, c.looked) == (0, 0, t.WAIT, "2026-12-24") and t.notes(c) == []


JOB = {"What We Saw": "An outside sales job is open.", "Source URL": "https://alder.example/jobs"}


def test_a_sales_job_counts_once_it_has_been_open_60_days(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row("sales job open", **JOB, **{"Happened On": "2026-10-22"}))
    assert c.points == 0 and c.watch == ["a sales job is open: counts if it is still there on December 21, 2026"]
    c = one(conn, tmp_path, row("sales job open", **JOB, **{"Happened On": "2026-10-21"}))
    assert kinds(c) == ["empty territory"] and c.points == 3 and c.watch == []


def test_a_job_with_no_date_counts_from_the_first_day_it_was_written_down(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row("sales job open", **JOB, **{"Happened On": "", "Seen On": "2026-10-01"}))
    assert c.points == 0 and c.check == ["a sales job was open on October 1, 2026: is it still?"] and c.could == 3
    c = one(conn, tmp_path, row("sales job open", **JOB, **{"Happened On": "", "Seen On": "2026-11-15"}))
    assert t.notes(c) == ["a sales job is open, posted on an unknown day: counts if it is still there on November 30, 2026"]
    c = one(conn, tmp_path, row("sales job open", **JOB, **{"Happened On": ""}))
    assert c.points == 3 and c.changes[0].happened_on == "2026-10-01"


def test_a_job_with_no_page_is_to_check(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, row("sales job open", **JOB | {"Source URL": "", "Happened On": "2026-06-01"}))
    assert (c.points, c.group, c.check) == (0, t.CHECK, ["a sales job is open: find a page that shows it"])


def left(who: str, day: str, years: str = "", url: str = "https://news.example/{}") -> Row:
    return row("rep left", **{"Who": who, "Happened On": day, "Years There": years, "What We Saw": f"The {who} rep left.",
                              "Source URL": url.format(who) if url else ""})  # fmt: skip


def test_reps_who_left(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, left("Tucson", "2026-02-01", "4"))
    assert (c.points, c.could) == (0, 0)  # four years isn't long enough
    c = one(conn, tmp_path, left("Tucson", "2026-02-01", "5"))
    assert kinds(c) == ["rep left"] and c.points == 1
    c = one(conn, tmp_path, left("Mesa", "2026-08-04", "9"))
    assert (c.could, c.group, c.check) == (0, t.WAIT, [])  # both are settled, so nothing is left to check
    assert kinds(c) == ["rep left"] and c.points == 1 and "Mesa" in c.changes[0].what  # 184 days apart: once, the later
    c = one(conn, tmp_path, left("Yuma", "2026-10-01"))
    assert kinds(c) == ["empty territory"] and c.points == 3  # and not one more for the rep
    assert c.changes[0].what == "Two or more reps left within six months. The Yuma rep left."


def test_one_rep_on_two_pages_is_one_rep_and_two_without_dates_are_to_check(conn: sqlite3.Connection, tmp_path: Path) -> None:
    c = one(conn, tmp_path, left("Tucson", "2026-09-01", "6"), left("tucson ", "2026-09-05", "6", "https://news.example/b"))
    assert kinds(c) == ["rep left"] and c.could == 0
    put(conn, tmp_path, *(left(w, "") | {"Website": "birch.example", "Account": "Birch"} for w in ("Tucson", "Mesa")))
    birch = next(x for x in t.rank(conn, "acme", TODAY)[0] if x.site == "birch.example")
    assert (birch.points, birch.could, birch.group, len(birch.check)) == (0, 3, t.CHECK, 2)
    # One of them settled: the other may still make two.
    put(conn, tmp_path, left("Mesa", "2026-09-01", url="https://news.example/c") | {"Website": "birch.example"})
    birch = next(x for x in t.rank(conn, "acme", TODAY)[0] if x.site == "birch.example")
    assert (birch.could, birch.check) == (3, ["Tucson: The Tucson rep left: find the date"])


# --- the order ---


def test_groups_and_order(conn: sqlite3.Connection, tmp_path: Path) -> None:
    def at(name: str, *of: str, **more: str) -> list[Row]:
        return [row(k, **{"Account": name, "Website": f"{name.lower()}.example"} | more) for k in of]

    put(conn, tmp_path, *at("Zinc", "none"), *at("Amber", "none"), *at("Price", "price increase"),
        *at("Two", "new leader", "service trouble"), *at("Five", "bought a company", "new leader"),
        *at("Early", "bought a company", **{"Happened On": "2026-03-01"}), *at("Recent", "bought a company"),
        *at("Four", "bought a company", "price increase"), *at("Undated", "system switch", **{"Happened On": ""}))
    found, _ = t.rank(conn, "acme", TODAY)
    assert [(c.account, c.points, c.group) for c in found] == [
        ("Five", 5, t.FIRST), ("Two", 4, t.FIRST), ("Four", 4, t.NEXT), ("Recent", 3, t.NEXT), ("Early", 3, t.NEXT),
        ("Undated", 0, t.CHECK), ("Price", 1, t.WAIT), ("Amber", 0, t.WAIT), ("Zinc", 0, t.WAIT)]
    assert t.rank(conn, "another business", TODAY) == ([], 0)


# --- keeping it up to date ---


def test_a_later_look_replaces_the_row_and_an_earlier_one_is_left_out(conn: sqlite3.Connection, tmp_path: Path) -> None:
    assert put(conn, tmp_path, row()) == (1, 0) == put(conn, tmp_path, row())
    assert put(conn, tmp_path, row(**{"Seen On": "2026-12-01", "Ruled Out": "old look"})) == (0, 1)
    assert put(conn, tmp_path, row(**{"Seen On": "2026-12-21", "Account": "Alder Supply Co"})) == (1, 0)
    (c,), _ = t.rank(conn, "acme", TODAY)
    assert (c.account, c.points, c.looked) == ("Alder Supply Co", 3, "2026-12-21")


def test_someone_contacted_comes_back_only_for_something_new_that_counts(conn: sqlite3.Connection, tmp_path: Path) -> None:
    def later(day: int, *rows: Row) -> t.Company:
        put(conn, tmp_path, *rows, now=datetime(2026, 12, day, 18, tzinfo=UTC))
        (c,), _ = t.rank(conn, "acme", TODAY)
        return c

    put(conn, tmp_path, row())
    t.mark(conn, "acme", "www.alder.example", NOW, contacted=TODAY)
    assert later(26, row(**{"Seen On": "2026-12-21"})).group == t.DONE  # looked again: the same change
    assert later(26, row("new leader", **{"Happened On": ""})).group == t.DONE  # nothing that counts yet
    c = later(27, row(**{"Seen On": "2026-12-22", "Happened On": "2026-12-20"}))  # another purchase on that page
    assert c.group == t.NEXT and t.notes(c)[0] == "new since you contacted them on December 25, 2026"
    t.mark(conn, "acme", "alder.example", datetime(2026, 12, 27, 19, tzinfo=UTC), contacted=date(2026, 12, 27))
    assert t.rank(conn, "acme", TODAY)[0][0].group == t.DONE


def test_what_was_already_on_the_list_is_not_new_to_someone_called_before_that(conn: sqlite3.Connection,
                                                                               tmp_path: Path) -> None:  # fmt: skip
    put(conn, tmp_path, row())
    t.mark(conn, "acme", "alder.example", NOW, contacted=date(2026, 12, 1))
    assert t.rank(conn, "acme", TODAY)[0][0].group == t.DONE


def test_left_alone_and_put_back(conn: sqlite3.Connection, tmp_path: Path) -> None:
    put(conn, tmp_path, row())
    t.mark(conn, "acme", "alder.example", NOW, contacted=TODAY)
    t.mark(conn, "acme", "https://alder.example/about", NOW, alone=TODAY)
    assert t.rank(conn, "acme", TODAY) == ([], 1)
    t.mark(conn, "acme", "alder.example", NOW)
    (c,), alone = t.rank(conn, "acme", TODAY)
    assert (c.contacted, c.group, alone) == ("", t.NEXT, 0)
    for site in ("birch.example", "", "not a site"):
        with pytest.raises(t.UnknownCompany, match="is in the trigger database"):
            t.mark(conn, "acme", site, NOW, contacted=TODAY)


def test_one_on_hold_is_to_check_whatever_its_points_until_put_back(conn: sqlite3.Connection, tmp_path: Path) -> None:
    put(conn, tmp_path, row(), row("new leader"))
    t.mark(conn, "acme", "alder.example", NOW, held="confirm their size")
    (c,), _ = t.rank(conn, "acme", TODAY)
    assert (c.points, c.group, t.notes(c)) == (5, t.CHECK, ["on hold: confirm their size"])
    t.mark(conn, "acme", "alder.example", NOW, contacted=TODAY)
    (c,), _ = t.rank(conn, "acme", TODAY)
    assert (c.group, c.held) == (t.DONE, "confirm their size")
    t.mark(conn, "acme", "alder.example", NOW)
    assert t.rank(conn, "acme", TODAY)[0][0].group == t.FIRST


def test_an_erased_persons_own_page_is_forgotten_and_nothing_else(conn: sqlite3.Connection, tmp_path: Path) -> None:
    url = "https://www.linkedin.com/in/ann-alder-1/"
    rows = [left("Tucson", "2026-09-01", "6", url), left("Mesa", "2026-09-02", "6", "https://www.linkedin.com/in/bo-birch-2")]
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
    c = one(conn, tmp_path, row(Account="<b>Alder</b>", **{"What We Saw": "<script>x</script>.",
                                                           "Source URL": 'https://news.example/"><i>'}),
            row("sales job open", Account="<b>Alder</b>", **JOB, **{"Happened On": "2026-12-01"}))  # fmt: skip
    page = t.to_html([c], TODAY, made_up=True)
    assert "<script" not in page and "<i>" not in page and "&lt;b&gt;Alder&lt;/b&gt;" in page
    assert "Made-up companies" in page and "Made-up" not in t.to_html([c], TODAY)
    assert "Contact next (1)" in page and "October 2, 2026" in page and "3 points" in page and "Contact first (" not in page
    assert "A sales job is open: counts if it is still there on January 30, 2027" in page
    assert "1 companies watched" not in page and "1 company watched" in page


def test_a_long_group_is_cut_short_on_the_page(conn: sqlite3.Connection, tmp_path: Path) -> None:
    put(conn, tmp_path, *(row(k, Account=f"Firm {n}", Website=f"{k[:3]}{n}.example") for n in range(t.SHOWN + 2)
                          for k in ("bought a company", "price increase")))  # fmt: skip
    page = t.to_html(t.rank(conn, "acme", TODAY)[0], TODAY)
    assert page.count('class="co"') == t.SHOWN and page.count("And 2 more in the CSV file.") == 2
    assert "Firm 1 (1)" in page and html.escape("company's own invoices", quote=False) in page


# --- planted traps: rows that look like a strong trigger and aren't ----------------------------------------------

J, R = "sales job open", "rep left"
TRAPS: dict[str, list[tuple[str, Row]]] = {
    "bought someone over a year ago": [("bought a company", {"Happened On": "2025-10-01"})],
    "a month that started over a year ago": [("bought a company", {"Happened On": "2025-12"})],
    "a purchase with no date": [("bought a company", {"Happened On": ""})],
    "a purchase no page shows": [("bought a company", {"Source URL": ""})],
    "a new website, not a new order system": [("system switch", {"Ruled Out": "only a new look"})],
    "a sales job posted last month": [(J, {"Happened On": "2026-11-20"})],
    "a sales job with no date, seen once": [(J, {"Happened On": ""})],
    "an old sales job nobody looked at again": [(J, {"Happened On": "2026-06-01", "Seen On": "2026-09-01"})],
    "a sales job for growth": [(J, {"Happened On": "2026-06-01", "Ruled Out": "a new territory"})],
    "one rep's departure on two pages": [(R, {"Who": "Mesa"}), (R, {"Who": " mesa", "Source URL": "https://b.example/2"})],
    "two reps gone nine months apart": [(R, {"Who": "Mesa", "Happened On": "2026-02-01"}), (R, {"Who": "Yuma", "Happened On": "2026-11-01"})],
    "two reps, one with no date": [(R, {"Who": "Mesa"}), (R, {"Who": "Yuma", "Happened On": ""})],
    "one new leader on three pages": [("new leader", {"Source URL": f"https://b.example/{n}"}) for n in range(3)],
    "a price increase and one long-time rep gone": [("price increase", {}), (R, {"Who": "Mesa", "Years There": "9"})],
}  # fmt: skip
REAL: dict[str, list[tuple[str, Row]]] = {
    "bought someone": [("bought a company", {})],
    "a month inside the year": [("system switch", {"Happened On": "2026-01"})],
    "a sales job open three months": [(J, {"Happened On": "2026-09-20"})],
    "two reps gone in two months": [(R, {"Who": "Mesa"}), (R, {"Who": "Yuma", "Happened On": "2026-08-15"})],
    "a new owner and service trouble": [("new leader", {}), ("service trouble", {})],
}


def test_planted_traps_never_reach_the_contact_lists_and_real_changes_do(conn: sqlite3.Connection, tmp_path: Path) -> None:
    rows: list[Row] = []
    for sort, some in (("trap", TRAPS), ("real", REAL)):
        for k, seen in enumerate(some.values()):
            for n in range(N):
                who: dict[str, Any] = {"Account": f"{sort} {k} {n}", "Website": f"{sort}{k}-{n}.example"}
                rows += [row(kind, **who, **more) for kind, more in seen]
    put(conn, tmp_path, *rows)
    found, _ = t.rank(conn, "acme", TODAY)
    call = {c.account for c in found if c.group in (t.FIRST, t.NEXT)}
    fell = sorted({a.rsplit(" ", 1)[0] for a in call if a.startswith("trap")})
    assert not fell and sum(a.startswith("real") for a in call) == N * len(REAL)
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert f"{N * len(TRAPS)} of {N * len(TRAPS)} planted traps" in readme and f"{N * len(REAL)} of {N * len(REAL)} real changes" in readme
