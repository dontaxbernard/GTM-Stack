"""`make data`: backup, restore, erase and offboard from the command line, with typed confirmations and receipts."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from gtm_stack.cli import data_ops
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash

ANN = email_hash("ann@acme.test")


def _out(tmp_path: Path) -> Path:
    out = tmp_path / "out"
    for db in (out / "warehouse.db", out / "crm" / "hubspot" / "warehouse.db"):
        db.parent.mkdir(parents=True, exist_ok=True)
        conn = warehouse.connect(db)
        warehouse.migrate(conn)
        with conn:
            conn.execute("INSERT INTO contacts (contact_id, account_id, email_hash) VALUES ('c1', 'a1', ?)", (ANN,))
            conn.execute("INSERT INTO integrations (tenant, provider, kind, secret_refs) VALUES ('acme', 'apollo', "
                         "'enrichment', '{\"api_key\": \"env:GTM_ACME_APOLLO_KEY\"}')")
        conn.close()
    (out / "crm" / "hubspot" / "scorecard.md").write_text("card")
    return out


def _run(out: Path, *argv: str, answers: tuple[str, ...] = ()) -> tuple[int, list[str]]:
    said: list[str] = []
    it: Iterator[str] = iter(answers)
    code = data_ops.run(["--out", str(out), *argv], say=said.append, ask=lambda _: next(it))
    return code, said


def _receipts(out: Path) -> list[dict[str, object]]:
    return [json.loads(p.read_text()) for p in sorted((out / "receipts").glob("*.json"))]


def test_backup_every_warehouse_then_restore_one(tmp_path: Path) -> None:
    out = _out(tmp_path)
    code, said = _run(out, "backup")
    assert code == 0 and len(said) == 2 and all("backed up" in s for s in said)
    copies = sorted((out / "backups").rglob("*.db"))
    assert [c.parent.name for c in copies] == ["hubspot", "out"]
    code, said = _run(out, "restore", str(copies[1]), answers=("no",))
    assert code == 1 and said == ["data: restore cancelled; nothing changed"]
    code, said = _run(out, "restore", str(copies[1]), answers=("restore",))
    assert code == 0 and "restored" in said[0] and _receipts(out)[0]["action"] == "restore"
    code, said = _run(out, "backup", "--db", str(tmp_path / "x.db"), "--to", str(tmp_path / "bk"))
    assert code == 1 and said == [f"data: REFUSED: no database at {tmp_path / 'x.db'}"]


def test_nothing_to_back_up_or_erase(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    assert _run(empty, "backup") == (1, ["data: REFUSED: no warehouse found to back up"])
    assert _run(empty, "erase", "--tenant", "acme") == (1, ["data: REFUSED: no warehouse found"])


def test_erase_takes_the_address_at_a_prompt_and_never_prints_or_stores_it(tmp_path: Path) -> None:
    out = _out(tmp_path)
    code, said = _run(out, "erase", "--tenant", "acme", answers=("Ann@Acme.test ",))
    assert code == 0 and len(said) == 2 and all("1 rows erased, 0 remain" in s for s in said)
    receipts = _receipts(out)
    assert len(receipts) == 2 and all(r["person_sha256"] == ANN for r in receipts)
    assert "ann@" not in json.dumps(receipts).lower() + " ".join(said).lower()
    assert _run(out, "erase", "--tenant", "acme", answers=("not-an-address",)) == (
        1, ["data: REFUSED: that is not an email address"])  # fmt: skip


def test_offboard_lists_keys_to_revoke_deletes_everything_and_writes_a_receipt(tmp_path: Path) -> None:
    out = _out(tmp_path)
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acm",))
    assert code == 1 and said[-1] == "data: offboarding cancelled; nothing changed"
    assert (out / "crm" / "hubspot").exists()
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acme",))
    assert code == 0 and not (out / "crm" / "hubspot").exists()
    assert "  apollo: api_key (kept in env:GTM_ACME_APOLLO_KEY)" in said and "revoke the CRM token" in said[-1]
    rec = _receipts(out)[0]
    assert rec["action"] == "offboard" and rec["folders"] == [
        {"folder": str(out / "crm" / "hubspot"), "files_deleted": 2, "exists_after": False}]  # fmt: skip
    assert rec["databases"][0]["deleted"]["integrations"] == 1  # type: ignore[index]
    conn = warehouse.connect(out / "warehouse.db")
    assert warehouse.rows(conn, "integrations") == []
    conn.close()


def test_offboard_a_business_with_no_keys(tmp_path: Path) -> None:
    out = _out(tmp_path)
    code, said = _run(out, "offboard", "--tenant", "other", "--db", str(out / "warehouse.db"), answers=("other",))
    assert code == 0 and not any("now revoke these keys" in s for s in said)


def test_clean_legacy_exports_retry_and_offboard(tmp_path: Path) -> None:
    out = _out(tmp_path)
    folder = out / "inbound/hubspot"
    archive = folder / "runs/1"
    archive.mkdir(parents=True)
    latest = folder / "packets.json"
    latest.write_text(json.dumps([{"email": "Ann@acme.test "}, {"email": "jo@acme.test"}]))
    (archive / "packets.partial").write_text("partial")
    (archive / "packets.notes").write_text("leave alone")
    saved = archive / "packets.json"
    saved.write_text("[]")
    assert _run(out, "backup")[0] == 0
    assert _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))[0] == 1
    assert _run(out, "bind", "--tenant", "acme")[0] == 0
    assert _run(out, "bind", "--tenant", "other")[0] == 1
    for broken in ("{", "[{}]"):
        saved.write_text(broken)
        assert _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))[0] == 1
    assert _run(out, "backup")[0] == 1
    assert _run(out, "erase", "--tenant", "acme", answers=("jo@acme.test",))[0] == 1
    saved.write_text(json.dumps([{"email": "ann@acme.test"}]))
    assert _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))[0] == 0
    assert json.loads(saved.read_text()) == []
    assert not (archive / "packets.partial").exists()
    assert (archive / "packets.notes").read_text() == "leave alone"
    assert json.loads(latest.read_text()) == [{"email": "jo@acme.test"}]
    backup = next((out / "backups/out").glob("*.db"))
    assert _run(out, "restore", str(backup), answers=("restore",))[0] == 0
    conn = warehouse.connect(out / "warehouse.db")
    assert not warehouse.rows(conn, "contacts")
    conn.close()
    assert _run(out, "offboard", "--tenant", "acme", answers=("acme",))[0] == 0
    assert not folder.exists()


def test_pre_export_schema_and_next_import_respect_erasure(tmp_path: Path) -> None:
    from gtm_stack import crm
    from gtm_stack.crm import sync
    from gtm_stack.data import briefs

    out = _out(tmp_path)
    db = out / "crm/hubspot/warehouse.db"
    conn = warehouse.connect(db)
    with conn:
        conn.execute("DROP TABLE pending_briefs")
        conn.execute("DELETE FROM schema_migrations WHERE name = '010_pending_briefs.sql'")
    assert _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))[0] == 0
    assert warehouse.migrate(conn) == ["010_pending_briefs.sql"]
    imp = crm.Import("hubspot")
    crm.add_contact(imp, "1", account="a", email="ann@acme.test", role="VP")
    crm.add_contact(imp, "2", account="a", email="jo@acme.test", role="VP")
    sync.writer(conn, frozenset(briefs.erased(out)))(imp)
    assert imp.counts["contacts:skipped:erased"] == imp.counts["contacts:loaded"] == 1
    assert [row["email_hash"] for row in warehouse.rows(conn, "contacts")] == [email_hash("jo@acme.test")]
    conn.close()


def test_packet_cleanup_when_json_precedes_old_partial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gtm_stack.data import briefs

    folder = tmp_path / "inbound/hubspot"
    folder.mkdir(parents=True)
    packet = folder / "packets.json"
    packet.write_text(json.dumps([{"email": "ann@acme.test"}]))
    partial = folder / "packets.partial"
    partial.write_text("unfinished")
    # Simulate a filesystem enumerating the destination before its stale staging file.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "rglob", lambda *_: iter((packet, partial)))
        assert briefs.scrub(tmp_path, ANN) == {"checked": 1, "changed": 1}
    assert not partial.exists()
    assert json.loads(packet.read_text()) == []
