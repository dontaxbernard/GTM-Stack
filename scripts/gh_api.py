"""GitHub reads for the standards checks in CI, through the runner's `gh` with the run's own token. Reads only.

Label trust: a label lets a check through only when the person who added it can write to the repository. GitHub
lets only people with triage access or more add labels; this also checks the actor, so a label from a bot or a
triage-only account does not count (CLAUDE.md, criterion 6 and 7).
"""

from __future__ import annotations

import json
import subprocess  # nosec B404 (runs gh with fixed arguments)
import time
from collections.abc import Callable
from typing import Any

WRITERS = frozenset({"admin", "maintain", "write"})
MAX_PAGES = 10  # label events read per pull request (1,000); past that the label is not trusted
Runner = Callable[[list[str]], str]


class ApiError(RuntimeError):
    """A GitHub read failed twice: the caller fails closed."""


def run_gh(args: list[str]) -> str:
    out = subprocess.run(["gh", "api", *args], capture_output=True, text=True, check=False)  # nosec B603 B607
    if out.returncode != 0:
        raise ApiError(f"gh api {args[0]}: exit {out.returncode}")
    return out.stdout


def get(path: str, run: Runner = run_gh, sleep: Callable[[float], None] = time.sleep) -> Any:
    """One GET, retried once after 5 seconds. A second failure raises ApiError: no cached answer stands in."""
    try:
        return json.loads(run([path]))
    except (ApiError, ValueError):
        sleep(5)
    try:
        return json.loads(run([path]))
    except (ApiError, ValueError) as err:
        raise ApiError(f"GitHub read failed twice: {path.split('?')[0]}") from err


def label_trusted(repo: str, number: int, label: str, labels: list[str], run: Runner = run_gh,
                  sleep: Callable[[float], None] = time.sleep) -> bool:  # fmt: skip
    """True when `label` is on the pull request now and its most recent adder has write access."""
    if label not in labels:
        return False
    events: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):  # oldest first, so the latest label event is on the last page
        found = get(f"repos/{repo}/issues/{number}/events?per_page=100&page={page}", run, sleep)
        events += found
        if len(found) < 100:
            break
    else:
        return False  # more events than we read: fail closed
    adders = [e.get("actor", {}).get("login") for e in events
              if e.get("event") == "labeled" and e.get("label", {}).get("name") == label]  # fmt: skip
    if not adders or not adders[-1]:
        return False
    perm = get(f"repos/{repo}/collaborators/{adders[-1]}/permission", run, sleep)
    return perm.get("permission") in WRITERS
