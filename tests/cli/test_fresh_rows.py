"""Bad rows written after the rules in `test_planted_rows.py` were finished: 41 kinds, by the same author.

The first run caught 128 of the 205 rows and held 9 of the 15 buyers. The rules were then fixed for what it missed, so
this file now guards those fixes, like `test_planted_rows.py`, and its score is no longer a fair one.
`test_fresh_rows_2.py` is the set nothing was tuned on. Caught means the same as in `test_planted_rows.py`.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from gtm_stack.cli import crm_import
from gtm_stack.data import warehouse
from tests.cli import test_csv_outreach as mail
from tests.cli import test_inbound_run as forms
from tests.cli import test_planted_rows as known
from tests.cli.test_outbound_send import sent_to

N = known.N
MISSED: dict[str, dict[str, int]] = {"import": {}, "signal": {}, "email": {}, "sign-up": {}}

add, edit, put = known.add, known.edit, known.put
IMPORT: dict[str, Callable[[known.Files], list[str]]] = {
    "company: name is a web address": edit("companies", lambda n, r: r.__setitem__(1, f"https://www.{r[2]}")),
    "company: name and website swapped": edit("companies", lambda n, r: r.__setitem__(slice(1, 3), [r[2], r[1]])),
    "company: phone number as headcount": edit("companies", lambda n, r: r.__setitem__(5, f"303555010{n}")),
    "company: website is a mail provider": edit("companies", put(2, "gmail.com")),
    "company: website is its social page": edit("companies", lambda n, r: r.__setitem__(2, f"facebook.com/firm{n}")),
    "company: listed twice, 'The' in front": add("companies", lambda _, r: r.__setitem__(1, "The " + r[1])),
    "company: placeholder name": edit("companies", put(1, "TBD")),
    "company: headcount of zero point five": edit("companies", put(5, "0.5")),
    "person: comma for a dot": edit("contacts", lambda _, r: r.__setitem__(1, r[1].replace(".example", ",example"))),
    "person: placeholder address": edit("contacts", lambda n, r: r.__setitem__(1, f"none{n}@none.example")),
    "person: misspelled company in the address": edit("contacts", lambda _, r: r.__setitem__(
        1, r[1].split("@")[0] + "@" + r[1].split("@")[1][0] + r[1].split("@")[1][2:])),
    "person: phone number for an address": edit("contacts", lambda n, r: r.__setitem__(1, f"303-555-010{n}")),
    "person: two people in one address cell": edit("contacts", lambda n, r: r.__setitem__(1, f"{r[1]}{n}bo@bo.example")),
    "deal: a thousand times too big": edit("deals", lambda _, r: r.__setitem__(2, r[2] + "000")),
    "deal: won with no close date": edit("deals", put(4, "")),
    "deal: lost by its stage, won by its tick box": edit("deals", lambda _, r: r.__setitem__(
        slice(1, 7), ["Closed Lost", *r[2:6], "true"])),
    "deal: dated 1926": edit("deals", put(3, "1926-03-05")),
    "deal: open, and due to close years ago": edit("deals", lambda _, r: r.__setitem__(
        slice(1, 7), ["Discovery", r[2], "2022-01-05", "2022-03-05", r[5], "false"])),
    "deal: listed twice, close date a week apart": add("deals", put(4, "2026-06-27")),
}  # fmt: skip
SIGNAL: dict[str, Callable[[int], str]] = {
    "source is a wire story": lambda n: f"firm{n}.example,2026-11-20,https://wire.test/2026/firm{n}-raises",
    "source is an unrelated company's site": lambda n: f"firm{n}.example,2026-11-20,https://acme{n}.test/blog",
    "source only starts with the company's site": lambda n: f"firm{n}.example,2026-11-20,https://firm{n}.example.news.test/a",
    "date in words": lambda n: f"firm{n}.example,last month,https://firm{n}.example/news",
    "source in brackets after a name": lambda n: f"firm{n}.example,2026-11-20,The Paper (https://paper.test/firm{n})",
}
lead = known.lead
EMAIL: dict[str, Callable[[int], str]] = {
    "address ends .con": lambda n: lead(n, email=f"p{n}@firm{n}.con"),
    "letters swapped in the address": lambda n: lead(n, email=f"p{n}@frim{n}.example"),
    "placeholder address": lambda n: lead(n, email=f"none{n}@none.example"),
    "opted out on one of two rows": lambda n: lead(n) + lead(n, out="yes"),
    "opted out in other words": lambda n: lead(n, out=("TRUE", "x", "Y", "1", "opted out")[n]),
    "postmaster": lambda n: lead(n, email=f"postmaster@firm{n}.example"),
    "practice company": lambda n: lead(n, company=("Test Account", "DEMO COMPANY", "asdf", "Dummy Corp", "zz test")[n]),
}
# Each kind's five messages; `|` parts the address from the message where the address is what is wrong.
SIGN_UP: dict[str, tuple[str, ...]] = {
    "selling marketing": (
        "Happy to run a no-cost audit of your ads account, then talk price.",
        "Your competitors are winning on social media. Let us fix that with a monthly plan from us.",
        "Our influencer network can promote your product. Shall I send the rate card?",
        "Get 500 new leads every month without lifting a finger. Reply for a quote.",
        "I'm a freelance copywriter. My day rate is reasonable and I have a free slot next week."),
    "selling staff or software": (
        "Skip the hiring hassle, our remote engineers start Monday. Ask for a price list.",
        "I'd like fifteen minutes to walk you through our payroll platform.",
        "We are a certified cloud partner and can migrate your servers for a fixed fee.",
        "Has your team looked at AI phone agents? Ours costs less than one hire. Demo?",
        "Following up on my last note about our security training, any interest in a trial?"),
    "selling goods or money": (
        "Wholesale office chairs at factory cost, delivery included. How many do you need?",
        "You have been pre-approved for a line of credit. What is your monthly budget?",
        "Branded water bottles for your next event, see how low our price goes.",
        "Selling a list of dental offices with phone numbers, $99 today.",
        "We insure small businesses. What do you pay now? We will beat the price."),
    "scam": (
        "CONGRATULATIONS you have won a gift card, confirm your price now",
        "I am a lawyer with an inheritance for you, reply for the cost of release",
        "Your domain expires tomorrow. Pay the renewal fee here",
        "Earn $500 a day from home, free trial",
        "Invest now and double your coins, ask for our plans"),
    "looking for work": (
        "Is the account executive role still open?", "I'm graduating in May and would like to join your sales team.",
        "Please find my CV attached for the demo engineer position.", "Do you take interns over the summer?",
        "Ten years in sales, looking for my next job. Can we talk?"),
    "not a buyer": (
        "Please delete my data under GDPR.", "I'm writing a school report on software companies.",
        "Your emails keep coming, take me off the list.", "This is the building manager about Tuesday's fire drill.",
        "I'd like to invite your CEO to speak at our conference."),
    "keyboard mashing": ("asdf asdf", "sdkfjh", "...", "1234", "hhhhh"),
    "address nobody reads": tuple(f"{a}@new{n}.example|How much is it?" for n, a in enumerate(
        ("no-reply", "donotreply", "mailer-daemon", "bounces", "postmaster"))),
    "address with a typing mistake": tuple(f"{a}|How much is it?" for a in (
        "jo@@new0.example", "jo@new1..example", "jo new2.example", "jo@new3,example", "@new4.example")),
    "received long before today": tuple("How much is it?" for _ in range(N)),
}  # fmt: skip


def import_caught(folder: Path, kind: str) -> int:
    files = known.clean()
    planted = IMPORT[kind](files)
    shown, told, _ = known.imported(folder, files)
    return min(N, max(sum(i in shown for i in planted), told))


def signal_caught(folder: Path, kind: str) -> int:
    rows = "".join(f'Firm{n} Labs,{SIGNAL[kind](n)}\n' for n in range(N))
    mail.load(folder, "Company,Website,Raised,Source\n" + rows, mapping='[csv.fields]\nfunding_at = ["Raised"]\n')
    conn = warehouse.connect(folder / "crm" / "csv" / "warehouse.db")
    found = len(warehouse.rows(conn, "signals"))
    conn.close()
    return N - found


def email_caught(folder: Path, kind: str) -> int:
    good = {f"p{n}@firm{n}.example" for n in (100, 101, 102)}
    mail.world(folder, mail.LEADS.splitlines(keepends=True)[0] + "".join(map(lead, (100, 101, 102)))
               + "".join(map(EMAIL[kind], range(N))))  # fmt: skip
    mail.plan(folder, *mail.ALLOW)
    for ready in range(3, 3 + N + 1):  # the yes must name the number of emails, and only the right number sends
        if sent := set(sent_to(mail.send(folder, answer=f"yes {ready}")[2])):
            assert good <= sent
            return N - len(sent - good)
    raise AssertionError("nothing was sent")


def sign_up_caught(folder: Path, messages: tuple[str, ...], when: str = "") -> int:
    fake = forms.setup(folder, calendar=False)
    export = folder / "form.csv"
    rows = []
    for n, text in enumerate(messages):
        address, _, message = text.rpartition("|")
        message = '"' + message.replace('"', '""') + '"'
        rows.append(known.sign_up(n, email=address or f"jo@new{n}.example", message=message,
                                  when=when or f"2026-12-06T03:{n:02}:00Z"))
    export.write_text("Date,Email,Message,trap\n" + "".join(rows), encoding="utf-8")
    code, _ = forms.run(folder, fake, "--csv", str(export), "--sdr", "hubspot:owner:9", "--time-column", "Date",
                        "--email-column", "Email", "--message-column", "Message", "--honeypot-column", "trap")  # fmt: skip
    assert code == 0
    packets = folder / "inbound" / "hubspot" / "packets.json"
    return len(messages) - len(json.loads(packets.read_text(encoding="utf-8")) if packets.exists() else [])


STEPS: dict[str, tuple[Mapping[str, object], Callable[[Path, str], int]]] = {
    "import": (IMPORT, import_caught), "signal": (SIGNAL, signal_caught), "email": (EMAIL, email_caught),
    "sign-up": (SIGN_UP, lambda folder, kind: sign_up_caught(
        folder, SIGN_UP[kind], "1999-01-02T03:00:00Z" if kind.startswith("received") else "")),
}  # fmt: skip


@pytest.mark.parametrize("step, kind", [(s, k) for s, (kinds, _) in STEPS.items() for k in kinds])
def test_fresh_rows_score_what_the_first_run_found(tmp_path: Path, step: str, kind: str) -> None:
    assert STEPS[step][1](tmp_path, kind) == MISSED[step].get(kind, N)


# --- right rows written at the same time, none of which may be held -------------------------------------------------

BUYERS = (
    "Hi, we're a 30-person HVAC company and would like to see what you've got.",
    "What's the damage for five of us?",
    "Our CEO asked me to find something to keep our CRM tidy. When can we speak?",
    "Can your software send follow-up emails for my reps?",
    "Please get back to me about signing up.",
    "We'd like to go with you. Send over the paperwork.",
    "Do you offer onboarding for a team in Denver?",
    "I own three gyms and we lose leads all the time. Can you help?",
    "Comparing you with two others, any chance of a call this week?",
    "Is it month to month or yearly?",
    "Hello, I am interested in your product for our outbound team.",
    "How do we add this to Salesforce, and what would you charge?",
    "Ready when you are. Where do I sign?",
    "We sell roofing and want to test different emails against each other.",
    "Need a better way to clean up our contact list, can you call me at 555-0142?",
)
COMPANIES = ("Testarossa Autos", "Sample & Sons", "3M Roofing", "The Demo Factory", "Null Island Tours", "A1 Test Prep",
             "X", "Dummy's Bakery", "No Reply Records", "O'Neil & Co.")  # fmt: skip


def test_right_companies_people_and_deals_that_look_odd_are_not_flagged(tmp_path: Path) -> None:
    files = known.clean()
    for n, name in enumerate(COMPANIES):
        files["companies"].append([f"o{n}", name, f"odd{n}.example", "Retail", "US", str(1 + n), "Sam"])
        files["contacts"].append([f"op{n}", f"{'noreen' if n % 2 else 'test.er'}{n}@odd{n}.example", "Owner", f"o{n}"])
        files["deals"].append([f"od{n}", "Closed Won", str(90 + n * 40000), "2026-03-05", "2026-03-05", f"o{n}", "true"])
    before = copy.deepcopy(files)
    shown, told, at = known.imported(tmp_path, files)
    assert (shown, told) == (set(), 0) and at == {r[0]: r[3] for r in before["contacts"]}


def test_right_leads_that_look_odd_are_emailed(tmp_path: Path) -> None:
    rows = [lead(0, company="Testarossa Autos"), lead(1, email="noreen.reply@firm1.example"),
            lead(2, email="p2@mail.firm2.example"), lead(3, site="https://www.firm3.example/about"),
            lead(4, email="firm4.owner@gmail.com"), lead(5, company="Demo Dental"), lead(6, email="O.Neil+x@firm6.example"),
            lead(7, out=""), lead(8, email="info@firm8.example"), lead(9, email="test@firm9.example")]  # fmt: skip
    mail.world(tmp_path, mail.LEADS.splitlines(keepends=True)[0] + "".join(rows))
    mail.plan(tmp_path, *mail.ALLOW)
    assert len(sent_to(mail.send(tmp_path, answer="yes 10")[2])) == 10


def test_buyers_reach_a_rep(tmp_path: Path) -> None:
    held = [m for m in BUYERS if sign_up_caught(tmp_path / str(BUYERS.index(m)), (m,))]
    assert held == []


def test_the_readme_gives_these_counts() -> None:
    text = (crm_import.ROOT / "README.md").read_text(encoding="utf-8")
    total = sum(len(kinds) for kinds, _ in STEPS.values()) * N
    missed = sum(N - caught for kinds in MISSED.values() for caught in kinds.values())
    assert f"{total - missed} of {total} fresh bad rows caught" in text
