import os
import stat
import subprocess
import sys
from pathlib import Path

from tests.cli.test_outbound_run import RUN, enrichment_on, run, synced

ROOT = Path(__file__).resolve().parents[2]


def test_importing_the_commands_makes_new_files_owner_only() -> None:
    # A fresh interpreter under the usual shell umask (022), so the result doesn't depend on this test process.
    code = "import os; os.umask(0o022); import gtm_stack.cli; print(oct(os.umask(0)))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": str(ROOT / "src")})  # fmt: skip
    assert out.stdout.strip() == "0o77"


def test_a_command_writes_its_plan_and_run_folder_for_the_owner_only(tmp_path: Path) -> None:
    synced(tmp_path)
    code, _ = run(tmp_path, enrichment_on(tmp_path), "--paid-lookups")
    folder = tmp_path / "outbound" / "hubspot"
    assert code == 0
    for path in (folder / "plan.json", folder / "runs" / RUN, folder / "runs" / RUN / "plan.json"):
        assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0, path
