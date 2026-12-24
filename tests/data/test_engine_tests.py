"""Reading a company's real Engine folder: the tests in it, and what is refused."""

import json
from pathlib import Path

import pytest

from gtm_stack.data import engine_link
from tests.data import engine_folder


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return engine_folder.make(tmp_path / "engine", monkeypatch)


def refused(folder: Path, business: str = "acme") -> str:
    with pytest.raises(engine_link.EngineLinkError) as err:
        engine_link.read_tests(folder, business)
    return str(err.value)


def test_every_test_in_the_folder_is_read(folder: Path) -> None:
    assert engine_link.read_tests(folder, "acme") == []
    dec_id = engine_folder.run_test(folder, "win", (1200, 12), (1200, 30))
    (found,) = engine_link.read_tests(folder, "acme")
    assert (found["id"], found["status"], found["ended"]) == (dec_id, "concluded", "2026-12-04")
    assert engine_link.counted(found["prereg"]["primary_metric"]) == ("positive_replies", "delivered")


def test_another_business_and_a_folder_that_is_no_company_are_refused(folder: Path, tmp_path: Path) -> None:
    assert "belongs to 'acme', not 'birch'" in refused(folder, "birch")
    assert "no client.json" in refused(tmp_path)
    assert "no client.json" in refused(tmp_path / "missing")
    (folder / "client.json").write_text("[]", encoding="utf-8")
    assert "can't be read (AttributeError)" in refused(folder)


@pytest.mark.parametrize("old, new", [("positive_replies: 30", "positive_replies: 60"), ("outcome: win", "outcome: loss"),
                                      ("Question subject", "Another subject"), ("ended: ", "ended: x")])  # fmt: skip
def test_a_result_changed_by_hand_is_refused(folder: Path, old: str, new: str) -> None:
    engine_folder.run_test(folder, "win", (1200, 12), (1200, 30))
    (path,) = (folder / "decisions").glob("*.md")
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new), encoding="utf-8")
    assert refused(folder).startswith("engine files refused: ")


def test_a_changed_count_in_the_snapshot_is_refused(folder: Path) -> None:
    engine_folder.run_test(folder, "win", (1200, 12), (1200, 30))
    (path,) = (folder / "snapshots").glob("*.json")
    snap = json.loads(path.read_text(encoding="utf-8"))
    snap["arms"][0]["positive_replies"] = 90
    path.write_text(json.dumps(snap), encoding="utf-8")
    assert refused(folder).startswith("engine files refused: ")


def test_a_file_that_cannot_be_read_is_refused(folder: Path) -> None:
    engine_folder.run_test(folder, "go", (900, 2), (900, 3), conclude=False)
    (path,) = (folder / "decisions").glob("*.md")
    good = path.read_text(encoding="utf-8")
    path.write_text(good.replace("type: ab_test", "type: {}"), encoding="utf-8")
    assert "can't be read (TypeError)" in refused(folder)
    path.write_text(good, encoding="utf-8")
    (folder / "client.json").write_bytes(b"\xff\xfe{")
    said = refused(folder)
    assert "client.json" in said or "can't be read" in said
