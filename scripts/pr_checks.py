"""Pull request checks that need GitHub's data (CLAUDE.md, criteria 1, 4, 7 and 8). Reads only.

  body     the PR body: attribution lines, sections in order, no banned text, no vendor name; a change to the
           pragma baseline needs the pragma-change label and a "Pragma change:" line
  ruleset  main's branch rules require the checks the standards depend on
  waiver   prints GTM_VENDOR_GATE_WAIVED=fork for a fork PR labelled fixes-vendor-digest by a writer, else nothing

The body is read from the event file GitHub writes, never pasted into a shell.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import gh_api
import standards

from gtm_stack.core import vendor_gate

ATTRIBUTION = ("<!-- claude-projects-attribution:", "_Requested by **")
# Each one is defined in CLAUDE.md, criterion 8.
BANNED = (
    (re.compile(r"\bJD\b|job description", re.I), "job-description wording"),
    (re.compile(r"\bcouncil\b", re.I), "review-council narration"),
    (re.compile(r"\bEGM\b|elephant[- ]goldfish", re.I), "design-review persona narration"),
    (re.compile(r"\bponytail\b", re.I), "code-simplicity review narration"),
    (re.compile(r"why this and not", re.I), "a 'why this and not X' section"),
)
BOTS = frozenset({"dependabot[bot]"})
REQUIRED_CHECKS = ("test (py3.11)", "test (py3.12)", "test (py3.13)", "secret scan (gitleaks, full history)",
                   "standards canary", "pr body and labels", "audit freshness", "branch rules")  # fmt: skip
BASELINE = "tests/standards/pragma_baseline.json"


def check_body(pr: Mapping[str, Any], banned: Mapping[str, int], baseline_changed: bool,
               pragma_label: bool) -> list[str]:  # fmt: skip
    body = str(pr.get("body") or "")
    out = [f"the PR body names a vendor ({h})" for h in vendor_gate.hits(body, banned)]
    if pr.get("user", {}).get("login") in BOTS:
        return out
    lines = body.splitlines()
    if len(lines) < 2 or not all(line.startswith(p) for line, p in zip(lines, ATTRIBUTION, strict=False)):
        out.append("the PR body must start with the two attribution lines")
    if not standards.headings_in_order(body):
        out.append("the PR body needs the sections " + ", ".join(standards.PR_HEADINGS) + ", in that order")
    out += [f"the PR body has {why}" for pattern, why in BANNED if pattern.search(body)]
    if baseline_changed and not (pragma_label and re.search(r"^Pragma change: \S", body, re.M)):
        out.append("the pragma baseline changed: add the pragma-change label and a 'Pragma change: <reason>' line")
    return out


def check_ruleset(rules: Sequence[Mapping[str, Any]]) -> list[str]:
    have = {c.get("context") for r in rules if r.get("type") == "required_status_checks"
            for c in (r.get("parameters") or {}).get("required_status_checks", [])}  # fmt: skip
    return [f"main's ruleset must require the check '{c}'" for c in REQUIRED_CHECKS if c not in have]


def _stderr(message: str) -> None:
    print(message, file=sys.stderr)


def main(argv: list[str], env: Mapping[str, str] | None = None, run: gh_api.Runner = gh_api.run_gh,
         sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] = print,
         report: Callable[[str], None] | None = None) -> int:  # fmt: skip
    """`say` gets the result; in waiver mode it is appended to $GITHUB_ENV, so the log lines go to `report`."""
    env = os.environ if env is None else env
    repo, mode = env["REPO"], (argv or [""])[0]
    log = report or (say if mode != "waiver" else _stderr)
    try:
        if mode == "ruleset":
            problems = check_ruleset(gh_api.get(f"repos/{repo}/rules/branches/main", run, sleep))
        else:
            event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
            pr = event["pull_request"]
            labels = [lbl["name"] for lbl in pr.get("labels", [])]
            if mode == "waiver":
                fork = pr["head"]["repo"]["full_name"] != pr["base"]["repo"]["full_name"]
                if fork and gh_api.label_trusted(repo, pr["number"], "fixes-vendor-digest", labels, run, sleep):
                    say("GTM_VENDOR_GATE_WAIVED=fork")
                return 0
            if mode != "body":
                say(f"usage: pr_checks.py body|ruleset|waiver (got {mode!r})")
                return 2
            label = gh_api.label_trusted(repo, pr["number"], "pragma-change", labels, run, sleep)
            changed = env.get("BASELINE_CHANGED") == "true"
            problems = check_body(pr, vendor_gate.load_banned(env), changed, label)
    except gh_api.ApiError as err:
        problems = [f"{err}; re-run this check"]
    for p in problems:
        log(f"::error title={mode}::{p}")
    log(f"{mode}: " + ("pass" if not problems else f"FAIL ({len(problems)})"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
