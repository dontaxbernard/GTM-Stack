"""Recoverable inbound exports. Call under the output root lock. Never persist raw addresses in SQLite."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gtm_stack.data.lifecycle import LifecycleError
from gtm_stack.data.sample_data import email_hash


def write(path: Path, value: Any) -> None:
    temp = path.with_suffix(".partial")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def bind(root: Path, tenant: str, *, adopt: bool = False) -> None:
    owner = root / "brief-owner.json"
    if owner.exists():
        if json.loads(owner.read_text()) != tenant:
            raise LifecycleError("output root belongs to another business")
    else:
        if not adopt and any((root / "inbound").rglob("packets.json")):
            raise LifecycleError("verify legacy exports first, then run data bind --tenant <business>")
        write(owner, tenant)


def ready(root: Path) -> None:
    if (root / "erasing.json").exists():
        raise LifecycleError("unfinished erasure: repeat data erase before resuming")


def erased(root: Path) -> set[str]:
    path = root / "erased.json"
    return set(json.loads(path.read_text())) if path.exists() else set()


def scrub(root: Path, digest: str) -> dict[str, int]:
    """Persist the exclusion before modifying files. A repeat finishes any interrupted cleanup."""
    write(root / "erased.json", sorted(erased(root) | {digest}))
    checked = changed = 0
    for path in (root / "inbound").rglob("packets.*"):
        if path.name == "packets.partial":
            path.unlink(missing_ok=True)
            continue
        if path.name != "packets.json":
            continue
        packets = json.loads(path.read_text())
        if not isinstance(packets, list) or not all(isinstance(p, dict) and isinstance(p.get("email"), str)
                                                   for p in packets):
            raise LifecycleError("invalid packets file, repair and repeat erasure")
        checked += 1
        kept = [p for p in packets if email_hash(p["email"]) != digest]
        if len(kept) != len(packets):
            write(path, kept)
            changed += 1
    return {"checked": checked, "changed": changed}


def cancel(conn: sqlite3.Connection, digest: str) -> None:
    row = conn.execute("SELECT payload FROM pending_briefs").fetchone()
    if row:
        data = json.loads(row[0])
        gone = {p["submission_id"] for p in data["packets"] if p["digest"] == digest}
        for items in (data["packets"], data["plan"]["leads"]):
            items[:] = [item for item in items if item["submission_id"] not in gone]
        data["plan"]["counts"]["routed"] = len(data["packets"])
        conn.execute("UPDATE pending_briefs SET payload = ?", (json.dumps(data),))


def publish(conn: sqlite3.Connection, out: Path, tenant: str, submissions: Sequence[dict[str, Any]]) -> Path:
    run, owner, raw = conn.execute("SELECT run_id, tenant, payload FROM pending_briefs").fetchone()
    if owner != tenant:
        raise LifecycleError("pending export belongs to another business")
    data = json.loads(raw)
    archive = out / "runs" / str(run)
    stage = archive.with_name("." + run)
    if not archive.exists():
        addresses = {(s.get("submission_id"), email_hash(str(s.get("email", "")))): str(s.get("email", "")).strip()
                     for s in submissions}
        for packet in data["packets"]:
            key = (packet["submission_id"], packet.pop("digest"))
            if key not in addresses:
                raise LifecycleError(f"run {run} needs the original submissions, restore the source and retry")
            packet["email"] = addresses[key]
        stage.mkdir(parents=True, exist_ok=True)
        for name, value in data.items():
            write(stage / f"{name}.json", value)
        stage.rename(archive)
    # A crash after rename leaves the canonical run intact. Finish the latest copies before acknowledging it.
    for name in ("plan.json", "packets.json"):
        write(out / name, json.loads((archive / name).read_text()))
    with conn:
        conn.execute("DELETE FROM pending_briefs")
    return archive
