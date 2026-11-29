from pathlib import Path
from typing import Any

import demo
import pytest


def run(tmp_path: Path, *args: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = demo.main(["--out", str(tmp_path), "--accounts", "200", *args], say=lines.append)
    return code, lines


def test_full_demo_gives_the_expected_answers(tmp_path: Path) -> None:
    code, lines = run(tmp_path)
    assert code == 0, lines
    assert "audit: planted problems found exactly: yes" in lines
    assert "audit: clean data passes every check: yes" in lines
    assert any(line.startswith("engine: 4 sealed arms linked, 4 joined") for line in lines)
    assert "eval: a run scoring under the floor is blocked by the gate: yes" in lines
    assert (tmp_path / "scorecard.html").exists() and (tmp_path / "sample.sql").exists()


def test_engine_step_alone_builds_the_warehouse_first(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "engine")
    assert code == 0 and lines[0].startswith("audit:")
    code, lines = run(tmp_path, "--only", "engine")
    assert code == 0 and lines[0].startswith("engine:")


def test_demo_fails_when_planted_problems_are_missed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = demo.sample_data.generate

    def wrong_key(n: int, plants: bool = True) -> Any:
        ds = real(n, plants=plants)
        if plants:
            ds.answer_key["stale_signals"] = []  # the checks now find stale signals nobody planted
        return ds

    monkeypatch.setattr(demo.sample_data, "generate", wrong_key)
    code, lines = run(tmp_path, "--only", "audit")
    assert code == 1 and lines[-1] == "demo: FAILED: audit"


def test_demo_fails_when_the_engine_files_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a: Any) -> Any:
        raise demo.engine_link.EngineLinkError("seal mismatch")

    monkeypatch.setattr(demo.engine_link, "read_engine", refuse)
    (tmp_path / "warehouse.db").touch()
    code, lines = run(tmp_path, "--only", "engine")
    assert code == 1 and "engine: refused: seal mismatch" in lines


def test_guard_and_eval_steps_report_unexpected_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(demo.guard, "decide", lambda a, p: demo.guard.GuardDecision(demo.guard.Decision.ALLOW, "X", ""))
    assert run(tmp_path, "--only", "guard")[0] == 1
    monkeypatch.setattr(demo.ev, "gate", lambda *a, **k: demo.ev.GateResult(True, ()))
    assert run(tmp_path, "--only", "eval")[0] == 1


def test_found_vs_planted_reports_mismatches() -> None:
    ds = demo.sample_data.generate(100)
    report = demo.dq_suite(ds.tables)
    key = dict(ds.answer_key, orphan_contacts=[])
    assert demo.found_vs_planted(report, ds.tables, key) == ["referential:account_id->account_id: found 3, planted 0"]


def test_stub_brief_refuses_without_sources() -> None:
    assert demo.stub_brief({"account": "A", "sources": []})["refused"] is True
    assert demo.stub_brief({"account": "A", "sources": ["s1"]})["citations"] == ["s1"]
