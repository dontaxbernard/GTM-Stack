"""`make lead-check` from the files to the two lists it writes."""

import argparse
import csv
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gtm_stack import email_sending as mail
from gtm_stack.cli import data_ops, lead_check
from gtm_stack.crm import person_ids, sync
from gtm_stack.data import briefs, warehouse
from tests.outbound.test_buy_gate import Row, lead, proof, save

PRICES = ("--price", "email=0.02", "--price", "phone=0.05")
NOW = datetime(2026, 12, 23, 18, tzinfo=UTC)


def run(tmp_path: Path, *argv: str) -> tuple[int, str]:
    said: list[str] = []
    code = lead_check.main(["--out", str(tmp_path / "out"), *argv], say=said.append, clock=lambda: NOW)
    return code, "\n".join(said)


def table(tmp_path: Path, name: str) -> list[Row]:
    with (tmp_path / "out" / "lead-check" / name).open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def files(tmp_path: Path, leads: list[Row], proofs: list[Row]) -> tuple[str, ...]:
    return ("--leads", str(save(tmp_path / "leads.csv", leads)), "--proof",
            str(save(tmp_path / "proof.csv", proofs)), *PRICES)  # fmt: skip


def test_every_lead_lands_in_one_list_with_the_price(tmp_path: Path) -> None:
    good, new, gone = lead(0), lead(1), lead(2, {"Account": "=Formula Freight"})
    argv = files(tmp_path, [good, new, gone], [proof(good), proof(new, **{"Started On": "2026-08"}),
                                              proof(gone, **{"Still There": "no"}), proof(lead(7))])  # fmt: skip
    code, said = run(tmp_path, *argv)
    assert code == 0 and "3 leads: 2 ready to buy, 0 to check first, 1 not to buy, 0 with nothing left" in said
    assert "the most it can cost: $0.14 for 4 lookups" in said and "nothing was bought" in said
    assert "1 proof row(s) fit no lead" in said and said.count("row 5") == 1 and "1 of them started this job" in said
    assert not any(x["Contact Name"] in said or x["Account"] in said for x in (good, new, gone))
    buy, rest = table(tmp_path, "buy-list.csv"), table(tmp_path, "not-buying.csv")
    assert [b["Contact Name"] for b in buy] == [good["Contact Name"], new["Contact Name"]]
    assert buy[0]["Look Up"] == "email and phone" and buy[0]["Most It Can Cost"] == "0.07"
    assert buy[0]["Proof"] == good["Contact LinkedIn URL"] and "last employer" in buy[1]["Note"]
    assert rest == [{"Row": "4", "Account": "'=Formula Freight", "Contact Name": gone["Contact Name"],
                     "Verdict": "stop", "Why": "proof row 4 says they left"}]  # fmt: skip


def test_without_proof_nobody_passes(tmp_path: Path) -> None:
    code, said = run(tmp_path, "--leads", str(save(tmp_path / "leads.csv", [lead()])), *PRICES)
    assert code == 0 and "0 ready to buy, 1 to check" in said and "no proof file was given" in said
    assert "cost" not in said and table(tmp_path, "buy-list.csv") == []


def test_many_stray_proof_rows_are_cut_short(tmp_path: Path) -> None:
    code, said = run(tmp_path, *files(tmp_path, [lead(0)], [proof(lead(i)) for i in range(1, 13)]))
    assert code == 0 and "row 2, 3, 4, 5, 6, 7, 8, 9, 10, 11 and more" in said


def test_a_refused_run_leaves_no_earlier_list_to_buy_from(tmp_path: Path) -> None:
    argv = files(tmp_path, [lead()], [proof(lead())])
    assert run(tmp_path, *argv)[0] == 0 and table(tmp_path, "buy-list.csv")
    (tmp_path / "proof.csv").write_text("Account\nAcme\n")
    code, said = run(tmp_path, *argv)
    assert code == 1 and said.startswith("lead-check: refused: proof.csv is missing column(s)")
    assert list((tmp_path / "out" / "lead-check").iterdir()) == []


def test_it_waits_for_other_runs_and_an_unfinished_erasure(tmp_path: Path) -> None:
    argv = files(tmp_path, [lead()], [proof(lead())])
    out = tmp_path / "out"
    out.mkdir()
    with sync.lock(out / "exports.lock"):
        assert run(tmp_path, *argv) == (1, "lead-check: refused: another run is using this warehouse (lock "
                                           "exports.lock)")  # fmt: skip
    briefs.write(out / "erasing.json", [])
    code, said = run(tmp_path, *argv)
    assert code == 1 and "unfinished erasure" in said
    (out / "erasing.json").unlink()
    (out / "warehouse.db").write_bytes(b"not a database, " * 64)
    code, said = run(tmp_path, *argv)
    assert code == 1 and "unexpected DatabaseError" in said


@pytest.mark.parametrize("bad", ["email", "email=", "email=free", "email=0", "email=-1", "email=nan", "fax=1"])
def test_a_price_that_makes_no_sense_is_refused(tmp_path: Path, bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        lead_check.price(bad)
    with pytest.raises(SystemExit):
        run(tmp_path, "--leads", "x.csv", "--price", bad)
    assert "write it like email=0.02" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        run(tmp_path, "--leads", "x.csv", "--price", "email=1", "--price", "email=2")
    assert "give each --price once" in capsys.readouterr().err


def test_people_who_opted_out_are_not_bought_by_address_phone_or_page(tmp_path: Path) -> None:
    asked = "alma@firm0.example"
    page = lead(0)
    phone, address = lead(1, {"Phone": "(212) 555-0101"}), lead(2, {"Work Email": "carmen@firm2.example"})
    bounced = lead(3, {"Work Email": "derek@firm3.example"})
    out = tmp_path / "out"
    out.mkdir()
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    page_key = person_ids.profile_key(page["Contact LinkedIn URL"])
    with conn:
        for kind, key in (("linkedin", page_key), ("phone", "2125550101")):
            conn.execute("INSERT INTO person_ids VALUES ('acme', ?, ?, ?, ?)", (
                mail.email_hash(asked), mail.sup.email_digest(asked), kind, person_ids.digest((kind, key or ""))))
    mail.suppress(conn, "acme", asked, "unsubscribe")
    mail.suppress(conn, "acme", "carmen@firm2.example", "manual")
    mail.suppress(conn, "acme", "derek@firm3.example", "hard_bounce")
    conn.close()
    people = [page, phone, address, bounced]
    code, said = run(tmp_path, *files(tmp_path, people, [proof(p) for p in people]))
    assert code == 0 and "1 ready to buy, 0 to check first, 3 not to buy" in said
    assert {r["Why"] for r in table(tmp_path, "not-buying.csv")} == {"asked not to be contacted"}


def test_erasing_a_person_and_offboarding_delete_the_lists(tmp_path: Path) -> None:
    out, argv = tmp_path / "out", files(tmp_path, [lead()], [proof(lead())])
    said: list[str] = []

    def data(answer: str, *cmd: str) -> int:
        return data_ops.run(["--out", str(out), *cmd, "--tenant", "acme"], say=said.append, ask=lambda _: answer)

    assert data("a@acme.test", "erase") == 1 and "no warehouse found" in said[-1]
    assert run(tmp_path, *argv)[0] == 0
    assert data("a@acme.test", "erase") == 0 and not (out / "lead-check").exists()
    assert any("delete the person from your lead and proof files too" in s for s in said)
    assert run(tmp_path, *argv)[0] == 0
    assert data("acme", "offboard") == 0 and not (out / "lead-check").exists()
    assert f"  deletes {out / 'lead-check'}" in said
