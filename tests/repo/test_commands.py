"""Each command of the Makefile starts when it is run the way the Makefile runs it.

The other tests call a command's `main` themselves, so a file that never calls it passes them all and does nothing.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMMANDS = sorted(set(re.findall(r"\$\(PY\) -m (gtm_stack\.[\w.]+)", (ROOT / "Makefile").read_text())))


def help_of(module: str, src: Path = ROOT / "src") -> str:
    done = subprocess.run([sys.executable, "-m", module, "--help"], cwd=ROOT, env=os.environ | {"PYTHONPATH": str(src)},
                          capture_output=True, text=True, timeout=60)  # fmt: skip
    return done.stdout if done.returncode == 0 else ""


def test_the_cleanup_is_one_of_them() -> None:
    assert {"gtm_stack.cli.crm_cleanup", "gtm_stack.cli.crm_writeback", "gtm_stack.cli.crm_import"} <= set(COMMANDS)


@pytest.mark.parametrize("module", COMMANDS)
def test_a_command_starts_when_make_runs_it(module: str) -> None:
    assert help_of(module).startswith("usage:")


def test_a_file_that_never_calls_its_main_is_caught(tmp_path: Path) -> None:
    (tmp_path / "quiet.py").write_text("def main() -> int:\n    return 0\n")
    assert help_of("quiet", tmp_path) == ""
