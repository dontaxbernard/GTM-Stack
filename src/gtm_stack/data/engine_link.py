"""Read the GTM Engine's sealed plans and lessons into `engine_link` rows. Read-only, fail closed.

Uses the pinned engine's own schema and seal checks, so this repo never re-implements (or weakens) them.
A plan whose seal does not match, or any file that fails the engine's schema, stops the whole load:
nothing partial reaches the warehouse.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from gtm.core import schema, util
from gtm.experiments import prereg


class EngineLinkError(ValueError):
    pass


def segment_key(segment: Mapping[str, Any] | None) -> str | None:
    """`vertical=fintech;persona=cfo`: the engine segment as one stable id, matching `segments.segment_id`."""
    if not segment:
        return None
    parts = []
    for k in sorted(segment):
        v = segment[k]
        parts.append(f"{k}={','.join(sorted(v)) if isinstance(v, list) else v}")
    return ";".join(parts)


def _lessons(lessons_dir: Path) -> tuple[list[dict[str, Any]], list[str]]:
    lessons: list[dict[str, Any]] = []
    problems: list[str] = []
    for path in sorted(lessons_dir.glob("*.md")):
        try:
            data, _ = util.read_frontmatter(path)
        except ValueError as exc:  # unreadable YAML or front matter
            problems.append(f"{path.name}: {exc}")
            continue
        errs = schema.validate("lesson", data)
        problems += [f"{path.name}: {e}" for e in errs]
        if not errs:
            lessons.append(data)
    return lessons, problems


def read_lessons(lessons_dir: Path) -> list[dict[str, Any]]:
    """Every lesson in the folder, checked with the engine's own schema. One bad file refuses them all."""
    if not lessons_dir.is_dir():
        raise EngineLinkError(f"engine folder not found: {lessons_dir}")
    lessons, problems = _lessons(lessons_dir)
    if problems:
        raise EngineLinkError("engine files refused: " + "; ".join(problems))
    return lessons


def read_engine(
    decisions_dir: Path, lessons_dir: Path, *, report: Callable[[str], None] = print,
) -> list[dict[str, Any]]:
    missing = [str(d) for d in (decisions_dir, lessons_dir) if not d.is_dir()]
    if missing:
        raise EngineLinkError(f"engine folder not found: {', '.join(missing)}")
    lessons, problems = _lessons(lessons_dir)
    lesson_for: dict[str, str] = {}
    for data in lessons:
        for ev in data.get("evidence") or []:
            lesson_for.setdefault(str(ev.get("decision_id")), str(data.get("id")))
    out: list[dict[str, Any]] = []
    skipped = 0
    for path in sorted(decisions_dir.glob("*.json")):
        try:
            d = util.read_json(path)
        except ValueError as exc:  # not JSON
            problems.append(f"{path.name}: {exc}")
            continue
        errs = schema.validate("decision", d)
        if not errs:
            errs = prereg.verify(d)
        if not errs and d["status"] == "planned":
            errs.append("plan is not sealed yet")
        if errs:
            problems += [f"{path.name}: {e}" for e in errs]
            continue
        if not prereg.is_experiment(d):
            skipped += 1
            continue
        p = d["prereg"]
        verdict = (d.get("results") or {}).get("outcome") or d["status"]
        out += [{"campaign_id": d["id"], "arm_id": arm["id"], "segment_id": segment_key(p.get("segment")),
                 "sealed_plan_id": p["prereg_hash"], "verdict": verdict, "lesson_id": lesson_for.get(d["id"])}
                for arm in p["arms"]]  # fmt: skip
    if skipped:
        report(f"engine: skipped {skipped} non-experiment decisions")
    if not out and not problems:
        raise EngineLinkError(f"no sealed plans with experiment arms in {decisions_dir}")
    if problems:
        raise EngineLinkError("engine files refused: " + "; ".join(problems))
    return out
