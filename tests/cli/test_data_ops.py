"""`make data`: backup, restore, erase and offboard from the command line, with typed confirmations and receipts."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gtm_stack.cli import data_ops, regular_check, regular_state
from gtm_stack.cli.page_work import Work
from gtm_stack.crm import person_ids, sync
from gtm_stack.data import briefs, lifecycle, warehouse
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
    code, said = _run(out, "backup", "--to", str(tmp_path / "bk"))  # one folder per warehouse under --to too
    assert code == 0 and sorted(p.parent.name for p in (tmp_path / "bk").rglob("*.db")) == ["hubspot", "out"]
    code, said = _run(out, "backup", "--db", str(tmp_path / "x.db"), "--to", str(tmp_path / "bk"))
    assert code == 1 and said == [f"data: REFUSED: no database at {tmp_path / 'x.db'}"]


def test_nothing_to_back_up_or_erase(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    assert _run(empty, "backup") == (1, ["data: REFUSED: no warehouse found to back up"])
    assert _run(empty, "erase", "--tenant", "acme") == (1, ["data: REFUSED: no warehouse found"])


def test_erase_takes_the_address_at_a_prompt_and_never_prints_or_stores_it(tmp_path: Path) -> None:
    out = _out(tmp_path)
    code, said = _run(out, "erase", "--tenant", "acme", answers=("Ann@Acme.test ",))
    assert code == 0 and len(said) == 3 and all("1 rows erased, 0 remain" in s for s in said[1:])
    assert said[0].startswith("data: rep packets: 0 entries removed from 0 file(s)")
    receipts = _receipts(out)
    assert len(receipts) == 3 and all(r["person_sha256"] == ANN for r in receipts)
    assert "ann@" not in json.dumps(receipts).lower() + " ".join(said).lower()
    assert _run(out, "erase", "--tenant", "acme", answers=("not-an-address",)) == (
        1, ["data: REFUSED: that is not an email address"])  # fmt: skip


def test_erase_reaches_rep_packets_and_a_syncs_copy_and_names_sealed_backups(tmp_path: Path) -> None:
    out = _out(tmp_path)
    shutil.copy(out / "crm" / "hubspot" / "warehouse.db", out / "crm" / "hubspot" / "warehouse.db.bak")
    (out / "backups" / "out").mkdir(parents=True)
    (out / "backups" / "out" / "warehouse-1.db").write_bytes(b"")
    run_dir = out / "inbound" / "hubspot" / "runs" / "20261217T000000Z"
    run_dir.mkdir(parents=True)
    packets = [{"submission_id": "s1", "email": "ann@acme.test"}, {"submission_id": "s2", "email": "bo@acme.test"}]
    for folder in (run_dir, out / "inbound" / "hubspot"):
        (folder / "packets.json").write_text(json.dumps(packets), encoding="utf-8")
    (run_dir / "packets.jsonl").write_text("".join(json.dumps(p) + "\n" for p in packets) + "\n", encoding="utf-8")
    (run_dir / "held.jsonl").write_text(json.dumps(packets[0]) + "\n", encoding="utf-8")
    (out / "inbound" / "salesforce").mkdir(parents=True)
    (out / "inbound" / "salesforce" / "packets.json").write_text(json.dumps(packets[1:]), encoding="utf-8")
    assert _run(out, "bind", "--tenant", "acme")[0] == 0
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 0 and len([s for s in said if "1 rows erased" in s]) == 3  # the .bak copy too
    assert "data: rep packets: 4 entries removed from 4 file(s)" in said[0]
    assert said[4] == (f"data: 1 backup(s) in {out / 'backups'} are sealed and unchanged; they may still hold this "
                       "person until they are pruned (see --keep) or deleted")  # fmt: skip
    for path in (run_dir / "packets.json", out / "inbound" / "hubspot" / "packets.json"):
        assert json.loads(path.read_text(encoding="utf-8")) == packets[1:]
    assert (run_dir / "packets.jsonl").read_text(encoding="utf-8") == json.dumps(packets[1]) + "\n"
    assert (run_dir / "held.jsonl").read_text(encoding="utf-8") == ""
    assert "ann@" not in "".join(p.read_text(encoding="utf-8") for p in out.rglob("packets.json*"))
    with pytest.raises(lifecycle.LifecycleError, match="64 hex"):
        lifecycle.erase_from_packets(out / "inbound", "not-a-hash", lambda a: a)
    assert lifecycle.erase_from_packets(out / "missing", ANN, lambda a: a) == {"files_changed": 0,
                                                                              "entries_removed": 0}


def test_erase_drops_the_fix_list_because_it_names_contact_ids(tmp_path: Path) -> None:
    out = _out(tmp_path)
    fixes = out / "crm" / "hubspot" / "records_to_fix.csv"
    fixes.write_text("record,record_id\ncontact,c1\n")
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 0 and not fixes.exists() and sum(f"removed {fixes}" in s for s in said) == 1


@pytest.mark.parametrize(("command", "typed"), [("erase", "ann@acme.test"), ("offboard", "acme")])
def test_the_files_given_to_the_page_go_too(tmp_path: Path, command: str, typed: str) -> None:
    out = _out(tmp_path)
    for tenant in ("acme", "other"):
        (out / "page-files" / tenant / "1").mkdir(parents=True)
        (out / "page-files" / tenant / "1" / "contacts.csv").write_text("Email\nann@acme.test\n")
    code, said = _run(out, command, "--tenant", "acme", answers=(typed,))
    assert code == 0 and [p.name for p in (out / "page-files").iterdir()] == ["other"]
    assert any(str(out / "page-files" / "acme") in s for s in said)


@pytest.mark.parametrize(("command", "typed"), [("erase", "ann@acme.test"), ("offboard", "acme")])
def test_files_whose_import_failed_can_still_be_erased(tmp_path: Path, command: str, typed: str) -> None:
    given = tmp_path / "out" / "page-files" / "acme"
    given.mkdir(parents=True)
    (given / "contacts.csv").write_text("Email\nann@acme.test\n")
    code, _ = _run(tmp_path / "out", command, "--tenant", "acme", answers=(typed,))
    assert code == 0 and not given.exists()


def test_the_regular_check_forgets_a_person_and_a_business(tmp_path: Path) -> None:
    out = _out(tmp_path)
    w = Work("acme", out, out / "warehouse.db", {})
    regular_check.set_up(w, "csv", datetime.now(UTC), every="month", day=1, hour=9)
    folder, drop = regular_state.home(out, "acme", "csv"), regular_check.files(w)
    (drop / "contacts.csv").write_text("Email\nann@acme.test\n")
    s = regular_state.schedule(folder) or {}
    briefs.write(folder / regular_state.SCHEDULE, s | {"emails": ["Ann@acme.test", "ray@acme.test"]})
    briefs.write(folder / regular_state.STATE, {"done_at": "x", "mail": {"to": ["ann@acme.test", "ray@acme.test"]}})
    damaged = regular_state.home(out, "acme", "hubspot")
    damaged.mkdir()
    (damaged / regular_state.SCHEDULE).write_text('{"emails": ["ann@acme.test"')
    with sync.lock(folder / regular_state.LOCK):
        code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
        assert code == 1 and "regular check is at work" in said[-1]
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 0 and "2 regular check(s) changed" in " ".join(said) and not drop.exists()
    assert (regular_state.schedule(folder) or {})["emails"] == ["ray@acme.test"]
    assert regular_state.state(folder) == {"done_at": "x", "mail": {"to": ["ray@acme.test"]}}
    assert regular_state.schedule(damaged) is None
    left = [p for p in (out / "regular-check").rglob("*") if p.is_file() and "ann@" in p.read_text().lower()]
    assert left == [] and "ann@" not in " ".join(said).lower()
    drop.mkdir()
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acme",))
    assert code == 0 and "leave this computer on for an hour" in " ".join(said)
    assert not folder.parent.exists() and not drop.exists() and regular_state.schedule(folder) is None


def test_the_trigger_list_goes_too(tmp_path: Path) -> None:
    out, page = _out(tmp_path), "https://www.linkedin.com/in/ann-alder-1"
    with closing(warehouse.connect(out / "warehouse.db")) as conn, conn:
        conn.execute("INSERT INTO stopped_ids (tenant, kind, id_sha256, at) VALUES ('acme', 'linkedin', ?, 'x')",
                     (person_ids.digest(("linkedin", "ann-alder-1")),))
        conn.executemany("INSERT INTO trigger_sightings VALUES ('acme', 'firm.example', 'rep left', ?, 'mesa', 'Mesa', 'Firm', "
                         "'2026-10-01', '2026-12-01', 'Left.', '', '', '2026-12-01T00:00:00Z')",
                         [(page,), ("https://news.example/1",)])  # fmt: skip

    def left() -> list[str]:
        with closing(warehouse.connect(out / "warehouse.db")) as conn:
            return [r[0] for r in conn.execute("SELECT source_url FROM trigger_sightings")]

    for command, typed, kept in (("erase", "ann@acme.test", ["https://news.example/1"]), ("offboard", "acme", [])):
        (out / "triggers").mkdir()
        (out / "triggers" / "contact-first.csv").write_text("list")
        code, said = _run(out, command, "--tenant", "acme", answers=(typed,))
        assert code == 0 and not (out / "triggers").exists() and left() == kept
        assert any(str(out / "triggers") in s for s in said)
        assert any("1 page(s) about this person removed" in s for s in said) == (command == "erase")


def test_erase_says_a_crm_cleanup_is_kept_and_may_name_the_person(tmp_path: Path) -> None:
    out = _out(tmp_path)
    run = out / "cleanup" / "acme" / "hubspot" / "runs" / "20261224T000000Z-abc123"
    run.mkdir(parents=True)
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 0 and run.is_dir() and any("1 CRM cleanup(s)" in s and "may still name" in s for s in said)


def test_file_loads_are_kept_by_erase_and_deleted_by_offboard(tmp_path: Path) -> None:
    out = _out(tmp_path)
    run = out / "load" / "acme" / "hubspot" / "runs" / "20261224T000000Z-abc123"
    run.mkdir(parents=True)
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 0 and run.is_dir() and any("1 file load(s)" in s and "may still name" in s for s in said)
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acme",))
    assert code == 0 and not (out / "load" / "acme").exists()
    assert any("only record of what we added from its files" in s for s in said)


def test_offboard_lists_keys_to_revoke_deletes_everything_and_writes_a_receipt(tmp_path: Path) -> None:
    out = _out(tmp_path)
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acm",))
    assert code == 1 and said[-1] == "data: offboarding cancelled; nothing changed"
    assert (out / "crm" / "hubspot").exists()
    for kind in ("inbound", "outbound"):
        (out / kind / "hubspot").mkdir(parents=True)
        (out / kind / "hubspot" / "plan.json").write_text("{}")
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acme",))
    assert code == 0 and not (out / "crm" / "hubspot").exists()
    assert not (out / "inbound" / "hubspot").exists() and not (out / "outbound" / "hubspot").exists()
    assert "  apollo: api_key (kept in env:GTM_ACME_APOLLO_KEY)" in said and "revoke the CRM token" in said[-1]
    rec = _receipts(out)[0]
    assert rec["action"] == "offboard" and rec["folders"] == [
        {"folder": str(out / "crm" / "hubspot"), "files_deleted": 2, "exists_after": False},
        {"folder": str(out / "inbound" / "hubspot"), "files_deleted": 1, "exists_after": False},
        {"folder": str(out / "outbound" / "hubspot"), "files_deleted": 1, "exists_after": False}]  # fmt: skip
    assert rec["databases"][0]["deleted"]["integrations"] == 1  # type: ignore[index]
    conn = warehouse.connect(out / "warehouse.db")
    assert warehouse.rows(conn, "integrations") == []
    conn.close()


def test_offboard_says_a_cleanup_is_the_only_record_before_deleting_it(tmp_path: Path) -> None:
    out = _out(tmp_path)
    (out / "cleanup" / "acme" / "hubspot").mkdir(parents=True)
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("",))
    assert code == 1 and (out / "cleanup" / "acme").is_dir()
    assert [s for s in said if "give the business its copy first" in s] == [
        f"  deletes {out / 'cleanup' / 'acme'}; it is the only record of companies we merged, so give the business its "
        "copy first"]  # fmt: skip
    assert _run(out, "offboard", "--tenant", "acme", answers=("acme",))[0] == 0
    assert not (out / "cleanup" / "acme").exists()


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
    (archive / "packets.json.tmp").write_text("cut short")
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
    assert not (archive / "packets.partial").exists() and not (archive / "packets.json.tmp").exists()
    assert (archive / "packets.notes").read_text() == "leave alone"
    assert json.loads(latest.read_text()) == [{"email": "jo@acme.test"}]
    backup = next((out / "backups/out").glob("*.db"))
    assert _run(out, "restore", str(backup), answers=("restore",))[0] == 0
    conn = warehouse.connect(out / "warehouse.db")
    assert not warehouse.rows(conn, "contacts")
    conn.close()
    assert _run(out, "offboard", "--tenant", "acme", answers=("acme",))[0] == 0
    assert not folder.exists()


def test_the_next_import_respects_an_erasure(tmp_path: Path) -> None:
    from gtm_stack import crm
    from gtm_stack.crm import sync
    from gtm_stack.data import briefs

    out = _out(tmp_path)
    conn = warehouse.connect(out / "crm/hubspot/warehouse.db")
    assert _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))[0] == 0
    imp = crm.Import("hubspot")
    crm.add_contact(imp, "1", account="a", email="ann@acme.test", role="VP")
    crm.add_contact(imp, "2", account="a", email="jo@acme.test", role="VP")
    sync.writer(conn, frozenset(briefs.erased(out)))(imp)
    assert imp.counts["contacts:skipped:erased"] == imp.counts["contacts:loaded"] == 1
    assert [row["email_hash"] for row in warehouse.rows(conn, "contacts")] == [email_hash("jo@acme.test")]
    conn.close()


def test_offboard_deletes_sign_up_runs_whose_crm_folder_is_gone(tmp_path: Path) -> None:
    out = _out(tmp_path)
    (out / "inbound" / "salesforce").mkdir(parents=True)
    code, said = _run(out, "offboard", "--tenant", "acme", answers=("acme",))
    assert code == 0 and f"  deletes {out / 'inbound' / 'salesforce'}" in said
    assert not (out / "inbound" / "salesforce").exists()


def test_a_damaged_warehouse_is_reported_and_the_erasure_can_be_repeated(tmp_path: Path) -> None:
    out = _out(tmp_path)
    good = (out / "warehouse.db").read_bytes()
    (out / "warehouse.db").write_bytes(b"not a database, " * 64)
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 1 and said[-1].startswith("data: FAILED: unexpected DatabaseError")
    assert _run(out, "backup") == (1, ["data: REFUSED: unfinished erasure: repeat data erase before resuming"])
    (out / "warehouse.db").write_bytes(good)
    # A sync's copy that turned up in between doesn't make it a different erasure.
    shutil.copy(out / "crm" / "hubspot" / "warehouse.db", out / "crm" / "hubspot" / "warehouse.db.bak")
    assert _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))[0] == 0
    assert _run(out, "backup")[0] == 0


@pytest.mark.parametrize("body", ["{not json", "[1, 2]", '{"a": 1}', '[{"email": null}]'])
def test_a_packet_file_that_cant_be_read_refuses_the_erase_before_anything_changes(tmp_path: Path,
                                                                                  body: str) -> None:
    out = _out(tmp_path)
    (out / "inbound" / "hubspot").mkdir(parents=True)
    (out / "inbound" / "hubspot" / "packets.json").write_text(body, encoding="utf-8")
    assert _run(out, "bind", "--tenant", "acme")[0] == 0
    code, said = _run(out, "erase", "--tenant", "acme", answers=("ann@acme.test",))
    assert code == 1 and said == [f"data: REFUSED: {out / 'inbound' / 'hubspot' / 'packets.json'} can't be read as "
                                  "rep packets; fix or remove it, then erase again"]
    conn = warehouse.connect(out / "warehouse.db")
    assert conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0] == 1  # nothing erased yet
    conn.close()


def _contacts(db: Path) -> int:
    conn = warehouse.connect(db)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM contacts").fetchone()[0])
    finally:
        conn.close()


@pytest.mark.parametrize(("folder", "source"), [("hubspot", "crm/hubspot/warehouse.db"), ("out", "warehouse.db")])
@pytest.mark.parametrize("damage", ["emptied", "unreadable", "lost"])
def test_restore_puts_a_backup_back_where_it_came_from(tmp_path: Path, folder: str, source: str, damage: str) -> None:
    out = _out(tmp_path)
    _run(out, "backup")
    db = out / source
    other = next(d for d in (out / "warehouse.db", out / "crm" / "hubspot" / "warehouse.db") if d != db)
    if damage == "emptied":
        conn = warehouse.connect(db)
        with conn:
            conn.execute("DELETE FROM contacts")
        conn.close()
    elif damage == "unreadable":
        db.write_bytes(b"not a database" * 99)
    else:
        shutil.rmtree(db.parent) if folder == "hubspot" else db.unlink()
    before = other.read_bytes()
    copy = next((out / "backups" / folder).glob("*.db"))
    asked: list[str] = []
    code = data_ops.run(["--out", str(out), "restore", str(copy)], say=asked.append,
                        ask=lambda q: asked.append(q) or "restore")  # type: ignore[func-returns-value]
    assert code == 0 and f"replace {db} with" in asked[0] and f"restored {db};" in asked[1]
    assert _contacts(db) == 1 and other.read_bytes() == before


def test_restore_refuses_to_guess_where_a_backup_came_from(tmp_path: Path) -> None:
    out = _out(tmp_path)
    _run(out, "backup")
    copy = next((out / "backups" / "hubspot").glob("*.db"))
    moved = tmp_path / "moved"
    shutil.copytree(out, moved)
    code, said = _run(moved, "restore", str(moved / copy.relative_to(out)))
    assert code == 1 and f"came from {out / 'crm' / 'hubspot' / 'warehouse.db'}" in said[0] and "--db" in said[0]
    sidecar = copy.with_suffix(".db.sha256")
    sidecar.write_text(sidecar.read_text().split("\n", 1)[1])  # a backup made before the source was recorded
    code, said = _run(out, "restore", str(copy))
    assert code == 1 and "doesn't say which database it came from" in said[0] and "--db" in said[0]
    missing = _run(out, "restore", str(out / "no.db"))
    assert missing == (1, ["data: REFUSED: the backup or its .sha256 file is missing"])
    spare = tmp_path / "spare" / "warehouse.db"
    code, _ = _run(out, "restore", str(copy), "--db", str(spare), answers=("restore",))
    assert code == 0 and _contacts(spare) == 1


def test_another_business_with_the_same_crm_gets_its_own_backup_back(tmp_path: Path) -> None:
    out = _out(tmp_path)
    main, acme = out / "crm" / "hubspot" / "warehouse.db", out / "acme" / "crm" / "hubspot" / "warehouse.db"
    acme.parent.mkdir(parents=True)
    shutil.copy(main, acme)
    _run(out, "backup", "--db", str(acme), "--to", str(tmp_path / "bk"))  # both are named hubspot/warehouse.db
    acme.unlink()
    before = main.read_bytes()
    code, said = _run(out, "restore", str(next((tmp_path / "bk").rglob("*.db"))), answers=("restore",))
    assert code == 0 and f"restored {acme};" in said[0]
    assert _contacts(acme) == 1 and main.read_bytes() == before
