"""What the regular check (`cli/regular_check.py`) keeps in `out/regular-check/<business>/<crm>/`, and its clearing up.

Apart from the check itself because `make data` erases and offboards where only the parts that read a CRM are installed.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from gtm_stack.crm import sync
from gtm_stack.data import briefs
from gtm_stack.data.sample_data import email_hash

SCHEDULE, STATE, LOCK = "schedule.json", "state.json", "run.lock"
FILES = "regular-files"  # out/regular-files/<business>: where someone with no CRM puts a new export


class Failed(RuntimeError):
    """This check couldn't be made. The message is safe to show, and names no customer."""


def home(out: Path, tenant: str, crm: str) -> Path:
    return out / "regular-check" / tenant / crm


def _read(path: Path, needs: Sequence[str]) -> dict[str, Any] | None:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        found = None
    if not isinstance(found, dict) or not set(needs) <= set(found):
        raise Failed(f"{path.name} of the regular check is damaged. Set the check up again")
    return found


def schedule(folder: Path) -> dict[str, Any] | None:
    s = _read(folder / SCHEDULE, ("every", "day", "hour", "emails", "from", "set_at"))
    if s is not None and not (valid(s["every"], s["day"], s["hour"]) and isinstance(s["emails"], list)):
        raise Failed(f"{SCHEDULE} of the regular check is damaged. Set the check up again")
    return s


def valid(every: object, day: object, hour: object) -> bool:
    days = {"month": range(1, 29), "week": range(7)}.get(str(every), range(0))
    return type(day) is int and day in days and type(hour) is int and hour in range(24)


def state(folder: Path) -> dict[str, Any]:
    """What happened so far. A damaged one starts empty: the next check is then made early, never skipped."""
    try:
        return _read(folder / STATE, ()) or {}
    except Failed:
        return {}


def turn_off(out: Path, tenant: str, crm: str) -> None:
    """The timer finds no schedule at its next hour, and then removes itself and the keys."""
    folder = home(out, tenant, crm)
    (folder / SCHEDULE).unlink(missing_ok=True)
    if folder.is_dir():
        briefs.write(folder / STATE, {k: v for k, v in state(folder).items() if k not in ("seen_at", "mail")})


def forget(out: Path, tenant: str, digest: str) -> int:
    """After a person is erased: no summary goes to them any more. Returns how many checks had their address. A schedule
    that can't be read may hold it too, so it goes, and the check has to be set up again."""
    found = 0
    for folder in sorted((out / "regular-check" / tenant).glob("*/")):
        try:
            s = schedule(folder)
        except Failed:
            (folder / SCHEDULE).unlink()
            found, s = found + 1, None
        left = [e for e in s["emails"] if email_hash(str(e)) != digest] if s else []
        if s and left != s["emails"]:
            briefs.write(folder / SCHEDULE, s | {"emails": left})
            found += 1
        if "mail" in (st := state(folder)):
            st["mail"]["to"] = [e for e in st["mail"]["to"] if e in left]
            briefs.write(folder / STATE, st)
    return found


def running(out: Path, tenant: str) -> bool:
    """Whether a check is at work on this business's lists, so no one answers a question that is about to change."""
    for path in (out / "regular-check" / tenant).glob(f"*/{LOCK}"):
        try:
            with sync.lock(path):
                pass
        except sync.Busy:
            return True
    return False
