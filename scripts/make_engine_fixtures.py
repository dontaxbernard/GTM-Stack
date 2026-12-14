"""Write the sample engine files the engine link reads, using the pinned engine's own sealing and writers.

Run once when the engine pin changes: python scripts/make_engine_fixtures.py fixtures/engine
Everything here is made up (fictional company refs, no people).
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm.core import util
from gtm.experiments import prereg

SEALED_AT = datetime(2026, 11, 4, 17, 0, tzinfo=UTC)


def decision(dec_id: str, vertical: str) -> dict[str, Any]:
    return {
        "schema_version": 1, "id": dec_id, "owner": "@operator", "type": "ab_test", "channel": "email",
        "status": "planned",
        "prereg": {
            "hypothesis": "Question subjects lift positive replies.", "primary_metric": "positive_reply_rate",
            "secondary_metrics": [], "arms": [{"id": "A", "role": "control"}, {"id": "B", "role": "treatment"}],
            "min_delivered_per_arm": 500, "min_days": 7, "segment": {"vertical": vertical},
            "pattern_keys": ["subject_line.question"], "lessons_applied": [], "locked_at": None, "prereg_hash": None,
        },
    }  # fmt: skip


def lesson() -> dict[str, Any]:
    return {
        "schema_version": 1, "id": "les-20261128-question-subjects-technical-buyers-x8r2",
        "title": "Question subjects lift replies from technical buyers with an audit trigger",
        "status": "active", "scope": "segment", "polarity": "positive", "channel": "email",
        "applies_to": {"verticals": ["fintech"], "personas": ["VP Engineering"]},
        "pattern_keys": ["subject_line.question"], "confidence": "medium", "validation_level": "leading",
        "evidence": [
            {"client_ref": "c-3f9a1b2e", "decision_id": "dec-20261104-question-subjects-k2p9", "relative_lift": 0.66,
             "ci95_relative": [0.05, 1.6], "delivered_per_arm": 1150, "confidence": "medium", "provenance": "api"},
            {"client_ref": "c-7d20aa11", "decision_id": "dec-20261101-question-subjects-r2d2", "relative_lift": 0.41,
             "ci95_relative": [0.02, 0.9], "delivered_per_arm": 900, "confidence": "medium", "provenance": "api"},
        ],
        "effect_range_relative": [0.41, 0.66],
        "mechanism": "When {{persona}} is mid-audit, a question about {{trigger_event}} reads as a peer check-in.",
        "how_to_apply": "Ask one specific question that names the trigger.",
        "boundary": "Weak for non-technical economic buyers.",
        "efficacy": {"applications": 0, "wins_when_applied": 0, "baseline_win_rate": None, "status": "unmeasured"},
        "first_promoted": "2026-11-28", "last_validated": "2026-11-28", "review_by": "2027-02-26",
        "supersedes": [], "contradicted_by": [], "released_in": None,
    }  # fmt: skip


def main(out: Path) -> int:
    for dec_id, vertical in (("dec-20261104-question-subjects-k2p9", "fintech"),
                             ("dec-20261105-short-openers-m4q1", "devtools")):  # fmt: skip
        util.write_json(out / "decisions" / f"{dec_id}.json", prereg.lock(decision(dec_id, vertical), SEALED_AT))
    data = lesson()
    util.write_frontmatter(out / "lessons" / f"{data['id'][4:]}.md", data, "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
