"""`make crm-watch` from the copy a sync or an import leaves to the list it writes, and every reason it refuses."""

import csv
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.cli import crm_import, crm_watch, data_ops
from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.quality import new_problems as watch
from tests.crm import test_crm_sync as fakes

T0 = datetime(2027, 1, 4, 9, tzinfo=UTC)


def check(out: Path, crm: str, *argv: str, now: datetime | None = None) -> tuple[int, str]:
    said: list[str] = []
    code = crm_watch.main(["--crm", crm, "--out", str(out), *argv], say=said.append, clock=lambda: now or datetime.now(UTC))
    return code, "\n".join(said)


def listed(out: Path, crm: str) -> list[dict[str, str]]:
    with (out / "crm" / crm / crm_watch.NEW).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def health(out: Path, crm: str) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((out / "health" / f"crm-watch-{crm}-latest.json").read_text())
    return found


def company(i: int, name: str = "", owner: str | None = "7") -> dict[str, Any]:
    return fakes.rec(str(i), name=name or f"Firm{i}", domain=f"{(name or f'firm{i}').lower()}.test", industry="x", country="US",
                     numberofemployees="5", hubspot_owner_id=owner)


def synced(tmp_path: Path, companies: list[dict[str, Any]], at: datetime) -> None:
    code, said = fakes.run_cli(tmp_path, fakes.hubspot_full(companies), "--mode", "full", at=at)
    assert code == 0, said


def imported(tmp_path: Path, rows: list[str]) -> Path:
    leads, out = tmp_path / "companies.csv", tmp_path / "out"
    leads.write_text("Company Name,Website,Industry,Country,Employees,Owner\n" + "\n".join(rows) + "\n")
    assert crm_import.main(["--crm", "csv", "--files", str(leads), "--out", str(out)], say=lambda _: None) == 0
    return out


FIRMS = [f"Firm{n},firm{n}.example,x,US,5,Bo" for n in range(1, 7)]
SECRETS = ("Firm", "example", "Bo")


def test_a_csv_import_is_checked_and_only_what_is_new_is_listed(tmp_path: Path) -> None:
    out = imported(tmp_path, [*FIRMS, "Firm1,firm1.example,x,US,5,"])
    code, said = check(out, "csv")
    assert code == 0 and "first check. 2 problems are already here" in said and listed(out, "csv") == []
    # The file comes back sorted another way, with a new copy of one company and an owner cleared on another.
    imported(tmp_path, ["=Firm9,firm9.example,x,US,5,", "Firm2,firm2.example,x,US,5,", "Firm1,firm1.example,x,US,5,",
                        *FIRMS[2:], FIRMS[0], "Firm3,firm3.example,x,US,5,Bo"])
    code, said = check(out, "csv")
    assert code == 0 and "3 new problems on 3 records in the last 7 days, 5 problems open in all" in said
    assert "1 possible duplicate companies, 2 missing details (1 of them filled in before), 0 other values" in said
    assert "0 fixed, 0 on records no longer" in said and "Nothing was changed in the CRM" in said
    assert not any(word in said for word in SECRETS)
    assert {(r["name"], r["problem"].split(" hubspot")[0]) for r in listed(out, "csv")} == {
        ("'=Firm9", "missing owner"), ("Firm2", "missing owner (it was filled in before)"),
        ("Firm3", "may be the same company as csv:companies-row-5 Firm3 (same name and same domain)")}
    again = listed(out, "csv")
    assert check(out, "csv")[1].splitlines()[:3] == said.splitlines()[:3] and listed(out, "csv") == again, "running it twice hides nothing"
    assert health(out, "csv")["ok"] is True


def test_a_synced_crm_is_checked_after_each_sync_and_old_news_drops_off(tmp_path: Path) -> None:
    out, firms = tmp_path, [company(n) for n in range(1, 7)]
    synced(tmp_path, firms, T0)
    assert check(out, "hubspot", now=T0)[0] == 0
    synced(tmp_path, [*firms, company(7, "Firm1"), company(8, owner=None)], T0 + timedelta(days=1))
    code, said = check(out, "hubspot", now=T0 + timedelta(days=1))
    assert code == 0 and "2 new problems on 2 records" in said and "(copy read 2027-01-05T09:00:00Z)" in said
    assert [r["record_id"] for r in listed(out, "hubspot")] == ["hubspot:7", "hubspot:8"]
    synced(tmp_path, [*firms, company(8, owner=None)], T0 + timedelta(days=20))  # the copy was deleted in the CRM
    code, said = check(out, "hubspot", now=T0 + timedelta(days=20))
    assert "0 new problems on 0 records in the last 7 days, 1 problems open" in said and "1 fixed, 0 on records no longer" in said
    assert listed(out, "hubspot") == []
    assert "1 new problems on 1 records in the last 30 days" in check(out, "hubspot", "--days", "30", now=T0 + timedelta(days=20))[1]


def refused(out: Path, crm: str, *argv: str, now: datetime | None = None) -> tuple[str, str]:
    """The message and the health code of a check that must refuse and leave what it kept alone."""
    kept = [p for n in (crm_watch.STATE, crm_watch.NEW) if (p := out / "crm" / crm / n).exists()]
    before = [p.read_bytes() for p in kept]
    code, said = check(out, crm, *argv, now=now)
    assert code == 1 and [p.read_bytes() for p in kept] == before and health(out, crm)["ok"] is False
    return said, health(out, crm)["detail"]


def test_a_failed_part_way_or_old_read_is_refused(tmp_path: Path) -> None:
    said, detail = refused(tmp_path, "hubspot")
    assert "there is no copy of the CRM" in said and detail == "check refused: no_copy"
    synced(tmp_path, [company(1)], T0)
    assert check(tmp_path, "hubspot", now=T0)[0] == 0
    said, detail = refused(tmp_path, "hubspot", now=T0 + timedelta(hours=49))
    assert "last read 49 hours ago" in said and detail == "check refused: old_copy"
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    with conn:
        conn.execute("INSERT INTO crm_sync_runs (run_id, crm, mode, started_at, status) VALUES ('x', 'hubspot', "
                     "'incremental', '2027-01-04T10:00:00Z', 'running')")
    said, detail = refused(tmp_path, "hubspot", now=T0)
    assert f'failed or stopped part-way; run make crm-sync CRM=hubspot SYNC_ARGS="--out {tmp_path}" (or' in said
    assert detail == "check refused: bad_read"
    with conn:
        conn.execute("UPDATE crm_sync_runs SET status = 'failed'")
    conn.close()
    assert "failed or stopped part-way" in refused(tmp_path, "hubspot", now=T0)[0]


def test_an_import_that_did_not_finish_is_refused(tmp_path: Path) -> None:
    out = imported(tmp_path, FIRMS)
    (out / "crm" / "csv" / "import.json").unlink()  # it is removed before the warehouse is built, and written after
    said, detail = refused(out, "csv")
    assert f"the last import didn't finish; run make csv-import FILES=\"...\" IMPORT_ARGS=\"--out {out}\" again" in said and detail == "check refused: bad_read"


def test_an_import_of_a_live_crm_can_be_checked_too(tmp_path: Path) -> None:
    code = crm_import.main(["--crm", "hubspot", "--out", str(tmp_path)], env={"HUBSPOT_TOKEN": "x"}, say=lambda _: None,
                           transport=fakes.hubspot_full([company(1)]))
    assert code == 0 and "first check. 0 problems" in check(tmp_path, "hubspot")[1]


def test_a_restored_older_copy_and_an_empty_one_are_refused(tmp_path: Path) -> None:
    synced(tmp_path, [company(1)], T0)
    db = tmp_path / "crm" / "hubspot" / "warehouse.db"
    old = lifecycle.backup(db, tmp_path / "kept")["backup"]
    synced(tmp_path, [company(1)], T0 + timedelta(hours=1))
    assert check(tmp_path, "hubspot", now=T0 + timedelta(hours=1))[0] == 0
    lifecycle.restore(Path(old), db)
    said, detail = refused(tmp_path, "hubspot", now=T0 + timedelta(hours=1))
    assert "older than the one last checked" in said and detail == "check refused: old_copy"
    conn = warehouse.connect(db)
    with conn:
        conn.execute("DELETE FROM accounts")
    conn.close()
    assert "holds no companies" in refused(tmp_path, "hubspot", "--start-over", now=T0)[0]


def test_a_big_sudden_change_is_refused_until_a_person_says_it_is_real(tmp_path: Path) -> None:
    out = imported(tmp_path, FIRMS)
    assert check(out, "csv")[0] == 0
    imported(tmp_path, [f"Firm{n},firm{n}.example,x,US,5," for n in range(1, 7)])
    said, detail = refused(out, "csv")
    assert "6 of 6 companies lost their owner" in said and "Nothing was recorded" in said
    assert f'make crm-watch CRM=csv ARGS="--out {out} --accept-change"' in said, "the command to type names the folder"
    assert detail == "check refused: sudden_change"
    assert "6 new problems" in check(out, "csv", "--accept-change")[1]


@pytest.mark.parametrize("damage", [
    lambda t: t[: len(t) // 2], lambda t: "[]", lambda t: t.replace("missing owner", "missing name"),
    lambda t: json.dumps(lifecycle.seal(json.loads(t) | {"version": 99})),
], ids=["cut short", "not a check", "edited", "from another version"])  # fmt: skip
def test_a_damaged_last_check_is_refused_and_can_be_started_over(tmp_path: Path, damage: Callable[[str], str]) -> None:
    out = imported(tmp_path, [*FIRMS, "Firm8,firm8.example,x,US,5,"])
    assert check(out, "csv")[0] == 0
    path = out / "crm" / "csv" / crm_watch.STATE
    path.write_text(damage(path.read_text()))
    said, detail = refused(out, "csv")
    assert "is damaged or from another version" in said and f'ARGS="--out {out} --start-over"' in said and detail == "check refused: bad_last_check"
    assert "first check. 1 problems" in check(out, "csv", "--start-over")[1] and check(out, "csv")[0] == 0


def test_a_run_cut_short_before_it_remembers_is_simply_done_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = imported(tmp_path, FIRMS)
    check(out, "csv")
    imported(tmp_path, [*FIRMS, FIRMS[0]])
    with monkeypatch.context() as m:
        m.setattr(briefs, "write", lambda *_: (_ for _ in ()).throw(OSError("disk full")))
        code, said = check(out, "csv")
    assert code == 1 and "unexpected OSError" in said and health(out, "csv")["detail"] == "unexpected OSError"
    assert "1 new problems" in check(out, "csv")[1]


def test_new_rules_or_a_new_mapping_are_said(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = imported(tmp_path, FIRMS)
    check(out, "csv")
    monkeypatch.setattr(watch, "rules", lambda _: "other")
    assert "the checks or the field mapping changed" in check(out, "csv")[1]
    assert "changed since" not in check(out, "csv")[1]


def test_it_waits_for_other_runs_and_an_unfinished_erasure(tmp_path: Path) -> None:
    out = imported(tmp_path, FIRMS)
    with sync.lock(out / "crm" / "csv" / "sync.lock"):
        code, said = check(out, "csv")
    assert code == 1 and "another run is using this warehouse" in said and not (out / "health" / "crm-watch-csv-latest.json").exists()
    briefs.write(out / "erasing.json", [])
    assert refused(out, "csv")[1] == "check refused: unfinished_erasure"


@pytest.mark.parametrize("days", ["0", "-1", "401", "x", "1.5"])
def test_the_number_of_days_must_make_sense(tmp_path: Path, days: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        check(tmp_path, "csv", "--days", days)
    assert "a whole number of days, 1 to 400" in capsys.readouterr().err


def test_it_never_writes_to_the_copy_of_the_crm(tmp_path: Path) -> None:
    out = imported(tmp_path, [*FIRMS, FIRMS[0]])

    def held() -> list[str]:
        conn = sqlite3.connect(out / "crm" / "csv" / "warehouse.db")
        try:
            return list(conn.iterdump())
        finally:
            conn.close()

    before = held()
    assert check(out, "csv")[0] == 0 and held() == before


COMPANIES = "Company ID,Company Name,Website,Industry,Country,Employees,Owner"
CONTACTS = "Contact ID,Email,Company ID"
DEALS = "Deal ID,Deal Name,Company ID,Amount,Deal Stage,Create Date"


def export(tmp_path: Path, companies: list[str], contacts: list[str], deals: list[str]) -> int:
    """The three files a CRM exports, imported by the real command. An empty list is a file left out."""
    files, args = tmp_path / "files", []
    files.mkdir(exist_ok=True)
    for name, head, rows in (("companies", COMPANIES, companies), ("contacts", CONTACTS, contacts), ("deals", DEALS, deals)):
        if rows:
            (files / f"{name}.csv").write_text("\n".join([head, *rows]) + "\n")
            args.append(str(files / f"{name}.csv"))
    said: list[str] = []
    code = crm_import.main(["--crm", "csv", "--files", *args, "--out", str(tmp_path / "out")], say=said.append)
    assert code == 0, said
    return code


def firm(n: int, like: int | None = None) -> str:
    return f"{n},Firm{like or n},firm{like or n}.example,x,US,5,Bo"


def contact(n: int, at: object) -> str:
    return f"{n},p{n}@firm.example,{at}"


def deal(n: int, at: object, amount: object = 500, made: str = "2026-12-01") -> str:
    return f"{n},Deal {n},{at},{amount},Open,{made}"


WHOLE = ([firm(n) for n in range(1, 41)], [contact(n, n % 20 + 1) for n in range(1, 61)],
         [deal(n, n % 20 + 1, 500 + n) for n in range(1, 41)])  # fmt: skip


@pytest.mark.parametrize(("contacts", "deals", "words"), [
    ([], WHOLE[2], "60 of 60 contacts are not in the copy any more"),
    (WHOLE[1][:50], WHOLE[2], "10 of 60 contacts are not in the copy any more"),
    (WHOLE[1], [], "40 of 40 deals are not in the copy any more"),
    ([contact(n, "") for n in range(1, 61)], WHOLE[2], "60 of 60 contacts lost their company"),
    ([contact(n, "").replace("firm.example", "gmail.com") for n in range(1, 61)], WHOLE[2], "60 of 60 contacts lost their company"),
    (WHOLE[1], [deal(n, "", 500 + n) for n in range(1, 41)], "40 of 40 deals lost their company"),
    (WHOLE[1], [deal(n, n % 20 + 1, "") for n in range(1, 41)], "40 of 40 deals lost their amount"),
], ids=["no contacts file", "half a contacts file", "no deals file", "blank contact links", "and no work address either", "blank deal links", "blank amounts"])
def test_a_lost_file_or_column_is_refused_not_reported_as_good_news(
        tmp_path: Path, contacts: list[str], deals: list[str], words: str) -> None:
    out = tmp_path / "out"
    export(tmp_path, *WHOLE)
    assert check(out, "csv")[0] == 0
    export(tmp_path, WHOLE[0], contacts, deals)
    said, detail = refused(out, "csv")
    assert words in said and detail == "check refused: sudden_change"
    export(tmp_path, *WHOLE)
    assert "0 new problems" in check(out, "csv")[1], "and nothing of it was remembered"


def test_ordinary_changes_however_many_are_not_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    export(tmp_path, *WHOLE)
    check(out, "csv")
    # A company is deleted with its 3 contacts and 2 deals, and 20 contacts move to another company.
    export(tmp_path, WHOLE[0][1:], [contact(n, 7 if n < 21 else n % 20 + 1) for n in range(1, 61) if n % 20],
           [d for d in WHOLE[2] if ",1,5" not in d])
    code, said = check(out, "csv")
    assert code == 0 and "0 new problems" in said
    # Every deal gets old at once: a lot of news, and all of it true.
    old = [deal(n, n % 20 + 1, 500 + n, "2020-01-01") for n in range(1, 41)]
    export(tmp_path, *WHOLE[:2], old)
    assert check(out, "csv")[0] == 0


def test_a_big_cleanup_is_reported_as_fixed(tmp_path: Path) -> None:
    out, firms = tmp_path / "out", [firm(n) for n in range(1, 201)]
    export(tmp_path, [*firms, *(firm(200 + n, n) for n in range(1, 31))], WHOLE[1], WHOLE[2])
    assert "first check. 30 problems" in check(out, "csv")[1]
    export(tmp_path, firms, WHOLE[1], WHOLE[2])
    code, said = check(out, "csv")
    assert code == 0 and "0 new problems" in said and "30 fixed, 0 on records no longer" in said


def test_a_hubspot_merge_that_makes_a_new_record_is_not_a_new_company(tmp_path: Path) -> None:
    firms = [company(n) for n in range(1, 7)]
    synced(tmp_path, [*firms, company(7, "Firm1"), company(8, "Firm2", owner=None), company(9, "Firm2", owner=None)], T0)
    assert "first check. 5 problems" in check(tmp_path, "hubspot", now=T0)[1]
    later = T0 + timedelta(days=1)
    synced(tmp_path, [*firms[1:], company(8, "Firm2", owner=None), company(90, "Firm2", owner=None), company(91, "Firm1")], later)
    code, said = check(tmp_path, "hubspot", now=later)
    assert code == 0 and "0 new problems on 0 records" in said and "1 fixed" in said and listed(tmp_path, "hubspot") == []


def test_the_same_files_again_are_said_to_be_the_same(tmp_path: Path) -> None:
    out = imported(tmp_path, FIRMS)
    check(out, "csv")
    imported(tmp_path, FIRMS)
    assert "the same files as at the last check" in check(out, "csv")[1]
    imported(tmp_path, FIRMS[1:])
    assert "same files" not in check(out, "csv")[1]


def test_starting_over_keeps_the_totals_of_what_was_fixed(tmp_path: Path) -> None:
    out = imported(tmp_path, [*FIRMS, FIRMS[0]])
    check(out, "csv")
    imported(tmp_path, FIRMS)
    assert "1 fixed" in check(out, "csv")[1]
    assert "first check" in check(out, "csv", "--start-over")[1] and "1 fixed" in check(out, "csv")[1]


def people(tmp_path: Path) -> Path:
    leads, out = tmp_path / "people.csv", tmp_path / "out"
    leads.write_text("Contact ID,Email,Company Name,Company ID\n1,ana@firm1.example,Firm1,1\n2,ana@firm1.example,Firm1,1\n"
                     "3,bo@firm1.example,Firm1,1\n4,bo@firm1.example,Firm1,1\n")
    assert crm_import.main(["--crm", "csv", "--files", str(leads), "--out", str(out)], say=lambda _: None) == 0
    return out


def erase(out: Path) -> int:
    return data_ops.run(["--out", str(out), "erase", "--tenant", "acme"], say=lambda _: None, ask=lambda _: "ana@firm1.example")


def test_erasing_a_person_drops_what_is_kept_about_them_and_nobody_else(tmp_path: Path) -> None:
    out = people(tmp_path)
    check(out, "csv")
    path = out / "crm" / "csv" / crm_watch.STATE

    def kept() -> list[str]:
        return [f[1] for f in json.loads(path.read_text())["open"] if f[0] == "contact"]

    assert kept() == ["csv:2", "csv:4"]
    assert erase(out) == 0 and kept() == ["csv:4"] and not (out / "crm" / "csv" / crm_watch.NEW).exists()
    assert check(out, "csv")[0] == 0 and kept() == ["csv:4"]


def test_erasing_a_person_drops_a_damaged_last_check_whole(tmp_path: Path) -> None:
    out = people(tmp_path)
    path = out / "crm" / "csv" / crm_watch.STATE
    path.write_text("{")
    assert erase(out) == 0 and not path.exists()
    assert erase(out) == 0


def test_erasing_a_person_when_the_copy_is_not_whole_drops_the_last_check_and_says_so(tmp_path: Path) -> None:
    """An import that stopped part-way left some contacts out, so who is still there can't be told."""
    out = people(tmp_path)
    check(out, "csv")
    folder, said = out / "crm" / "csv", list[str]()
    (folder / "import.json").unlink()
    (folder / (crm_watch.NEW + ".partial")).write_text("left by a run that was cut short")
    crm_watch.forget(folder, "csv", said.append)
    assert not (folder / crm_watch.STATE).exists() and not (folder / (crm_watch.NEW + ".partial")).exists()
    assert "the next crm-watch is a first check again" in said[0]


def test_the_usual_folder_is_not_named_in_a_command_to_type() -> None:
    folder = crm_watch.DEFAULT_OUT / "crm"
    assert crm_watch._read_again(folder / "csv", "csv") == 'run make csv-import FILES="..." again'
    assert crm_watch._read_again(folder / "salesforce", "salesforce") == "run make crm-sync CRM=salesforce (or crm-import) again"
