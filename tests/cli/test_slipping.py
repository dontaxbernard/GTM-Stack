"""`make slipping`, from invoice files to the list and the page a person opens. Every customer here is made up."""

import csv
import json
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from gtm_stack.cli import data_ops, slipping
from gtm_stack.crm import sync

NOW = datetime(2026, 12, 21, 9, tzinfo=UTC)
END = date(2026, 12, 20)
HEAD = "Invoice Number,Customer Name,Invoice Date,Total\n"


def every(name: str, gap: int, start: int = 1080, stop: int = 0, total: str = "100") -> list[tuple[int, str, str]]:
    return [(d, name, total) for d in range(start, stop - 1, -gap)]


STEADY = every("Steady", 10)
SLIDE = [*every("Elm Partners", 10, stop=101), *every("Elm Partners", 10, start=90, total="40")]
ALL = [*STEADY, *every("=Birch Labs", 30, stop=150, total="1000"), *SLIDE, *every("<b>Fern", 200, start=700, stop=290)]


def invoices(folder: Path, rows: Sequence[tuple[int, str, str]] = ALL, extra: str = "") -> Path:
    path = folder / "invoices.csv"
    text = "".join(f"{n},{who},{END - timedelta(days=ago)},{total}\n" for n, (ago, who, total) in enumerate(rows))
    path.write_text(HEAD + text + extra, encoding="utf-8")
    return path


def run(out: Path, *files: Path, args: Sequence[str] = (), now: datetime = NOW) -> tuple[int, str]:
    said: list[str] = []
    code = slipping.main(["--tenant", "acme", "--out", str(out), *args, "--files", *map(str, files)], say=said.append,
                         clock=lambda: now)  # fmt: skip
    return code, "\n".join(said)


def rows(out: Path) -> list[dict[str, str]]:
    with (out / "slipping" / slipping.LIST).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def page(out: Path) -> str:
    return (out / "slipping" / slipping.PAGE).read_text(encoding="utf-8")


def test_the_list_the_page_and_what_is_printed(tmp_path: Path) -> None:
    source = invoices(tmp_path)
    before = source.read_bytes()
    code, said = run(tmp_path / "out", source, args=["--name", "Acme & Sons", "--made-up"])
    assert code == 0 and source.read_bytes() == before
    got = rows(tmp_path / "out")
    assert [(r["Rank"], r["What Happened"], r["Customer"], r["Amount"], r["What The Amount Is"]) for r in got] == [
        ("1", "Stopped ordering", "'=Birch Labs", "13000.00", "billed in the 12 months up to their last order, less credits since"),
        ("1", "Ordering less", "Elm Partners", "540.00", "less in the last 90 days than in the same 90 days a year earlier"),
        ("", "Stopped ordering", "<b>Fern", "200.00", "billed in the 12 months up to their last order, less credits since")]  # fmt: skip
    assert got[2]["Check First"] and not got[0]["Check First"] and got[0]["Last Order"] == "2026-07-23"
    assert "stopped ordering: 1, billed $13,000 in the 12 months" in said and "ordering less: 1, billed $540 less" in said
    assert "1 more to check first" in said and "not on the list: 1 customers: buying as usual" in said
    assert not any(name in said for name in ("Birch", "Elm", "Fern", "Steady"))
    html = page(tmp_path / "out")
    assert "Acme &amp; Sons: customers who are slipping" in html and "Made-up data" in html
    assert "<b>$13,000</b>" in html and "<b>$540</b>" in html and "<b>1 customer</b>" in html
    assert ">2026-07-23</td>" in html and ">$3,000</td>" in html and "<bdi>they ordered only 3 times" in html
    assert "&lt;b&gt;Fern" in html and "<b>Fern" not in html and "http" not in html and "<script" not in html
    assert sorted(p.name for p in (tmp_path / "out" / "slipping").iterdir()) == [slipping.LIST, slipping.PAGE]


def test_the_kinds_are_ranked_apart(tmp_path: Path) -> None:
    small = every("Gorse", 30, stop=150, total="1")
    assert run(tmp_path / "out", invoices(tmp_path, [*ALL, *small]))[0] == 0
    assert [(r["Rank"], r["Customer"]) for r in rows(tmp_path / "out")] == [
        ("1", "'=Birch Labs"), ("2", "Gorse"), ("1", "Elm Partners"), ("", "<b>Fern")]  # fmt: skip


def test_an_empty_list_says_nobody(tmp_path: Path) -> None:
    code, said = run(tmp_path / "out", invoices(tmp_path, STEADY))
    assert code == 0 and rows(tmp_path / "out") == [] and "to check first" not in said
    assert "stopped ordering: 0, billed nothing" in said
    html = page(tmp_path / "out")
    assert "<li>1: buying as usual</li>" in html and html.count("<p>Nobody.</p>") == 3 and "<b>0 customers</b>" in html and "Made-up" not in html


def test_the_page_shows_the_largest_and_says_how_many_more(tmp_path: Path) -> None:
    many = [r for n in range(slipping.SHOWN + 2) for r in every(f"{'abcdefghijklmnopqrstuvwxyz'[n % 26] * 5}{n} Co", 30, stop=150)]
    code, _ = run(tmp_path / "out", invoices(tmp_path, [*STEADY, *many]))
    assert code == 0 and "And 2 more in slipping_customers.csv." in page(tmp_path / "out")


def test_invoice_files_in_the_folder_it_empties_are_refused_and_kept(tmp_path: Path) -> None:
    folder = tmp_path / "out" / "slipping"
    folder.mkdir(parents=True)
    mine = invoices(folder).rename(folder / slipping.LIST)
    code, said = run(tmp_path / "out", mine)
    assert code == 1 and "which every run empties; move them" in said and mine.exists()


def test_text_in_the_currency_column_is_never_printed(tmp_path: Path) -> None:
    code, said = run(tmp_path / "out", invoices(tmp_path), args=["--column", "currency=Customer Name"])
    assert code == 0 and "currency " in said and not any(n in said.casefold() for n in ("birch", "elm", "steady"))


def test_what_was_not_counted_is_said(tmp_path: Path) -> None:
    code, said = run(tmp_path / "out", invoices(tmp_path, extra="x,Gorse,soon,5\n"))
    assert code == 0 and "not counted: 1 rows: no date that can be read" in said
    assert "<li>1: no date that can be read</li>" in page(tmp_path / "out")


def test_warnings(tmp_path: Path) -> None:
    clean = run(tmp_path / "out", invoices(tmp_path))[1]
    assert "WARNING" not in clean
    code, late = run(tmp_path / "out", invoices(tmp_path), now=NOW + timedelta(days=10))
    assert code == 0 and "WARNING: the last invoice is 11 days old" in late
    short = [*every("Steady", 10, start=300), *every("Birch", 10, start=300, stop=150), *every("Elm", 10, start=300, stop=160)]
    code, said = run(tmp_path / "out", invoices(tmp_path, short))
    assert "less than two years" in page(tmp_path / "out")
    assert code == 0 and "less than two years" in said and "over half of the customers" in said


def refused(out: Path, why: str, *files: Path, args: Sequence[str] = (), now: datetime = NOW) -> None:
    code, said = run(out, *files, args=args, now=now)
    assert code == 1 and said.startswith("slipping: refused: ") and why in said, said
    assert list((out / "slipping").iterdir()) == []  # and no earlier list is left to read


def test_a_refused_run_leaves_no_earlier_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out, source = tmp_path / "out", invoices(tmp_path)
    assert run(out, source)[0] == 0
    refused(out, "the last invoice in the files is from 2026-12-20", source, now=NOW + timedelta(days=60))
    assert run(out, source)[0] == 0
    refused(out, "gone.csv: can't be read", tmp_path / "gone.csv")
    assert run(out, source)[0] == 0

    def full(*_: object, **__: object) -> str:
        raise OSError("no space left")

    monkeypatch.setattr(slipping, "to_html", full)
    refused(out, "unexpected OSError", source)


def test_a_missing_month_is_refused_unless_a_person_says_it_was_closed(tmp_path: Path) -> None:
    daily = [r for r in every("Steady", 1, start=800) if not 300 <= r[0] < 335]
    source = invoices(tmp_path, daily)
    refused(tmp_path / "out", "nobody was billed between", source)
    assert run(tmp_path / "out", source, args=["--allow-gap"])[0] == 0


def test_a_folder_of_files_and_columns_by_name(tmp_path: Path) -> None:
    folder = tmp_path / "in"
    folder.mkdir()
    text = "Who,When,How Much\n" + "".join(f"Birch,{END - timedelta(days=d):%d/%m/%Y},5\n" for d in range(0, 300, 10))
    (folder / "a.csv").write_text(text, encoding="utf-8")
    args = ["--column", "customer=Who", "--column", "date=When", "--column", "amount=How Much", "--dates", "dmy"]
    assert run(tmp_path / "out", folder, args=args)[0] == 0


@pytest.mark.parametrize("args, says", [
    (["--column", "customer"], "write it like customer="), (["--column", "colour=Who"], "write it like customer="),
    (["--drop", "0"], "the drop from 1 to 99 percent"), (["--tenant", " "], "--tenant names the business"),
])  # fmt: skip
def test_options_that_make_no_sense(args: list[str], says: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        run(tmp_path / "out", tmp_path / "x.csv", args=args)
    assert says in capsys.readouterr().err


def test_another_businesss_folder_and_a_run_at_the_same_time_are_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    with sync.lock(out / "exports.lock"):
        assert run(out, invoices(tmp_path))[0] == 1
    (out / "brief-owner.json").write_text(json.dumps("birch"), encoding="utf-8")
    refused(out, "belongs to another business", invoices(tmp_path))


def test_erasing_a_person_and_offboarding_delete_the_list(tmp_path: Path) -> None:
    out, source = tmp_path / "out", invoices(tmp_path)

    def data(answer: str, what: str) -> tuple[int, str]:
        said: list[str] = []
        code = data_ops.run(["--out", str(out), what, "--tenant", "acme"], say=said.append, ask=lambda _: answer)
        return code, "\n".join(said)

    assert run(out, source)[0] == 0
    code, said = data("ana@birch.example", "erase")
    assert code == 0 and "take them out of your invoice files too" in said and not (out / "slipping").exists()
    assert run(out, source)[0] == 0
    code, said = data("acme", "offboard")
    assert code == 0 and not (out / "slipping").exists()
