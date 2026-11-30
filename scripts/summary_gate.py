"""Name-check the audit scorecard before it goes on a GitHub Actions run summary page.

Anyone with read access to the repo can open that page, so it may hold only the scorecard's own fixed words,
numbers and column names: never a company, person, email or domain from the data. The gate is fail-closed: one
word off the allow-list, one character outside printable ASCII (so a name in another script, or a full-width
"@", cannot slip past the word check), or anything shaped like an email, domain or URL, and the whole card is
withheld.

Usage: python scripts/summary_gate.py out/scorecard.md >> "$GITHUB_STEP_SUMMARY"
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path

# Every word the scorecard's templates can print (quality.checks, dedupe, the demo's audit step and crm_import), and
# the column names its checks use. A new template word must be added here, in a reviewed PR.
WORDS = """
    a account accounts all and any applied approved are at audit check checks clean columns completeness count data
    days detail duplicate duplicates empty every exactly expected extra fail failed fails feed fields found freshness
    have id if in is live may merges missing month newest no null observed of old older owner pass passes planted
    point problems projected quality rate readable referential result revenue row rows safe schema seed seen stopped
    than the threshold timestamps to unreadable valid
    contacts crm import loaded meet object opportunities returned skipped target
"""
ALLOWED = frozenset(WORDS.split())
WORD = re.compile(r"[A-Za-z]+")
OFF_RANGE = re.compile(r"[^\t\n\r\x20-\x7e]")  # the word check sees only A-Z, so every other letter is refused here
SHAPED = re.compile(r"@|://|[A-Za-z][\w-]*\.[A-Za-z]")  # an email, a URL, or a domain such as acme.test
WITHHELD = ("Scorecard withheld: it held text that is not on the allow-list in scripts/summary_gate.py, so it may "
            "name something from the data. Read out/scorecard.md where only the team can see it.\n")  # fmt: skip


def problems(text: str) -> list[str]:
    """What keeps this card off the summary page. Counts only: the offending text itself is never repeated."""
    unknown = {w for w in WORD.findall(text) if w.lower() not in ALLOWED}
    found = [f"{len(unknown)} words not on the allow-list"] if unknown else []
    if odd := OFF_RANGE.findall(text):
        found.append(f"{len(odd)} characters outside printable ASCII")
    return found + ([f"{len(SHAPED.findall(text))} email, domain or URL shapes"] if SHAPED.search(text) else [])


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        text = Path(args[0]).read_text(encoding="utf-8")
    except (IndexError, OSError):
        sys.stdout.write("No scorecard: the audit stopped before writing it.\n")
        return 1
    found = problems(text)
    sys.stdout.write(WITHHELD + "".join(f"- {p}\n" for p in found) if found else text)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
