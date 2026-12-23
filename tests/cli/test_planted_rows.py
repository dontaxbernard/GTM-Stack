"""Bad rows planted in otherwise clean files, and how many of them GTM Stack catches.

Each kind of bad row is planted 5 times, on its own, in a file whose other rows are right. The kinds are mistakes
people make in real files, chosen without looking at what the code checks, so some are missed. `SHORT` names those:
a kind that stops being caught fails here, and so does one that starts to be (change its count and the README's,
which is checked below).

Caught means a person is told or the row does no harm:
  import   the record is in a list to work through, is counted as left out or unreadable, or is put right
  signal   the date is not put on the company as news about it
  email    the row's address gets no email (for a person listed twice: gets one, not two)
  sign-up  the row is not handed to a sales rep (for one sent twice: is handed over once)
"""

import copy
import csv
import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from gtm_stack.cli import crm_import
from gtm_stack.data import warehouse
from gtm_stack.email_sending import health
from tests.cli import test_csv_outreach as mail
from tests.cli import test_inbound_run as forms
from tests.cli.test_outbound_send import db, sent_to

N = 5
Table = list[list[str]]
Files = dict[str, Table]
SHORT = {  # how many of the 5 are caught, for each kind that is not caught every time
    "import": {"company: negative headcount": 0, "company: listed twice, name typo and second domain": 0,
               "company: test record": 0,
               "person: listed twice under two ids": 0, "person: linked to another company": 0,
               "deal: negative amount": 0, "deal: won with no amount": 0, "deal: closed before it was created": 0,
               "deal: created in the future": 0, "deal: listed twice under two ids": 0},
    # Only the source's address is read, never the page: a news story about a namesake looks like one about this company.
    "signal": {"source is a news story about another company with the same name": 0},
    "email": {"no-reply address": 0, "address at another company": 0, "test company": 0},
    "sign-up": {"sent in the future": 0},
}  # fmt: skip

HEADERS = {
    "companies": ["Record ID", "Company Name", "Company Domain Name", "Industry", "Country", "Number of Employees",
                  "Company Owner"],
    "contacts": ["Record ID", "Email", "Job Title", "Associated Company IDs"],
    "deals": ["Record ID", "Deal Stage", "Amount", "Create Date", "Close Date", "Associated Company IDs",
              "Is Closed Won"],
}  # fmt: skip
FIRST = ("Alder", "Birch", "Cobalt", "Drift", "Elm", "Fern", "Granite", "Harbor", "Iris", "Juniper")
SECOND = ("Labs", "Works", "Freight", "Health", "Ledger", "Supply", "Systems", "Cloud", "Foods", "Motors")


def clean() -> Files:
    """100 companies, 200 people and 100 deals with nothing wrong."""
    out: Files = {"companies": [], "contacts": [], "deals": []}
    for i in range(100):
        name = f"{FIRST[i % 10]} {SECOND[i // 10]}"
        site = name.lower().replace(" ", "") + ".example"
        out["companies"].append([f"c{i}", name, site, "Software", "US", str(50 + i), f"Rep {i % 4}"])
        out["contacts"] += [[f"p{i}{k}", f"{k}@{site}", "CFO", f"c{i}"] for k in "ab"]
        won = i % 3 == 0
        out["deals"].append([f"d{i}", "Closed Won" if won else "Discovery", str(1000 + i), "2026-03-05",
                             "2026-06-20" if won else "2027-06-20", f"c{i}", str(won).lower()])  # fmt: skip
    return out


def edit(table: str, change: Callable[[int, list[str]], object]) -> Callable[[Files], list[str]]:
    """Spoil 5 rows in place."""
    def plant(files: Files) -> list[str]:
        rows = [files[table][30 + 3 * n] for n in range(N)]  # every third deal is won
        for n, row in enumerate(rows):
            change(n, row)
        return [r[0] for r in rows]

    return plant


def add(table: str, change: Callable[[int, list[str]], object], *, new_id: bool = True) -> Callable[[Files], list[str]]:
    """Add 5 changed copies of rows that are there."""
    def plant(files: Files) -> list[str]:
        rows = [list(files[table][30 + 3 * n]) for n in range(N)]
        for n, row in enumerate(rows):
            row[0] = f"x{n}" if new_id else row[0]
            change(n, row)
        files[table] += rows
        return [r[0] for r in rows]

    return plant


def put(column: int, value: str) -> Callable[[int, list[str]], object]:
    return lambda _, row: row.__setitem__(column, value)


def shift(_: int, row: list[str]) -> None:
    row[1:] = [*row[2:], row[1]]


def respell(row: list[str], *, name: bool = False, site: bool = False) -> None:
    row[1] = row[1][:2] + row[1][3:] if name else row[1]
    row[2] = row[2].replace(".example", ".test") if site else row[2]


IMPORT = {
    "company: no owner": edit("companies", put(6, "")),
    "company: no website": edit("companies", put(2, "")),
    "company: website is not a site": edit("companies", put(2, "see notes")),
    "company: no name": edit("companies", put(1, "")),
    "company: headcount is a word": edit("companies", put(5, "lots")),
    "company: negative headcount": edit("companies", put(5, "-40")),
    "company: values one column off": edit("companies", shift),
    "company: another company's website": edit("companies", lambda n, r: r.__setitem__(2, f"{FIRST[n]}Labs.example")),
    "company: listed twice, name written differently": add("companies", lambda _, r: r.__setitem__(
        1, r[1].upper() + ", Inc.")),
    "company: listed twice, second domain": add("companies", lambda _, r: respell(r, site=True)),
    "company: listed twice, name typo": add("companies", lambda _, r: respell(r, name=True)),
    "company: listed twice, name typo and second domain": add("companies", lambda _, r: respell(r, name=True,
                                                                                                site=True)),
    "company: same record twice": add("companies", lambda *_: None, new_id=False),
    "company: test record": add("companies", lambda n, r: r.__setitem__(slice(1, 3), [f"Test Company {n}",
                                                                                      f"asdf{n}.example"])),
    "person: no email": edit("contacts", put(1, "")),
    "person: address with no @": edit("contacts", put(1, "ana at birch")),
    "person: address with no .com part": edit("contacts", lambda n, r: r.__setitem__(1, f"p{n}@birch")),
    "person: listed twice under two ids": add("contacts", lambda *_: None),
    "person: linked to a company not in the files": edit("contacts", lambda n, r: r.__setitem__(3, f"c90{n}")),
    "person: five companies' people under one id not in the files": edit("contacts", put(3, "c999")),
    "person: one id not in the files, addresses at unlisted companies": edit(
        "contacts", lambda n, r: r.__setitem__(slice(1, 4), [f"p{n}@unlisted{n}.example", "CFO", "c999"])),
    "person: address with a space in it": edit("contacts", lambda n, r: r.__setitem__(1, "ana " + r[1])),
    "person: linked to no company": edit("contacts", lambda n, r: r.__setitem__(slice(1, 4), [f"p{n}@gmail.com", "CFO",
                                                                                              ""])),
    "person: linked to another company": edit("contacts", lambda n, r: r.__setitem__(3, f"c{n}")),
    "deal: linked to a company not in the files": edit("deals", put(5, "c999")),
    "deal: linked to no company": edit("deals", put(5, "")),
    "deal: amount is a word": edit("deals", put(2, "TBD")),
    "deal: negative amount": edit("deals", put(2, "-5000")),
    "deal: won with no amount": edit("deals", put(2, "")),
    "deal: closed before it was created": edit("deals", put(4, "2025-01-01")),
    "deal: created in the future": edit("deals", put(3, "2036-03-05")),
    "deal: date that does not exist": edit("deals", put(3, "2026-02-31")),
    "deal: listed twice under two ids": add("deals", lambda *_: None),
    "deal: same record twice": add("deals", lambda *_: None, new_id=False),
}  # fmt: skip


def imported(folder: Path, files: Files) -> tuple[set[str], int, dict[str, str]]:
    """The record ids a person is shown in the two lists, how many rows the import says it left out or could not read,
    and the company each person ended up at."""
    paths = []
    for name, rows in files.items():
        paths.append(str(folder / f"{name}.csv"))
        with open(paths[-1], "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([HEADERS[name], *rows])
    said: list[str] = []
    assert crm_import.main(["--crm", "csv", "--out", str(folder), "--files", *paths], say=said.append) == 0, said
    out, shown = folder / "crm" / "csv", set()
    for name, columns in (("records_to_fix", ["record_id"]), ("proposed_merges", ["keep_record_id", "merge_record_id"])):
        with (out / f"{name}.csv").open(encoding="utf-8-sig", newline="") as f:
            shown |= {row[c].removeprefix("csv:") for row in csv.DictReader(f) for c in columns}
    told = sum(int(n) for line in said for n in re.findall(r"(?:left out: |unreadable: \S+ in )(\d+)", line))
    conn = warehouse.connect(out / "warehouse.db")
    at = {r["contact_id"].removeprefix("csv:"): r["account_id"].removeprefix("csv:")
          for r in warehouse.rows(conn, "contacts")}  # fmt: skip
    conn.close()
    return shown, told, at


def import_caught(folder: Path, kind: str) -> int:
    files = clean()
    before = {r[0]: r[3] for r in files["contacts"]}
    planted = IMPORT[kind](files)
    shown, told, at = imported(folder, files)
    # Nothing right is flagged: a flagged company that was not planted is the one its copy or its website points to.
    others = shown - set(planted)
    assert len(others) in (0, N) and (not others or kind.startswith(("company: listed", "company: another"))), others
    # A person whose company id is wrong can still be put at the right company, from the address.
    put_right = sum(at.get(i) == before[i] for i in planted
                    if kind.startswith("person:") and "not in the files" in kind)
    assert told <= N
    return max(sum(i in shown for i in planted), told, put_right)


# A company, its website, the day it raised money and where that was read. The company in the CRM is at firmN.example;
# a different company with the same name is at firmN.test.
SIGNAL: dict[str, Callable[[int], str]] = {
    "source is about another company with the same name": lambda n: f"firm{n}.example,2026-11-20,https://firm{n}.test/news",
    "source is about another company with the same name, no website": lambda n: f",2026-11-20,https://firm{n}.test/news",
    "source is a news story about another company with the same name": lambda n: (
        f"firm{n}.example,2026-11-20,https://news.test/firm{n}"),
    "website is another company's with the same name": lambda n: f"firm{n}.test,2026-11-20,https://firm{n}.test/news",
    "date that does not exist": lambda n: f"firm{n}.example,2026-02-31,https://firm{n}.example/news",
    "date in the future": lambda n: f"firm{n}.example,2036-11-20,https://firm{n}.example/news",
}


def signal_caught(folder: Path, kind: str) -> int:
    crm_file = "Company Name,Company Domain Name\n" + "".join(f"Firm{n} Labs,firm{n}.example\n" for n in (*range(N), 9))
    rows = [f"Firm{n} Labs,{SIGNAL[kind](n)}\n" for n in range(N)]
    rows.append("Firm9 Labs,firm9.example,2026-11-20,https://firm9.example/news\n")
    mail.load(folder, "Company,Website,Raised,Source\n" + "".join(rows), companies=crm_file,
              mapping='[csv.fields]\nfunding_at = ["Raised"]\n')  # fmt: skip
    conn = warehouse.connect(folder / "crm" / "csv" / "warehouse.db")
    site = {a["account_id"]: a["domain"] for a in warehouse.rows(conn, "accounts")}
    marked = {site[s["account_id"]] for s in warehouse.rows(conn, "signals")}
    conn.close()
    assert "firm9.example" in marked, "a good signal was lost"
    return N - sum(f"firm{n}.example" in marked for n in range(N))


def lead(n: int, *, company: str | None = None, site: str | None = None, email: str | None = None,
         out: str = "no") -> str:  # fmt: skip
    return ",".join([f"Firm{n} Labs" if company is None else company, f"firm{n}.example" if site is None else site,
                     f"p{n}@firm{n}.example" if email is None else email, "CTO", out]) + "\n"  # fmt: skip


# Each kind's rows, and what else is known of those companies: a deal's stage, or an earlier unsubscribe.
EMAIL: dict[str, tuple[Callable[[int], str], str]] = {
    "opted out in the file": (lambda n: lead(n, out="yes"), ""),
    "on the do-not-email list": (lead, "unsubscribed"),
    "already a customer": (lead, "Closed Won"),
    "in an open deal": (lead, "Proposal"),
    "person listed twice": (lambda n: lead(n) * 2, ""),
    "person listed twice, address in capitals": (lambda n: lead(n) + lead(n, email=f"P{n}@FIRM{n}.example"), ""),
    "no address": (lambda n: lead(n, email=""), ""),
    "address with no @": (lambda n: lead(n, email="ana at firm"), ""),
    "address with no .com part": (lambda n: lead(n, email=f"p{n}@firm{n}"), ""),
    "address with a space in it": (lambda n: lead(n, email=f"ana p{n}@firm{n}.example"), ""),
    "address with a space after it": (lambda n: lead(n, email=f"p{n}@firm{n}.example x"), ""),
    "address with two dots": (lambda n: lead(n, email=f"ana..p{n}@firm{n}.example"), ""),
    "no-reply address": (lambda n: lead(n, email=f"noreply@firm{n}.example"), ""),
    "address at another company": (lambda n: lead(n, email=f"p{n}@other{n}.example"), ""),
    "no company": (lambda n: lead(n, company="", site="", email=f"p{n}@gmail.com"), ""),
    "company with no name": (lambda n: lead(n, company=""), ""),
    "test company": (lambda n: lead(n, company="TEST do not use"), ""),
}


def email_caught(folder: Path, kind: str) -> int:
    row, known = EMAIL[kind]
    good = [f"p{n}@firm{n}.example" for n in (100, 101, 102)]
    rows = mail.LEADS.splitlines(keepends=True)[0] + "".join(map(lead, (100, 101, 102))) + "".join(map(row, range(N)))
    mail.world(folder, rows)
    if known == "unsubscribed":
        conn = db(folder)
        for n in range(N):
            health.record(conn, "acme", "gmail", "unsubscribe", address=f"p{n}@firm{n}.example")
        conn.close()
    elif known:
        mail.load(folder, rows, deals="Deal Name,Stage,Amount,Company,Website\n" + "".join(
            f"D{n},{known},5,Firm{n} Labs,firm{n}.example\n" for n in range(N)))  # fmt: skip
    assert mail.plan(folder, *mail.ALLOW)[0] == 0
    twice = "twice" in kind
    # The yes must name how many emails are ready, so read that first, as a person does.
    offered = re.search(r"(\d+) ready", mail.send(folder)[1])
    assert offered
    sent = sent_to(mail.send(folder, answer=f"yes {offered[1]}")[2])
    assert set(good) <= set(sent), "a good lead got no email"
    bad = [a.lower() for a in sent if a not in good]
    assert not twice or len(set(bad)) == N, "a person listed twice got no email at all"
    return N - (len(bad) - len(set(bad)) if twice else len(bad))


PRICE = "What does pricing look like for 50 seats?"


def sign_up(n: int, email: str | None = None, message: str = PRICE, trap: str = "", when: str = "") -> str:
    when = when or f"2026-12-06T03:0{n}:00Z"
    return f"{when},{f'jo@new{n}.example' if email is None else email},{message},{trap}\n"


SIGN_UP: dict[str, Callable[[int], str]] = {
    "bot that filled the hidden field": lambda n: sign_up(n, trap="http://x.test"),
    "no address": lambda n: sign_up(n, email=""),
    "address with no @": lambda n: sign_up(n, email="jo at new"),
    "address with no .com part": lambda n: sign_up(n, email=f"jo@new{n}"),
    "link spam": lambda n: sign_up(n, message="We rank your site first on search http://seo.test"),
    "agency pitch": lambda n: sign_up(n, message="We offer outsourced development services for your team"),
    "link spam that mentions pricing": lambda n: sign_up(
        n, message="We rank your site first. What is your pricing? http://seo.test"),
    "agency pitch that mentions pricing": lambda n: sign_up(
        n, message="We offer outsourced development and our pricing is low"),
    "ranking pitch that asks for a price": lambda n: sign_up(
        n, message="We can improve your rankings. How much is your ad budget?"),
    "job seeker": lambda n: sign_up(n, message="I want to apply for a job and my resume is attached"),
    "customer who needs support": lambda n: sign_up(n, message="I can't log in to my account"),
    "someone testing the form": lambda n: sign_up(n, email=f"test{n}@test.example", message="test"),
    "no message": lambda n: sign_up(n, message=""),
    "same row twice": lambda n: sign_up(n) * 2,
    "same person again an hour later": lambda n: sign_up(n) + sign_up(n, when=f"2026-12-06T04:0{n}:00Z"),
    "unreadable time": lambda n: sign_up(n, when="last Tuesday"),
    "sent in the future": lambda n: sign_up(n, when=f"2031-12-06T03:0{n}:00Z"),
}


def sign_up_caught(folder: Path, kind: str) -> int:
    fake = forms.setup(folder, calendar=False)
    export = folder / "form.csv"
    export.write_text("Date,Email,Message,trap\n" + sign_up(9, email="kim@good.example")
                      + "".join(map(SIGN_UP[kind], range(N))), encoding="utf-8")  # fmt: skip
    code, _ = forms.run(folder, fake, "--csv", str(export), "--sdr", "hubspot:owner:9", "--time-column", "Date",
                        "--email-column", "Email", "--message-column", "Message", "--honeypot-column", "trap")  # fmt: skip
    assert code == 0
    packets = json.loads((folder / "inbound" / "hubspot" / "packets.json").read_text(encoding="utf-8"))
    emails = [p["email"] for p in packets]
    assert "kim@good.example" in emails, "the good sign-up did not reach a rep"
    twice, bad = kind.startswith("same"), [e for e in emails if e != "kim@good.example"]
    assert not twice or len(set(bad)) == N, "a person who signed up twice reached no rep"
    return N - (len(bad) - len(set(bad)) if twice else len(bad))


STEPS: dict[str, tuple[Mapping[str, object], Callable[[Path, str], int]]] = {
    "import": (IMPORT, import_caught), "signal": (SIGNAL, signal_caught), "email": (EMAIL, email_caught), "sign-up": (SIGN_UP, sign_up_caught),
}  # fmt: skip


@pytest.mark.parametrize("step, kind", [(s, k) for s, (kinds, _) in STEPS.items() for k in kinds])
def test_planted_rows_are_caught(tmp_path: Path, step: str, kind: str) -> None:
    assert STEPS[step][1](tmp_path, kind) == SHORT[step].get(kind, N)


def test_clean_files_raise_nothing(tmp_path: Path) -> None:
    files = clean()
    shown, told, at = imported(tmp_path, copy.deepcopy(files))
    assert not shown and told == 0 and at == {r[0]: r[3] for r in files["contacts"]}


# --- right rows that look odd: none may be held back ----------------------------------------------------------------

ODD_ADDRESS = ("Ana Ruiz <{}>", "mailto:{}", "{}; other@else.example", "{} (work)", " {} ")
SHORT_MESSAGE = ("Can we buy 50 seats?", "We need 20 licenses.", "Ready to purchase for a team of 12", "How do we get started?",
                 "Please call me")  # fmt: skip


def test_an_oddly_written_address_is_still_emailed(tmp_path: Path) -> None:
    rows = "".join(lead(n, email=form.format(f"p{n}@firm{n}.example")) for n, form in enumerate(ODD_ADDRESS))
    rows += lead(8, email="pat.o'neil@firm8.example")
    mail.world(tmp_path, mail.LEADS.splitlines(keepends=True)[0] + rows)
    mail.plan(tmp_path, *mail.ALLOW)
    want = {f"p{n}@firm{n}.example" for n in range(N)} | {"pat.o'neil@firm8.example"}
    assert set(sent_to(mail.send(tmp_path, answer="yes 6")[2])) == want


def test_a_signal_from_the_news_or_the_companys_own_site_is_kept(tmp_path: Path) -> None:
    sources = ("https://news.test/a", "https://blog.firm1.example/a", "", "Web form", "https://linkedin.com/company/firm4")
    rows = "".join(f"Firm{n} Labs,firm{n}.example,2026-11-20,{s}\n" for n, s in enumerate(sources))
    mail.load(tmp_path, "Company,Website,Raised,Source\n" + rows, mapping='[csv.fields]\nfunding_at = ["Raised"]\n')
    conn = warehouse.connect(tmp_path / "crm" / "csv" / "warehouse.db")
    assert len(warehouse.rows(conn, "signals")) == N
    conn.close()


def test_a_buyers_short_message_reaches_a_rep(tmp_path: Path) -> None:
    fake = forms.setup(tmp_path, calendar=False)
    export = tmp_path / "form.csv"
    export.write_text("Date,Email,Message,trap\n" + "".join(sign_up(n, message=m) for n, m in enumerate(SHORT_MESSAGE)),
                      encoding="utf-8")  # fmt: skip
    forms.run(tmp_path, fake, "--csv", str(export), "--sdr", "hubspot:owner:9", "--time-column", "Date",
              "--email-column", "Email", "--message-column", "Message", "--honeypot-column", "trap")  # fmt: skip
    packets = json.loads((tmp_path / "inbound" / "hubspot" / "packets.json").read_text(encoding="utf-8"))
    assert {p["email"] for p in packets} == {f"jo@new{n}.example" for n in range(N)}


def test_the_readme_gives_these_counts() -> None:
    text = (crm_import.ROOT / "README.md").read_text(encoding="utf-8")
    for step, (kinds, _) in STEPS.items():
        assert set(SHORT[step]) <= set(kinds)
        caught = sum(SHORT[step].get(kind, N) for kind in kinds)
        assert f"{caught} of {len(kinds) * N} planted bad {step} rows caught" in text
