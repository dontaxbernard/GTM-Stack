"""The page's Clean step for a business that brings files: from the upload to its clean files, and what is refused."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from gtm_stack.cli import page_view
from gtm_stack.crm_writeback import csv_clean, csv_desk
from tests.cli.page_browser import Person, Seen
from tests.cli.test_page import person

COMPANIES = (b"Record ID,Company name,Website,Industry\n1,Birch,birch.test,Retail\n2,Birch LLC,www.birch.test,\n"
             b"3,Dune,dune.test,Mining\n")  # fmt: skip
PEOPLE = (b"Email,First Name,Job Title,Associated Company IDs\nana@birch.test,Ana,,2\n"
          b"bo@birch.test,Bo,CEO,1\ncy@birch.test,Cy,CTO,1\n")  # fmt: skip
NAME = "my list (é).csv"


def brought(tmp_path: Path) -> Person:
    p = person(tmp_path)
    p.choose({NAME: COMPANIES, "people.csv": PEOPLE})
    assert "Done: your files read." in p.wait().text
    return p


def ready(p: Person, said: str = "yes", title: str = "COO") -> Seen:
    p.press(p.see().questions()[0][1], said)
    form = next(f for i, f in p.see("/?details=1").details().items() if i.endswith("job title"))
    p.press(form, "yes" if title else "no", change_to=title)
    assert p.press(p.see().form("/plan")).status == 303
    return p.wait()


def rows(raw: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline="")))


def got(p: Person, seen: Seen, folder: str) -> dict[str, list[list[str]]]:
    links = [x for x in seen.links if x.startswith("/copy?") and dict(parse_qsl(urlsplit(x).query))["in"] == folder]
    return {dict(parse_qsl(urlsplit(x).query))["name"]: rows(p.get(x).body) for x in links}


def test_from_the_upload_to_the_clean_files(tmp_path: Path) -> None:
    p = brought(tmp_path)
    seen = ready(p)
    assert "Ready to look over" in seen.text and "the files are not changed" in seen.text
    look = p.see("/confirm")
    assert "Your own files are not changed." in look.text and "Only the person your business named" not in look.text
    assert "Every cell that changes" in look.text and "people.csv, row 2Job TitleCOO" in look.text.replace("\n", "")
    draft = got(p, look, "to-approve")
    assert [r[0] for r in draft[NAME]] == ["Record ID", "1", "3"]
    assert draft["people.csv"][1] == ["ana@birch.test", "Ana", "COO", "1"]
    sure = p.see(p.press(look.form("/approve"), name="Ana Ruiz").headers["Location"])
    assert "Your own files are never changed." in sure.text and "Make these my clean files" in sure.text
    assert "MERGE 1 AND CHANGE 1" in sure.text
    assert p.press(sure.form("/clean"), phrase="MERGE 1 AND CHANGE 1").status == 303
    done = p.wait()
    assert "Your clean files are ready." in done.text and "Nothing was thrown away" in done.text
    assert got(p, done, "clean") == draft
    assert got(p, done, "before") == {NAME: rows(COMPANIES), "people.csv": rows(PEOPLE)}
    assert got(p, done, "taken-out") == {NAME: [rows(COMPANIES)[i] for i in (0, 2)]}
    assert b"merged into Birch" in p.get("/file/after.csv").body and b"changed" in p.get("/file/result.csv").body


def test_the_next_month_starts_from_the_clean_files(tmp_path: Path) -> None:
    p = brought(tmp_path)
    ready(p)
    sure = p.see(p.press(p.see("/confirm").form("/approve"), name="Ana Ruiz").headers["Location"])
    p.press(sure.form("/clean"), phrase="MERGE 1 AND CHANGE 1")
    clean = {n: csv_clean.write(t, ",") for n, t in got(p, p.wait(), "clean").items()}
    p.choose(clean)
    seen = p.wait()
    assert "No duplicates were found." in seen.text and "From your last cleanup, " in seen.text
    assert "These don't have what you brought in after that." in seen.text and "Your clean files" not in seen.text


def test_a_very_long_list_of_cells_is_cut_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(page_view, "CELLS", 1)
    p = brought(tmp_path)
    ready(p)
    assert "more, all in the list below." in p.see("/confirm").text


def test_a_warning_is_shown_to_its_end_with_the_whole_list_beside_it(tmp_path: Path) -> None:
    names = [f"{n} Family Dentistry of the Greater Region" for n in ("Acme", "Birch", "Cedar", "Dune", "Elm", "Fir")]
    p = person(tmp_path)
    p.choose({"a.csv": ("Company,Website\n" + "".join(f"{n},{n[:3]}.test\n" for n in names)).encode(),
              "b.csv": ("Company,Website,Do Not Contact\n"
                        + "".join(f"{n} Inc,{n[:3]}.test,yes\n" for n in names)).encode()})  # fmt: skip
    p.wait()
    for i in range(len(names)):
        p.press(p.see().questions()[i][1], "yes")
    p.press(p.see().form("/plan"))
    p.wait()
    sure = p.see(p.press(p.see("/confirm").form("/approve"), name="Ana Ruiz").headers["Location"])
    assert f"{names[4]} (row 6 of a.csv) and 1 more" in sure.text and "[cut:" not in sure.text
    assert "/file/look-at.csv" in sure.links and names[5].encode() in p.get("/file/look-at.csv").body


def test_a_file_name_with_any_letters_is_downloaded_under_it(tmp_path: Path) -> None:
    p = brought(tmp_path)
    ready(p)
    r = p.get(next(x for x in p.see("/confirm").links if x.startswith("/copy?") and "people" not in x))
    assert r.headers["Content-Disposition"] == (
        "attachment; filename=\"my list ___.csv\"; filename*=UTF-8''my%20list%20%28%C3%A9%29.csv")


@pytest.mark.parametrize("query", ["in=clean&name=people.csv", "in=before&name=../plan.json", "in=..&name=plan.json",
                                   "in=to-approve&name=nope.csv", ""])  # fmt: skip
def test_only_a_file_that_is_there_is_given(tmp_path: Path, query: str) -> None:
    p = brought(tmp_path)
    assert p.get("/copy?" + query).status == 404
    ready(p)
    assert p.get("/copy?" + query).status == 404


def test_with_no_yes_there_is_nothing_to_make(tmp_path: Path) -> None:
    p = brought(tmp_path)
    p.press(p.see().questions()[0][1], "no")
    assert "Say yes to at least one change first." in p.see().text
    p.press(p.see("/?details=1").details()["correct contact csv:people-row-2 job title"], "yes", change_to="=1")
    p.press(p.see().form("/plan"))
    seen = p.wait()
    assert "nothing is left to change" in seen.text.lower() and "Not changing contact Ana (ana@birch.test)" in seen.text


def test_one_full_name_and_the_exact_words(tmp_path: Path) -> None:
    p = brought(tmp_path)
    ready(p, title="")
    r = p.press(p.see("/confirm").form("/approve"), name="Ana")
    assert r.status == 409 and "type your full name" in Seen(r.body.decode()).text
    sure = p.see(p.press(p.see("/confirm").form("/approve"), name="Ana Ruiz").headers["Location"])
    assert p.press(sure.form("/clean"), phrase="yes").status == 409
    assert not list(tmp_path.glob("out/cleanup/acme/csv/runs/*/clean"))


def test_clean_files_whose_list_of_results_is_gone_are_still_shown(tmp_path: Path) -> None:
    p = brought(tmp_path)
    ready(p)
    sure = p.see(p.press(p.see("/confirm").form("/approve"), name="Ana Ruiz").headers["Location"])
    p.press(sure.form("/clean"), phrase="MERGE 1 AND CHANGE 1")
    p.wait()
    run = next(tmp_path.glob("out/cleanup/acme/csv/runs/*"))
    (run / "result.csv").unlink()
    seen = p.see()
    assert "Your clean files" in seen.text and set(got(p, seen, csv_desk.CLEAN)) == {NAME, "people.csv"}
    assert p.post("/check", {"run": run.name}).status == 400


def test_companies_on_no_list_leave_no_rows_out(tmp_path: Path) -> None:
    p = person(tmp_path)
    p.choose({"people.csv": b"Email,Company,Website\na@birch.test,Birch,birch.test\nb@dune.test,Birch Labs,birch.test\n"})
    p.wait()
    ready_form = p.see().questions()[0][1]
    p.press(ready_form, "yes")
    p.press(p.see().form("/plan"))
    p.wait()
    sure = p.see(p.press(p.see("/confirm").form("/approve"), name="Ana Ruiz").headers["Location"])
    p.press(sure.form("/clean"), phrase="MERGE 1")
    done = p.wait()
    assert "The rows left out" not in done.text and len(got(p, done, "clean")["people.csv"]) == 3


def test_a_person_listed_twice_is_asked_about_or_the_page_says_why_not(tmp_path: Path) -> None:
    p = person(tmp_path)
    p.choose({"people.csv": b"Email,First Name,Last Name,Notes\nana@birch.test,Ana,Ruiz,\nana@birch.test,Ana,Ruiz,\n"
                            b"bo@birch.test,Bo,Oh,tea\nbo@birch.test,Bo,Oh,coffee\n"})  # fmt: skip
    seen = p.wait()
    assert "1 more pair(s) of rows look alike" in seen.text
    listed = rows(p.get("/file/look-alikes.csv").body)
    assert [r[2] for r in listed[1:]] == ["Bo Oh"] and listed[1][-1].endswith("under 'Notes'")
    p.press(p.see().questions()[0][1], "yes")
    p.press(p.see().form("/plan"))
    assert "Ready to look over" in p.wait().text
    assert [r[0] for r in got(p, p.see("/confirm"), "to-approve")["people.csv"][1:]] == [
        "ana@birch.test", "bo@birch.test", "bo@birch.test"]  # fmt: skip


def test_rows_that_both_stay_are_told_with_a_list_of_what_they_say(tmp_path: Path) -> None:
    p = person(tmp_path)
    p.choose({"list.csv": b"Company,Website,Fit note\nBirch,birch.test,calls first\nBirch,birch.test,has a team\n"})
    p.wait()
    assert "1 more pair(s) of rows look alike" in p.see().text
    assert rows(p.get("/file/look-alikes.csv").body)[1][-1] == "each says something of its own under Fit note"
