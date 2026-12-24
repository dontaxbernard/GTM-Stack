"""A slice of the cleanup's stress test on every pull request. The long run is `python -m tests.crm_writeback.stress`."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtm_stack.crm_writeback import cleanup
from tests.crm_writeback import stress


@pytest.mark.parametrize("crm", stress.CRMS)
@pytest.mark.parametrize("attack", stress.ATTACKS)
def test_every_promise_holds_under_each_attack(attack: str, crm: str, tmp_path: Path) -> None:
    for seed in range(100):
        stress.run(seed, attack, tmp_path, crm)


def test_the_stress_run_reports_what_broke(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The stress test can fail: with the parent and child rule taken out, it says so."""
    assert stress.main(["--runs", "20"]) == 0
    real = cleanup.blocked
    monkeypatch.setattr(cleanup, "blocked", lambda *a: None if "parent" in (real(*a) or "") else real(*a))
    ends, broken = stress.batch((0, 300, "calm", "hubspot"))
    assert ends["calm: BROKEN"] == len(broken) > 0
    assert any("no family in one merged record" in b for b in broken)
