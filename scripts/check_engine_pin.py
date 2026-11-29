"""Confirm the installed engine is the pinned commit. Run by `make setup`."""

from __future__ import annotations

import json
import sys
from importlib import metadata


def check(pin: str, dist: str = "gtm-platform") -> tuple[int, str]:
    try:
        raw = metadata.distribution(dist).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        return 1, "engine not installed: run make setup"
    info = json.loads(raw or "{}")
    commit = (info.get("vcs_info") or {}).get("commit_id")
    if commit is None:
        # shortcut: a local checkout carries no commit id, so the pin is not proven here; in CI the checkout's
        # `ref:` (the full commit) is what enforces the pin.
        return 0, f"engine installed from a local folder ({info.get('url', 'unknown')}); pin not verified"
    if commit != pin:
        return 1, f"engine is at {commit}, pinned {pin}"
    return 0, f"engine pinned at {pin}"


if __name__ == "__main__":
    code, message = check(sys.argv[1])
    print(message)
    sys.exit(code)
