from pathlib import Path

import pytest
import summary_gate as gate

from gtm_stack.cli import demo


@pytest.mark.parametrize("seed", [20261129, 1, 99999999])
def test_every_scorecard_the_audit_writes_passes_the_gate(tmp_path: Path, seed: int,
                                                          capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    demo.step_audit(tmp_path, 200, lambda s: None, seed)
    card = (tmp_path / "scorecard.md").read_text()
    assert gate.problems(card) == []
    assert gate.main([str(tmp_path / "scorecard.md")]) == 0 and capsys.readouterr().out == card


def test_a_failed_audit_card_passes_too() -> None:
    card = ("Audit result (seed 1): FAILED: duplicates: found 8, planted 7, 0 missing, 1 extra; clean data fails a "
            "check\n\n| freshness:seen_at | FAIL | 0 | 90 | no readable timestamps: the feed may have stopped |\n"
            "| null_rate:owner_id | FAIL | 1 | 0 | no rows to check |")  # fmt: skip
    assert gate.problems(card) == []


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("| row_count | pass | 1 | 1 | Granite Labs 0001 |", ["2 words not on the allow-list"]),
        (
            "| row_count | pass | 1 | 1 | rows |  maple-cloud.test",
            ["3 words not on the allow-list", "1 email, domain or URL shapes"],
        ),
        ("| row_count | pass | 1 | 1 | a@b |", ["1 words not on the allow-list", "1 email, domain or URL shapes"]),
        ("| row_count | pass | 1 | 1 | \u0413\u0430\u0437 |", ["3 characters outside printable ASCII"]),  # Cyrillic
        ("| row_count | pass | 1 | 1 | \u4e1c\u4eac |", ["2 characters outside printable ASCII"]),  # CJK
        ("| rows | \uff4a\uff20\uff42\uff0e\uff43 |", ["5 characters outside printable ASCII"]),  # full-width a@b.c
        ("| rows | caf\u00e9 |", ["1 words not on the allow-list", "1 characters outside printable ASCII"]),
    ],
)
def test_anything_from_the_data_withholds_the_whole_card(tmp_path: Path, text: str, found: list[str],
                                                         capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    assert gate.problems(text) == found
    (tmp_path / "card.md").write_text(text)
    assert gate.main([str(tmp_path / "card.md")]) == 1
    out = capsys.readouterr().out
    assert out.startswith("Scorecard withheld:") and out.isascii() and "Granite" not in out and "maple" not in out


def test_a_missing_card_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert gate.main([str(tmp_path / "nope.md")]) == 1 and gate.main([]) == 1
    assert capsys.readouterr().out.startswith("No scorecard")
