"""The page a manager opens to approve or skip each merge (`review.py`): one file that works with no internet.

It is the only page of ours with a script, because it has to work as a file on a computer without GTM Stack. The
browser runs exactly that script and nothing else (its hash is in the page's own rules), and the page can't load or
send anything. What a CRM holds is only ever shown as text.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

SELF, NONE = "'self'", "'none'"
ASSETS = Path(__file__).resolve().parent / "assets"
# One highlight for all the records that are duplicates of each other, so that a group stands out. None is the yellow,
# green or red that means check first, approved or skipped. They come back every 6 groups, so a group has a number too.
COLORS = ("#b9ceff", "#ffc791", "#d9c6ff", "#a6e6e2", "#ffbfe2", "#dfe98c")
HIGHLIGHT = "".join(f".g{i}{{--same:{color}}}" for i, color in enumerate(COLORS)) + ".same{background:var(--same)}\n"
STYLE, SCRIPT, BODY = ((ASSETS / f"review.{kind}").read_text(encoding="ascii") for kind in ("css", "js", "html"))
STYLE += HIGHLIGHT


def colors(groups: Iterable[int]) -> dict[int, int]:
    """The highlight of each group of duplicates, for the groups in the order they are shown: its own by its number, or
    the next one when the group shown just before it has that. The page's script picks them the same way."""
    out: dict[int, int] = {}
    last = -1
    for g in groups:
        if g not in out:
            out[g] = (g - 1 + (last == (g - 1) % len(COLORS))) % len(COLORS)
        last = out[g]
    return out


def data(shown: Mapping[str, Any]) -> str:
    """Everything the page shows, as the text whose hash the answer names. ASCII, and nothing in it ends a script."""
    return json.dumps(shown, separators=(",", ":")).replace("<", "\\u003c")


def _hash(text: str) -> str:
    return f"'sha256-{base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()}'"


def rules(*, here: bool) -> str:
    """What the browser lets the page do: this style, this script and, on GTM Stack's own page, one answer to it."""
    return (f"default-src 'none'; style-src {_hash(STYLE)}; script-src {_hash(SCRIPT)}; base-uri 'none'; "
            f"form-action {SELF if here else NONE}")  # fmt: skip


def document(shown: str, *, here: str = "") -> str:
    """The whole page. `here`: where to post the answer, when it is opened from GTM Stack itself."""
    form = f'<form id="here" method="post" action="{here}"><input type="hidden" name="answer"></form>' if here else ""
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
            f'content="{rules(here=bool(here))}"><meta name="viewport" content="width=device-width">'
            f"<title>Approve merges</title><style>{STYLE}</style></head><body>{BODY}{form}"
            f'<script type="application/json" id="data">{shown}</script><script>{SCRIPT}</script></body></html>')


def shown_in(page: str) -> str:
    """The data of a page made here."""
    return page.split('id="data">', 1)[1].split("</script>", 1)[0]
