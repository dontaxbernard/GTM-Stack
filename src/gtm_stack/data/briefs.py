"""What an output folder remembers about itself: the one business it belongs to, and the people erased from it.
Call under the folder's lock (`exports.lock`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from gtm_stack.data.lifecycle import LifecycleError


def write(path: Path, value: Any) -> None:
    """Replace a JSON file whole: a crash part-way leaves the old one."""
    temp = path.with_suffix(".partial")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def bind(root: Path, tenant: str, *, adopt: bool = False) -> None:
    owner = root / "brief-owner.json"
    if owner.exists():
        if json.loads(owner.read_text()) != tenant:
            raise LifecycleError("output root belongs to another business")
    else:
        if not adopt and any((root / "inbound").rglob("packets.json*")):
            raise LifecycleError("check that every export here is this business's, then run "
                                 "`make data ARGS=\"bind --tenant <business>\"`")
        write(owner, tenant)


def ready(root: Path) -> None:
    if (root / "erasing.json").exists():
        raise LifecycleError("unfinished erasure: repeat data erase before resuming")


def erased(root: Path) -> set[str]:
    path = root / "erased.json"
    return set(json.loads(path.read_text())) if path.exists() else set()


def exclude(root: Path, digest: str) -> None:
    """Remember an erased person's hash, so no import, sync, sign-up or restore brings them back."""
    write(root / "erased.json", sorted(erased(root) | {digest}))
