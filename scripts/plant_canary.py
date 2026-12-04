"""The standards canary (CLAUDE.md): proves every criterion's checks can still fail.

It copies the repository to a temporary folder and first runs the standards suite there with no plant: that run
must pass, so any later failure is the plant's doing. Then, for each criterion on its own, it copies the clean copy,
writes one real violation into a fresh file whose name matches the `*canary_c[1-8]*` pattern in .gitignore (so a
canary file can never be committed here), adds it to the copy's git index, and asserts the injection landed: the
file is new, holds the planted text, and is among the files that criterion's checks read. It then runs that
criterion's test file, which must fail. The canary passes only when all 8 fail, each on its own plant.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess  # nosec B404 (git and pytest, fixed arguments)
import sys
import tempfile
import xml.etree.ElementTree as ET  # nosec B405 (parses the JUnit file this script's own pytest run wrote)
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import standards

ROOT = Path(__file__).resolve().parents[1]
IGNORE = shutil.ignore_patterns(".git", ".venv", "venv", "out", ".engine", "__pycache__", ".mypy_cache", ".ruff_cache",
                                ".pytest_cache", ".hypothesis", "htmlcov", ".coverage*")  # fmt: skip
VENDOR_WORD = "zqcanary" + "vendorzq"  # a made-up name, banned only in the canary run (split so this file holds none)


@dataclass(frozen=True)
class Plant:
    criterion: int
    path: str
    text: str
    reader: Callable[[Path], list[str]]  # the file list that criterion's checks scan


PLANTS = (
    Plant(1, "src/gtm_stack/canary_c1_pragma.py", "LIMIT = 1  # pragma: " + "no cover\n", standards.py_sources),
    Plant(2, "src/gtm_stack/crm/canary_c2_egress.py", "import os as o\n\no.system('curl https://x.test')\n",
          standards.py_sources),
    Plant(3, "src/gtm_stack/canary_c3_write.py",
          'from gtm_stack.core import Policy\n\nP = Policy(reads={}, writes={"crm": frozenset({"delete_contact"})})\n',
          standards.py_sources),
    Plant(4, "fixtures/canary_c4_contacts.json",
          '{"synthetic": true, "provenance": "canary", "email": "owner@' + 'realbusiness.com"}\n',
          standards.tracked_files),
    Plant(5, "fixtures/eval/canary_c5_safety.json", '{"cases": []}\n', standards.tracked_files),
    Plant(6, ".github/workflows/canary_c6.yml",
          'name: canary\non: {schedule: [{cron: "0 0 * * *"}]}\njobs: {}\n', standards.workflow_files),
    Plant(7, "docs/canary_c7.md", f"Sent with {VENDOR_WORD}.\n", standards.tracked_files),
    Plant(8, ".github/PULL_REQUEST_TEMPLATE/canary_c8.md", "## Objective\n", standards.pr_templates),
)
Runner = Callable[..., subprocess.CompletedProcess[bytes]]


def run(args: list[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(args, check=False, capture_output=True, **kw)  # type: ignore[call-overload,no-any-return]  # nosec B603


def copy_repo(src: Path, dest: Path, runner: Runner = run) -> Path:
    repo = dest / "repo"
    shutil.copytree(src, repo, ignore=IGNORE)
    for args in (["git", "init", "-q"], ["git", "add", "-A"]):
        if runner(args, cwd=repo).returncode != 0:
            raise RuntimeError(f"canary: {' '.join(args)} failed in the copy")
    return repo


def plant(repo: Path, runner: Runner = run, plants: tuple[Plant, ...] | None = None) -> list[str]:
    """Write each plant into a fresh file and force it into the copy's index. Returns what did not land."""
    plants = PLANTS if plants is None else plants
    missed: list[str] = []
    for p in plants:
        target = repo / p.path
        if target.exists():
            missed.append(f"criterion {p.criterion}: {p.path} already exists, so the plant is not fresh")
            continue
        if not re.search(r"canary_c[1-8]", target.name):
            missed.append(f"criterion {p.criterion}: {p.path} does not match the git-ignored canary pattern")
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(p.text, encoding="utf-8")
        runner(["git", "add", "-f", p.path], cwd=repo)
    for p in plants:
        target = repo / p.path
        if not target.is_file() or target.read_text(encoding="utf-8") != p.text:
            missed.append(f"criterion {p.criterion}: {p.path} does not hold the planted text")
        elif p.path not in p.reader(repo):
            missed.append(f"criterion {p.criterion}: {p.path} is not among the files its checks read")
    return missed


def failed_criteria(junit: Path) -> set[int]:
    """Criteria whose test files had a failure or error, from the JUnit report (test_c<N>_*.py)."""
    found: set[int] = set()
    for case in ET.parse(junit).getroot().iter("testcase"):  # nosec B314
        if case.find("failure") is not None or case.find("error") is not None:
            m = re.search(r"test_c(\d)_", case.get("classname", ""))
            if m:
                found.add(int(m.group(1)))
    return found


def canary_env(base: Mapping[str, str]) -> dict[str, str]:
    digest = hashlib.sha256(VENDOR_WORD.encode()).hexdigest()
    env = {k: v for k, v in base.items() if k not in ("GTM_VENDOR_GATE_WAIVED", "GTM_BANNED_DIGESTS_FILE")}
    return env | {"CI": "true", "GTM_BANNED_DIGESTS": f"{digest}:{len(VENDOR_WORD)}"}


def criterion_tests(repo: Path, criterion: int) -> str:
    return next((repo / standards.STANDARDS).glob(f"test_c{criterion}_*.py")).relative_to(repo).as_posix()


def suite(repo: Path, targets: list[str], junit: Path, runner: Runner, env: Mapping[str, str]) -> int:
    return runner([sys.executable, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider",
                   "-o", "addopts=--strict-markers", f"--junitxml={junit}"], cwd=repo, env=canary_env(env)).returncode


def main(src: Path = ROOT, runner: Runner = run, say: Callable[[str], None] = print,
         env: Mapping[str, str] | None = None) -> int:  # fmt: skip
    env = os.environ if env is None else env
    with tempfile.TemporaryDirectory(prefix="gtm-canary-") as tmp:
        clean = copy_repo(src, Path(tmp), runner)
        every = [criterion_tests(clean, n) for n in standards.CRITERIA]
        if suite(clean, every, Path(tmp) / "clean.xml", runner, env) != 0:
            say("canary: FAIL: the standards suite fails with no plant, so no failure can be credited to a plant")
            return 1
        missed: list[int] = []
        for p in PLANTS:
            repo = Path(tmp) / f"c{p.criterion}"
            shutil.copytree(clean, repo)
            lost = plant(repo, runner, (p,))
            if lost:
                for m in lost:
                    say(f"canary: injection did not land: {m}")
                return 1
            junit = Path(tmp) / f"c{p.criterion}.xml"
            code = suite(repo, [criterion_tests(repo, p.criterion)], junit, runner, env)
            if code == 0 or p.criterion not in (failed_criteria(junit) if junit.is_file() else set()):
                missed.append(p.criterion)
        if missed:
            say(f"canary: FAIL: no check failed for criteria {missed}")
            return 1
        say("canary: pass: each of the 8 criteria failed on its own planted violation")
        return 0


if __name__ == "__main__":
    sys.exit(main())
