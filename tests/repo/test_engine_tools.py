import json
import re
from importlib import metadata
from pathlib import Path
from typing import Any

import check_engine_pin
import make_engine_fixtures
import pytest

ROOT = Path(__file__).resolve().parents[2]
PIN = "ebd4373dbd15e36184ac678b06a99b535b2daee4"


def test_every_copy_of_the_engine_pin_agrees() -> None:
    # The pin lives in seven places (CI checks it out for the tests, the big lists, the big merges and the standards canary); a bump that misses one would test one engine and ship another.
    make = re.findall(r"^ENGINE_COMMIT := ([0-9a-f]{40})$", (ROOT / "Makefile").read_text(encoding="utf-8"), re.M)
    ci = re.findall(r"ref: ([0-9a-f]{40})", (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    readme = re.findall(r"at commit `([0-9a-f]{7})`", (ROOT / "README.md").read_text(encoding="utf-8"))
    overview = re.findall(r"pinned commit, `([0-9a-f]{7})`", (ROOT / "OVERVIEW.md").read_text(encoding="utf-8"))
    assert make == [PIN] and ci == [PIN, PIN, PIN, PIN] and readme == [PIN[:7], PIN[:7]] and overview == [PIN[:7]]


class Dist:
    def __init__(self, text: str | None) -> None:
        self.text = text

    def read_text(self, name: str) -> str | None:
        return self.text


@pytest.mark.parametrize(
    ("direct_url", "code", "message"),
    [
        ({"url": "https://x", "vcs_info": {"commit_id": PIN}}, 0, "engine pinned at"),
        ({"url": "https://x", "vcs_info": {"commit_id": "abc"}}, 1, "engine is at abc"),
        ({"url": "file:///engine"}, 0, "pin not verified"),
        (None, 0, "pin not verified"),
    ],
)
def test_pin_check(monkeypatch: pytest.MonkeyPatch, direct_url: Any, code: int, message: str) -> None:
    text = None if direct_url is None else json.dumps(direct_url)
    monkeypatch.setattr(metadata, "distribution", lambda name: Dist(text))
    got_code, got_message = check_engine_pin.check(PIN)
    assert got_code == code and message in got_message


def test_pin_check_without_the_engine() -> None:
    assert check_engine_pin.check(PIN, dist="no-such-engine-dist") == (1, "engine not installed: run make setup")


def test_fixture_maker_matches_the_committed_fixtures(tmp_path: Path) -> None:
    assert make_engine_fixtures.main(tmp_path) == 0
    committed = ROOT / "fixtures" / "engine"
    made = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*") if p.is_file())
    assert made == sorted(p.relative_to(committed) for p in committed.rglob("*") if p.is_file())
    for rel in made:
        assert (tmp_path / rel).read_bytes() == (committed / rel).read_bytes()
