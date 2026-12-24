"""`make results`, from what the other commands really recorded to the page the owner reads."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import email_sending as mail
from gtm_stack.cli import data_ops, results
from gtm_stack.core.client import Monitor
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from tests.cli import test_csv_outreach as from_file
from tests.cli import test_outbound_send as sending
from tests.crm_writeback import test_writeback as writeback
from tests.data import engine_folder

NOW = datetime.now(UTC)
MONTH = NOW.astimezone().strftime("%Y-%m")


def run(out: Path, *args: str, crm: str = "hubspot", tenant: str = "acme", month: str = MONTH) -> tuple[int, str]:
    said: list[str] = []
    argv = ["--tenant", tenant, "--crm", crm, "--out", str(out), "--month", month, *args]
    return results.main(argv, say=said.append, clock=lambda: NOW), "\n".join(said)


def page(out: Path, month: str = MONTH) -> str:
    return (out / "results" / f"{month}.html").read_text(encoding="utf-8")


def test_a_month_from_the_real_commands(tmp_path: Path) -> None:
    out = tmp_path / "out"
    sending.world(out)
    assert sending.run(out, sending.Fake(), answer="yes 3")[0] == 0
    conn = sending.db(out)
    fake = writeback.FakeHubSpot()
    ig.connect(conn, "acme", "hubspot-write", writeback.HS, settings=writeback.HS_SETTINGS)
    assert ig.test(conn, "acme", "hubspot-write", transport=fake, audit=guard.ListAudit(), monitor=Monitor(),
                   env=writeback.ENV)[0]  # fmt: skip
    ig.enable(conn, "acme", "hubspot-write")
    with conn:
        ig.log_event(conn, "acme", "gmail", mail.REPLIES_CHECKED)
    conn.close()
    items = [writeback.SCORE, {**writeback.SCORE, "field": "gtm_tier", "value": "a"}, {**writeback.SCORE, "record_id":
             "hubspot:2"}]  # fmt: skip
    db = out / "warehouse.db"
    _, lines = writeback.go(db, fake, "--changes", writeback.changes(tmp_path, items))
    assert writeback.go(db, fake, "--apply", writeback.run_of(lines), answer="yes 3")[0] == 0
    code, said = run(out, "--name", "Acme Tile")
    assert code == 0, said
    assert "  records fixed: 1\n  meetings booked: 0\n  new deals: 0\n  won: 0\n" in said  # two were lead scores
    assert "  winning messages: Not measured (no GTM Engine folder was given)" in said
    text = page(out)
    assert "<h1>Acme Tile: results for " in text and "The CRM was last read on" in text and "Birch" not in said
    assert list((out / "results").iterdir()) == [out / "results" / f"{MONTH}.html"]


def test_leads_from_a_file_and_the_engines_tests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    from_file.world(out)
    engine = engine_folder.make(tmp_path / "engine", monkeypatch)
    start = min(NOW, NOW.astimezone().replace(day=1, hour=12).astimezone(UTC)) - timedelta(days=14)
    engine_folder.run_test(engine, "win", (1200, 12), (1200, 30), start=start)
    code, said = run(out, "--engine", str(engine), crm="csv")
    assert code == 0 and "  winning messages: 1\n" in said
    assert "records fixed: Not measured (no cleanup has been applied to the files yet)" in said
    assert "Winner: “Question subject”" in page(out) and "The CRM was last read on" in page(out)
    code, said = run(out, "--engine", str(engine), "--engine-id", "birch", crm="csv")
    assert code == 1 and "results: refused: " in said and "belongs to 'acme', not 'birch'" in said


def test_nothing_recorded_yet_is_not_measured_and_says_what_to_run(tmp_path: Path) -> None:
    code, said = run(tmp_path / "out", "--made-up")
    assert code == 0 and said.count("Not measured") == 6
    assert "Made-up data" in page(tmp_path / "out")
    assert results.crm_copy(tmp_path, "hubspot", NOW) == (
        "there is no complete copy of the CRM: run make crm-sync CRM=hubspot")
    assert "make csv-import" in str(results.crm_copy(tmp_path, "csv", NOW))


def test_a_refusal_leaves_the_earlier_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    assert run(out)[0] == 0
    before = page(out)
    code, said = run(out, tenant="birch")
    assert code == 1 and "results: refused: " in said
    with sync.lock(out / "exports.lock"):
        assert run(out)[0] == 1
    (out / "crm" / "hubspot").mkdir(parents=True)
    (out / "crm" / "hubspot" / "warehouse.db").write_bytes(b"not a database, not at all" * 40)
    code, said = run(out)
    assert code == 1 and "results: refused: unexpected DatabaseError" in said
    assert page(out) == before

    def full(*_: object, **__: object) -> None:
        raise OSError("disk full")

    (out / "crm" / "hubspot" / "warehouse.db").unlink()
    monkeypatch.setattr(Path, "replace", full)
    code, said = run(out)
    assert code == 1 and "check the out folder" in said and page(out) == before


def test_a_wrong_month_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as err:
        run(tmp_path, month="December")
    assert err.value.code == 2 and "write the month like 2026-12" in capsys.readouterr().err


def test_an_old_crm_copy_is_shown_with_its_date(tmp_path: Path) -> None:
    sending.world(tmp_path, at=NOW - timedelta(days=60))
    found = results.crm_copy(tmp_path / "crm" / "hubspot", "hubspot", NOW)
    assert not isinstance(found, str) and NOW - found[1] >= timedelta(days=60)
    assert len(found[0]["accounts"]) == 3


def test_offboarding_deletes_the_pages(tmp_path: Path) -> None:
    out, said = tmp_path / "out", list[str]()
    assert run(out)[0] == 0
    assert data_ops.run(["--out", str(out), "offboard", "--tenant", "acme"], say=said.append, ask=lambda _: "acme") == 0
    assert not (out / "results").exists() and f"  deletes {out / 'results'}" in said


def test_a_database_that_a_newer_version_changed_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    with conn:
        conn.execute("UPDATE schema_migrations SET sha256 = 'x'")
    conn.close()
    code, said = run(out)
    assert code == 1 and "unexpected MigrationError" in said


def test_the_module_never_opens_the_crm_copy_for_writing(tmp_path: Path) -> None:
    sending.world(tmp_path)
    db = tmp_path / "crm" / "hubspot" / "warehouse.db"
    before = db.read_bytes()
    assert run(tmp_path)[0] == 0 and db.read_bytes() == before
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT count(*) FROM accounts").fetchone() == (3,)
    conn.close()
