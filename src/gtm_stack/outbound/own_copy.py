"""The business's own three emails, for a list of leads it chose itself (`make outbound-run CRM=csv ARGS="--copy ..."`).

    [[email]]
    day = 0
    subject = "A question for {account}"
    body = \"\"\"
    Hi, I run a repair shop near {account}. As {role}, do you handle the vans yourself?
    \"\"\"

Three `[[email]]` tables, `day` 0 first. `{account}` is the company's name and `{role}` the person's job title (or "a
leader there"). The same checks as GTM Stack's own copy apply, on a sample company here and on every lead later.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gtm_stack import evals as ev
from gtm_stack import outbound

SAMPLE = "Birch Labs"
FIXES = {
    "copy_shape": "it needs 3 emails, days rising from 0, subjects up to 70 characters and bodies up to 700",
    "copy_filled": "only {account} and {role} can be filled in",
    "copy_personal": "the first email must name the company with {account}",
    "copy_safe": "it can't hold links, email addresses or tabs",
}


class BadCopy(ValueError):
    """The file can't be used; the message says what to change."""


def load(path: Path) -> Callable[[str, str | None], tuple[dict[str, Any], ...]]:
    """A function that writes the three emails for one company name and job title."""
    try:
        steps = tomllib.loads(path.read_text(encoding="utf-8-sig"))["email"]
        emails = [(s["day"], s["subject"].strip(), s["body"].strip()) for s in steps]
    except OSError:
        raise BadCopy(f"{path.name} can't be read (is the path right?)") from None
    except tomllib.TOMLDecodeError as err:
        raise BadCopy(f"{path.name} is not valid TOML: {err}") from None
    except (KeyError, TypeError, AttributeError, UnicodeDecodeError):
        raise BadCopy(f"{path.name} needs three [[email]] tables, each with day, subject and body") from None

    def write(account: str, role: str | None) -> tuple[dict[str, Any], ...]:
        return outbound.fill(emails, account, role)

    case = ev.Case("sample", {"account": SAMPLE}, {})
    for c in ev.deterministic({"steps": list(write(SAMPLE, None))}, case, outbound.COPY_CHECKS):
        if not c.passed:
            raise BadCopy(f"{path.name}: {FIXES[c.name]}")
    return write
