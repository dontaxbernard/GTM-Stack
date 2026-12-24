"""Backup, restore, erasure and purge: each proves its result, and refuses what it cannot prove."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from gtm_stack.data import lifecycle, warehouse
from gtm_stack.data.sample_data import email_hash

ANN = email_hash("ann@acme.test")
BOB = email_hash("bob@acme.test")


def _db(path: Path) -> sqlite3.Connection:
    conn = warehouse.connect(path)
    warehouse.migrate(conn)
    with conn:
        conn.executemany("INSERT INTO contacts (contact_id, account_id, email_hash) VALUES (?, 'a1', ?)",
                         [("c-ann", ANN), ("c-bob", BOB)])  # fmt: skip
        conn.executemany("INSERT INTO touches (touch_id, account_id, contact_id, channel, at) VALUES (?, 'a1', ?, "
                         "'email', '2026-12-01')", [("t1", "c-ann"), ("t2", "c-ann"), ("t3", "c-bob")])  # fmt: skip
        conn.execute("INSERT INTO email_sequences VALUES ('acme', 'hubspot', 'a1', 'c-ann', ?, '2026-12-01', '{}')",
                     (ANN,))  # fmt: skip
        conn.execute("INSERT INTO email_test_versions VALUES ('acme', ?, 'opener', 'A', '2026-12-01')", (ANN,))
        conn.execute("INSERT INTO outreach_answers VALUES ('acme', ?, 'email', 'interested', '2026-12-01')", (ANN,))
        conn.execute("INSERT INTO inbound_leads (submission_id, channel, received_at, email_hash, outcome) "
                     "VALUES ('s1', 'form', '2026-12-01', ?, 'routed')", (ANN,))  # fmt: skip
        conn.execute("INSERT INTO inbound_leads (submission_id, channel, received_at, email_hash, outcome, "
                     "duplicate_of) VALUES ('s2', 'form', '2026-12-02', ?, 'duplicate', 's1')", (BOB,))  # fmt: skip
        for tenant in ("acme", "other"):
            conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) "
                         "VALUES (?, 'm1', 'gmail', '2026-12-01', 'draft', ?, 'drafted')", (tenant, ANN))  # fmt: skip
            conn.execute("INSERT INTO email_events (tenant, provider, event_id, at, kind, to_sha256) "
                         "VALUES (?, 'gmail', 'e1', '2026-12-01', 'reply', ?)", (tenant, ANN))  # fmt: skip
            conn.execute("INSERT INTO integrations (tenant, provider, kind, secret_refs) VALUES (?, 'apollo', "
                         "'enrichment', ?)", (tenant, json.dumps({"api_key": f"env:GTM_{tenant.upper()}_KEY"})))
    return conn


def _count(conn: sqlite3.Connection, sql: str, *args: object) -> int:
    return int(conn.execute(sql, args).fetchone()[0])


def test_erase_removes_the_person_everywhere_and_keeps_the_opt_out(tmp_path: Path) -> None:
    conn = _db(tmp_path / "w.db")
    rec = lifecycle.erase_person(conn, "acme", ANN.upper())
    assert rec["deleted"] == {"touches": 2, "contacts": 1, "inbound_leads": 1, "email_sends": 2, "email_events": 2,
                              "email_sequences": 1, "email_test_versions": 1, "outreach_log": 0,
                              "outreach_answers": 1, "person_ids": 0, "leads": 0, "revenue_listed": 0}  # fmt: skip
    assert set(rec["remaining"].values()) == {0} and rec["suppression_added"] and rec["person_sha256"] == ANN
    assert _count(conn, "SELECT COUNT(*) FROM email_suppressions WHERE email_sha256 = ? AND source = 'erasure'",
                  ANN) == 1  # fmt: skip
    assert _count(conn, "SELECT COUNT(*) FROM contacts") == 1 and _count(conn, "SELECT COUNT(*) FROM touches") == 1
    assert _count(conn, "SELECT COUNT(*) FROM inbound_leads WHERE duplicate_of IS NULL") == 1  # Bob's link is cleared
    again = lifecycle.erase_person(conn, "acme", ANN)  # a second request finds nothing and adds no second row
    assert sum(again["deleted"].values()) == 0 and not again["suppression_added"]
    assert "ann@" not in json.dumps(rec)


def test_a_receipt_carries_a_checkable_digest() -> None:
    rec = lifecycle.seal({"action": "x", "n": 1})
    assert lifecycle.seal(rec) == rec
    assert lifecycle.seal({**rec, "n": 2})["receipt_sha256"] != rec["receipt_sha256"]


def test_erase_refuses_anything_but_a_hash(tmp_path: Path) -> None:
    conn = _db(tmp_path / "w.db")
    for bad in ("ann@acme.test", "z" * 64, ANN[:-1]):
        with pytest.raises(lifecycle.LifecycleError, match="SHA-256"):
            lifecycle.erase_person(conn, "acme", bad)


def test_erase_works_on_a_warehouse_without_the_email_tables(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "bare.db"))
    conn.execute("CREATE TABLE contacts (contact_id TEXT, email_hash TEXT)")
    conn.execute("INSERT INTO contacts VALUES ('c1', ?)", (ANN,))
    rec = lifecycle.erase_person(conn, "acme", ANN)
    assert rec["deleted"] == {"contacts": 1} and not rec["suppression_added"]


def test_erase_refuses_to_claim_success_when_rows_remain(tmp_path: Path) -> None:
    conn = _db(tmp_path / "w.db")
    conn.execute("CREATE TRIGGER keep BEFORE DELETE ON contacts BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(lifecycle.LifecycleError, match="could not be proven"):
        lifecycle.erase_person(conn, "acme", ANN)


def test_purge_deletes_only_that_business_and_proves_it(tmp_path: Path) -> None:
    conn = _db(tmp_path / "w.db")
    assert lifecycle.keys_to_revoke(conn, "acme") == [
        {"provider": "apollo", "setting": "api_key", "kept_in": "env:GTM_ACME_KEY"}]
    rec = lifecycle.purge_tenant(conn, "acme")
    assert rec["deleted"]["email_sends"] == 1 and rec["deleted"]["integrations"] == 1
    assert set(rec["remaining"].values()) == {0}
    assert _count(conn, "SELECT COUNT(*) FROM email_sends WHERE tenant = 'other'") == 1
    with pytest.raises(lifecycle.LifecycleError, match="name the business"):
        lifecycle.purge_tenant(conn, " ")
    conn.execute("CREATE TRIGGER keep BEFORE DELETE ON email_sends BEGIN SELECT RAISE(IGNORE); END")
    with pytest.raises(lifecycle.LifecycleError, match="could not be proven"):
        lifecycle.purge_tenant(conn, "other")


def test_keys_to_revoke_without_an_integrations_table(tmp_path: Path) -> None:
    assert lifecycle.keys_to_revoke(sqlite3.connect(str(tmp_path / "e.db")), "acme") == []


def test_delete_folder_counts_and_proves(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "crm" / "hubspot"
    (d / "sub").mkdir(parents=True)
    (d / "warehouse.db").write_text("x")
    (d / "sub" / "scorecard.md").write_text("x")
    assert lifecycle.delete_folder(d) == {"folder": str(d), "files_deleted": 2, "exists_after": False}
    assert lifecycle.delete_folder(d)["files_deleted"] == 0  # already gone
    d.mkdir()
    monkeypatch.setattr("gtm_stack.data.lifecycle.shutil.rmtree", lambda *a, **k: None)
    with pytest.raises(lifecycle.LifecycleError, match="could not delete"):
        lifecycle.delete_folder(d)


def test_backup_and_restore_round_trip(tmp_path: Path) -> None:
    db = tmp_path / "warehouse.db"
    _db(db).close()
    rec = lifecycle.backup(db, tmp_path / "bk")
    copy = Path(rec["backup"])
    assert lifecycle.sha256_file(copy) == rec["sha256"]
    conn = warehouse.connect(db)
    with conn:
        conn.execute("DELETE FROM contacts")
    conn.close()
    back = lifecycle.restore(copy, db)
    assert back["sha256"] == rec["sha256"] and back["previous_kept_at"].endswith(".before-restore")
    assert _count(warehouse.connect(db), "SELECT COUNT(*) FROM contacts") == 2
    fresh = tmp_path / "new" / "warehouse.db"  # restoring onto a machine with no warehouse yet
    assert lifecycle.restore(copy, fresh)["previous_kept_at"] is None and fresh.is_file()


def test_backup_keeps_only_the_newest(tmp_path: Path) -> None:
    db = tmp_path / "warehouse.db"
    _db(db).close()
    for _ in range(4):
        last = lifecycle.backup(db, tmp_path / "bk", keep=2)
    assert last["pruned"] == 1 and len(list((tmp_path / "bk").glob("*.db"))) == 2
    assert len(list((tmp_path / "bk").glob("*.sha256"))) == 2


def test_backup_prunes_only_its_own_database(tmp_path: Path) -> None:
    for name in ("warehouse.db", "warehouse-eu.db"):
        _db(tmp_path / name).close()
    eu = lifecycle.backup(tmp_path / "warehouse-eu.db", tmp_path / "bk", keep=1)
    for _ in range(2):
        lifecycle.backup(tmp_path / "warehouse.db", tmp_path / "bk", keep=1)
    assert Path(eu["backup"]).is_file()  # warehouse's pruning never reaches warehouse-eu's backups
    assert len(list((tmp_path / "bk").glob("*.db"))) == 2


def test_backup_refusals(tmp_path: Path) -> None:
    with pytest.raises(lifecycle.LifecycleError, match="no database"):
        lifecycle.backup(tmp_path / "missing.db", tmp_path / "bk")
    db = tmp_path / "warehouse.db"
    _db(db).close()
    with pytest.raises(lifecycle.LifecycleError, match="at least one"):
        lifecycle.backup(db, tmp_path / "bk", keep=0)


def test_restore_refuses_a_changed_or_broken_backup(tmp_path: Path) -> None:
    db = tmp_path / "warehouse.db"
    _db(db).close()
    copy = Path(lifecycle.backup(db, tmp_path / "bk")["backup"])
    with pytest.raises(lifecycle.LifecycleError, match="missing"):
        lifecycle.restore(tmp_path / "nope.db", db)
    with copy.open("ab") as f:
        f.write(b"tampered")
    with pytest.raises(lifecycle.LifecycleError, match="does not match"):
        lifecycle.restore(copy, db)
    junk = tmp_path / "bk" / "junk.db"
    junk.write_bytes(b"not a database at all" * 100)
    junk.with_suffix(".db.sha256").write_text(f"{lifecycle.sha256_file(junk)}  junk.db\n")
    with pytest.raises(lifecycle.LifecycleError, match="integrity"):
        lifecycle.restore(junk, db)


def test_the_copy_kept_before_a_restore_holds_writes_still_in_the_wal_file(tmp_path: Path) -> None:
    db = tmp_path / "warehouse.db"
    _db(db).close()
    rec = lifecycle.backup(db, tmp_path / "bk")
    live = warehouse.connect(db)  # stays open, so its last write is still only in warehouse.db-wal
    with live:
        live.execute("DELETE FROM contacts")
    try:
        assert Path(f"{db}-wal").stat().st_size > 0
        kept = Path(lifecycle.restore(Path(rec["backup"]), db)["previous_kept_at"])
    finally:
        live.close()
    assert _count(warehouse.connect(kept), "SELECT COUNT(*) FROM contacts") == 0


def _odd_header(db: Path) -> bytes:
    """A header SQLite reads but will not write to."""
    raw = bytearray(db.read_bytes())
    raw[18] = 9
    return bytes(raw)


@pytest.mark.parametrize("damage", [lambda db: b"not a database" * 99, _odd_header])
def test_restore_over_a_damaged_database_keeps_it_as_it_was(tmp_path: Path, damage: Callable[[Path], bytes]) -> None:
    db = tmp_path / "warehouse.db"
    _db(db).close()
    copy = Path(lifecycle.backup(db, tmp_path / "bk")["backup"])
    kept = tmp_path / "warehouse.db.before-restore"
    broken = damage(db)
    db.write_bytes(broken)
    (tmp_path / "warehouse.db-shm").write_bytes(b"old")
    assert lifecycle.restore(copy, db)["previous_kept_at"] == str(kept) and kept.read_bytes() == broken
    assert _contacts(db) == 2
    (tmp_path / "warehouse.db.before-restore-wal").write_bytes(b"old")
    lifecycle.restore(copy, db)  # now a healthy one, kept in place of the damaged file
    assert _contacts(db) == _contacts(kept) == 2
    assert not list(tmp_path.glob("*.tmp"))


def _contacts(db: Path) -> int:
    conn = warehouse.connect(db)
    try:
        return _count(conn, "SELECT COUNT(*) FROM contacts")
    finally:
        conn.close()


@pytest.mark.parametrize("mode", ["WAL", "DELETE"])
def test_restore_refuses_a_database_in_use_and_changes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                               mode: str) -> None:
    monkeypatch.setattr(lifecycle, "LOCK_WAIT", 0.1)
    db = tmp_path / "warehouse.db"
    _db(db).close()
    copy = Path(lifecycle.backup(db, tmp_path / "bk")["backup"])
    other = sqlite3.connect(str(db), isolation_level=None)
    other.execute(f"PRAGMA journal_mode = {mode}")
    other.execute("BEGIN IMMEDIATE")
    other.execute("DELETE FROM contacts WHERE contact_id = 'c-ann'")
    with pytest.raises(lifecycle.LifecycleError, match="in use; stop any run"):
        lifecycle.restore(copy, db)
    other.execute("COMMIT")
    other.close()
    assert _contacts(db) == 1 and not (tmp_path / "warehouse.db.before-restore").exists()


def test_a_copy_made_before_people_had_numbers_has_none_to_keep(tmp_path: Path) -> None:
    conn = sqlite3.connect(tmp_path / "old.db")
    assert lifecycle.person_ids(conn, ANN) == set()
    conn.close()
