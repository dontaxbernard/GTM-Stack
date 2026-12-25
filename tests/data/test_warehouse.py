import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from gtm.core import util
from gtm.experiments import prereg

from gtm_stack.data import engine_link, warehouse

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "fixtures" / "engine"


def test_migrate_is_ordered_idempotent_and_refuses_edits(tmp_path: Path) -> None:
    (tmp_path / "001_a.sql").write_text("CREATE TABLE a (x TEXT);")
    (tmp_path / "002_b.sql").write_text("CREATE TABLE b (x TEXT);")
    (tmp_path / "notes.sql").write_text("this is not a migration")
    conn = warehouse.connect(":memory:")
    assert warehouse.migrate(conn, tmp_path) == ["001_a.sql", "002_b.sql"]
    assert warehouse.migrate(conn, tmp_path) == []
    (tmp_path / "001_a.sql").write_text("CREATE TABLE a (x TEXT, y TEXT);")
    with pytest.raises(warehouse.MigrationError):
        warehouse.migrate(conn, tmp_path)


def test_a_failing_migration_leaves_nothing_behind_and_reruns_clean(tmp_path: Path) -> None:
    (tmp_path / "001_a.sql").write_text("CREATE TABLE a (x TEXT);")
    (tmp_path / "002_b.sql").write_text("CREATE TABLE b (x TEXT);\nINSERT INTO b VALUES ('1');\nCREATE TABLE oops (;")
    conn = warehouse.connect(tmp_path / "w.db")
    with pytest.raises(warehouse.MigrationError) as err:
        warehouse.migrate(conn, tmp_path)
    assert str(err.value).startswith("002_b.sql failed and was rolled back: ")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"schema_migrations", "a"}  # 001 kept, nothing of 002
    assert [r[0] for r in conn.execute("SELECT name FROM schema_migrations")] == ["001_a.sql"]
    (tmp_path / "002_b.sql").write_text("CREATE TABLE b (x TEXT);\nINSERT INTO b VALUES ('1');")
    assert warehouse.migrate(conn, tmp_path) == ["002_b.sql"]
    assert [tuple(r) for r in conn.execute("SELECT x FROM b")] == [("1",)]


def test_real_migrations_create_the_tables() -> None:
    conn = warehouse.connect(":memory:")
    assert warehouse.migrate(conn) == ["001_core.sql", "002_webhook_events.sql", "003_inbound_leads.sql",
                                      "004_integrations.sql", "005_llm_evals.sql", "006_email.sql",
                                      "007_crm_sync.sql", "008_email_protection.sql", "009_deliverability.sql",
                                      "010_crm_writes.sql", "011_email_sequences.sql",
                                      "012_email_test_versions.sql", "013_outreach_log.sql",
                                      "014_person_ids.sql", "015_crm_cleanups.sql",
                                      "016_missed_revenue.sql", "017_outreach_answers.sql", "018_crm_merges_by_kind.sql",
                                      "019_crm_not_read.sql", "020_crm_loads.sql", "021_reviews.sql", "023_triggers.sql"]
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert names >= {"segments", "accounts", "contacts", "signals", "touches", "opportunities", "usage_daily",
                     "billing", "engine_link", "webhook_events", "inbound_leads"}


def test_load_is_all_or_nothing_and_checks_names() -> None:
    conn = warehouse.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY)")
    assert warehouse.load(conn, "t", []) == 0
    with pytest.raises(sqlite3.IntegrityError):
        warehouse.load(conn, "t", [{"id": "1"}, {"id": "1"}])
    assert warehouse.rows(conn, "t") == []
    assert warehouse.load(conn, "t", [{"id": "1"}]) == 1
    assert warehouse.rows(conn, "t") == [{"id": "1"}]
    with pytest.raises(ValueError):
        warehouse.load(conn, "t; DROP TABLE t", [{"id": "2"}])
    with pytest.raises(ValueError):
        warehouse.load(conn, "t", [{"id) VALUES ('x'); --": "2"}])
    with pytest.raises(ValueError):
        warehouse.rows(conn, "t where 1")


def test_engine_link_reads_sealed_plans_and_lessons() -> None:
    rows = engine_link.read_engine(FIX / "decisions", FIX / "lessons")
    assert len(rows) == 4
    first = rows[0]
    assert first["segment_id"] == "vertical=fintech" and first["verdict"] == "running"
    assert first["sealed_plan_id"].startswith("v2:")
    assert first["lesson_id"] == "les-20261128-question-subjects-technical-buyers-x8r2"
    assert rows[2]["lesson_id"] is None


def test_engine_link_never_writes_engine_files(tmp_path: Path) -> None:
    before = {p: p.read_bytes() for p in FIX.rglob("*") if p.is_file()}
    engine_link.read_engine(FIX / "decisions", FIX / "lessons")
    assert {p: p.read_bytes() for p in FIX.rglob("*") if p.is_file()} == before


def copy_fixtures(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    dec, les = tmp_path / "d", tmp_path / "l"
    dec.mkdir()
    les.mkdir()
    src = sorted((FIX / "decisions").glob("*.json"))[0]
    data = util.read_json(src)
    return dec, les, data


def test_tampered_plan_is_refused_and_nothing_partial_loads(tmp_path: Path) -> None:
    dec, les, data = copy_fixtures(tmp_path)
    good = sorted((FIX / "decisions").glob("*.json"))[1]
    (dec / good.name).write_bytes(good.read_bytes())
    tampered = copy.deepcopy(data)
    tampered["prereg"]["min_delivered_per_arm"] = 300  # edited after the seal
    util.write_json(dec / "tampered.json", tampered)
    conn = warehouse.connect(":memory:")
    warehouse.migrate(conn)
    with pytest.raises(engine_link.EngineLinkError, match="prereg_hash mismatch"):
        warehouse.load(conn, "engine_link", engine_link.read_engine(dec, les))
    # The good plan next to it was not loaded either.
    assert warehouse.rows(conn, "engine_link") == []


def test_missing_or_empty_engine_folders_are_refused(tmp_path: Path) -> None:
    conn = warehouse.connect(":memory:")
    warehouse.migrate(conn)
    with pytest.raises(engine_link.EngineLinkError, match="engine folder not found"):
        warehouse.load(conn, "engine_link", engine_link.read_engine(tmp_path / "nope", FIX / "lessons"))
    with pytest.raises(engine_link.EngineLinkError, match="engine folder not found"):
        warehouse.load(conn, "engine_link", engine_link.read_engine(FIX / "decisions", tmp_path / "nope"))
    (tmp_path / "empty").mkdir()
    with pytest.raises(engine_link.EngineLinkError, match="no sealed plans"):
        warehouse.load(conn, "engine_link", engine_link.read_engine(tmp_path / "empty", FIX / "lessons"))
    assert warehouse.rows(conn, "engine_link") == []


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("bad.json", "{not json", "bad.json"),
        ("list.json", "[1, 2]", "schema"),
        ("planned.json", None, "not sealed"),
    ],
)
def test_bad_decision_files_are_refused(tmp_path: Path, name: str, content: str | None, message: str) -> None:
    dec, les, data = copy_fixtures(tmp_path)
    if content is None:
        data = dict(data, status="planned", prereg={**data["prereg"], "locked_at": None, "prereg_hash": None})
        data.pop("started", None)
        content = json.dumps(data)
    (dec / name).write_text(content)
    with pytest.raises(engine_link.EngineLinkError, match=message):
        engine_link.read_engine(dec, les)


def test_bad_lesson_files_are_refused(tmp_path: Path) -> None:
    dec, les, _ = copy_fixtures(tmp_path)
    (les / "nofm.md").write_text("no front matter")
    with pytest.raises(engine_link.EngineLinkError, match=r"nofm\.md"):
        engine_link.read_engine(dec, les)
    (les / "nofm.md").unlink()
    (les / "bad.md").write_text("---\ntitle: missing everything\n---\n")
    with pytest.raises(engine_link.EngineLinkError, match="schema"):
        engine_link.read_engine(dec, les)


def test_segment_key() -> None:
    assert engine_link.segment_key(None) is None
    assert engine_link.segment_key({}) is None
    assert engine_link.segment_key({"vertical": "fintech"}) == "vertical=fintech"
    assert engine_link.segment_key({"vertical": ["b", "a"], "geo": "na"}) == "geo=na;vertical=a,b"


def test_load_can_skip_rows_already_there_and_counts_only_new_ones() -> None:
    conn = warehouse.connect(":memory:")
    conn.execute("CREATE TABLE t (id TEXT PRIMARY KEY, v INTEGER)")
    assert warehouse.load(conn, "t", [{"id": "a", "v": 1}]) == 1
    assert warehouse.load(conn, "t", [{"id": "a", "v": 2}, {"id": "b", "v": 3}], skip_existing=True) == 1
    assert warehouse.rows(conn, "t") == [{"id": "a", "v": 1}, {"id": "b", "v": 3}]


def test_read_lessons_checks_every_lesson_with_the_engine_schema(tmp_path: Path) -> None:
    _, les, _ = copy_fixtures(tmp_path)
    assert [x["id"] for x in engine_link.read_lessons(FIX / "lessons")] == ["les-20261128-question-subjects-technical-buyers-x8r2"]
    with pytest.raises(engine_link.EngineLinkError, match="not found"):
        engine_link.read_lessons(tmp_path / "missing")
    (les / "bad.md").write_text("---\ntitle: missing everything\n---\n")
    with pytest.raises(engine_link.EngineLinkError, match=r"bad\.md"):
        engine_link.read_lessons(les)


def test_sealed_strategy_is_not_an_experiment(tmp_path: Path) -> None:
    from datetime import UTC, datetime
    from shutil import copytree

    decisions = copytree(FIX / "decisions", tmp_path / "decisions")
    d = dict(schema_version=1, id="dec-20261210-strategy-x123", owner="@operator", type="strategy",
             channel="email", status="planned", prereg={"hypothesis": "Change strategy for the pilot."})
    util.write_json(decisions / "strategy.json", prereg.lock(d, datetime(2026, 12, 10, tzinfo=UTC)))
    lines: list[str] = []
    assert len(engine_link.read_engine(decisions, FIX / "lessons", report=lines.append)) == 4
    assert lines == ["engine: skipped 1 non-experiment decisions"]


def test_a_file_database_waits_for_another_writer_instead_of_failing(tmp_path: Path) -> None:
    db = tmp_path / "w.db"
    first, second = warehouse.connect(db), warehouse.connect(db)
    try:
        assert first.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert second.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
        first.execute("CREATE TABLE t (x INTEGER)")
        first.commit()
        first.execute("BEGIN IMMEDIATE")
        first.execute("INSERT INTO t VALUES (1)")
        assert second.execute("SELECT count(*) FROM t").fetchone()[0] == 0  # a reader never waits on the writer
        second.execute("PRAGMA busy_timeout = 1")  # this test only: give up at once to show the lock is real
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            second.execute("BEGIN IMMEDIATE")
        first.commit()
        second.execute("BEGIN IMMEDIATE")
        second.execute("INSERT INTO t VALUES (2)")
        second.commit()
    finally:
        first.close()
        second.close()


def test_an_in_memory_database_stays_in_memory() -> None:
    conn = warehouse.connect(":memory:")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
    conn.close()


def test_remove_takes_the_wal_files_too_so_a_new_database_starts_empty(tmp_path: Path) -> None:
    db = tmp_path / "w.db"
    conn = warehouse.connect(db)
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    keep = sqlite3.connect(str(db))  # a second connection holds the WAL open
    for suffix in ("-wal", "-shm"):
        assert Path(f"{db}{suffix}").exists()
    keep.close()
    conn.close()
    Path(f"{db}-journal").write_bytes(b"")
    Path(f"{db}-wal").write_bytes(b"left over")
    warehouse.remove(db)
    assert sorted(p.name for p in tmp_path.iterdir()) == []
    warehouse.remove(db)  # nothing there: no error
