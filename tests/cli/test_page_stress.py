"""A slice of the page's stress test on every pull request. The long run is `python -m tests.cli.page_stress`."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtm_stack.crm_writeback import desk
from tests.cli import page_stress


@pytest.mark.parametrize(("kind", "runs"), [("clicks", 30), ("door", 1000), ("text", 1000), ("upload", 1000)])
def test_every_promise_holds(kind: str, runs: int, tmp_path: Path) -> None:
    for seed in range(runs):
        page_stress.run(seed, kind, tmp_path)


def test_the_stress_run_reports_what_broke(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The stress test can fail: when any words are taken for the last yes, it says so."""
    assert page_stress.main(["--runs", "20"]) == 0
    assert "20 runs, 20 of them different" in capsys.readouterr().out
    monkeypatch.setattr(desk.Confirmation, "check_phrase", lambda self, typed: None)
    ends, broken, _ = page_stress.batch((0, 50, "clicks"))
    assert ends["clicks: BROKEN"] == len(broken) > 0
