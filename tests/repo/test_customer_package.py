"""The customer package: one file to open, on a computer with no git, make or GitHub (packaging/).

Each test runs the real installer as a double-click does, in a home folder of its own. Nothing is downloaded: the
package under test holds this repository's own code and a stand-in for the engine. `uname`, `fdesetup` and `open` are
stand-ins too where a test needs a Mac.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = "Install GTM Stack.command"
INTERNAL = ("docs/triggers.md", "src/gtm_stack/cli/triggers.py")  # our own tool, not part of what customers buy
MODULES = ("brain/index", "core/schema", "core/util", "experiments/prereg", "experiments/stats", "safety/validation")


@dataclass
class Computer:
    home: Path
    box: Path
    bin: Path

    @property
    def app(self) -> Path:
        return self.home / "gtm/gtm-stack"

    @property
    def data(self) -> Path:
        return self.home / "gtm/gtm-stack-data"

    @property
    def opener(self) -> Path:
        return self.home / "Desktop/GTM Stack.command"

    def command(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)

    def package(self, version: str) -> None:
        (self.box / "files/version").write_text(version + "\n")
        self.seal()

    def seal(self) -> None:
        files = self.box / "files"
        rows = [f"{hashlib.sha256((files / n).read_bytes()).hexdigest()}  {n}\n" for n in ("stack.tar.gz", "version")]
        (files / "SHA256SUMS").write_text("".join(rows))

    def install(self, typed: str = "Alder Labs, Inc.\n") -> subprocess.CompletedProcess[str]:
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "LANG": "C.UTF-8"}
        return subprocess.run(["bash", str(self.box / INSTALLER)], input=typed, env=env, capture_output=True,
                              text=True, timeout=120)  # fmt: skip

    def left_over(self) -> list[Path]:
        return list((self.home / "gtm").glob(".gtm-stack.*"))


def stack_archive(folder: Path, version: str) -> Path:
    """What packaging/build.sh puts in stack.tar.gz, with an engine that is only names."""
    tree = folder / f"tree-{version}"
    shutil.copytree(ROOT / "src", tree / "src", ignore=shutil.ignore_patterns("__pycache__"))
    (tree / "engine").mkdir()
    (tree / "engine/requirements.txt").write_text("# nothing to download\n")
    (tree / "version").write_text(version + "\n")
    info = "gtm_platform-0.0.0.dist-info"
    with zipfile.ZipFile(tree / "engine/gtm_platform-0.0.0-py3-none-any.whl", "w") as wheel:
        names = [f"gtm/{m}.py" for m in MODULES]
        names += [f"{p}/__init__.py" for p in sorted({str(Path(n).parent) for n in names} | {"gtm"})]
        for name in names:
            wheel.writestr(name, "")
        names.append("email_validator.py")  # the engine brings it, and this repository's code reads it at the start
        wheel.writestr(names[-1], "class EmailNotValidError(ValueError): ...\ndef validate_email(*a, **k): ...\n")
        wheel.writestr(f"{info}/METADATA", "Metadata-Version: 2.1\nName: gtm-platform\nVersion: 0.0.0\n")
        wheel.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        rows = [*names, f"{info}/METADATA", f"{info}/WHEEL", f"{info}/RECORD"]
        wheel.writestr(f"{info}/RECORD", "".join(f"{n},,\n" for n in rows))
    with tarfile.open(folder / f"{version}.tar.gz", "w:gz") as tar:
        tar.add(tree, ".")
    return folder / f"{version}.tar.gz"


@pytest.fixture(scope="module")
def archives(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    folder = tmp_path_factory.mktemp("package")
    return {v: stack_archive(folder, v) for v in ("1", "2")}


@pytest.fixture
def pc(tmp_path: Path, archives: dict[str, Path]) -> Computer:
    # Spaces in every path, as in a real Downloads folder.
    pc = Computer(tmp_path / "Maya Torres", tmp_path / "GTM Stack setup", tmp_path / "bin")
    for folder in (pc.home / "Desktop", pc.box / "files", pc.bin):
        folder.mkdir(parents=True)
    shutil.copy(ROOT / "packaging/install.command", pc.box / INSTALLER)
    shutil.copy(archives["1"], pc.box / "files/stack.tar.gz")
    (pc.bin / "python3.13").symlink_to(Path(sys.executable).resolve())
    pc.package("1")
    return pc


def update(pc: Computer, archives: dict[str, Path]) -> None:
    shutil.copy(archives["2"], pc.box / "files/stack.tar.gz")
    pc.package("2")


def refused(done: subprocess.CompletedProcess[str], why: str) -> None:
    assert done.returncode == 1 and "Not installed yet." in done.stderr and why in done.stderr, done.stderr
    assert "Traceback" not in done.stderr and "line " not in done.stderr


def test_a_first_install_leaves_one_thing_to_double_click_that_opens_the_page(pc: Computer) -> None:
    done = pc.install()
    assert done.returncode == 0, done.stderr
    assert "GTM Stack is installed (version 1)" in done.stdout and str(pc.data) in done.stdout
    assert (pc.data / "business").read_text() == "alder-labs-inc\n"
    assert stat.S_IMODE(pc.data.stat().st_mode) == 0o700 and pc.left_over() == []
    env = {"HOME": str(pc.home), "PATH": "/usr/bin:/bin", "BROWSER": "true"}
    page = subprocess.Popen([str(pc.opener)], env=env, stdout=subprocess.PIPE, text=True)
    try:
        assert page.stdout and "GTM Stack is open in your browser" in page.stdout.readline()
        refused(pc.install(), "GTM Stack is open. Press Close on its page")  # never swapped out from under a cleanup
    finally:
        page.terminate()
        page.wait(timeout=10)
        assert page.stdout
        page.stdout.close()
    assert (pc.app / "out").resolve() == pc.data  # every other command keeps its records there too


def test_an_update_keeps_the_records_and_the_version_before_it_and_asks_nothing(
        pc: Computer, archives: dict[str, Path]) -> None:  # fmt: skip
    assert pc.install().returncode == 0
    (pc.data / "warehouse.db").write_text("records")
    update(pc, archives)
    for _ in range(2):  # the same package twice changes nothing more
        done = pc.install(typed="")
        assert done.returncode == 0 and "called?" not in done.stdout, done.stderr
        assert (pc.app / "version").read_text() == "2\n"
        assert (pc.home / "gtm/gtm-stack.previous/version").read_text() == "1\n"
        assert (pc.app / "out/warehouse.db").read_text() == "records"
    assert pc.left_over() == []


def test_an_install_cut_off_between_the_two_moves_is_finished_by_running_it_again(
        pc: Computer, archives: dict[str, Path]) -> None:  # fmt: skip
    assert pc.install().returncode == 0
    (pc.data / "warehouse.db").write_text("records")
    pc.app.rename(pc.home / "gtm/gtm-stack.previous")
    update(pc, archives)
    assert pc.install(typed="").returncode == 0
    assert (pc.app / "version").read_text() == "2\n" and (pc.app / "out/warehouse.db").read_text() == "records"
    assert (pc.home / "gtm/gtm-stack.previous/version").read_text() == "1\n"


@pytest.mark.parametrize("broken", ["requirements", "code"])
def test_a_copy_that_does_not_build_or_start_leaves_the_working_one_alone(pc: Computer, broken: str) -> None:
    assert pc.install().returncode == 0
    tree = pc.home / "tree"
    with tarfile.open(pc.box / "files/stack.tar.gz") as tar:
        tar.extractall(tree, filter="data")
    if broken == "requirements":
        (tree / "engine/requirements.txt").write_text("nothing-here==1\n")  # no hash: pip refuses it offline
    else:
        (tree / "src/gtm_stack/cli/page.py").write_text("raise RuntimeError\n")
    with tarfile.open(pc.box / "files/stack.tar.gz", "w:gz") as tar:
        tar.add(tree, ".")
    pc.package("2")
    refused(pc.install(typed=""), "Nothing you had was changed")
    assert (pc.app / "version").read_text() == "1\n" and pc.left_over() == []
    assert (pc.home / "gtm/gtm-stack-install.log").stat().st_size > 0


def test_a_damaged_or_incomplete_package_is_refused(pc: Computer) -> None:
    with (pc.box / "files/stack.tar.gz").open("ab") as f:
        f.write(b"x")
    refused(pc.install(), "The package was damaged")
    (pc.box / "files/stack.tar.gz").unlink()
    refused(pc.install(), "Part of the package is missing (stack.tar.gz)")
    assert not (pc.home / "gtm").exists()


@pytest.mark.parametrize("typed", ["", "\n", "???\n", "東京\n"])
def test_a_name_it_cannot_use_is_refused_and_asked_again(pc: Computer, typed: str) -> None:
    refused(pc.install(typed), "It needs your business's name")
    assert not pc.app.exists() and not (pc.data / "business").exists()
    assert pc.install("Alder\n").returncode == 0


def test_a_name_is_only_ever_a_name(pc: Computer) -> None:
    assert pc.install("$(touch pwned); rm -rf ../../ 'x' " + "y" * 80 + "\n").returncode == 0
    name = (pc.data / "business").read_text().strip()
    assert name.startswith("touch-pwned-rm-rf-x-yy") and len(name) == 40
    assert list(pc.home.rglob("pwned")) == []


def test_records_from_an_install_made_by_hand_and_a_developers_copy_are_left_alone(pc: Computer) -> None:
    (pc.app / "out").mkdir(parents=True)
    refused(pc.install(), "installed by hand and holds records")
    (pc.app / ".git").mkdir()
    refused(pc.install(), "developer's copy")
    assert (pc.app / "out").is_dir()


def test_a_file_of_the_same_name_on_the_desktop_is_never_replaced(pc: Computer) -> None:
    pc.opener.write_text("mine")
    done = pc.install()
    assert done.returncode == 0 and pc.opener.read_text() == "mine"
    assert (pc.home / "gtm/GTM Stack.command").exists() and f"in {pc.home / 'gtm'}." in done.stdout


def test_no_python_or_an_old_one_says_where_to_get_it(pc: Computer) -> None:
    (pc.bin / "python3.13").unlink()
    for name in ("python3.13", "python3.12", "python3.11", "python3.14", "python3.15", "python3"):
        pc.command(name, "exit 1")  # each is there, and too old
    refused(pc.install(), "Get the macOS installer for Python 3.13 from https://www.python.org/downloads/macos/")


def mac(pc: Computer, vault: str = "FileVault is On.") -> None:
    pc.command("uname", "echo Darwin")
    pc.command("fdesetup", f"echo '{vault}'")
    pc.command("open", f"echo \"$1\" > '{pc.home}/opened'")


def test_on_a_mac_the_disk_must_be_encrypted(pc: Computer) -> None:
    mac(pc, "FileVault is Off.")
    refused(pc.install(), "Turn on FileVault")
    pc.command("fdesetup", "exit 1")  # no answer counts as off
    refused(pc.install(), "Turn on FileVault")
    mac(pc)
    assert "FileVault" not in pc.install().stderr


def test_on_a_mac_with_no_python_the_download_page_opens(pc: Computer) -> None:
    mac(pc)
    (pc.bin / "python3.13").unlink()
    for name in ("python3.13", "python3.12", "python3.11", "python3.14", "python3.15", "python3"):
        pc.command(name, "exit 1")
    refused(pc.install(), "It needs Python 3.13")
    assert (pc.home / "opened").read_text() == "https://www.python.org/downloads/macos/\n"


def test_on_a_mac_a_python_that_cannot_check_certificates_is_named(pc: Computer) -> None:
    mac(pc)
    (pc.bin / "python3.13").unlink()
    real = Path(sys.executable).resolve()
    pc.command("python3.13", f"case \"$2\" in *cert_store_stats*) exit 1 ;; esac\nexec '{real}' \"$@\"")
    refused(pc.install(), "double-click Install Certificates")
    assert not pc.app.exists()


def test_another_system_is_refused(pc: Computer) -> None:
    pc.command("uname", "echo MINGW64_NT")
    refused(pc.install(), "runs on a Mac or Linux computer only")


# The builder


def git(folder: Path, *args: str) -> str:
    env = os.environ | {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@example.com"}  # fmt: skip
    return subprocess.run(["git", "-C", str(folder), "-c", "commit.gpgsign=false", *args], env=env, check=True,
                          capture_output=True, text=True).stdout.strip()  # fmt: skip


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    """A small copy of each repository, the engine pinned where the Makefile says."""
    engine, stack = tmp_path / "engine", tmp_path / "stack"
    for repo in (engine, stack):
        repo.mkdir()
        git(repo, "init", "-q")
    (engine / "requirements-runtime.txt").write_text("# none\n")
    git(engine, "add", ".")
    git(engine, "commit", "-qm", "engine")
    for name in ("LICENSE", "README.md", "SECURITY.md", "pyproject.toml", "requirements.txt"):
        shutil.copy(ROOT / name, stack / name)
    shutil.copytree(ROOT / "packaging", stack / "packaging")
    for name in ("docs/designs", "fixtures", "scripts", "src", "tests", "tools/buy-gate"):
        (stack / name).mkdir(parents=True)
        (stack / name / "a.txt").write_text("a")
    (stack / "docs/page.md").write_text("a")
    for name in INTERNAL:
        (stack / name).parent.mkdir(parents=True, exist_ok=True)
        (stack / name).write_text("ours")
    (stack / "Makefile").write_text(f"ENGINE_COMMIT := {git(engine, 'rev-parse', 'HEAD')}\n")
    git(stack, "add", ".")
    git(stack, "commit", "-qm", "stack")
    return stack, engine


def build(stack: Path, engine: str, tmp: Path) -> subprocess.CompletedProcess[str]:
    """`pip wheel` is a stand-in, since the real one downloads its build tools."""
    fake = tmp / "python"
    fake.write_text(f"#!/bin/bash\nif [[ \"$1 $2 $3\" == '-m pip wheel' ]]; then\n"
                    f"  while [[ $1 != --wheel-dir ]]; do shift; done; touch \"$2/gtm_platform-0-py3-none-any.whl\"\n"
                    f"else exec '{sys.executable}' \"$@\"; fi\n")  # fmt: skip
    fake.chmod(0o755)
    return subprocess.run(["bash", str(stack / "packaging/build.sh"), engine, str(tmp / "out")],
                          env=os.environ | {"PYTHON": str(fake)}, capture_output=True, text=True,
                          timeout=60)  # fmt: skip


def test_the_package_holds_what_a_customer_runs_and_no_more(repos: tuple[Path, Path], tmp_path: Path) -> None:
    stack, engine = repos
    done = build(stack, str(engine), tmp_path)
    assert done.returncode == 0, done.stderr
    zipped = Path(done.stdout.strip())
    digest = hashlib.sha256(zipped.read_bytes()).hexdigest()
    assert (zipped.parent / (zipped.name + ".sha256")).read_text().split() == [digest, zipped.name]
    assert git(stack, "rev-parse", "HEAD")[:7] in zipped.name
    with zipfile.ZipFile(zipped) as z:
        z.extractall(tmp_path / "unzipped")
        mode = z.getinfo(f"GTM Stack setup/{INSTALLER}").external_attr >> 16
        assert mode & 0o111 == 0o111  # a double-click needs it
    box = tmp_path / "unzipped/GTM Stack setup"
    assert {p.name for p in box.iterdir()} == {INSTALLER, "START HERE.txt", "files"}
    check = ["sha256sum", "-c", "SHA256SUMS"] if shutil.which("sha256sum") else ["shasum", "-a", "256", "-c", "SHA256SUMS"]
    assert subprocess.run(check, cwd=box / "files", capture_output=True, timeout=10).returncode == 0
    with tarfile.open(box / "files/stack.tar.gz") as tar:
        names = {n.removeprefix("./") for n in tar.getnames()}
    assert {"src/a.txt", "docs/page.md", "engine/requirements.txt", "engine/gtm_platform-0-py3-none-any.whl",
            "version"} <= names  # fmt: skip
    assert not [n for n in names if n.startswith(("tests", "tools", "docs/designs", "packaging", ".git", *INTERNAL))]
    assert all((ROOT / name).is_file() for name in INTERNAL)  # a renamed file would slip into the package


def test_a_package_is_never_built_from_uncommitted_work_or_another_engine(
        repos: tuple[Path, Path], tmp_path: Path) -> None:  # fmt: skip
    stack, engine = repos
    assert "name the engine checkout" in build(stack, "", tmp_path).stderr
    assert "doesn't have the pinned engine commit" in build(stack, str(stack), tmp_path).stderr
    (stack / "src/a.txt").write_text("changed")
    done = build(stack, str(engine), tmp_path)
    assert done.returncode == 1 and "changes that aren't committed" in done.stderr
    git(stack, "checkout", "-q", "src/a.txt")
    (stack / "Makefile").write_text("ENGINE_COMMIT := main\n")
    assert "the Makefile has no engine commit" in build(stack, str(engine), tmp_path).stderr
    assert not (tmp_path / "out").exists()
