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


def test_real_migrations_create_the_tables() -> None:
    conn = warehouse.connect(":memory:")
    assert warehouse.migrate(conn) == ["001_core.sql", "002_webhook_events.sql", "003_inbound_leads.sql",
                                      "004_integrations.sql", "005_llm_evals.sql", "006_email.sql",
                                      "007_crm_sync.sql", "008_email_protection.sql", "009_deliverability.sql",
                                      "010_pending_briefs.sql"]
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
