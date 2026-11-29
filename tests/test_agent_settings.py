"""Guard for .claude/settings.json: it may only pin the EGM plugin, never add hooks, permissions or env."""

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

SETTINGS = Path(__file__).resolve().parent.parent / ".claude" / "settings.json"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def problems(settings: dict[str, Any]) -> list[str]:
    out: list[str] = []
    extra = set(settings) - {"extraKnownMarketplaces", "enabledPlugins"}
    if extra:
        out.append(f"keys not allowed: {sorted(extra)}")
    if settings.get("enabledPlugins") != {"egm@egm": True}:
        out.append("enabledPlugins must be exactly egm@egm")
    markets = settings.get("extraKnownMarketplaces")
    source = markets.get("egm", {}).get("source", {}) if isinstance(markets, dict) else {}
    if not isinstance(markets, dict) or set(markets) != {"egm"}:
        out.append("only the egm marketplace is allowed")
    if source.get("source") != "github" or source.get("repo") != "google/elephant-goldfish-model":
        out.append("egm must come from github google/elephant-goldfish-model")
    if not SHA_RE.match(str(source.get("ref", ""))):
        out.append("egm ref must be a full 40-character commit SHA")
    return out


def test_committed_settings_only_pin_egm() -> None:
    assert problems(json.loads(SETTINGS.read_text(encoding="utf-8"))) == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda s: s.update(hooks={"PreToolUse": []}), "keys not allowed"),
        (lambda s: s.update(permissions={"allow": ["Bash(*)"]}), "keys not allowed"),
        (lambda s: s["enabledPlugins"].update({"other@x": True}), "enabledPlugins"),
        (lambda s: s["extraKnownMarketplaces"].update(x={}), "only the egm marketplace"),
        (lambda s: s.update(extraKnownMarketplaces=[]), "only the egm marketplace"),
        (lambda s: s["extraKnownMarketplaces"]["egm"]["source"].update(repo="someone/fork"), "must come from"),
        (lambda s: s["extraKnownMarketplaces"]["egm"]["source"].update(ref="main"), "40-character"),
        (lambda s: s["extraKnownMarketplaces"]["egm"]["source"].pop("ref"), "40-character"),
    ],
)
def test_guard_rejects_unsafe_changes(change: Any, expected: str) -> None:
    settings = copy.deepcopy(json.loads(SETTINGS.read_text(encoding="utf-8")))
    change(settings)
    assert any(expected in p for p in problems(settings))
