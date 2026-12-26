"""The repo is proprietary: LICENSE reserves all rights, pyproject says so, and no tracked file grants an
open-source license."""

import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LICENSE = (ROOT / "LICENSE").read_text(encoding="utf-8")
# Phrases that only appear when a file grants an open-source or public license.
GRANTS = re.compile(
    r"permission is hereby granted|SPDX-License-Identifier|licensed under the|\bMIT License\b|Apache License|"
    r"GNU (?:Lesser |Affero )?General Public License|Mozilla Public License|BSD \d-Clause|Creative Commons|"
    r"\bUnlicense\b|released into the public domain",
    re.I,
)


def test_license_reserves_all_rights() -> None:
    assert re.match(r"Copyright \(c\) 2026 \S.* All rights reserved\.\n", LICENSE)
    assert "No license is granted." in LICENSE and "prior written permission" in LICENSE
    assert not GRANTS.search(LICENSE)


def test_pyproject_marks_the_project_proprietary() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["license"] == "LicenseRef-Proprietary" and project["license-files"] == ["LICENSE"]
    # A license classifier next to an SPDX `license` makes current setuptools refuse to install (PEP 639).
    assert not any(c.startswith("License ::") for c in project["classifiers"])
    assert "Private :: Do Not Upload" in project["classifiers"]  # PyPI refuses an accidental upload

# This file names them to catch them. The other is the notice humanizer's authors ask to keep beside their skill: it covers
# that copy only, and `test_humanizer.py` pins its words.
KNOWN = {"tests/repo/test_license.py", ".claude/skills/humanizer/LICENSE"}


def test_no_tracked_file_grants_an_open_source_license() -> None:
    files = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, check=True,
                           text=True).stdout.split("\0")  # fmt: skip
    hits = [f for f in files if f and f not in KNOWN and (ROOT / f).is_file()
            and GRANTS.search((ROOT / f).read_text(encoding="utf-8", errors="ignore"))]  # fmt: skip
    assert hits == []


def test_the_grant_check_catches_an_open_source_license() -> None:
    for text in ("MIT License\n\nPermission is hereby granted, free of charge", "# SPDX-License-Identifier: MIT",
                 "Licensed under the Apache License, Version 2.0"):  # fmt: skip
        assert GRANTS.search(text)
    assert not GRANTS.search("Copyright (c) 2026 Someone. All rights reserved.")
