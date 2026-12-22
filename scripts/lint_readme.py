"""Lint README.md so it keeps telling the truth about what GTM Stack does, and every doc's commands so they paste.

    sections     the README keeps its operating sections (REQUIRED below), each once
    sends        Results states how many outbound emails were really sent: "Outbound email | N sent", 0 until
                 live sending runs, never left out
    links        every relative link points to a file in the repo
    commands     every `make <target>` it tells a reader to run is a target in the Makefile
    paste        no command block in the customer docs (DOCS below) has a # note: a Mac's terminal (zsh) doesn't treat
                 a pasted # as a comment, so the line fails. Notes go in the text around the block

Usage: python scripts/lint_readme.py
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = ("The problems it solves", "How it works", "What runs, and when", "Protecting the sending domain",
            "Results", "Known limitations", "Install and run", "License")  # fmt: skip
HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
SENDS = re.compile(r"^\|\s*Outbound email\s*\|\s*(\d[\d,]*)\s+sent\b", re.MULTILINE)
LINK = re.compile(r"\]\(([^)\s]+)\)")
MAKE = re.compile(r"\bmake\s+([a-z][a-z0-9-]*)")
TARGET = re.compile(r"^([a-z][a-z0-9-]*)\s*:(?!=)", re.MULTILINE)
DOCS = ("README.md", "docs/*.md", "src/gtm_stack/**/README.md")
FENCE = re.compile(r"^[ \t>]*(`{3,}|~{3,})[ \t]*(\w*)[^\n`]*\n(.*?)^[ \t>]*\1[ \t]*$", re.MULTILINE | re.DOTALL)
SHELL = ("", "sh", "bash", "zsh", "shell", "console")  # a fence with no language is a command block here
QUOTED = re.compile(r"""'[^']*'|"[^"]*\"""")
NOTE = re.compile(r"(?:^|\s)#")


def _section(text: str, title: str) -> str:
    parts = re.split(r"^##\s+", text, flags=re.MULTILINE)
    return next((p for p in parts if p.split("\n", 1)[0].strip() == title), "")


def problems(root: Path = ROOT) -> list[str]:
    readme, makefile = root / "README.md", root / "Makefile"
    if not readme.is_file():
        return ["README.md is missing"]
    text = readme.read_text(encoding="utf-8")
    out = []
    headings = HEADING.findall(text)
    for title in REQUIRED:
        n = headings.count(title)
        if n != 1:
            out.append(f"section '{title}' appears {n} times, needs exactly 1")
    if not SENDS.search(_section(text, "Results")):
        out.append("Results must state real sends as '| Outbound email | N sent' (0 until live sending runs)")
    for target in sorted(set(LINK.findall(text))):
        if re.match(r"[a-z][a-z0-9+.-]*:|#", target):
            continue  # a web link or an anchor in this file
        path = target.split("#", 1)[0]
        if not (root / path).exists():
            out.append(f"link to {path} points to no file")
    targets = set(TARGET.findall(makefile.read_text(encoding="utf-8"))) if makefile.is_file() else set()
    for name in sorted(set(MAKE.findall(text)) - targets):
        out.append(f"`make {name}` is not a Makefile target")
    return out + paste_problems(root)


def paste_problems(root: Path) -> list[str]:
    out = []
    for path in sorted({p for pattern in DOCS for p in root.glob(pattern)}):
        text = path.read_text(encoding="utf-8")
        for block in FENCE.finditer(text):
            if block[2].lower() not in SHELL:
                continue
            first = text.count("\n", 0, block.start(3)) + 1
            out += [f"{path.relative_to(root)}:{n}: a # note in a command block fails when pasted into a Mac terminal"
                    for n, line in enumerate(block[3].splitlines(), first)
                    if NOTE.search(QUOTED.sub("", line))]  # fmt: skip
    return out


def main(argv: Sequence[str] | None = None) -> int:
    root = Path(argv[0]) if argv else ROOT
    found = problems(root)
    for line in found:
        print(line)
    print(f"README lint: {len(found)} problem(s)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
