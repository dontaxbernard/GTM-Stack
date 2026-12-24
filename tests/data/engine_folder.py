"""A made-up company's GTM Engine folder, written by the Engine itself."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from gtm.brain import index
from gtm.core.util import write_json
from gtm.experiments import entries
from gtm.sending import snapshots

CLIENT = {
    "schema_version": 1, "id": "acme", "display_name": "Acme Tile", "aliases": ["Acme"], "domains": ["acme.test"],
    "segment": {"verticals": ["tile"], "company_sizes": ["11-50"], "personas": ["Owner"], "geos": ["US"]},
    "offer_type": "demo", "channels": ["email"],
    "connectors": {"sending": {"secret_ref": "op://GTM/acme-sending/credential", "metrics_tools": ["campaign_metrics"],
                               "read_tools": ["fetch_campaign_report", "campaign_metrics"]}},
    "crm": {"system": "hubspot", "attribution_enabled": False}, "owners": ["@alex-operator"],
    "data_retention_days": 365, "status": "active"}  # fmt: skip
START = datetime(2026, 11, 20, 16, tzinfo=UTC)


def make(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GTM_OPERATOR", "@alex-operator")
    monkeypatch.delenv("CLIENT_DENYLIST", raising=False)
    for d in ("context", "decisions", "snapshots", "winners", "anti-patterns", "playbooks"):
        (root / d).mkdir(parents=True)
    write_json(root / "client.json", CLIENT)
    (root / "context" / "icp.md").write_text("# ICP\n\nTile shops with their own vans.\n", encoding="utf-8")
    index.write_index(root)
    return root


def run_test(root: Path, slug: str, a: tuple[int, int], b: tuple[int, int], *, start: datetime = START,
             source: str = "sending", conclude: bool = True, stops: int = 0,
             control_stops: int = 0) -> str:  # fmt: skip
    """One A/B test: planned, sealed, its counts saved and, unless told not to, concluded 14 days later."""
    repo = entries.ClientRepo(root)
    path = entries.plan(
        repo, daily_sends=100, planned_per_arm=1000, slug=slug, lessons_applied=[], pattern_keys=["subject_line.question"],
        hypothesis="Question subjects lift positive replies for tile shops.", now=start,
        arms=[{"id": "A", "role": "control", "description": "Statement subject"},
              {"id": "B", "role": "treatment", "description": "Question subject"}])  # fmt: skip
    dec_id: str = "dec-" + path.stem[:10].replace("-", "") + path.stem[10:]
    entries.lock(repo, dec_id, start)
    end = start + timedelta(days=14)
    arms = [{"arm_ref": f"arm-{ref}", "contacted": sent, "delivered": sent, "positive_replies": yes, "replies": yes,
             "meetings": 0, "bounces": 0, "spam_complaints": 0, "unsubscribes": n}
            for ref, (sent, yes), n in (("a", a, control_stops), ("b", b, stops))]  # fmt: skip
    snap = snapshots.normalize({"campaign_ref": f"camp-{slug}", "arms": arms}, source=source,
                               pulled_by="@alex-operator", connector_version="1.0.0", channel="email",
                               pulled_at=end)  # fmt: skip
    snapshots.store(root, snap)
    entries.attach_snapshot(repo, dec_id, {"A": (snap["id"], "arm-a"), "B": (snap["id"], "arm-b")})
    if conclude:
        entries.conclude(repo, dec_id, end)
    return dec_id
