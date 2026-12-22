"""The workflow lint and the README lint pass on this repo, and each fails on a planted problem."""

import shutil
from pathlib import Path

import lint_readme
import lint_workflows
import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    dest = tmp_path / "repo"
    shutil.copytree(ROOT, dest, ignore=shutil.ignore_patterns(".git", ".venv", ".engine", "out", "__pycache__",
                                                               ".mypy_cache", ".ruff_cache", ".pytest_cache"))
    return dest


def test_this_repo_passes_both(capsys: pytest.CaptureFixture[str]) -> None:
    assert lint_workflows.problems() == [] and lint_workflows.main([]) == 0
    assert lint_readme.problems() == [] and lint_readme.main([]) == 0
    assert capsys.readouterr().out == "workflow lint: 0 problem(s)\nREADME lint: 0 problem(s)\n"


# --- workflows ------------------------------------------------------------------------------------------------------


SCHEDULED = """name: nightly
on:
  schedule:
    - cron: "0 3 * * *"
permissions:
  contents: read
jobs:
  {job}:
    runs-on: ubuntu-latest
    steps:
      - run: {run}
"""


@pytest.mark.parametrize("run", ["python -c 'import smtplib'", "sendmail -t < note.txt",
                                 'make integrations ARGS="--tenant acme email-test"',
                                 "curl https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                                 "python -m gtm_stack.cli.connect email-sync"])  # fmt: skip
def test_a_scheduled_job_that_could_send_email_fails(repo: Path, run: str, capsys: pytest.CaptureFixture[str]) -> None:
    (repo / ".github/workflows/nightly.yml").write_text(SCHEDULED.format(job="digest", run=run), encoding="utf-8")
    assert lint_workflows.main([str(repo)]) == 1
    out = capsys.readouterr().out
    assert ".github/workflows/nightly.yml: scheduled job 'digest' contains an email-send primitive" in out


def test_the_same_step_on_a_pull_request_trigger_is_not_a_scheduled_send(repo: Path) -> None:
    text = SCHEDULED.format(job="t", run="sendmail -t").replace('schedule:\n    - cron: "0 3 * * *"', "pull_request:")
    (repo / ".github/workflows/pr.yml").write_text(text, encoding="utf-8")
    assert lint_workflows.problems(repo) == []


@pytest.mark.parametrize("text, why", [
    ("jobs: [unclosed", "not valid YAML"),
    ("- just a list\n", "needs `on` and `jobs`"),
    ("on: push\njobs: {}\n", "no top-level permissions"),
])  # fmt: skip
def test_a_broken_workflow_fails(repo: Path, text: str, why: str) -> None:
    (repo / ".github/workflows/bad.yml").write_text(text, encoding="utf-8")
    [problem] = lint_workflows.problems(repo)
    assert problem.startswith(".github/workflows/bad.yml: ") and why in problem


def test_no_workflows_at_all_fails(tmp_path: Path) -> None:
    assert lint_workflows.problems(tmp_path) == ["no workflows found under .github/workflows"]


# --- README ---------------------------------------------------------------------------------------------------------


def edit(repo: Path, old: str, new: str) -> None:
    path = repo / "README.md"
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


@pytest.mark.parametrize("old, new, why", [
    ("## Known limitations", "## Limits", "section 'Known limitations' appears 0 times"),
    ("## Results", "## Results\n\n## Results", "section 'Results' appears 2 times"),
    ("| Outbound email | 0 sent.", "| Outbound email | none yet.", "Results must state real sends"),
    ("(docs/email.md)", "(docs/missing.md)", "link to docs/missing.md points to no file"),
    ("`make demo` ", "`make showcase` ", "`make showcase` is not a Makefile target"),
])  # fmt: skip
def test_a_readme_that_drifts_fails(repo: Path, old: str, new: str, why: str,
                                    capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    edit(repo, old, new)
    assert lint_readme.main([str(repo)]) == 1 and why in capsys.readouterr().out


def test_a_real_send_count_passes(repo: Path) -> None:
    edit(repo, "| Outbound email | 0 sent.", "| Outbound email | 1,250 sent.")
    assert lint_readme.problems(repo) == []


def test_web_links_and_anchors_are_not_files(repo: Path) -> None:
    edit(repo, "## License", "See [the site](https://example.com/x) and [below](#license).\n\n## License")
    assert lint_readme.problems(repo) == []


def test_a_missing_readme_or_makefile_fails(repo: Path) -> None:
    (repo / "Makefile").unlink()
    assert any("is not a Makefile target" in p for p in lint_readme.problems(repo))
    (repo / "README.md").unlink()
    assert lint_readme.problems(repo) == ["README.md is missing"]


def test_a_note_in_a_command_block_fails_in_any_customer_doc(repo: Path) -> None:
    planted = {"docs/email.md": "~~~ Bash\nmake demo ARGS=\"x\"   # each person's reply\n~~~\n",
               "src/gtm_stack/inbound/README.md": "1. Then:\n\n   ```sh\n   # first\n   make demo\n   ```\n"}
    for name, block in planted.items():
        path = repo / name
        lines = path.read_text(encoding="utf-8").count("\n")
        with path.open("a", encoding="utf-8") as f:
            f.write(block)
        found = [p for p in lint_readme.problems(repo) if p.startswith(f"{name}:")]
        assert len(found) == 1 and int(found[0].split(":")[1]) > lines and "# note" in found[0]


def test_other_languages_and_a_hash_inside_a_word_are_fine(repo: Path) -> None:
    with (repo / "docs" / "email.md").open("a", encoding="utf-8") as f:
        f.write("```toml\na = 1  # note\n```\n```cron\n# daily\n```\n```\nopen page.html#top\necho \"a # b\"\n```\n")
    assert lint_readme.problems(repo) == []
