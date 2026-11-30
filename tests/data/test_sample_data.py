import csv
import json
import sqlite3
from pathlib import Path

from gtm_stack.data import sample_data as sd


def test_same_seed_same_data_and_no_real_people() -> None:
    a, b = sd.generate(50), sd.generate(50)
    assert a.tables == b.tables and a.answer_key == b.answer_key
    assert sd.generate(50, seed=1).tables != a.tables
    text = json.dumps(a.tables)
    assert "@" not in text  # emails are never stored, only hashes
    assert all(r["domain"].endswith(".test") for r in a.tables["accounts"])
    assert all(len(c["email_hash"]) == 64 for c in a.tables["contacts"])


def test_planted_problems_match_the_answer_key() -> None:
    ds = sd.generate(200)
    key = ds.answer_key
    accounts = {r["account_id"]: r for r in ds.tables["accounts"]}
    assert sorted(a for a, r in accounts.items() if r["owner_id"] is None) == key["missing_owner"]
    assert len(key["duplicate_accounts"]) == 8
    kinds = {k.rsplit(":", 1)[1] for k in key["duplicate_accounts"]}
    assert kinds == {"spelling", "domain_alias", "subsidiary"}
    orphans = sorted(c["contact_id"] for c in ds.tables["contacts"] if c["account_id"] not in accounts)
    assert orphans == key["orphan_contacts"]
    months = {b["month"] for b in ds.tables["billing"]}
    assert key["late_billing"] == ["2026-11-01"] and "2026-11-01" not in months


def test_clean_data_has_no_answer_key_and_no_problems() -> None:
    ds = sd.generate(100, plants=False)
    assert ds.answer_key == {}
    ids = {r["account_id"] for r in ds.tables["accounts"]}
    assert len(ids) == 100 and all(r["owner_id"] for r in ds.tables["accounts"])
    assert all(c["account_id"] in ids for c in ds.tables["contacts"])
    assert "2026-11-01" in {b["month"] for b in ds.tables["billing"]}


def test_csv_and_sql_outputs(tmp_path: Path) -> None:
    ds = sd.generate(20, usage_days=3)
    paths = sd.write_csv(ds, tmp_path / "csv")
    assert [p.stem for p in paths] == list(sd.TABLES)
    with paths[1].open() as fh:
        assert len(list(csv.DictReader(fh))) == len(ds.tables["accounts"])
    assert json.loads((tmp_path / "csv" / "answer_key.json").read_text()) == ds.answer_key
    sql = sd.write_sql(ds, tmp_path / "out" / "data.sql")
    from gtm_stack.data import warehouse

    conn = warehouse.connect(":memory:")
    warehouse.migrate(conn)
    conn.executescript(sql.read_text())
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == len(ds.tables["accounts"])


def test_sql_literals() -> None:
    assert sd.sql_literal(None) == "NULL"
    assert sd.sql_literal(True) == "TRUE" and sd.sql_literal(False) == "FALSE"
    assert sd.sql_literal(3) == "3" and sd.sql_literal(0.5) == "0.5"
    assert sd.sql_literal("O'Brien") == "'O''Brien'"
    conn = sqlite3.connect(":memory:")
    assert conn.execute(f"SELECT {sd.sql_literal(True)}").fetchone()[0] == 1
