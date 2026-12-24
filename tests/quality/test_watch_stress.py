"""Random made-up CRMs, each taken through several checks, against a second bookkeeper that knows what was changed.

The bookkeeper never looks at the code under test: it keeps each record's true company, empty fields and address as it
changes them, and says how many problems are new, fixed, gone and open. CI runs a sample. For more, with other cases:
`GTM_STRESS=1000000 GTM_STRESS_SEED=1 pytest tests/quality/test_watch_stress.py`. A case is its number: `case(7)` is
always the same one.
"""

import json
import os
import random
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

from gtm_stack.quality import dedupe, review_lists
from gtm_stack.quality import new_problems as watch

CASES = int(os.environ.get("GTM_STRESS", "1500"))
FIRST = int(os.environ.get("GTM_STRESS_SEED", "0")) * 10_000_000
T0 = datetime(2027, 1, 4, 9, tzinfo=UTC)
FIELDS = ("segment_id", "region", "employees", "owner_id")
WORDS = ("alder", "birch", "cedar", "dogwood", "elm", "fir", "ginkgo", "hazel", "ivy", "juniper", "larch", "maple",
         "oak", "pine", "rowan", "spruce", "tupelo", "willow", "yew", "zelkova")  # fmt: skip


class World:
    """One made-up CRM and the truth about it."""

    def __init__(self, r: random.Random, *, csv: bool) -> None:
        self.r, self.csv, self.next = r, csv, r.choice((1, 8, 95, 9_998))
        self.accounts: dict[int, dict[str, Any]] = {}
        self.contacts: dict[int, dict[str, Any]] = {}
        self.deals: dict[int, dict[str, Any]] = {}
        self.company: dict[int, int] = {}  # record -> the real company it is about
        self.row: dict[int, int] = {}
        self.new = self.fixed = self.gone = 0
        for _ in range(r.randint(1, 12)):
            self.add()
        for _ in range(r.randint(0, 4)):
            self.twin()

    def id(self) -> int:
        self.next += 1
        return self.next

    def rows(self, table: dict[int, dict[str, Any]], column: str) -> list[dict[str, Any]]:
        """As the warehouse would hold them: in any order, and in CSV files named by a row that moves."""
        items = list(table.items())
        self.r.shuffle(items)
        if table is self.accounts:
            self.row = {k: n for n, (k, _) in enumerate(items, 2)}

        def name(k: int, n: int) -> str:
            return f"csv:leads-row-{n}" if self.csv else f"hubspot:{k}"

        out = []
        for n, (k, v) in enumerate(items, 2):
            v = dict(v)
            if column != "account_id":
                v["account_id"] = name(v["account_id"], self.row.get(v["account_id"], 0))
            else:
                v["source_ids"] = json.dumps({"crm": name(k, n)})
            out.append({column: name(k, n)} | v)
        return out

    def add(self, like: int | None = None, empty: int = 0) -> int:
        k, r = self.id(), self.r
        if like is None:
            stem = f"{r.choice(WORDS)}{k}{r.choice(WORDS)}"
            name, domain, self.company[k] = stem, f"{stem}.example", k
        else:
            stem = self.accounts[like]["domain"].removeprefix("eu.").removesuffix(".example")
            name = r.choice((stem, stem.upper(), stem + " Inc", stem + ", inc.", stem + " Labs"))
            domain = r.choice(("", "eu.")) + stem + ".example"
            self.company[k] = self.company[like]
        row: dict[str, Any] = {"domain": domain, "name": name, "segment_id": "industry=x", "region": "US",
                               "employees": k, "owner_id": f"o{r.randint(1, 3)}", "merged_into": None}  # fmt: skip
        row |= dict.fromkeys(r.sample(FIELDS, empty))
        self.accounts[k] = row
        return k

    def missing(self, k: int) -> int:
        return sum(self.accounts[k][f] in (None, "") for f in FIELDS)

    def size(self, k: int) -> int:
        return sum(self.company[a] == self.company[k] for a in self.accounts)

    def repeats(self, c: int) -> int:
        return sum(v["email_hash"] == self.contacts[c]["email_hash"] for v in self.contacts.values())

    # What can happen between two checks. Each says what it should add up to.
    def fresh(self) -> None:
        empty = self.r.choice((0, 0, 1, 2, 4))
        self.add(empty=empty)
        self.new += empty

    def twin(self) -> None:
        empty = self.r.choice((0, 0, 1))
        self.add(self.r.choice(list(self.accounts)), empty)
        self.new += 1 + empty

    def blank(self) -> None:
        k, f = self.r.choice(list(self.accounts)), self.r.choice(FIELDS)
        self.new += self.accounts[k][f] not in (None, "")
        self.accounts[k][f] = self.r.choice((None, ""))

    def fill(self) -> None:
        k, f = self.r.choice(list(self.accounts)), self.r.choice(FIELDS)
        self.fixed += self.accounts[k][f] in (None, "")
        self.accounts[k][f] = self.id()

    def delete(self) -> None:
        k = self.r.choice(list(self.accounts))
        if len(self.accounts) > 1 and not any(v["account_id"] == k for t in (self.contacts, self.deals)
                                              for v in t.values()):  # fmt: skip
            self.gone += self.missing(k)
            self.fixed += self.size(k) > 1  # a duplicate removed is a duplicate fixed
            del self.accounts[k]

    def merge(self) -> None:
        """HubSpot's own merge: both records go, and a new one holds the first one's values, else the second's."""
        pairs = [(a, b) for a in self.accounts for b in self.accounts if a != b and self.company[a] == self.company[b]]
        if self.csv or not pairs:
            return
        a, b = self.r.choice(pairs)
        both = self.missing(a) + self.missing(b)
        site = {k: self.accounts[k]["domain"] for k in (a, b)}
        new = self.id()
        self.accounts[new] = {f: v if v not in (None, "") else self.accounts[b][f] for f, v in self.accounts[a].items()}
        self.company[new] = self.company[a]
        # The new record is the older of the two under another id, or the one whose website it has.
        was = min(k for k in (a, b) if dedupe.base_domain(site[k]) == dedupe.base_domain(site[a]))
        self.fixed += 1 + self.missing(was) - self.missing(new)
        self.gone += both - self.missing(was)
        for v in (*self.contacts.values(), *self.deals.values()):
            v["account_id"] = new if v["account_id"] in (a, b) else v["account_id"]
        del self.accounts[a], self.accounts[b]

    def person(self) -> None:
        """Someone new, or an address again. It also moves which record of a pair is the one to keep."""
        k = self.id()
        again = self.r.choice([v["email_hash"] for v in self.contacts.values()] or [""]) if self.r.random() < 0.3 else ""
        self.new += bool(again)
        self.contacts[k] = {"account_id": self.r.choice(list(self.accounts)), "role": None,
                            "email_hash": again or f"{k:064x}"}  # fmt: skip

    def leave(self) -> None:
        if self.contacts:
            c = self.r.choice(list(self.contacts))
            twins = [k for k, v in self.contacts.items() if v["email_hash"] == self.contacts[c]["email_hash"]]
            # The newer of two is the one listed, so when the older one goes, the newer one is fine again.
            self.gone += len(twins) > 1 and c != min(twins)
            self.fixed += len(twins) > 1 and c == min(twins)
            del self.contacts[c]

    def move(self) -> None:
        if self.contacts:
            self.contacts[self.r.choice(list(self.contacts))]["account_id"] = self.r.choice(list(self.accounts))

    def rename(self) -> None:
        """A company's website and name become another's: it leaves one group of duplicates and joins another."""
        k, other = (self.r.choice(list(self.accounts)) for _ in range(2))
        if self.company[k] != self.company[other]:
            self.fixed += self.size(k) > 1
            self.new += 1
            if self.csv:  # with no id, a row under another name is another record: its empty fields go and come back
                self.new += self.missing(k)
                self.gone += self.missing(k)
            self.accounts[k] |= {f: self.accounts[other][f] for f in ("domain", "name")}
            self.company[k] = self.company[other]

    def address(self) -> None:
        """A contact's address becomes a new one."""
        if self.contacts:
            c = self.r.choice(list(self.contacts))
            self.fixed += self.repeats(c) > 1
            self.contacts[c]["email_hash"] = f"{self.id():064x}"

    def deal(self) -> None:
        k = self.id()
        self.deals[k] = {"account_id": self.r.choice(list(self.accounts)), "stage": "Open", "amount": 1000 + k,
                         "created_at": "2026-12-01T00:00:00Z", "closed_at": None, "outcome": None}  # fmt: skip

    def nothing(self) -> None:
        pass

    def open(self) -> int:
        groups = Counter(self.company[k] for k in self.accounts)
        addresses = Counter(v["email_hash"] for v in self.contacts.values())
        return (sum(map(self.missing, self.accounts)) + sum(n - 1 for n in groups.values())
                + sum(n - 1 for n in addresses.values()))  # fmt: skip


EVENTS = (World.fresh, World.twin, World.blank, World.fill, World.delete, World.merge, World.merge, World.person, World.person, World.leave,
          World.move, World.rename, World.address, World.deal, World.nothing)  # fmt: skip


def look(w: World, last: watch.State | None, now: datetime) -> watch.State:
    accounts = w.rows(w.accounts, "account_id")
    contacts, deals = w.rows(w.contacts, "contact_id"), w.rows(w.deals, "opp_id")
    people, money, _ = review_lists.links(accounts, contacts, deals)
    found = watch.duplicates(accounts)
    today = watch.scan(accounts, contacts, deals, found, now)
    if last:
        last = watch.carry(last, today)
        watch.check_sudden(last, today)  # one ordinary change is never too much
    state = watch.compare(last, today, now=now, data_at=now.strftime(watch.STAMP), rules_id="r")
    lines = watch.rows(state, today, watch.since(now, 7), accounts=accounts, found=found, people=people, money=money)
    dupes, fixes = watch.fresh(state, watch.since(now, 7))
    assert bool(lines) == bool(dupes or fixes) and len(lines) <= len(dupes) + len(fixes)
    return json.loads(json.dumps(state))  # type: ignore[no-any-return]


def case(number: int) -> int:
    """Run one made-up CRM through its checks; returns how many checks."""
    r = random.Random(number)
    w = World(r, csv=r.random() < 0.3)
    now, checks = T0, r.randint(2, 5)
    state = look(w, None, now)
    assert watch.count(state) == w.open(), number
    assert watch.fresh(state, watch.since(now, 7)) == ([], []), "the first check calls nothing new"
    for _ in range(checks):
        w.new = w.fixed = w.gone = 0
        before = watch.count(state)
        # One event between checks shows exactly which count is wrong; several may cancel out (blank, then fill).
        r.choice(EVENTS)(w)
        now += timedelta(days=1, minutes=r.randint(0, 600))
        state = look(w, state, now)
        got = {k: sum(v.values()) for k, v in state["history"][now.strftime("%Y-%m-%d")].items()}
        assert (got["new"], got["fixed"] + got["gone"]) == (w.new, w.fixed + w.gone), number
        # Rows with no id that hold the same can't be told apart, so there "fixed" and "gone" can trade places.
        assert w.csv or got["gone"] == w.gone, number
        assert watch.count(state) == w.open() == before + w.new - w.fixed - w.gone, number
        assert len(watch.fresh(state, now.strftime("%Y-%m-%d"))[0]) + len(
            watch.fresh(state, now.strftime("%Y-%m-%d"))[1]) == w.new, number  # fmt: skip
    return checks


NAMES = ("Acme", "Acme Inc", "ACME, Ltd.", "Acme Labs", "Birch", "Birch LLC", "Birchs", "Cedarwood", "Cedarwoods", "", " ", "\u00c5cme",
         "\u0410cme", "\U0001f333 Tree", "=1+1", "a#1", "csv:x-row-3", "Test Company 3", "New\nLine", "\u202eemcA", "x" * 300, "Inc")
SITES = ("acme.test", "eu.acme.test", "acme.co", "acme.net", "birch.test", "birch.net", "cedar.test", "cedar.net", "gmail.com", "",
         "https://www.acme.test/x?y", "ACME.test.", "b\u00fccher.test", "not a site", "a..b", "co.uk", "acme.co.uk", "1.2.3.4", "@", "x#1.test")
SIZES, DATES = (None, 0, 5, -1, 10**12), ("2026-12-01T00:00:00Z", "", "soon", "1970-01-01", "2031-01-01T00:00:00Z")


def hostile(number: int) -> int:
    """Names and websites that nearly match, or are not one at all, in no pattern. No bookkeeper can say what each
    change should find, so these are the things that must hold whatever it is."""
    r = random.Random(number)
    made = [0]

    def rec(prefix: str) -> str:
        made[0] += 1
        return f"{prefix}{made[0]}"

    def company() -> dict[str, Any]:
        row: dict[str, Any] = {"account_id": rec(r.choice(("hubspot:", "csv:leads-row-"))), "name": r.choice(NAMES), "domain": r.choice(SITES),
               "segment_id": r.choice(("s", None)), "region": "US", "employees": r.choice(SIZES), "owner_id": r.choice(("o", "")),
               "source_ids": '{"crm": "x"}', "merged_into": None}
        if row["account_id"].startswith("hubspot:"):  # an import always writes these two itself for a file's rows
            row |= {"source_ids": r.choice(('{"crm": "x"}', "?")), "merged_into": r.choice((None,) * 9 + ("hubspot:1",))}
        return row

    def extras() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        at = [a["account_id"] for a in accounts] + ["hubspot:0", ""]
        return ([{"contact_id": f"hubspot:{n}", "account_id": r.choice(at), "email_hash": f"{n:064x}"} for n in range(r.randint(0, 5))],
                [{"opp_id": rec("hubspot:"), "account_id": r.choice(at), "amount": r.choice(SIZES), "stage": "s", "created_at": r.choice(DATES),
                  "closed_at": r.choice((None, *DATES)), "outcome": r.choice((None, "won", "lost"))} for _ in range(r.randint(0, 4))])

    def look(last: watch.State | None, n: int) -> tuple[watch.State, tuple[int, int, int]]:
        now = T0 + timedelta(days=n)
        found = watch.duplicates(accounts)
        today = watch.scan(accounts, contacts, deals, found, now)
        if last:
            last = watch.carry(last, today)
            if n % 3 < 2:  # only the order changed, or which company a contact is at
                watch.check_sudden(last, today)
        state = watch.compare(last, today, now=now, data_at="", rules_id="")
        people, money, _ = review_lists.links(accounts, contacts, deals)
        watch.rows(state, today, watch.since(now, 0), accounts=accounts, found=found, people=people, money=money)
        t = dict.fromkeys(("new", "fixed", "gone"), 0)
        t |= {k: sum(v.values()) for k, v in state["history"].get(now.strftime("%Y-%m-%d"), {}).items()}
        assert last is None or watch.count(last) + t["new"] - t["fixed"] - t["gone"] == watch.count(state), number
        members = [k for g in state["groups"] for k in g]
        assert len(members) == len(set(members)) and all(list(g.values()).count(None) == 1 for g in state["groups"]), number
        return json.loads(json.dumps(state)), (t["new"], t["fixed"], t["gone"])

    accounts = [company() for _ in range(r.randint(1, 8))]
    contacts, deals = extras()
    state, _ = look(None, 0)
    for n in range(1, 4):
        r.shuffle(accounts)
        moved = {}
        for row, a in enumerate(accounts, 1000 * n):  # a CSV file sorted another way: its rows get other numbers
            if a["account_id"].startswith("csv:"):
                moved[a["account_id"]] = a["account_id"] = f"csv:leads-row-{row}"
        for x in contacts + deals:
            x["account_id"] = moved.get(x["account_id"], x["account_id"])
        r.shuffle(contacts)
        r.shuffle(deals)
        state, t = look(state, 3 * n)
        assert t == (0, 0, 0), f"{number}: the same CRM read in another order"
        for c in contacts:  # among companies that are there, so no link breaks
            if any(a["account_id"] == c["account_id"] for a in accounts):
                c["account_id"] = r.choice(accounts)["account_id"]
        state, t = look(state, 3 * n + 1)
        assert t == (0, 0, 0), f"{number}: only contacts moved"
        what = r.randint(0, 4)
        if what == 0:
            accounts.append(company())
        elif what == 1 and len(accounts) > 1:
            del accounts[r.randrange(len(accounts))]
        elif what == 2:
            accounts = r.sample(accounts, r.randint(1, len(accounts)))
        elif what == 3:
            accounts[r.randrange(len(accounts))] |= {"name": r.choice(NAMES), "domain": r.choice(SITES)}
        else:
            contacts, deals = extras()
        state, _ = look(state, 3 * n + 2)
    return 9


def loss(number: int) -> int:
    """A CRM that changes in ordinary ways, and then the tool also loses sight of part of it: a file or a column is
    missing, whole or in part. The loss must be refused exactly when it is past the limits, and the rest never."""
    r = random.Random(number)
    size = r.randint(3, r.choice((8, 40, 90)))

    def company(n: int, like: int) -> dict[str, Any]:
        return {"account_id": f"hubspot:{n}", "name": f"Firm{like}", "domain": f"firm{like}.example", "segment_id": "s",
                "region": "US", "employees": 5, "owner_id": "o", "source_ids": '{"crm": "x"}', "merged_into": None}  # fmt: skip

    accounts = {n: company(n, n) for n in range(1, size + 1)}
    copies = {n: r.randint(1, size) for n in range(size + 1, size + 1 + r.randint(0, size))}
    accounts |= {n: company(n, like) for n, like in copies.items()}
    contacts = [{"contact_id": f"hubspot:{n}", "account_id": f"hubspot:{r.choice([*accounts, 999])}",
                 "email_hash": f"{n:064x}"} for n in range(r.randint(0, 2 * size))]  # fmt: skip
    deals = [{"opp_id": f"hubspot:{n}", "account_id": f"hubspot:{r.choice([*accounts, 999])}", "stage": "s", "amount": 5 + n,
              "created_at": "2026-12-01T00:00:00Z", "closed_at": None, "outcome": None} for n in range(r.randint(0, 2 * size))]

    def scan(now: datetime) -> watch.Scan:
        rows = list(accounts.values())
        return watch.scan(rows, contacts, deals, watch.duplicates(rows), now)

    last = watch.compare(None, scan(T0), now=T0, data_at="", rules_id="")
    # Ordinary, however many at once: a cleanup merges duplicates (into the old id or a new one), a company or two is
    # deleted with all its records, people move, and every open deal gets old.
    for n, like in copies.items():
        if r.random() < 0.5:
            to = like
            if r.random() < 0.5 and like in accounts:
                to = 1000 + n
                accounts[to] = accounts.pop(like) | {"account_id": f"hubspot:{to}"}
            for v in contacts + deals:
                if v["account_id"] in (f"hubspot:{n}", f"hubspot:{like}") and to in accounts:
                    v["account_id"] = f"hubspot:{to}"
            if to in accounts:
                del accounts[n]
    alone = [k for k in accounts if k <= size and k not in copies.values()]
    for k in r.sample(alone, min(len(alone), r.randint(0, 2), len(accounts) - 1)):
        del accounts[k]
        contacts = [c for c in contacts if c["account_id"] != f"hubspot:{k}"]
        deals = [d for d in deals if d["account_id"] != f"hubspot:{k}"]
    moved_to = set[str]()
    for c in contacts:
        if c["account_id"] != "hubspot:999" and r.random() < 0.3:
            c["account_id"] = f"hubspot:{r.choice(list(accounts))}"
            moved_to.add(c["account_id"])
    later = T0 + timedelta(days=r.randint(1, 900))
    watch.check_sudden(watch.carry(last, scan(later)), scan(later))

    field = r.choice(FIELDS)
    what = r.choice(("contacts", "deals", "contact links", "deal links", "amounts", "a field", "companies"))
    linked = [v for v in (contacts if what == "contact links" else deals) if v["account_id"] != "hubspot:999"]
    # A contact that moved to a company that then goes has lost its link, and is refused as one: not what is asked here.
    choices: dict[str, list[Any]] = {"contacts": contacts, "deals": deals, "amounts": deals, "a field": list(accounts.values()),
                       "companies": [accounts[k] for k in alone if k in accounts and f"hubspot:{k}" not in moved_to]}  # fmt: skip
    rows = choices.get(what, linked)
    hit = r.sample(rows, r.choice((len(rows), r.randint(0, len(rows)), min(len(rows), r.randint(0, 12)))))
    was, others = len(rows), 0
    # Those that are at a company are counted on their own too: losing all of them is a lost link or a lost file.
    at_company = ((sum(v["account_id"] != "hubspot:999" for v in hit), sum(v["account_id"] != "hubspot:999" for v in rows))
                  if what in ("contacts", "deals") else (0, 0))
    if what == "contacts":
        contacts = [c for c in contacts if c not in hit]
    elif what == "deals":
        deals = [d for d in deals if d not in hit]
    elif what == "companies":  # and every record at one of them stays, at no company
        others = len(last["accounts"]) - len(rows)
    for v in hit:
        if what in ("contact links", "deal links"):
            v["account_id"] = ""
        elif what == "amounts":
            v["amount"] = None
        elif what == "a field":
            v[field] = None
        elif what == "companies":
            del accounts[int(v["account_id"].split(":")[1])]
    today = scan(later)
    try:
        watch.check_sudden(watch.carry(last, today), today)
        stopped = False
    except watch.Refused:
        stopped = True
    n = len(hit)
    if what == "companies":  # up to two were deleted above, and those count too
        assert stopped or n <= 5 or n * 10 <= was + others, number
        assert not stopped or (n + 2 > 5 and (n + 2) * 10 > was + others) or not accounts, number
    else:
        assert stopped == any((n > 5 and n * 10 > of) or n == of > 2 for n, of in ((n, was), at_company)), (
            f"{number}: {n} of {was} {what}")  # fmt: skip
    return 2


def test_a_loss_is_refused_past_the_limits_and_ordinary_changes_never_are() -> None:
    assert sum(loss(FIRST + n) for n in range(CASES // 3)) == 2 * (CASES // 3)


def test_odd_and_nearly_matching_records_never_raise_a_false_alarm() -> None:
    assert sum(hostile(FIRST + n) for n in range(CASES // 3)) == 9 * (CASES // 3)


def test_every_change_is_counted_once_and_nothing_else_is() -> None:
    assert sum(case(FIRST + n) for n in range(CASES)) >= 2 * CASES
