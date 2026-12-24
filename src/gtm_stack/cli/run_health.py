"""A health record after every scheduled run, saved where a person or a monitor can check it.

`out/health/runs.jsonl` gets one line per run (the history); `out/health/<job>-latest.json` holds the last run, so a
scheduler's check is one file read: alert when `ok` is false or the file is older than the schedule. Counts and
names only, never URLs, payloads or addresses.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack.core.client import Monitor

# Health records hold job and check names from code and these detail shapes only: no company, person or message
# text can reach them, because the file is meant to be read by monitors outside the business.
JOB = re.compile(r"[a-z][a-z0-9-]{0,40}")
DETAILS = (re.compile(r""), re.compile(r"\d+ of \d+ data-quality checks meet target"),
           re.compile(r"(?:import failed|check refused): [a-z_]{1,40}"),
           re.compile(r"unexpected [A-Za-z_][A-Za-z0-9_]{0,60}"))  # fmt: skip


def record(out: Path, job: str, *, ok: bool, monitor: Monitor, refused: int = 0, detail: str = "",
           dlq_depth: int = 0) -> dict[str, Any]:  # fmt: skip
    if not JOB.fullmatch(job):
        raise ValueError("run health: the job name must be a short lowercase code")
    if not any(d.fullmatch(detail) for d in DETAILS):
        raise ValueError("run health: detail must be one of the fixed shapes, never free text")
    entry = {"job": job, "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "ok": ok, "detail": detail,
             "refused": refused, **monitor.report(dlq_depth)}  # fmt: skip
    folder = out / "health"
    folder.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, sort_keys=True)
    with (folder / "runs.jsonl").open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    (folder / f"{job}-latest.json").write_text(line + "\n", encoding="utf-8")
    return entry
