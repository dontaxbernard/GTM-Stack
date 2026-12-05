"""The guards on the guards: planted tests are registered, can't be switched off, and the canary works."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import plant_canary as pcy
import pytest
import standards as s

from gtm_stack.core import vendor_gate as vg

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "tests/standards"


def planted_in_code() -> dict[str, int]:
    found: dict[str, int] = {}
    for path in sorted(HERE.glob("*.py")):
        for fn in ast.parse(path.read_text(encoding="utf-8")).body:
            if not isinstance(fn, ast.FunctionDef):
                continue
            for d in fn.decorator_list:
                if isinstance(d, ast.Call) and ast.unparse(d.func) == "pytest.mark.planted":
                    found[f"tests/standards/{path.name}::{fn.name}"] = ast.literal_eval(d.keywords[0].value)
    return found


def test_the_registry_matches_the_planted_tests_and_covers_every_criterion() -> None:
    with (HERE / "planted.toml").open("rb") as f:
        listed = {p["id"]: p["criterion"] for p in tomllib.load(f)["planted"]}
    assert listed == planted_in_code()
    assert sorted(set(listed.values())) == list(s.CRITERIA)
    for pid, n in listed.items():
        name = pid.split("::")[0].rsplit("/", 1)[1]
        assert name.startswith(f"test_c{n}_") and pid.split("::")[1].startswith("test_planted_"), pid


def test_the_whole_checker_passes_on_this_repo(capsys: pytest.CaptureFixture[str]) -> None:
    assert s.main(ROOT) == 0
    assert capsys.readouterr().out == "standards: 8 of 8 criteria pass\n"


def test_the_checker_reports_each_failing_criterion(copy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (copy / "CLAUDE.md").unlink()
    assert s.main(copy) == 1
    assert capsys.readouterr().out.splitlines() == ["criterion 8: CLAUDE.md is missing",
                                                    "standards: 7 of 8 criteria pass"]


META_TEST = '''import pytest


@pytest.mark.planted(criterion=1)
def test_planted_skips() -> None:
    pytest.skip("switched off")


def test_plain_skip() -> None:
    pytest.skip("switched off")


@pytest.mark.xfail(reason="x")
def test_unexpected_pass() -> None:
    pass
'''


@pytest.mark.parametrize("ci", ["", "true"])
def test_a_skipped_or_xpassing_standards_test_fails(tmp_path: Path, ci: str) -> None:
    """Runs the real conftest on a planted skip: the planted test always fails; a plain skip fails in CI; a file
    that skips itself whole always fails."""
    folder = tmp_path / "tests/standards"
    folder.mkdir(parents=True)
    for name in ("conftest.py", "std_helpers.py"):
        (folder / name).write_text((HERE / name).read_text(encoding="utf-8"), encoding="utf-8")
    (folder / "planted.toml").write_text('[[planted]]\nid = "tests/standards/test_x.py::test_planted_skips"\n'
                                         "criterion = 1\n", encoding="utf-8")  # fmt: skip
    (folder / "test_x.py").write_text(META_TEST, encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\nxfail_strict = true\n'
                                             'markers = ["planted(criterion): x"]\n', encoding="utf-8")  # fmt: skip
    env = {k: v for k, v in os.environ.items() if k != "CI"} | ({"CI": ci} if ci else {})
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:cov", "tests/standards", "-rA"]
    out = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, env=env)
    assert out.returncode == 1, out.stdout
    summary = out.stdout.splitlines()[-1]
    if ci:
        assert summary.startswith("3 failed"), out.stdout
        assert "planted tests that did not pass: tests/standards/test_x.py::test_planted_skips" in out.stdout
    else:
        assert summary.startswith("2 failed, 1 skipped"), out.stdout
    (folder / "test_y.py").write_text("import pytest\n\npytest.skip('off', allow_module_level=True)\n",
                                      encoding="utf-8")  # fmt: skip
    out = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, env=env)
    assert out.returncode != 0 and "a standards test file may not skip itself" in out.stdout, out.stdout


class Runner:
    """Stands in for git and pytest. The clean run (all 8 files) passes unless `clean` is set; a run of one
    criterion's file writes a JUnit report and fails when that criterion is in `failing`."""

    def __init__(self, failing: set[int], code: int = 1, git: int = 0, clean: int = 0) -> None:
        self.failing, self.code, self.git, self.clean = failing, code, git, clean
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        if args[0] == "git":
            real = subprocess.run(args, cwd=kw["cwd"], capture_output=True, check=False)
            return subprocess.CompletedProcess(args, self.git or real.returncode)
        assert kw["env"]["CI"] == "true" and "GTM_VENDOR_GATE_WAIVED" not in kw["env"]
        files = [a for a in args if a.startswith("tests/standards/test_c")]
        if len(files) > 1:
            return subprocess.CompletedProcess(args, self.clean)
        n = int(files[0].split("test_c")[1][0])
        junit = next(a for a in args if a.startswith("--junitxml=")).split("=", 1)[1]
        case = (f'<testcase classname="tests.standards.test_c{n}_x" name="t"><failure/></testcase>'
                if n in self.failing else "")  # fmt: skip
        Path(junit).write_text(f'<testsuites><testsuite><testcase classname="tests.standards.test_meta" name="m"/>'
                               f'{case}</testsuite></testsuites>', encoding="utf-8")  # fmt: skip
        return subprocess.CompletedProcess(args, self.code if n in self.failing else 0)


@pytest.mark.parametrize(("runner", "code", "said"), [
    (Runner(set(range(1, 9))), 0, "canary: pass: each of the 8 criteria failed on its own planted violation"),
    (Runner(set(range(1, 8))), 1, "canary: FAIL: no check failed for criteria [8]"),
    (Runner(set(range(1, 9)), code=0), 1, "canary: FAIL: no check failed for criteria [1, 2, 3, 4, 5, 6, 7, 8]"),
    (Runner(set(range(1, 9)), clean=1), 1,
     "canary: FAIL: the standards suite fails with no plant, so no failure can be credited to a plant"),
])  # fmt: skip
def test_the_canary_passes_only_when_every_criterion_fails_on_its_own_plant(runner: Runner, code: int,
                                                                            said: str) -> None:  # fmt: skip
    out: list[str] = []
    assert pcy.main(ROOT, runner, out.append, env={"GTM_VENDOR_GATE_WAIVED": "fork", "PATH": os.environ["PATH"]}) \
        == code
    assert out == [said]
    if code == 0:  # one clean run of all 8 files, then each file once on its own plant
        runs = [[a for a in c if a.startswith("tests/standards/")] for c in runner.calls if c[0] != "git"]
        assert len(runs[0]) == 8 and [len(r) for r in runs[1:]] == [1] * 8


def test_each_injection_lands_where_its_checks_read(tmp_path: Path) -> None:
    repo = pcy.copy_repo(ROOT, tmp_path)
    assert pcy.plant(repo) == []
    caught = s.run_all(repo)
    # Criterion 7's checker only pins the placeholder; its scan runs in the test, on the canary run's digest.
    banned = vg.load_banned(pcy.canary_env({"GTM_BANNED_DIGESTS_FILE": str(tmp_path / "none")}))
    caught[7] = [rel for rel in s.tracked_files(repo) if vg.hits((repo / rel).read_text(encoding="utf-8",
                                                                                         errors="replace"), banned)]
    assert all(caught[n] for n in s.CRITERIA), {n: v for n, v in caught.items() if not v}


def test_an_injection_that_does_not_land_stops_the_canary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = pcy.copy_repo(ROOT, tmp_path)
    (repo / pcy.PLANTS[0].path).write_text("already here\n", encoding="utf-8")
    bad = pcy.Plant(5, "fixtures/eval/not_ignored.json", "{}\n", s.tracked_files)
    lost = pcy.Plant(6, ".github/canary_c6_elsewhere.yml", "x: 1\n", s.workflow_files)
    monkeypatch.setattr(pcy, "PLANTS", (*pcy.PLANTS, bad, lost))
    assert pcy.plant(repo) == [
        "criterion 1: src/gtm_stack/canary_c1_pragma.py already exists, so the plant is not fresh",
        "criterion 5: fixtures/eval/not_ignored.json does not match the git-ignored canary pattern",
        "criterion 1: src/gtm_stack/canary_c1_pragma.py does not hold the planted text",
        "criterion 5: fixtures/eval/not_ignored.json does not hold the planted text",
        "criterion 6: .github/canary_c6_elsewhere.yml is not among the files its checks read"]
    out: list[str] = []
    monkeypatch.setattr(pcy, "PLANTS", (bad,))
    assert pcy.main(ROOT, Runner(set()), out.append) == 1 and out == [
        "canary: injection did not land: criterion 5: fixtures/eval/not_ignored.json does not match the git-ignored "
        "canary pattern", "canary: injection did not land: criterion 5: fixtures/eval/not_ignored.json does not "
        "hold the planted text"]  # fmt: skip


def test_the_canary_files_are_git_ignored_here() -> None:
    for p in pcy.PLANTS:
        out = subprocess.run(["git", "check-ignore", "-q", p.path], cwd=ROOT, check=False)
        assert out.returncode == 0, p.path


def test_a_failed_copy_and_a_missing_report_stop_the_canary(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="canary: git init -q failed in the copy"):
        pcy.copy_repo(ROOT, tmp_path, Runner(set(), git=1))
    assert pcy.failed_criteria(_junit(tmp_path, '<testcase classname="tests.repo.test_x" name="t"><error/>'
                                                '</testcase>')) == set()  # fmt: skip

    class NoReport(Runner):
        def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[bytes]:
            if args[0] == "git" or sum(a.startswith("tests/standards/test_c") for a in args) > 1:
                return super().__call__(args, **kw)
            return subprocess.CompletedProcess(args, 1)

    out: list[str] = []
    assert pcy.main(ROOT, NoReport(set()), out.append, env={}) == 1
    assert out == ["canary: FAIL: no check failed for criteria [1, 2, 3, 4, 5, 6, 7, 8]"]


def _junit(tmp_path: Path, cases: str) -> Path:
    path = tmp_path / "j.xml"
    path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>", encoding="utf-8")
    return path


def test_run_captures_output() -> None:
    out = pcy.run(["git", "--version"])
    assert out.returncode == 0 and out.stdout.startswith(b"git version")
