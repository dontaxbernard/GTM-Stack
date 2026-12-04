"""A health record after every scheduled run, saved where a person or a monitor can check it.

`out/health/runs.jsonl` gets one line per run (the history); `out/health/<job>-latest.json` holds the last run, so a
scheduler's check is one file read: alert when `ok` is false or the file is older than the schedule. Counts and
names only, never URLs, payloads or addresses.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack.core.client import Monitor


def record(out: Path, job: str, *, ok: bool, monitor: Monitor, refused: int = 0, detail: str = "",
           dlq_depth: int = 0) -> dict[str, Any]:  # fmt: skip
    entry = {"job": job, "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "ok": ok, "detail": detail,
             "refused": refused, **monitor.report(dlq_depth)}  # fmt: skip
    folder = out / "health"
    folder.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True)
    with (folder / "runs.jsonl").open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    (folder / f"{job}-latest.json").write_text(line + "\n", encoding="utf-8")
    return entry
