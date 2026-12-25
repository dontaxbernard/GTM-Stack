"""`make triggers` from the file a person fills in to the page and list it writes."""

import argparse
import csv
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from gtm_stack.cli import triggers
from gtm_stack.crm import sync
from gtm_stack.data import briefs
from tests.outbound.test_triggers import Row, row, save

NOW = datetime(2026, 12, 25, 18, tzinfo=UTC)


def run(tmp_path: Path, *argv: str, tenant: str = "acme", now: datetime = NOW) -> tuple[int, str]:
    said: list[str] = []
    code = triggers.main(["--tenant", tenant, "--out", str(tmp_path / "out"), *argv], say=said.append, clock=lambda: now)
    return code, "\n".join(said)


def table(tmp_path: Path) -> list[Row]:
    with (tmp_path / "out" / "triggers" / "contact-first.csv").open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def test_from_a_file_to_the_list_and_the_page(tmp_path: Path) -> None:
    birch = {"Account": "=Birch Parts", "Website": "birch.example"}
    one = save(tmp_path / "one.csv", [row(), row("new leader", **{"What We Saw": "A new president."})])
    two = save(tmp_path / "two.csv", [row("none", **birch, **{"Seen On": "2026-11-01"})])
    code, said = run(tmp_path, "--add", str(one), "--add", str(two))
    assert code == 0 and "one.csv: 2 rows kept\n" in said and "two.csv: 1 rows kept" in said
    assert ("triggers: 2 companies: 1 contact first, 0 check first, 1 wait, 0 already contacted") in said
    assert "1 were last looked at over 7 days ago" in said and "Alder" not in said and "Birch" not in said
    first, last = table(tmp_path)
    assert first == {
        "Order": "1", "Group": "Contact first", "Points": "5", "Account": "Alder Supply", "Website": "alder.example",
        "What Changed": "Bought or merged with another company: It bought Birch Parts.; New owner, president or sales leader: "
        "A new president.", "When": "2026-10-02; 2026-10-02", "Source URL": "https://news.example/1 https://news.example/1",
        "Also": "", "Last Looked": "2026-12-20", "Contacted On": ""}  # fmt: skip
    assert last["Account"] == "'=Birch Parts" and last["Group"] == "Wait"
    page = (tmp_path / "out" / "triggers" / "contact-first.html").read_text(encoding="utf-8")
    assert "Alder Supply" in page and "Made-up" not in page
    assert sorted(p.name for p in (tmp_path / "out" / "triggers").iterdir()) == ["contact-first.csv", "contact-first.html"]


def test_an_older_file_says_what_it_left_out(tmp_path: Path) -> None:
    run(tmp_path, "--add", str(save(tmp_path / "new.csv", [row()])))
    _, said = run(tmp_path, "--add", str(save(tmp_path / "old.csv", [row(**{"Seen On": "2026-12-01"})])))
    assert "old.csv: 0 rows kept, 1 left out: a later look is already here" in said


def test_contacted_left_alone_and_put_back(tmp_path: Path) -> None:
    run(tmp_path, "--add", str(save(tmp_path / "seen.csv", [row()])))
    _, said = run(tmp_path, "--contacted", "alder.example", "--on", "2026-12-24")
    assert "1 already contacted" in said and table(tmp_path)[0]["Contacted On"] == "2026-12-24"
    run(tmp_path, "--contacted", "alder.example")
    assert table(tmp_path)[0]["Contacted On"] == "2026-12-25"
    _, said = run(tmp_path, "--leave-alone", "alder.example")
    assert "1 more are left alone, as you asked" in said and table(tmp_path) == []
    _, said = run(tmp_path, "--put-back", "alder.example", "--made-up")
    assert "1 check first" in said and table(tmp_path)[0]["Contacted On"] == ""
    assert "Made-up companies" in (tmp_path / "out" / "triggers" / "contact-first.html").read_text(encoding="utf-8")


def test_on_hold_with_a_reason(tmp_path: Path) -> None:
    run(tmp_path, "--add", str(save(tmp_path / "seen.csv", [row()])))
    _, said = run(tmp_path, "--hold", "alder.example", "--why", "confirm their size")
    (got,) = table(tmp_path)
    assert "1 check first" in said and (got["Points"], got["Also"]) == (
        "3", "on hold: confirm their size; not enough yet: it takes 5 points from 2 sorts of change, one of them worth 3")


def test_a_refused_run_keeps_nothing_and_leaves_the_last_list(tmp_path: Path) -> None:
    run(tmp_path, "--add", str(save(tmp_path / "seen.csv", [row()])))
    before = table(tmp_path)
    good = save(tmp_path / "good.csv", [row("new leader")])
    code, said = run(tmp_path, "--add", str(good), "--add", str(save(tmp_path / "bad.csv", [row(Account="")])))
    assert code == 1 and said == "triggers: refused: bad.csv: nothing was added. row 2: no company name"
    code, said = run(tmp_path, "--add", str(good), "--contacted", "birch.example")  # the file is fine, the website isn't
    assert code == 1 and "no company with the website 'birch.example'" in said
    assert table(tmp_path) == before and run(tmp_path)[0] == 0 and table(tmp_path) == before
    code, said = run(tmp_path, tenant="other")
    assert code == 1 and said.startswith("triggers: refused: ")


def test_it_waits_for_other_runs_and_names_no_file_when_the_disk_fails(tmp_path: Path) -> None:
    run(tmp_path, "--add", str(save(tmp_path / "seen.csv", [row()])))
    with sync.lock(tmp_path / "out" / "exports.lock"):
        assert "another run is using this warehouse" in run(tmp_path)[1]
    briefs.write(tmp_path / "out" / "erasing.json", [])
    assert "unfinished erasure" in run(tmp_path)[1]
    (tmp_path / "out" / "erasing.json").unlink()
    (tmp_path / "out" / "warehouse.db").write_bytes(b"not a database, " * 64)
    code, said = run(tmp_path)
    assert code == 1 and "unexpected DatabaseError; check the files and the disk" in said


@pytest.mark.parametrize("argv, why", [
    (["--on", "2026-12-24"], "goes with --contacted"),
    (["--contacted", "alder.example", "--on", "2026-12-27"], "the past day they were contacted"),
    (["--hold", "alder.example"], "--hold and --why go together"),
    (["--hold", "alder.example", "--why", " "], "--hold and --why go together"),
    (["--why", "their size"], "--hold and --why go together"),
    (["--contacted", "alder.example", "--on", "yesterday"], "write the day like 2026-12-31"),
])  # fmt: skip
def test_options_that_make_no_sense_are_refused(tmp_path: Path, argv: list[str], why: str,
                                                 capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    with pytest.raises(SystemExit):
        run(tmp_path, *argv)
    assert why in capsys.readouterr().err and not (tmp_path / "out").exists()


def test_the_business_must_be_named(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        run(tmp_path, tenant=" ")
    assert "--tenant names the business" in capsys.readouterr().err


def test_the_database_holds_whole_rows(tmp_path: Path) -> None:
    run(tmp_path, "--add", str(save(tmp_path / "seen.csv", [row()])))
    with sqlite3.connect(tmp_path / "out" / "warehouse.db") as conn:
        (got,) = conn.execute("SELECT tenant, site, cause, seen_on, added_at FROM trigger_sightings")
    assert got == ("acme", "alder.example", "", "2026-12-20", "2026-12-25T18:00:00Z")
    with pytest.raises(argparse.ArgumentTypeError):
        triggers._day("2026-13-01")
    assert triggers._day("2026-12-31") == date(2026, 12, 31)
