"""`scripts/regular_check.sh`, run as the timer and a double-click run it, on a made-up Linux computer and a made-up Mac.

`crontab`, `uname`, `security` (the Keychain), `launchctl` and `caffeinate` are stand-ins that keep what they are given.
Python is one too where a CRM would be asked; the files-only tests run the real check. Not a real Mac: what macOS does
with a locked screen or after a restart can only be seen on one (docs/regular-check.md, Known limits).
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "regular_check.sh"
KEY = "pat-na1-made-up.value_1"
NAME = "com.gtm-stack.check.acme.hubspot"
CRONTAB = """state="$HOME/cron"
if [[ -f "$HOME/cron-broken" ]]; then echo "crontab: permission denied" >&2; exit 1; fi
case "$1" in
  -l) [[ -f "$state" ]] || { echo "no crontab for ana" >&2; exit 1; }; cat "$state" ;;
  -) cat > "$state" ;;
esac"""
SECURITY = """import os, pathlib, shlex, sys
box = pathlib.Path(os.environ["HOME"], "keychain"); box.mkdir(exist_ok=True)
with open(box.parent / "seen-by-ps", "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
if (box.parent / "keychain-asks").exists() and sys.argv[1] == "find-generic-password":
    import time; time.sleep(60)
a = sys.argv[1:] if sys.argv[1] != "-i" else shlex.split(sys.stdin.read())
opt = {k: v for k, v in zip(a, a[1:]) if k in ("-s", "-a")}
if a[0] == "add-generic-password":
    if (box.parent / "keychain-locked").exists(): sys.exit(1)
    (box / f"{opt['-s']}~{opt['-a']}").write_text(a[a.index("-w") + 1])
elif a[0] == "find-generic-password":
    p = box / f"{opt['-s']}~{opt['-a']}"
    if not p.exists(): sys.exit(44)
    print(p.read_text())
elif a[0] == "delete-generic-password":
    found = sorted(box.glob(f"{opt['-s']}~*"))
    if not found: sys.exit(44)
    found[0].unlink()"""
# Answers as `regular_check.py` does, and keeps what it was asked with and which keys it was given.
PYTHON = """import json, os, pathlib, sys
home = pathlib.Path(os.environ["HOME"]); do = sys.argv[-1]
plan = json.loads((home / "plan").read_text())
keys = {k: os.environ.get(k) for k in ("HUBSPOT_TOKEN", "GTM_ACME_KEY", "GTM_SENDING_MODE")}
with open(home / "asked", "a") as f: f.write(json.dumps([sys.argv[1:], keys]) + "\\n")
if do == "--needs": print("HUBSPOT_TOKEN\\tHubSpot key (read only)\\nGTM_ACME_KEY\\tMailbox key")
if do == "--check-key" and plan.get(do): print("regular-check: refused: this key can do more than read")
sys.exit(plan.get(do, 0))"""


class Computer:
    def __init__(self, tmp: Path, *, mac: bool) -> None:
        self.home, self.bin, self.mac = tmp / "Ana's 100% home & co", tmp / "bin", mac
        self.home.mkdir()
        self.bin.mkdir()
        self.out, self.db = self.home / "gtm data", self.home / "gtm data" / "warehouse.db"
        self.out.mkdir()
        self.python = self.bin / "python"
        self.command("uname", f"echo {'Darwin' if mac else 'Linux'}")
        self.command("crontab", CRONTAB)
        self.command("launchctl", 'echo "$*" >> "$HOME/launchctl"; [[ "$1" != bootstrap || ! -f "$HOME/no-launchd" ]]')
        self.command("caffeinate", 'echo "$*" >> "$HOME/caffeinate"')
        self.command("python", PYTHON, sys.executable)
        self.command("security", SECURITY, sys.executable)
        self.plan()

    def command(self, name: str, body: str, runs: str = "/bin/bash") -> None:
        (self.bin / name).write_text(f"#!{runs}\n{body}\n")
        (self.bin / name).chmod(0o755)

    def plan(self, **codes: int) -> None:
        (self.home / "plan").write_text(json.dumps({f"--{k.replace('_', '-')}": v for k, v in codes.items()}))

    @property
    def env(self) -> dict[str, str]:
        return {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "GTM_PYTHON": str(self.python),
                "GTM_TIMER_WAIT": "0", "GTM_KEYCHAIN_WAIT": "2"}  # fmt: skip

    def go(self, do: str, typed: str = "", crm: str = "hubspot", **more: str) -> subprocess.CompletedProcess[str]:
        args = ["bash", str(SCRIPT), do, "acme", crm, str(self.out), str(self.db)]
        return subprocess.run(args, input=typed, env=self.env | more, capture_output=True, text=True, timeout=60)

    def asked(self) -> list[tuple[str, dict[str, str | None]]]:
        path = self.home / "asked"
        lines = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        return [(args[-1], keys) for args, keys in lines]

    def keys(self) -> dict[str, str]:
        if self.mac:
            return {p.name.split("~")[1]: p.read_text() for p in (self.home / "keychain").glob(f"{NAME}~*")}
        path = self.home / ".config/gtm-stack" / f"{NAME}.env"
        return dict(x.split("=", 1) for x in path.read_text().splitlines()) if path.exists() else {}

    def timer(self) -> bool:
        if self.mac:
            return (self.home / "Library/LaunchAgents" / f"{NAME}.plist").exists()
        return NAME in self.cron()

    def cron(self) -> str:
        return (self.home / "cron").read_text() if (self.home / "cron").exists() else ""

    def tick(self) -> subprocess.CompletedProcess[str]:
        """What the timer does each hour, from what was really written down for it."""
        if self.mac:
            plist = plistlib.loads((self.home / "Library/LaunchAgents" / f"{NAME}.plist").read_bytes())
            assert (plist["StartInterval"], plist["RunAtLoad"], plist["Label"]) == (3600, True, NAME)
            args = plist["ProgramArguments"]
        else:
            (line,) = [x for x in self.cron().splitlines() if NAME in x]
            assert re.search(r"(?<!\\)%", line) is None  # cron would end the command there
            args = ["/bin/sh", "-c", line.removeprefix("7 * * * * ").replace("\\%", "%")]
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin"}
        return subprocess.run(args, env=env, capture_output=True, text=True, timeout=60)


@pytest.fixture(params=["linux", "mac"])
def pc(request: pytest.FixtureRequest, tmp_path: Path) -> Computer:
    return Computer(tmp_path, mac=request.param == "mac")


def test_on_saves_the_keys_starts_the_timer_and_the_timer_hands_them_over(pc: Computer) -> None:
    (pc.home / "cron").write_text("0 5 * * * /usr/local/bin/backup 100\\%\n")
    done = pc.go("on", f"  {KEY} \nmail-key\n")
    assert done.returncode == 0 and "The regular check is on." in done.stdout, done.stderr
    assert KEY not in done.stdout + done.stderr
    assert pc.keys() == {"HUBSPOT_TOKEN": KEY, "GTM_ACME_KEY": "mail-key"} and pc.timer()
    assert [do for do, _ in pc.asked()] == ["--needs", "--check-key"] and pc.asked()[1][1]["HUBSPOT_TOKEN"] == KEY
    (pc.home / "asked").unlink()
    assert pc.tick().returncode == 0
    due, needs, run = pc.asked()
    assert (due[0], needs[0], run[0]) == ("--due", "--needs", "--run") and due[1]["HUBSPOT_TOKEN"] is None
    assert run[1] == {"HUBSPOT_TOKEN": KEY, "GTM_ACME_KEY": "mail-key", "GTM_SENDING_MODE": "live"}
    assert pc.go("on", f"new-{KEY}\nmail-key\n").returncode == 0  # a key that was replaced, and never two timers
    assert pc.keys()["HUBSPOT_TOKEN"] == f"new-{KEY}" and pc.cron().count(NAME) == (0 if pc.mac else 1)
    for path in (p for p in pc.home.rglob("*") if p.is_file() and p.name not in ("asked",)):
        if KEY in path.read_text(errors="replace"):
            assert "keychain" in path.parts or stat.S_IMODE(path.stat().st_mode) == 0o600, path
    if pc.mac:  # other programs can read a command line
        assert KEY not in (pc.home / "seen-by-ps").read_text() and "-i -w" in (pc.home / "caffeinate").read_text()
    assert pc.go("off").returncode == 0
    assert pc.keys() == {} and not pc.timer() and pc.asked()[-1][0] == "--off"
    assert pc.cron() == "0 5 * * * /usr/local/bin/backup 100\\%\n"


def test_a_key_that_can_write_is_never_saved(pc: Computer) -> None:
    pc.plan(check_key=4)
    done = pc.go("on", f"{KEY}\nmail-key\n")
    assert done.returncode == 1 and "can do more than read" in done.stdout and "the key was not saved" in done.stderr
    assert pc.keys() == {} and not pc.timer()
    assert not [p for p in pc.home.rglob("*") if p.is_file() and p.name != "asked" and KEY in p.read_text()]


def test_a_saved_key_that_can_write_now_goes_with_its_timer(pc: Computer) -> None:
    pc.go("on", f"{KEY}\nmail-key\n")
    pc.plan(run=4)
    assert pc.go("run").returncode == 4 and pc.keys() == {} and not pc.timer()


def test_when_the_schedule_is_gone_the_timer_clears_up_after_itself(pc: Computer) -> None:
    pc.go("on", f"{KEY}\nmail-key\n")
    pc.plan(due=3)
    pc.tick()
    assert pc.keys() == {} and not pc.timer() and pc.asked()[-1][0] == "--due"


@pytest.mark.parametrize("due", [1, 2])
def test_most_hours_nothing_happens_and_nothing_is_lost(pc: Computer, due: int) -> None:
    pc.go("on", f"{KEY}\nmail-key\n")
    pc.plan(due=due)
    pc.tick()
    assert pc.asked()[-1][0] == "--due" and len(pc.keys()) == 2 and pc.timer()


def test_a_disk_that_is_not_there_forgets_nothing(pc: Computer) -> None:
    pc.go("on", f"{KEY}\nmail-key\n")
    pc.out.rename(pc.home / "away")
    n = len(pc.asked())
    assert pc.go("run").returncode == 1 and len(pc.asked()) == n and len(pc.keys()) == 2 and pc.timer()


@pytest.mark.parametrize("typed", ["", "\n", "two words\n", 'x"; rm -rf ~\n', "$(id)\n", "kéy\n", "a\\b\n", "a%b\n"])
def test_what_is_not_a_key_is_not_saved(pc: Computer, typed: str) -> None:
    done = pc.go("on", typed)
    assert done.returncode == 1 and "doesn't look like a key. Nothing was saved" in done.stderr
    assert pc.keys() == {} and not pc.timer() and [do for do, _ in pc.asked()] == ["--needs"]


def test_with_no_schedule_or_a_damaged_one_it_says_so(pc: Computer) -> None:
    pc.plan(needs=3)
    assert "set the regular check up first" in pc.go("on").stderr
    pc.plan(needs=1)
    assert pc.go("on").returncode == 1 and not pc.timer()


def test_a_timer_that_cannot_start_leaves_no_key_behind(pc: Computer) -> None:
    (pc.home / ("no-launchd" if pc.mac else "cron-broken")).touch()
    done = pc.go("on", f"{KEY}\nmail-key\n")
    assert done.returncode == 1 and "timer could not be started" in done.stderr
    assert pc.keys() == {} and not pc.timer()


def test_other_peoples_cron_lines_survive_a_list_that_cannot_be_read(tmp_path: Path) -> None:
    pc = Computer(tmp_path, mac=False)
    pc.go("on", f"{KEY}\nmail-key\n")
    before = pc.cron()
    (pc.home / "cron-broken").touch()
    pc.go("off")
    assert pc.cron() == before and pc.keys() == {}


def test_a_keychain_that_cannot_save_leaves_nothing_on(tmp_path: Path) -> None:
    pc = Computer(tmp_path, mac=True)
    (pc.home / "keychain-locked").touch()
    done = pc.go("on", f"{KEY}\nmail-key\n")
    assert done.returncode == 1 and "could not be saved" in done.stderr and not pc.timer()


def test_a_keychain_that_waits_for_an_answer_nobody_gives_does_not_hang_the_check(tmp_path: Path) -> None:
    pc = Computer(tmp_path, mac=True)
    pc.go("on", f"{KEY}\nmail-key\n")
    (pc.home / "keychain-asks").touch()
    start = time.monotonic()
    assert pc.go("run", GTM_KEYCHAIN_WAIT="0.3").returncode == 0 and time.monotonic() - start < 30
    assert pc.asked()[-1][0] == "--run" and not pc.asked()[-1][1]["HUBSPOT_TOKEN"]  # which then says it is missing


@pytest.mark.parametrize(("args", "why"), [
    (["on"], "use: regular_check.sh"), (["on", "../x", "hubspot", "o", "d"], "bad business"),
    (["on", "acme", "zoho", "o", "d"], "bad business"), (["delete", "acme", "csv", "o", "d"], "use on, off or run")])  # fmt: skip
def test_a_wrong_command_is_refused(pc: Computer, args: list[str], why: str) -> None:
    done = subprocess.run(["bash", str(SCRIPT), *args], env=pc.env, capture_output=True, text=True, timeout=30)
    assert done.returncode == 1 and why in done.stderr and pc.asked() == []


# --- with the real check ----------------------------------------------------------------------------------------------


def test_with_files_the_real_check_runs_from_cron_and_turns_itself_off(tmp_path: Path) -> None:
    pc = Computer(tmp_path, mac=False)
    pc.python = Path(sys.executable)
    base = ["--tenant", "acme", "--crm", "csv", "--out", str(pc.out), "--db", str(pc.db)]
    env = {**pc.env, "PYTHONPATH": str(ROOT / "src")}

    def check(*do: str) -> str:
        done = subprocess.run([sys.executable, "-m", "gtm_stack.cli.regular_check", *base, *do], env=env, text=True,
                              capture_output=True, timeout=60)  # fmt: skip
        assert done.returncode == 0, done.stderr
        return done.stdout

    check("--every", "month")
    (pc.out / "regular-files/acme/companies.csv").write_text(
        "Company Name,Website\n" + "".join(f"Firm{n % 9},firm{n % 9}.example\n" for n in range(10)))
    done = pc.go("on", crm="csv")
    assert done.returncode == 0, done.stderr
    name = NAME.replace("hubspot", "csv")
    (line,) = pc.cron().splitlines()
    command = line.removeprefix("7 * * * * ").replace("\\%", "%")
    clean = {"HOME": str(pc.home), "PATH": f"{pc.bin}:/usr/bin:/bin"}
    subprocess.run(["/bin/sh", "-c", command], env=clean, timeout=60, check=True)
    log = pc.out / "regular-check/log.txt"
    assert "1 possible merge " in log.read_text() and "Traceback" not in log.read_text(), log.read_text()
    assert "Last check:" in check("--status") and (pc.out / "cleanup/acme/csv/merges.csv").is_file()
    check("--off")
    subprocess.run(["/bin/sh", "-c", command], env=clean, timeout=60, check=True)
    assert name not in pc.cron()


def test_a_check_killed_half_way_is_made_at_the_next_hour(tmp_path: Path) -> None:
    out = tmp_path / "out"
    base = [sys.executable, "-m", "gtm_stack.cli.regular_check", "--tenant", "acme", "--crm", "csv", "--out", str(out),
            "--db", str(out / "warehouse.db")]  # fmt: skip
    env = os.environ | {"PYTHONPATH": str(ROOT / "src")}

    def check(do: str) -> int:
        return subprocess.run([*base, do], env=env, capture_output=True, timeout=60).returncode

    subprocess.run([*base, "--every", "month"], env=env, check=True, capture_output=True, timeout=60)
    (out / "regular-files/acme/companies.csv").write_text(
        "Company Name,Website\n" + "".join(f"Firm{n},firm{n}.example\n" for n in range(5000)))
    lock = out / "regular-check/acme/csv/run.lock"
    for wait in (0.0, 0.3):
        run = subprocess.Popen([*base, "--run"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while not (lock.exists() and lock.stat().st_size):
            time.sleep(0.01)
        time.sleep(wait)
        run.send_signal(signal.SIGKILL)
        run.wait(timeout=10)
        assert check("--due") == 0  # still owed, and no lock is left behind
        lock.write_text("")
    assert check("--run") == 0 and check("--due") == 2


def test_the_script_is_plain_bash_that_a_mac_has() -> None:
    text = SCRIPT.read_text()
    assert os.access(SCRIPT, os.X_OK) and shutil.which("bash")
    for new in ("declare -A", "mapfile", "readarray", "${n^^", "${n,,", "|&", "wait -n"):  # bash 4 and later
        assert new not in text
