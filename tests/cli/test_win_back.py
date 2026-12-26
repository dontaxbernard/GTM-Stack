"""`make win-back`, from invoice files and a fake CRM, through the real import, to the list, the page and the emails that go
out. Every customer, person and address here is made up."""

import base64
import csv
import email
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import email_sending as mail
from gtm_stack.cli import crm_import, data_ops, slipping, win_back
from gtm_stack.core.client import Request, Response
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.outbound import by_hand, humanizer
from gtm_stack.revenue.win_back import EMAILS, STATUSES
from tests.email_sending import test_mail as tm

NOW = datetime.now(UTC).replace(microsecond=0)  # the sending limits count from the real clock
END = NOW.date() - timedelta(days=1)
SF = "https://acme.my.salesforce.com"
ENV = {**tm.ENV, "HUBSPOT_TOKEN": "t", "SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_ACCESS_TOKEN": "t"}
MAP = '[hubspot.fields]\ndo_not_call = ["donotcall"]\n'
SEND, DRAFTS = "/gmail/v1/users/me/messages/send", "/gmail/v1/users/me/drafts"
READY, CALL, CHECK, NO = STATUSES


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def every(name: str, gap: int = 30, start: int = 1080, stop: int = 150, total: str = "1000") -> list[tuple[int, str, str]]:
    return [(d, name, total) for d in range(start, stop - 1, -gap)]


STEADY = every("Steady Farms", 10, stop=0)


def invoices(folder: Path, *names: str, more: Sequence[tuple[int, str, str]] = ()) -> Path:
    """Everyone in `names` stopped ordering five months ago, the first of them the largest."""
    rows = [r for n, name in enumerate(names) for r in every(name, total=str(9000 - n * 100))]
    path = folder / "invoices.csv"
    with path.open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(["Invoice Number", "Customer Name", "Invoice Date", "Total"])
        out.writerows((n, who, END - timedelta(days=d), t) for n, (d, who, t) in enumerate([*STEADY, *rows, *more]))
    return path


def company(i: int, name: str, site: str = "", owner: str = "7", **more: str) -> dict[str, Any]:
    return {"id": str(i), "properties": {"name": name, "domain": site or f"c{i}.example", "hubspot_owner_id": owner, **more}}


def person(i: int, at: int, address: str | None = None, title: str = "", **more: Any) -> dict[str, Any]:
    name = {"firstname": f"Ana{chr(97 + i % 26)}", "lastname": "Ruiz"}
    return {"id": str(i), "properties": {"email": address if address is not None else f"p{i}@c{at}.example", "jobtitle": title,
                                         "associatedcompanyid": str(at), "createdate": ago(900), "hs_email_optout": None,
                                         **name, **more}}  # fmt: skip


class Fake(tm.Fake):
    """HubSpot and the mail provider on one wire. `now`: what HubSpot says about a contact when it is read by itself, when
    that is not what the import saw; None when it is gone."""

    def __init__(self, companies: Sequence[Any] = (), contacts: Sequence[Any] = (), deals: Sequence[Any] = (),
                 now: Mapping[str, Any] | None = None) -> None:  # fmt: skip
        super().__init__()
        pages = {"companies": companies, "contacts": contacts, "deals": deals}
        self.routes |= {f"/crm/v3/objects/{k}": (200, {"results": list(v)}) for k, v in pages.items()}
        for c in contacts:
            changed = (now or {}).get(c["id"], {})
            self.routes[f"/crm/v3/objects/contacts/{c['id']}"] = (404, {}) if changed is None else (
                200, {"properties": c["properties"] | changed})  # fmt: skip
        self.routes["/crm/v3/owners/7"] = (200, {"id": "7", "firstName": "Jo", "lastName": "Lee"})
        self.on_send: Callable[[], None] = lambda: None

    def send(self, request: Request, timeout: float) -> Response:
        if request.url.endswith((SEND, DRAFTS)):
            self.on_send()
        return super().send(request, timeout)

    def mails(self) -> list[Any]:
        return [email.message_from_bytes(base64.urlsafe_b64decode(json.loads(r.body or b"")["raw"]))
                for r in self.sent if r.url.endswith(SEND)]  # fmt: skip


def bring_in(out: Path, name: str, fake: Any, mapping: str = MAP) -> None:
    said: list[str] = []
    out.mkdir(exist_ok=True)
    (out / "map.toml").write_text(mapping, encoding="utf-8")
    assert crm_import.main(["--crm", name, "--out", str(out), "--mapping", str(out / "map.toml")], env=ENV, transport=fake,
                           say=said.append) == 0, said  # fmt: skip


def from_files(out: Path, folder: Path, **contents: str) -> None:
    paths, said = [], list[str]()
    for n, text in contents.items():
        paths.append(folder / f"{n}.csv")
        paths[-1].write_text(text, encoding="utf-8")
    assert crm_import.main(["--crm", "csv", "--out", str(out), "--files", *map(str, paths)], env={}, say=said.append) == 0, said


def run(out: Path, source: Path, fake: Any = None, *args: str, crm: str = "hubspot", answer: str = "", tty: bool = True,
        env: Mapping[str, str] = ENV, now: datetime = NOW, mapped: bool = True,
        clock: Callable[[], datetime] | None = None) -> tuple[int, str]:  # fmt: skip
    said: list[str] = []
    if crm != "csv" and mapped:
        args = ("--mapping", str(out / "map.toml"), *args)
    code = win_back.main(["--tenant", "acme", "--crm", crm, "--name", "Acme Supply", "--out", str(out), *args, "--files",
                          str(source)], env=env, transport=fake or Fake(), say=said.append, ask=lambda _: answer,
                         interactive=lambda: tty, clock=clock or (lambda: now))  # fmt: skip
    return code, "\n".join(said)


def rows(out: Path) -> dict[str, dict[str, str]]:
    with (out / "win-back" / win_back.LIST).open(encoding="utf-8-sig", newline="") as f:
        return {r["Customer"]: r for r in csv.DictReader(f)}


def statuses(out: Path) -> dict[str, str]:
    return {k: r["Status"] for k, r in rows(out).items()}


def page(out: Path) -> str:
    return (out / "win-back" / win_back.PAGE).read_text(encoding="utf-8")


def mailbox(out: Path, mode: str = "live", **settings: str) -> None:
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    tm.on(conn, "gmail", **{"mode": mode, **(tm.FOOT if mode != "preview" else {}), **settings})
    conn.close()


BUYER = "Purchasing Manager"


def one(tmp_path: Path, now: Mapping[str, Any] | None = None) -> tuple[Path, Path, Fake]:
    """One lost customer with a buyer, as HubSpot holds them."""
    fake = Fake([company(1, "Birch Labs")], [person(11, 1, title=BUYER, phone="+1 415 555 0101")], now=now)
    bring_in(tmp_path / "out", "hubspot", fake)
    return tmp_path / "out", invoices(tmp_path, "Birch Labs"), fake


# --- the list ---------------------------------------------------------------------------------------------------------


def test_each_lost_customer_comes_with_a_contact_an_owner_and_an_email(tmp_path: Path) -> None:
    out = tmp_path / "out"
    fake = Fake(
        [company(1, "Birch Labs, Inc."), company(2, "COBALT FREIGHT"), company(3, "Dune Foods"),
         company(4, "Elm Partners", "elm-a.example"), company(5, "Elm Partners", "elm-b.example"), company(7, "Gorse Motors", owner="")],
        [person(11, 1, title="CEO"), person(12, 1, title=BUYER, phone="+1 415 555 0101", notes_last_contacted=ago(200)),
         person(21, 2, "", "Owner", phone="+1 415 555 0102"), person(31, 3, phone="+1 415 555 0103", donotcall="yes",
                                                                    hs_email_optout="true"),
         person(41, 4), person(71, 7), person(72, 7)])  # fmt: skip
    bring_in(out, "hubspot", fake)
    source = invoices(tmp_path, "Birch Labs", "Cobalt Freight", "Dune Foods", "Elm Partners", "Fern Dental", "Gorse Motors")
    before = source.read_bytes()
    code, said = run(out, source, fake, env={**ENV, "HUBSPOT_PORTAL_ID": "4242"})
    assert code == 0 and source.read_bytes() == before, said
    got = rows(out)
    assert statuses(out) == {"Birch Labs": READY, "Cobalt Freight": CALL, "Elm Partners": CHECK, "Fern Dental": CHECK,
                             "Gorse Motors": CHECK, "Dune Foods": NO}  # fmt: skip
    assert list(got) == ["Birch Labs", "Cobalt Freight", "Elm Partners", "Fern Dental", "Gorse Motors", "Dune Foods"]
    birch = got["Birch Labs"]
    assert (birch["Contact"], birch["Job Title"], birch["Email"], birch["Phone"], birch["Account Owner"]) == (
        "Anam Ruiz", BUYER, "p12@c1.example", "'+1 415 555 0101", "Jo Lee")
    assert birch["Why This Person"].startswith("buys for the company; last talked to on ")
    assert (birch["CRM Company"], birch["CRM Record"]) == ("Birch Labs, Inc.", "hubspot:1")
    assert birch["Open It"] == "https://app.hubspot.com/contacts/4242/record/0-2/1"
    month = END - timedelta(days=150)
    assert birch["Subject"] == "Your orders from Acme Supply"
    assert birch["Email Text"].startswith("Hi Anam,\n\nBirch Labs used to order from us about once a month, and the last order "
                                          f"I can find is from {month:%B}. Did we get")  # fmt: skip
    cobalt = got["Cobalt Freight"]
    assert (cobalt["Email"], cobalt["Phone"], cobalt["Email Text"]) == ("", "'+1 415 555 0102", "")
    assert got["Elm Partners"]["Check First"] == "2 companies in the CRM have this name"
    assert got["Elm Partners"]["It May Be"] == "Elm Partners (hubspot:4) or Elm Partners (hubspot:5)"
    assert got["Fern Dental"]["Check First"] == "no company in the CRM has this name"
    assert "nothing shows which of the 2 people" in got["Gorse Motors"]["Check First"]
    assert got["Gorse Motors"]["Account Owner"] == win_back.NOBODY
    dune = got["Dune Foods"]  # the owner is still named, and the person never is
    assert dune["Check First"] == "they asked not to be contacted" and dune["Account Owner"] == "Jo Lee"
    assert not any(dune[k] for k in ("Contact", "Email", "Phone", "Job Title", "Email Text"))
    assert "email ready: 1; to call: 1; to check first: 3; asked not to be contacted: 1" in said
    assert not re.search("Birch|Cobalt|Dune|Elm|Ruiz|@", said)
    assert {r.method for r in fake.sent} == {"GET"} and not fake.mails()
    assert sorted(p.name for p in (out / "win-back").iterdir()) == [win_back.LIST, win_back.PAGE]
    html = page(out)
    assert "Acme Supply: customers to win back" in html and "<b>1</b>" in html and "Jo Lee" in html
    assert "p31@c3.example" not in html and "+1 415 555 0103" not in html and "<script" not in html
    assert "HUBSPOT" not in html and "Made-up" not in html
    kept = (out / "health" / "win-back-latest.json").read_text(encoding="utf-8")
    assert '"ok": true' in kept and "Birch" not in kept


def test_a_customer_who_orders_less_gets_the_other_email(tmp_path: Path) -> None:
    out, _, fake = one(tmp_path)
    slid = [*every("Birch Labs", 10, stop=101, total="100"), *every("Birch Labs", 10, start=90, stop=0, total="40")]
    assert run(out, invoices(tmp_path, more=slid), fake, "--made-up")[0] == 0
    text = rows(out)["Birch Labs"]["Email Text"]
    assert "has ordered less from us lately" in text and "{" not in text and "used to order" not in text
    assert "Made-up data" in page(out)


def test_the_page_shows_text_from_the_crm_as_text(tmp_path: Path) -> None:
    out = tmp_path / "out"
    fake = Fake([company(1, "Birch Labs")], [person(11, 1, title="<b>Buyer</b>", lastname="<img src=x>")])
    bring_in(out, "hubspot", fake)
    many = [f"Fern {chr(97 + n)}{chr(97 + n)}{chr(97 + n)}{chr(97 + n)} Dental" for n in range(slipping.SHOWN + 1)]
    assert run(out, invoices(tmp_path, "Birch Labs", *many), fake)[0] == 0
    html = page(out)
    assert "&lt;img src=x&gt;" in html and "<img" not in html and "&lt;b&gt;Buyer" in html
    assert "And 1 more in win_back.csv" in html


def test_nobody_slipping_is_an_empty_list(tmp_path: Path) -> None:
    out, _, fake = one(tmp_path)
    code, _ = run(out, invoices(tmp_path), fake)
    assert code == 0 and rows(out) == {} and "Nobody is slipping" in page(out)


# --- the CRM as it is now ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("now, status, why", [
    ({"hs_email_optout": "true"}, CALL, ""),
    ({"donotcall": "yes"}, READY, ""),
    ({"hs_email_optout": "true", "donotcall": "yes"}, NO, "they asked not to be contacted"),
    ({"email": "new@c1.example"}, CHECK, win_back.CHANGED),
    ({"email": None}, CHECK, win_back.CHANGED),
    (None, CHECK, "nobody there can be reached"),
])  # fmt: skip
def test_what_changed_since_the_sync_counts(tmp_path: Path, now: Any, status: str, why: str) -> None:
    out, source, fake = one(tmp_path, now={"11": now})
    assert run(out, source, fake)[0] == 0
    got = rows(out)["Birch Labs"]
    assert got["Status"] == status and why in got["Check First"]
    assert bool(got["Email Text"]) == (status == READY)
    assert bool(got["Phone"]) == (status in (CALL, CHECK) and now is not None)


def test_the_next_person_is_put_forward_when_the_first_has_since_opted_out(tmp_path: Path) -> None:
    out = tmp_path / "out"
    fake = Fake([company(1, "Birch Labs")], [person(11, 1, title=BUYER), person(12, 1, title="Owner")],
                now={"11": {"hs_email_optout": "true"}})  # fmt: skip
    bring_in(out, "hubspot", fake)
    assert run(out, invoices(tmp_path, "Birch Labs"), fake)[0] == 0
    assert rows(out)["Birch Labs"]["Email"] == "p12@c1.example" and "p11@" not in page(out)


def test_our_own_do_not_email_list_counts(tmp_path: Path) -> None:
    out, source, fake = one(tmp_path)
    mailbox(out)
    conn = warehouse.connect(out / "warehouse.db")
    mail.suppress(conn, "acme", "p11@c1.example", "hard_bounce")
    assert run(out, source, fake)[0] == 0 and statuses(out) == {"Birch Labs": CALL}  # a bad address, not a no
    mail.suppress(conn, "acme", "p11@c1.example", "unsubscribe")
    conn.close()
    assert run(out, source, fake)[0] == 0 and statuses(out) == {"Birch Labs": NO}


def test_owners_whose_names_cannot_be_read_are_shown_by_number(tmp_path: Path) -> None:
    out, source, fake = one(tmp_path)
    fake.routes["/crm/v3/owners/7"] = (403, {"category": "MISSING_SCOPES"})
    code, said = run(out, source, fake)
    assert code == 0 and rows(out)["Birch Labs"]["Account Owner"] == "7"
    assert "WARNING: the owners' names can't be read" in said and "crm.objects.owners.read" in said


def test_without_a_do_not_call_field_nobody_is_put_forward_for_a_call(tmp_path: Path) -> None:
    out = tmp_path / "out"
    fake = Fake([company(1, "Birch Labs"), company(2, "Cobalt Freight")],
                [person(11, 1, phone="+1 415 555 0101"), person(21, 2, "", phone="+1 415 555 0102")])  # fmt: skip
    bring_in(out, "hubspot", fake, "")
    code, said = run(out, invoices(tmp_path, "Birch Labs", "Cobalt Freight"), fake, mapped=False)
    assert code == 0 and "WARNING: no “do not call” field was read" in said and "415 555" not in page(out)
    assert statuses(out) == {"Birch Labs": READY, "Cobalt Freight": CHECK}
    assert "nobody is put forward for a call" in rows(out)["Cobalt Freight"]["Check First"]


# --- Salesforce and files ---------------------------------------------------------------------------------------------


def salesforce(hidden: tuple[str, ...] = ()) -> Any:
    data: dict[str, list[dict[str, Any]]] = {
        "Account": [{"Id": "001000000000001AAA", "Name": "Birch Labs", "Website": "birch.example", "OwnerId": "005000000000001AAA"}],
        "Contact": [{"Id": f"00300000000000{n}AAA", "AccountId": "001000000000001AAA", "Name": who, "FirstName": who.split()[0],
                     "Email": address, "Title": title, "MobilePhone": "+1 415 555 0101", "HasOptedOutOfEmail": False,
                     "DoNotCall": False}
                    for n, who, address, title in ((1, "Ana Ruiz", "ana@birch.example", BUYER), (2, "Ben Ode", None, "CEO"))],
        "Opportunity": [], "Lead": [], "User": [{"Id": "005000000000001AAA", "Name": "Jo Lee"}]}  # fmt: skip

    class Org(Fake):
        def send(self, request: Request, timeout: float) -> Response:
            if not request.url.startswith(SF):
                return super().send(request, timeout)
            self.sent.append(request)
            q: str = parse_qs(urlsplit(request.url).query)["q"][0]
            asked, rest = q.removeprefix("SELECT ").split(" FROM ")
            if any(f in hidden for f in asked.split(", ")):
                return Response(400, {}, json.dumps([{"errorCode": "INVALID_FIELD"}]).encode())
            some = [{f: r.get(f) for f in asked.split(", ")} for r in data[rest.split()[0]] if "IN (" not in rest or r["Id"] in rest]
            return Response(200, {}, json.dumps({"totalSize": len(some), "done": True, "records": some}).encode())

    return Org()


def test_salesforce_gives_the_same(tmp_path: Path) -> None:
    out, fake = tmp_path / "out", salesforce()
    bring_in(out, "salesforce", fake, "")
    code, said = run(out, invoices(tmp_path, "Birch Labs"), fake, crm="salesforce")
    got = rows(out)["Birch Labs"]
    assert code == 0 and got["Status"] == READY, said
    assert (got["Contact"], got["Email"], got["Phone"], got["Account Owner"]) == (
        "Ana Ruiz", "ana@birch.example", "'+1 415 555 0101", "Jo Lee")
    assert got["Open It"] == f"{SF}/001000000000001AAA" and got["Email Text"].startswith("Hi Ana,")


def test_salesforce_without_the_do_not_call_field_still_gives_the_email(tmp_path: Path) -> None:
    out, fake = tmp_path / "out", salesforce(("DoNotCall",))
    bring_in(out, "salesforce", fake, "")
    assert run(out, invoices(tmp_path, "Birch Labs"), fake, crm="salesforce")[0] == 0
    got = rows(out)["Birch Labs"]
    assert (got["Status"], got["Phone"]) == (READY, "")


PEOPLE = "First Name,Last Name,Email,Job Title,Phone,Company,Website,Company Owner,Unsubscribed,Do Not Call,Notes\n"
FILE = PEOPLE + (
    f"Ana,Ruiz,ana@birch.example,{BUYER},+1 415 555 0101,Birch Labs,birch.example,Jo Lee,no,no,\n"
    ",,ana@birch.example,,,Birch Labs,birch.example,,no,no,\n"
    f"Ben,Ode,ben@cobalt.example,{BUYER},+1 415 555 0102,Cobalt Freight,cobalt.example,Jo Lee,yes,no,\n"
    f"Cy,Poe,cy@dune.example,{BUYER},+1 415 555 0103,Dune Foods,dune.example,Jo Lee,no,no,Do not contact - legal\n"
    f"Di,Fox,,{BUYER},+1 415 555 0104,Elm Partners,elm.example,,no,no,\n"
    f"Ed,Low,ed@gorse.example,{BUYER},+1 415 555 0105,Gorse Motors,gorse.example,,no,no,\n")
NAMES = ("Birch Labs", "Cobalt Freight", "Dune Foods", "Elm Partners", "Gorse Motors")


def test_csv_files_give_the_same(tmp_path: Path) -> None:
    out = tmp_path / "out"
    from_files(out, tmp_path, people=FILE, firms="Company,Website,Do Not Contact\nGorse Motors,gorse.example,yes\n"
                                                    "Birch Labs,birch.example,no\n")
    code, said = run(out, invoices(tmp_path, *NAMES), crm="csv")
    assert code == 0, said
    assert statuses(out) == {"Birch Labs": READY, "Cobalt Freight": CALL, "Elm Partners": CALL, "Dune Foods": NO,
                             "Gorse Motors": NO}  # fmt: skip
    got = rows(out)
    assert (got["Birch Labs"]["Contact"], got["Birch Labs"]["Email"], got["Birch Labs"]["Account Owner"]) == (
        "Ana Ruiz", "ana@birch.example", "Jo Lee")
    assert (got["Elm Partners"]["Contact"], got["Elm Partners"]["Phone"]) == ("Di Fox", "'+1 415 555 0104")
    assert not {"cy@dune.example", "ed@gorse.example", "ben@cobalt.example"} & set(page(out).split())
    assert got["Birch Labs"]["CRM Record"].startswith("csv:") and got["Birch Labs"]["Open It"] == ""


def test_files_with_no_opt_out_column_are_refused_until_a_person_says_so(tmp_path: Path) -> None:
    out = tmp_path / "out"
    from_files(out, tmp_path, people="First Name,Email,Company,Website\nAna,ana@birch.example,Birch Labs,birch.example\n")
    source = invoices(tmp_path, "Birch Labs")
    code, said = run(out, source, crm="csv")
    assert code == 1 and "has no opt-out column" in said and not (out / "win-back" / win_back.LIST).exists()
    assert run(out, source, None, "--no-opt-out-column", crm="csv")[0] == 0 and statuses(out) == {"Birch Labs": READY}


# --- a person's answers -----------------------------------------------------------------------------------------------


def answered(out: Path, folder: Path, **cells: Mapping[str, str]) -> str:
    """A copy of the list with some cells filled in, by the first word of the customer's name."""
    got = list(rows(out).values())
    for r in got:
        r.update(cells.get(re.findall(r"\w+", r["Customer"])[0], {}))
    path = folder / "answers.csv"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, list(got[0]), delimiter=";")
        w.writeheader()
        w.writerows(got)
    return str(path)


def test_a_person_settles_what_was_unsure(tmp_path: Path) -> None:
    out = tmp_path / "out"
    fake = Fake([company(4, "Elm Partners", "elm-a.example"), company(5, "Elm Partners", "elm-b.example"),
                 company(6, "Fern Dental"), company(7, "Gorse Motors", notes_last_updated=ago(3)), company(8, "Heron")],
                [person(51, 5), person(61, 6, hs_email_optout="true", donotcall="yes"), person(71, 7), person(81, 8)])  # fmt: skip
    bring_in(out, "hubspot", fake)
    source = invoices(tmp_path, "Elm Partners", "Fern Dental", "Gorse Motors", "=Heron Bay")
    assert run(out, source, fake)[0] == 0
    assert statuses(out) == {"Elm Partners": CHECK, "Gorse Motors": CHECK, "'=Heron Bay": CHECK, "Fern Dental": NO}
    assert "was contacted on" in rows(out)["Gorse Motors"]["Check First"]
    path = answered(out, tmp_path, Elm={"Right Record": "5"}, Fern={"OK To Contact": "yes"}, Gorse={"OK To Contact": "Yes"},
                    Heron={"Right Record": "hubspot:8"})  # fmt: skip
    code, said = run(out, source, fake, "--answers", path)
    assert code == 0 and "your answers: 2 records and 2 yes used" in said and "no longer fit" not in said
    assert statuses(out) == {"Elm Partners": READY, "Gorse Motors": READY, "'=Heron Bay": READY, "Fern Dental": NO}
    assert rows(out)["Elm Partners"]["Email"] == "p51@c5.example"
    # They order again, then stop once more: the old yes is not a yes to that.
    later = invoices(tmp_path, "Elm Partners", "Fern Dental", "=Heron Bay", more=every("Gorse Motors", stop=120))
    code, said = run(out, later, fake, "--answers", path)
    assert code == 0 and "1 yes no longer fit" in said and statuses(out)["Gorse Motors"] == CHECK


@pytest.mark.parametrize("cells, why", [
    ({"Right Record": "999"}, "row 2: Right Record is not a company in this copy of hubspot"),
    ({"OK To Contact": "maybe"}, "row 2: OK To Contact must be yes, no or empty"),
    ({"Status": "x\nEmail"}, ""),
])  # fmt: skip
def test_an_answer_that_cannot_be_used_is_refused(tmp_path: Path, cells: dict[str, str], why: str) -> None:
    out, source, fake = one(tmp_path)
    assert run(out, source, fake)[0] == 0
    code, said = run(out, source, fake, "--answers", answered(out, tmp_path, Birch=cells))
    assert code == bool(why) and why in said and "Birch" not in said


@pytest.mark.parametrize("text, why", [
    ("Customer,Case\nBirch Labs,x\n", "needs the columns Customer, Right Record, OK To Contact, Case"),
    ("", "needs the columns"),
    ('Customer,Right Record,OK To Contact,Case\n"Birch', "can't be read: save it as CSV UTF-8"),
    ("Customer,Right Record,OK To Contact,Case\nBirch Labs,1,,\nBirch Labs,2,,\n", "row 3: this customer has two different"),
    ("Customer,Right Record,OK To Contact,Case\nBirch Labs\n", ""),
])  # fmt: skip
def test_answers_that_are_not_a_copy_of_the_list_are_refused(tmp_path: Path, text: str, why: str) -> None:
    fake = Fake([company(1, "Birch Labs"), company(2, "Cobalt Freight")], [person(11, 1)])
    bring_in(tmp_path / "out", "hubspot", fake)
    path = tmp_path / "answers.csv"
    path.write_text(text, encoding="utf-8")
    code, said = run(tmp_path / "out", invoices(tmp_path, "Birch Labs"), fake, "--answers", str(path))
    assert code == bool(why) and why in said


# --- the business's own words -----------------------------------------------------------------------------------------

OWN = """wording_ok = ["here's the thing"]
[stopped]
subject = "{customer} and {us}"
body = '''Hello{first}, here's the thing: your last order was in {month}, and you ordered {rhythm}.'''
[less]
subject = "Fewer orders"
body = "Hi{first}, is anything wrong?"
"""


def test_the_business_can_use_its_own_words(tmp_path: Path) -> None:
    out, source, fake = one(tmp_path)
    path = tmp_path / "win.toml"
    path.write_text(OWN, encoding="utf-8")
    assert run(out, source, fake, "--copy", str(path))[0] == 0
    got = rows(out)["Birch Labs"]
    assert got["Subject"] == "Birch Labs and Acme Supply" and got["Email Text"].startswith("Hello Anal, here's the thing")


@pytest.mark.parametrize("text, why", [
    (None, "can't be read"),
    ("not toml", "is not valid TOML"),
    ("[stopped]\nsubject = 'a'\nbody = 'b'\n", "needs a [stopped] and a [less] table"),
    (OWN.replace("{us}", "{price}"), "[stopped] has a word in braces this doesn't know"),
    (OWN.replace('"Fewer orders"', '""'), "the subject of [less] must be one line"),
    (OWN.replace('wording_ok = ["here\'s the thing"]', ""), "[stopped]: "),
])  # fmt: skip
def test_words_that_cannot_be_used_are_refused(tmp_path: Path, text: str | None, why: str) -> None:
    out, source, fake = one(tmp_path)
    path = tmp_path / "win.toml"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    code, said = run(out, source, fake, "--copy", str(path))
    assert code == 1 and why in said and not (out / "win-back" / win_back.LIST).exists()


# --- sending ----------------------------------------------------------------------------------------------------------


def two(tmp_path: Path, mode: str = "live", **settings: str) -> tuple[Path, Path, Fake]:
    fake = Fake([company(1, "Birch Labs"), company(2, "Cobalt Freight")],
                [person(11, 1, title=BUYER), person(21, 2, title=BUYER)])  # fmt: skip
    bring_in(tmp_path / "out", "hubspot", fake)
    mailbox(tmp_path / "out", mode, **settings)
    return tmp_path / "out", invoices(tmp_path, "Birch Labs", "Cobalt Freight"), fake


def test_nothing_goes_out_without_a_typed_yes(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    assert run(out, source, fake, answer="yes 2")[0] == 0 and not fake.mails()  # without --send nothing is even asked
    code, said = run(out, source, fake, "--send", answer="yes")
    assert code == 1 and "win-back: not approved; nothing sent" in said and not fake.mails()
    code, said = run(out, source, fake, "--send", answer="yes 2", tty=False)
    assert code == 0 and "nothing sent: run it at a terminal" in said and not fake.mails() and "@" not in said
    assert run(out, source, fake, "--send", answer="yes 2", env={**ENV, "GTM_SENDING_MODE": "mock"})[0] == 0
    assert not fake.mails()


def test_a_yes_sends_exactly_what_was_shown_and_only_once(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    code, said = run(out, source, fake, "--send", "--only", "Birch Labs", answer="yes 1")
    assert code == 0 and [m["To"] for m in fake.mails()] == ["p11@c1.example"], said
    assert "win-back email, account hubspot:1" in said and "To: p11@c1.example" in said and "outbound-send" not in said
    assert "1 Main St, Springfield, IL 62701\nTo stop these emails" in said
    body = fake.mails()[0].get_payload(decode=True).decode()
    assert "Birch Labs used to order from us" in body and rows(out)["Birch Labs"]["Email Text"].split("\n")[-1] in body
    (kept,) = (out / "outbound" / "hubspot" / "sends").glob("*.json")
    assert '"status": "sent"' in kept.read_text(encoding="utf-8") and "@" not in kept.read_text(encoding="utf-8")
    conn = warehouse.connect(out / "warehouse.db")
    assert conn.execute("SELECT count(*) FROM email_sequences").fetchone()[0] == 0  # so it gets no follow-up
    conn.close()
    # Straight after, the customer was just contacted, so a person has to look first.
    code, said = run(out, source, fake, "--send", answer="yes 1")
    assert code == 0 and [m["To"] for m in fake.mails()] == ["p11@c1.example", "p21@c2.example"]
    assert statuses(out)["Birch Labs"] == CHECK
    path = answered(out, tmp_path, Birch={"OK To Contact": "yes"})
    code, said = run(out, source, fake, "--send", "--answers", path, "--skip", "Cobalt Freight", answer="yes 1")
    assert code == 1 and "no email is ready for 1 of the customers" in said and len(fake.mails()) == 2
    code, said = run(out, source, fake, "--send", "--answers", path, answer="yes 1")
    assert code == 0 and "left out: 1: this message was already handled" in said and "nothing to send" in said
    assert len(fake.mails()) == 2


def test_someone_emailed_in_the_last_90_days_waits(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    conn = warehouse.connect(out / "warehouse.db")
    with conn:
        conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status, detail) VALUES "
                     "('acme', 'x.y.0', 'gmail', ?, 'live', ?, 'sent', '')", (ago(60), mail.email_hash("p11@c1.example")))
    conn.close()
    code, said = run(out, source, fake, "--send", answer="yes 1")
    assert code == 0 and "left out: 1: this address was emailed in the last 90 days" in said
    assert [m["To"] for m in fake.mails()] == ["p21@c2.example"]


def test_the_days_limit_holds(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path, daily_limit="1")
    code, said = run(out, source, fake, "--send", "--skip", "Cobalt Freight", answer="no")
    assert code == 1 and "Type" not in said and "left out" not in said
    code, said = run(out, source, fake, "--send", answer="yes 1")
    assert code == 0 and "left out: 1: today's sending limit leaves no room" in said
    assert [m["To"] for m in fake.mails()] == ["p11@c1.example"]


def test_drafts_go_to_the_drafts_folder(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path, "draft")
    code, said = run(out, source, fake, "--send", answer="yes 2")
    assert code == 0 and "2 of 2 put in Drafts" in said and not fake.mails()
    assert sum(r.url.endswith(DRAFTS) for r in fake.sent) == 2


def test_a_linkedin_note_nobody_checked_for_answers_holds_the_send(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    conn = warehouse.connect(out / "warehouse.db")
    person_id, day = email_hash("p11@c1.example"), ago(40)
    with conn:
        conn.execute("INSERT INTO outreach_log (tenant, to_sha256, channel, event, day, at, logged_at) VALUES ('acme', ?, "
                     "'linkedin', 'sent', ?, ?, ?)", (person_id, day[:10], day, day))  # fmt: skip
    assert by_hand.must_check(conn, "acme", [person_id], NOW)
    conn.close()
    code, said = run(out, source, fake, "--send", answer="yes 2")
    assert code == 1 and "some of these people got a LinkedIn note" in said and not fake.mails()


def test_sending_from_csv_files(tmp_path: Path) -> None:
    out, fake = tmp_path / "out", Fake()
    from_files(out, tmp_path, people=FILE)
    mailbox(out)
    code, said = run(out, invoices(tmp_path, *NAMES), fake, "--send", "--only", "Birch Labs", crm="csv", answer="yes 1")
    assert code == 0 and [m["To"] for m in fake.mails()] == ["ana@birch.example"], said


def test_sending_needs_a_fresh_copy_and_a_mailbox(tmp_path: Path) -> None:
    out, source, fake = one(tmp_path)
    code, said = run(out, source, fake, "--send")
    assert code == 1 and "win-back: refused: no email provider is on" in said
    code, said = run(out, source, fake, "--send", now=NOW + timedelta(hours=30))
    assert code == 1 and "sending needs a copy of the last 24 hours" in said


def test_an_approval_left_open_too_long_is_refused(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    times = iter([NOW, NOW + timedelta(hours=2)])
    code, said = run(out, source, fake, "--send", answer="yes 2", clock=lambda: next(times))
    assert code == 1 and "the approval was open for over an hour" in said and not fake.mails()


# --- refusals, and data that goes -------------------------------------------------------------------------------------


def test_it_refuses_with_what_to_do_next_and_leaves_no_old_list(tmp_path: Path) -> None:
    out, source, fake = one(tmp_path)
    assert run(out, source, fake)[0] == 0
    code, said = run(out, source, fake, now=NOW + timedelta(days=9))
    assert code == 1 and "hubspot was last read on" in said and not list((out / "win-back").iterdir())
    inside = out / "win-back" / "invoices.csv"
    inside.write_bytes(source.read_bytes())
    code, said = run(out, inside, fake)
    assert code == 1 and "which every run empties" in said and inside.exists()
    code, said = run(out, tmp_path / "missing.csv", fake)
    assert code == 1 and "win-back: refused:" in said and "Traceback" not in said
    with sync.lock(out / "exports.lock"):
        assert run(out, source, fake)[0] == 1
    (out / "warehouse.db").write_bytes(b"not a database, whatever its name says" * 30)
    code, said = run(out, source, fake)
    assert code == 1 and "unexpected DatabaseError" in said


@pytest.mark.parametrize("extra, why", [
    (["--name", " "], "--name is the business's name"), (["--name", "{us}"], "--name is the business's name"),
    (["--no-opt-out-column"], "goes with --crm csv"), (["--crm", "csv", "--mapping", "m.toml"], "--mapping"),
    (["--only", "Birch Labs"], "go with --send"), (["--tenant", " "], "--tenant names the business"),
    (["--drop", "0"], "the drop from 1 to 99"),
])  # fmt: skip
def test_bad_options_are_refused(tmp_path: Path, extra: list[str], why: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        win_back.main(["--tenant", "acme", "--crm", "hubspot", "--files", "x.csv", "--name", "Acme Supply", "--out",
                       str(tmp_path), *extra])  # fmt: skip
    assert why in " ".join(capsys.readouterr().err.split())


def test_erasing_a_person_and_offboarding_delete_the_list(tmp_path: Path) -> None:
    out, source, fake = one(tmp_path)

    def data(answer: str, what: str) -> tuple[int, str]:
        said: list[str] = []
        code = data_ops.run(["--out", str(out), what, "--tenant", "acme"], say=said.append, ask=lambda _: answer)
        return code, "\n".join(said)

    assert run(out, source, fake)[0] == 0
    code, said = data("p11@c1.example", "erase")
    assert code == 0 and "win-back; if this person is a customer" in said and not (out / "win-back").exists()
    assert run(out, source, fake)[0] == 0 and "p11@" not in page(out)  # nor do they come back from the copy
    assert data("acme", "offboard")[0] == 0 and not (out / "win-back").exists()


def test_the_page_has_each_email_to_its_last_word(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    assert run(out, source, fake)[0] == 0
    ready = [r for r in rows(out).values() if r["Email Text"]]
    assert ready and all(unescape(page(out)).count(r["Email Text"]) for r in ready) and "[cut:" not in page(out)


def test_the_built_in_emails_pass_our_own_writing_check() -> None:
    for subject, body in EMAILS.values():
        assert humanizer.held((subject, body)) is None
        assert len(body.split()) < 90 and "?" in body and not re.search(r"[—–!$]", body)


def test_a_provider_turned_off_is_a_refusal(tmp_path: Path) -> None:
    out, source, fake = two(tmp_path)
    conn = warehouse.connect(out / "warehouse.db")
    ig.disable(conn, "acme", "gmail")
    conn.close()
    assert "no email provider is on" in run(out, source, fake, "--send")[1]
