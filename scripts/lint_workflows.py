"""Lint the GitHub Actions workflows: each one parses, declares its own token permissions, and no scheduled
workflow can send email.

A scheduled run has no person watching it, and GTM Stack sends email only after a person's yes, so a workflow with
a `schedule` trigger may not mention a way to send: SMTP, sendmail, a send-email call, an email provider's API, the
`email-test` draft, or `make integrations` (the command that reaches email providers). Reading bounce lists
(`email-sync`) belongs on the business's own scheduler, not in GitHub. Usage: python scripts/lint_workflows.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
SEND = re.compile(
    r"\b(smtp\w*|sendmail|send_email|mail\.send|sendgrid|mailgun|email-test|make\s+integrations|"
    r"gmail\.googleapis\.com|graph\.microsoft\.com|gtm_stack\.cli\.connect|gtm_stack\.email_sending)\b",
    re.IGNORECASE,
)


def _triggers(doc: Mapping[Any, Any]) -> Any:
    return doc.get("on", doc.get(True))  # YAML 1.1 reads a bare `on:` key as true


def _scheduled(doc: Mapping[Any, Any]) -> bool:
    on = _triggers(doc)
    return isinstance(on, Mapping) and "schedule" in on


def _strings(node: Any) -> list[str]:
    if isinstance(node, str):
        return [node]
    if isinstance(node, Mapping):
        return [s for k, v in node.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(node, list):
        return [s for v in node for s in _strings(v)]
    return []


def problems(root: Path = ROOT) -> list[str]:
    out = []
    files = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    if not files:
        return ["no workflows found under .github/workflows"]
    for path in files:
        name = path.relative_to(root).as_posix()
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as err:
            out.append(f"{name}: not valid YAML ({str(err).splitlines()[0]})")
            continue
        if not isinstance(doc, Mapping) or not isinstance(doc.get("jobs"), Mapping) or not _triggers(doc):
            out.append(f"{name}: needs `on` and `jobs`")
            continue
        if "permissions" not in doc:
            out.append(f"{name}: no top-level permissions (the token would get the repository default)")
        if _scheduled(doc):
            for job, body in doc["jobs"].items():
                hits = sorted({m.group(0).lower() for s in _strings(body) for m in SEND.finditer(s)})
                if hits:
                    out.append(f"{name}: scheduled job {job!r} contains an email-send primitive ({', '.join(hits)})")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    root = Path(argv[0]) if argv else ROOT
    found = problems(root)
    for line in found:
        print(line)
    print(f"workflow lint: {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
