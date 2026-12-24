"""Emailing people from CSV files, end to end: csv-import, outbound-run, outbound-send, with Gmail faked."""

import json
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import outbound
from gtm_stack.cli import crm_import, outbound_run, outbound_send
from gtm_stack.crm import ImportFailed, csv_send
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import warehouse
from gtm_stack.email_sending import health
from gtm_stack.outbound import own_copy
from tests.cli.test_outbound_send import ENV, NOW, Fake, db, later, sent_to
from tests.connections.test_integrations import APOLLO_OK, on
from tests.connections.test_integrations import ENV as KEYS
from tests.connections.test_integrations import Fake as Enrichment
from tests.email_sending import test_mail as tm

LEADS = """Company,Website,Email,Job Title,Unsubscribed
Birch Labs,birch.example,ana@birch.example,CTO,no
Birch Labs,birch.example,ben@birch.example,,
Cedar Co,cedar.example,cy@cedar.example,CEO,2026-11-02
Dune Inc,dune.example,di@dune.example,CFO,No
"""
COPY = '''
[[email]]
day = 0
subject = "A question for {account}"
body = """
Hi, do you still run the {account} vans yourselves?

As {role}, you would know."""

[[email]]
day = 3
subject = "Following up"
body = "Any thoughts?"

[[email]]
day = 7
subject = "Last note"
body = "I will leave it here."
'''
ALLOW = ("--allow-stale",)


def world(out: Path, leads: str = LEADS, *, copy: str = COPY, mapping: str | None = None) -> None:
    """One lead list imported, and Gmail connected for the business `acme`."""
    out.mkdir(exist_ok=True)
    load(out, leads, mapping=mapping)
    (out / "emails.toml").write_text(copy, encoding="utf-8")
    conn = db(out)
    warehouse.migrate(conn)
    tm.on(conn, "gmail", **tm.LIVE)
    conn.close()


def load(out: Path, leads: str = LEADS, *, mapping: str | None = None, **more: str) -> list[str]:
    paths, said = [], list[str]()
    for name, body in {"leads": leads, **more}.items():
        paths.append(out / f"{name}.csv")
        paths[-1].write_text(body, encoding="utf-8")
    args = ["--crm", "csv", "--out", str(out), "--files", *map(str, paths)]
    if mapping is not None:
        (out / "map.toml").write_text(mapping, encoding="utf-8")
        args += ["--mapping", str(out / "map.toml")]
    assert crm_import.main(args, say=said.append) == 0, said
    return said


def plan(out: Path, *args: str, copy: bool = True) -> tuple[int, str]:
    said: list[str] = []
    argv = ["--crm", "csv", "--out", str(out), "--tenant", "acme", *args]
    code = outbound_run.main(argv + (["--copy", str(out / "emails.toml")] if copy else []), env=KEYS,
                             transport=Enrichment(APOLLO_OK), say=said.append)  # fmt: skip
    return code, "\n".join(said)


def send(out: Path, *args: str, answer: str = "", tty: bool = True) -> tuple[int, str, Fake]:
    said: list[str] = []
    fake = Fake()
    code = outbound_send.main(["--tenant", "acme", "--crm", "csv", "--out", str(out), *args], env=ENV, transport=fake,
                              say=said.append, ask=lambda _: answer, interactive=lambda: tty)  # fmt: skip
    return code, "\n".join(said), fake


def leads(out: Path) -> Any:
    return json.loads((out / "outbound" / "csv" / "plan.json").read_text(encoding="utf-8"))["leads"]


def test_a_lead_list_is_emailed_in_the_businesss_own_words_after_a_yes(tmp_path: Path) -> None:
    world(tmp_path)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 0 and "outbound-run: csv: 4 contacts, 4 leads" in text and "(leads-row-2)" in text
    raw = (tmp_path / "outbound" / "csv" / "plan.json").read_text(encoding="utf-8")
    assert "@" not in raw and "leads-row" not in raw
    code, text, fake = send(tmp_path, answer="yes 3")
    assert code == 0, text
    assert sorted(sent_to(fake)) == ["ana@birch.example", "ben@birch.example", "di@dune.example"]
    assert "Subject: A question for Birch Labs\n\nHi, do you still run the Birch Labs vans yourselves?\n\nAs CTO," in text
    assert "As a leader there, you would know." in text
    assert "contact csv:" in text and "(leads-row-4): they opted out in the files, on one of their records" in text
    assert all(r.url.startswith("https://") and "hubapi" not in r.url for r in fake.sent)
    kept = next((tmp_path / "outbound" / "csv" / "sends").glob("*.json")).read_text(encoding="utf-8")
    assert "@birch" not in kept
    code, text, fake = send(tmp_path, answer="yes 3")
    assert sent_to(fake) == [] and "nothing to send" in text


def test_the_next_file_with_the_same_name_is_other_people(tmp_path: Path) -> None:
    world(tmp_path)
    plan(tmp_path, *ALLOW)
    assert send(tmp_path, answer="yes 3")[0] == 0
    lead_file = "Company,Email,Opt out\nElm Ltd,ed@elm.example,no\nBirch Labs,ana@birch.example,no\n"
    with pytest.raises(AssertionError, match="part way through"):
        load(tmp_path, lead_file)
    files = ["--files", str(tmp_path / "leads.csv")]
    assert crm_import.main(["--crm", "csv", "--out", str(tmp_path), "--end-follow-ups", *files], say=lambda _: None) == 0
    plan(tmp_path, *ALLOW)
    code, _text, fake = send(tmp_path, answer="yes 1")
    assert code == 0 and sent_to(fake) == ["ed@elm.example"]  # row 2 again, but not Ana


def test_follow_ups_go_out_from_the_files_too(tmp_path: Path) -> None:
    world(tmp_path)
    plan(tmp_path, *ALLOW)
    assert send(tmp_path, answer="yes 3")[0] == 0
    later(tmp_path, 3)
    code, text, fake = send(tmp_path, "--follow-ups", answer="yes 3")
    assert code == 0 and len(sent_to(fake)) == 3 and "Subject: Following up" in text


def test_the_do_not_email_list_and_deals_hold_for_a_file(tmp_path: Path) -> None:
    world(tmp_path)
    load(tmp_path, deals="Deal Name,Stage,Amount,Company,Website\nA,Closed Won,5,Dune Inc,dune.example\n")
    conn = db(tmp_path)
    health.record(conn, "acme", "gmail", "unsubscribe", address="ana@birch.example")
    conn.close()
    _code, text = plan(tmp_path, *ALLOW)
    assert "stopped at: suppressed 1" in text and len(leads(tmp_path)) == 3
    _code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == ["ben@birch.example"] and "do-not-email list" in text


def test_a_person_in_no_known_company_is_left_out(tmp_path: Path) -> None:
    world(tmp_path, "Company,Email,Opt out\nBirch,ana@birch.example,no\n,joe@gmail.com,no\n")
    _code, text = plan(tmp_path, *ALLOW)
    assert "stopped at: unknown_account 1" in text


@pytest.mark.parametrize("header, cell, out", [
    ("Email Opt Out", "1", True), ("Email Opt Out", "0", False), ("Opted out of email: News", "TRUE", True),
    ("Unsubscribed from all email", "", False), ("Do Not Contact", "maybe", True), ("DNC", "N/A", False),
    ("Unsubscribe Date", "2026-01-01", True), ("Email Opt-In", "no", True), ("Email Opt-In", "yes", False),
    ("Marketing consent", "", False), ("Lead Status", "Unsubscribed", True), ("Lead Status", "Do not contact", True),
    ("Notes", "asked how to unsubscribe a colleague", False), ("Email Opt-In", "withdrawn", True),
    ("Consent date", "2026-01-02", False), ("Subscribed", "Subscribed (single opt-in)", False),
    ("Lead Status", "Do Not Contact - legal", True), ("Status", "Unsubscribed from all", True),
    ("Don't email", "yes", True), ("Subscription Status", "Not subscribed", True),
])  # fmt: skip
def test_what_counts_as_an_opt_out(header: str, cell: str, out: bool) -> None:
    assert csv_send.opted_out(["Email", header], ["a@b.example", cell]) is out


def test_an_opt_out_on_any_row_of_any_file_counts(tmp_path: Path) -> None:
    world(tmp_path, "Company,Email\nBirch Labs,ana@birch.example\nCedar,cy@cedar.example\nDune,di@dune.example\n")
    load(tmp_path, (tmp_path / "leads.csv").read_text(encoding="utf-8"),
         old="Email,Unsubscribed\nANA@birch.example; x@birch.example,yes\ncy@cedar.example,no\n,yes\n")  # fmt: skip
    plan(tmp_path, *ALLOW)
    code, text, fake = send(tmp_path)
    assert code == 1 and "leads.csv has no opt-out column" in text and fake.sent == []  # Dune is in no other file
    code, text, fake = send(tmp_path, "--no-opt-out-column", answer="yes 2")
    assert code == 0 and sorted(sent_to(fake)) == ["cy@cedar.example", "di@dune.example"]


MESSY = "Company,Website,Email,Job Title,Unsubscribed,Notes\n"
BEN = "Birch Labs,birch.example,ben@birch.example,CTO,no,\n"


@pytest.mark.parametrize("rows, more", [
    # An unquoted comma: the row can't be loaded, but it names Ana and she may have opted out on it.
    ("Birch Labs,birch.example,ana@birch.example,CTO,yes,call, later\nBirch Labs,birch.example,ana@birch.example,,no,\n",
     {}),
    # Her address is in another column of the row that opted out, or beside another in one cell.
    ("Birch Labs,birch.example,ana@birch.example,,no,\nBirch Labs,,x@birch.example,,yes,was ana@birch.example.\n", {}),
    ("Birch Labs,birch.example,ana@birch.example,,no,\nBirch Labs,,x@birch.example|ana@birch.example,,yes,\n", {}),
    # Her company opted out, by website or by name.
    ("Birch Labs,birch.example,ana@birch.example,,no,\n",
     {"companies": "Company Name,Website,Do Not Contact\nBirch,www.birch.example,yes\nElm,elm.example,no\n"}),
    ("Birch Labs,birch.example,ana@birch.example,,no,\n",
     {"companies": "Company Name,Industry,Do Not Contact\n\"Birch Labs, Inc.\",Software,yes\n"}),
])  # fmt: skip
def test_an_opt_out_in_a_messy_file_still_counts(tmp_path: Path, rows: str, more: dict[str, str]) -> None:
    world(tmp_path)
    other = "Cedar,cedar.example,cy@cedar.example,CEO,no,\n"
    load(tmp_path, MESSY + rows + other, **more)
    plan(tmp_path, *ALLOW)
    _code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == ["cy@cedar.example"] and "opted out of email in the files" in text


def test_a_customer_is_never_mailed_from_another_row(tmp_path: Path) -> None:
    world(tmp_path)
    load(tmp_path, MESSY + "Old Co,old.example,ana@old.example,,no,\nWon Co,won.example,ana@old.example,,no,\n"
         "Birch,birch.example,ben@birch.example,,no,\nCedar,cedar.example,cy@cedar.example,,no,\n",
         deals="Deal Name,Stage,Amount,Company,Website\nA,Closed Won,5,Won Co,won.example\n"
         "B,Closed Won,5,Birch Holdings,birch.example\n")  # fmt: skip
    _code, text = plan(tmp_path, *ALLOW)
    assert "suppressed 2" in text
    _code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == ["cy@cedar.example"]


def test_a_big_company_is_finished_over_days_and_one_bad_title_drops_one_person(tmp_path: Path) -> None:
    people = "".join(f"Birch Labs,birch.example,p{i}@birch.example,CTO,no,\n" for i in range(5))
    world(tmp_path, MESSY + people + "Birch Labs,birch.example,q@birch.example,Founder @ Birch,no,\n"
          "Birch Labs,birch.example,r@birch.example,CTO r@birch.example,no,\n")  # fmt: skip
    _code, text = plan(tmp_path, *ALLOW)
    assert len(leads(tmp_path)) == 6 and "(leads-row-7): its sequence fails the copy checks" in text
    assert "@" not in json.dumps(leads(tmp_path))
    gone: list[str] = []
    for n in (3, 3):
        _code, _text, fake = send(tmp_path, answer=f"yes {n}")
        gone += sent_to(fake)
        conn = db(tmp_path)
        with conn:
            conn.execute("UPDATE email_sends SET at = '2026-01-01T00:00:00Z'")
        conn.close()
    assert len(set(gone)) == 6


def test_a_renamed_company_is_no_reason_for_a_second_first_email(tmp_path: Path) -> None:
    world(tmp_path, MESSY + BEN)
    plan(tmp_path, *ALLOW)
    assert send(tmp_path, answer="yes 1")[0] == 0
    conn = db(tmp_path)
    with conn:
        conn.execute("UPDATE email_sends SET at = '2026-01-01T00:00:00Z'")
    conn.close()
    load(tmp_path, MESSY + BEN.replace("Birch Labs", "Birch Works"))
    plan(tmp_path, *ALLOW)
    _code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == [] and "this address was emailed before" in text


def change(out: Path) -> None:
    (out / "leads.csv").write_text(LEADS.replace("2026-11-02", ""), encoding="utf-8")


def new_mapping(out: Path) -> None:
    (out / "map.toml").write_text('[csv.fields]\nemail = ["Email", "Company"]\n', encoding="utf-8")


@pytest.mark.parametrize("break_it, why", [
    (change, "leads.csv changed or moved since the CSV import"),
    (lambda out: (out / "leads.csv").unlink(), "leads.csv changed or moved since the CSV import"),
    (new_mapping, "the mapping file changed since the CSV import"),
    (lambda out: (out / "crm" / "csv" / "import.json").unlink(), "no CSV import in the last 24 hours"),
    (lambda out: (out / "crm" / "csv" / "import.json").write_text(""), "no CSV import in the last 24 hours"),
    (lambda out: (out / "outbound" / "csv" / "plan.json").unlink(), "--tenant acme --copy <your emails file>"),
])  # fmt: skip
def test_files_that_changed_since_the_import_send_nothing(tmp_path: Path, break_it: Callable[[Path], Any],
                                                          why: str) -> None:  # fmt: skip
    world(tmp_path, mapping='[csv.fields]\nemail = ["Email"]\n')
    plan(tmp_path, *ALLOW)
    break_it(tmp_path)
    code, text, fake = send(tmp_path, answer="yes 3")
    assert code == 1 and why in text and fake.sent == [] and "@" not in text


def test_no_record_of_the_files_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ImportFailed, match="no record of the CSV files"):
        csv_send.recipients(tmp_path, [], [])


def test_an_old_import_is_refused(tmp_path: Path) -> None:
    world(tmp_path)
    path = tmp_path / "crm" / "csv" / "import.json"
    old = json.loads(path.read_text(encoding="utf-8")) | {"made_at": (NOW - timedelta(hours=25)).isoformat()}
    path.write_text(json.dumps(old), encoding="utf-8")
    code, text = plan(tmp_path, *ALLOW)
    assert code == 1 and "no CSV import in the last 24 hours" in text


def test_a_list_nobody_verified_needs_the_override(tmp_path: Path) -> None:
    world(tmp_path)
    code, text = plan(tmp_path)
    assert code == 1 and "add ARGS=--allow-stale" in text and "(leads-row-2)" in text


def test_a_long_list_warns_briefly(tmp_path: Path) -> None:
    world(tmp_path, MESSY + "".join(f"Co {i},c{i}.example,a@c{i}.example,,no,\n" for i in range(25)))
    code, text = plan(tmp_path, *ALLOW)
    assert code == 0 and text.count("  warning: ") == 20 and "and 5 more warnings like these" in text


def test_signal_dates_in_a_file_work_as_in_a_crm(tmp_path: Path) -> None:
    at = (NOW - timedelta(days=3)).strftime("%Y-%m-%d")
    signal = f"Company,Website,Email,Raised,Opt out\nBirch Labs,birch.example,ana@birch.example,{at},no\n"
    world(tmp_path, signal, mapping='[csv.fields]\nfunding_at = ["Raised"]\n')
    conn = db(tmp_path)
    on(conn, "apollo", Enrichment(APOLLO_OK))
    conn.close()
    code, text = plan(tmp_path, "--paid-lookups", *ALLOW, copy=False)
    assert code == 0 and "1 signals, 1 leads" in text
    code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == ["ana@birch.example"] and "congrats on the round" in text


def test_a_list_with_no_signals_says_to_write_the_emails(tmp_path: Path) -> None:
    world(tmp_path)
    code, text = plan(tmp_path, copy=False)
    assert code == 1 and "--copy emails.toml" in text


@pytest.mark.parametrize("copy, why", [
    ("[[email", "is not valid TOML"), ("x = 1", "needs three [[email]] tables"), ("email = 5", "needs three"),
    (COPY.replace('"Last note"', "5"), "needs three"),
    (COPY.replace("day = 7", "day = 2"), "it needs 3 emails, days rising from 0"),
    (COPY.replace("{role}", "{first_name}"), "only {account} and {role}"),
    (COPY.replace("{account}", "you"), "must name the company"),
    (COPY.replace("Any thoughts?", "See https://birch.example"), "can't hold links"),
    (COPY.replace("{role}", "you\\tthere"), "can't hold links, email addresses or tabs"),
])  # fmt: skip
def test_emails_that_fail_a_check_say_what_to_fix(tmp_path: Path, copy: str, why: str) -> None:
    world(tmp_path, copy=copy)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 1 and why in text and not (tmp_path / "outbound" / "csv").exists()


def test_a_copy_file_that_is_not_there(tmp_path: Path) -> None:
    with pytest.raises(own_copy.BadCopy, match=r"gone\.toml can't be read"):
        own_copy.load(tmp_path / "gone.toml")


def test_options_that_do_not_go_together(tmp_path: Path) -> None:
    for main, args in ((outbound_run.main, ["--crm", "hubspot", "--copy", "x"]),
                       (outbound_send.main, ["--tenant", "a", "--crm", "csv", "--mapping", "x"]),
                       (outbound_send.main, ["--tenant", "a", "--crm", "hubspot", "--no-opt-out-column"])):  # fmt: skip
        with pytest.raises(SystemExit):
            main([*args, "--out", str(tmp_path)])


def test_ids_stay_the_same_and_one_person_is_one_contact() -> None:
    def company(i: str, name: str, domain: str) -> dict[str, Any]:
        return {"account_id": f"csv:{i}", "name": name, "domain": domain}

    def person(i: str, account: str, digest: str) -> dict[str, Any]:
        return {"contact_id": f"csv:{i}", "account_id": account, "email_hash": digest * 64, "role": None}

    out = csv_send.stable({
        "accounts": [company("1", "Birch", "g.example"), company("2", "Cedar", "g.example"),
                     company("3", "birch", "g.example"), company("4", "", ""), company("5", "", "")],
        "contacts": [person("a", "csv:1", "a"), person("b", "csv:3", "a"), person("c", "", "c")],
        "opportunities": [],
    }, outbound.in_a_deal)  # fmt: skip
    assert [a["row"] for a in out["accounts"]] == ["csv:1", "csv:2", "csv:4", "csv:5"]
    assert len({a["account_id"] for a in out["accounts"]}) == 4
    assert [(c["row"], c["contact_id"]) for c in out["contacts"]] == [("csv:a", "csv:" + "a" * 16),
                                                                      ("csv:c", "csv:" + "c" * 16)]  # fmt: skip
    assert out["contacts"][0]["account_id"] == out["accounts"][0]["account_id"] and out["contacts"][1]["account_id"] == ""
    said: list[str] = []
    csv_send.naming(said.append, out)(f"account csv:{'f' * 16} and contact csv:{'a' * 16}")
    assert said == [f"account csv:{'f' * 16} and contact csv:{'a' * 16} (a)"]


def test_the_mapping_digest_changes_with_the_mapping() -> None:
    assert fieldmap.default("csv").digest() != fieldmap.parse({"csv": {"fields": {"email": ["E"]}}}, "csv").digest()


@pytest.mark.parametrize("header, cells, want", [
    ("Company,Website,Email,First Name,Last Name", "Birch,birch.example,a@birch.example,Ana,Ruiz", {"Ana Ruiz"}),
    ("Company,Website,Email,Name", "Birch,birch.example,a@birch.example,Ana Ruiz", {"Ana Ruiz"}),
    ("Company,Website,Email,Full Name,First Name", "Birch,birch.example,a@birch.example,,Ana", {"Ana"}),
    ("Company,Website,Email,Contact Name", "Birch,birch.example,,Ana Ruiz", None),
    ("Company,Website,Email", "Birch,birch.example,a@birch.example", None),
    ("Name,Website,Email,Full Name", "Birch,birch.example,a@birch.example", None),  # Name is the company's here
])  # fmt: skip
def test_peoples_names_are_read_only_from_their_own_columns(tmp_path: Path, header: str, cells: str,
                                                            want: set[str] | None) -> None:  # fmt: skip
    load(tmp_path, f"{header}\n{cells}\n")
    assert list(csv_send.names(tmp_path / "crm" / "csv").values()) == ([want] if want else [])


def test_a_long_note_without_a_space_is_read_at_once_and_hides_no_address() -> None:
    note = "x" * 200_000
    start = time.monotonic()
    assert csv_send.IN_TEXT.findall(note) == []
    assert csv_send.IN_TEXT.findall(f"{note} ana@birch.example|bo@cedar.example.") == ["ana@birch.example", "bo@cedar.example"]
    assert time.monotonic() - start < 5  # before, one such cell took minutes
    longest = f"{'a' * 64}@birch.example"
    assert csv_send.IN_TEXT.findall(longest) == [longest]
