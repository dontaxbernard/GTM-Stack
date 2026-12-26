"""The invoices of a made-up company 7 to 15 years old, as its accounting system would export the last three of them, with
the right answer for each customer known from what was planted.

Most customers are steady, once-only or long gone. The rest stopped, buy less, buy only in season, changed the spelling of
their name, or are nobody in particular (`Cash Sale`). Some have two records
under two spellings, and the orders moved from one to the other. The files have the mess real ones do: names in any case,
credits, voided invoices, payments, footers, two exports that overlap, and jobs under a customer. The QuickBooks report is
an Excel file, as QuickBooks makes it.
"""

from __future__ import annotations

import csv
import random
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from tests.revenue import workbook

STYLES = ("flat", "lines", "quickbooks")
# What each kind of customer should be: on the list as this, or not at all.
WANT = {"stopped": "Stopped ordering", "big": "Stopped ordering", "less": "Ordering less"}
KINDS = (("steady", 40), ("once", 50), ("stopped", 9), ("less", 6), ("season", 5), ("gone", 8), ("new", 6), ("moved", 1),
         ("nobody", 1), ("test", 1), ("big", 1), ("two records", 3))  # fmt: skip
WORDS = ("Birch", "Cobalt", "Dune", "Elm", "Fern", "Gorse", "Heron", "Iris", "Juniper", "Kestrel", "Larch", "Maple", "Nettle",
         "Osprey", "Pine", "Quartz", "Rowan", "Sable", "Tamar", "Umber", "Vale", "Willow", "Yarrow", "Zephyr")  # fmt: skip
TRADES = ("Foods", "Freight", "Hydraulics", "Dental", "Roofing", "Printing", "Farms", "Cafe", "Motors", "Supply")


Files = Mapping[str, Sequence[Sequence[object]]]


@dataclass
class Buyer:
    kind: str
    name: str
    id: str
    orders: dict[date, int] = field(default_factory=dict)  # cents by day, credits taken off
    names: tuple[str, ...] = ()
    last: date | None = None

    def billed(self, end: date, days: int) -> int:
        return sum(v for d, v in self.orders.items() if 0 <= (end - d).days < days)


@dataclass
class Made:
    buyers: list[Buyer]
    files: Files
    end: date
    planted: Counter[str]

    def write(self, folder: Path) -> list[Path]:
        folder.mkdir(parents=True, exist_ok=True)
        for name, rows in self.files.items():
            if name.endswith(".xlsx"):
                (folder / name).write_bytes(workbook.workbook(rows))
                continue
            with (folder / name).open("w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(rows)
        return [folder / n for n in self.files]


def _name(n: int) -> str:
    """A different name for each number, no two a slip of the keys apart."""
    letters = "bcdfghjklmnprstvz"
    word = ""
    for shift in (0, 1, 2):  # each letter is written twice over, so that two words differ in several places
        x = n // 17**shift % 17
        word += letters[x] + "aeiou"[x % 5] + letters[(x * 7 + 3 * shift + 5) % 17] + "ou"[x % 2]
    return f"{WORDS[n % 24]} {word.title()} {TRADES[n // 24 % 10]}"


def _days(r: random.Random, first: int, last: int, gap: int, jitter: float) -> list[int]:
    out, at = [], float(first)
    while at <= last:
        out.append(round(at))
        at += max(1.0, gap * r.uniform(1 - jitter, 1 + jitter))
    return out


def _misspelled(r: random.Random, name: str) -> str:
    """The same company as somebody else typed it into another record."""
    first, middle, last = name.split(" ")
    at = r.randrange(2, len(middle) - 1)
    return r.choice((f"{first} {middle[:at]}{middle[at + 1:]} {last}", f"{first} {middle}", f"The {name}",
                     f"{first} {middle} {last} Services", f"{first} {middle[:at]}{middle[at]}{middle[at:]} {last}"))  # fmt: skip


def make(seed: int, customers: int, end: date, style: str = "", years: int = 3) -> Made:
    span = 365 * years  # days in the files
    r = random.Random(f"invoices {seed}")  # nosec B311: test data
    style = style or STYLES[seed % 3]
    kinds, weights = zip(*KINDS, strict=True)
    zero = end - timedelta(days=span - 1)
    buyers: list[Buyer] = []
    for n in range(customers):
        kind = "steady" if n == 0 else r.choices(kinds, weights)[0]
        b = Buyer(kind, _name(n), f"C{10_000 + n}")
        gap, size = r.choice((7, 14, 30, 30, 30, 60, 60, 91, 91, 91)), r.randrange(5_000, 900_000)
        first, last = r.randrange(0, 40), span - 1
        if kind in ("stopped", "big"):  # "big" has a slip of the keys in the last one
            last -= round(max(2.6 * gap, gap + 80, 50)) + r.randrange(0, 150)
        elif kind == "gone":
            last -= r.randrange(560, 700)
            gap = min(gap, 30)
        elif kind == "new":
            first = span - r.randrange(20, 200)
        elif kind == "less":
            gap = r.choice((7, 14, 30, 30, 30))
        days = _days(r, first, last, gap, 0.15)
        slid = span - r.randrange(190, 240)
        if kind == "once":
            days = [r.randrange(0, span)]
        elif kind == "season":  # the same five months every year, over by the end of the files
            off = r.randrange(60, 200)
            days = [d for d in _days(r, first, last, 14, 0.15) if off <= (span - 1 - d) % 365 < off + 150]
        elif kind == "nobody":
            b.name = r.choice(("Cash Sale", "Walk-in Customer", "CASH CUSTOMER", "Misc. Customer"))
        elif kind == "test":
            b.name = r.choice(("Test Customer", "ZZ Test 1", "Sample Account"))
        for d in days:
            cents = round(size * r.uniform(0.9, 1.1))
            if kind == "less" and d >= slid:
                cents = round(cents * 0.35)
            elif kind == "big" and d == days[-1]:
                cents *= 1000
            b.orders[zero + timedelta(days=d)] = cents
        b.names = (b.name,) * 3 + (b.name.upper(), f" {b.name}, Inc. ") if kind not in ("nobody", "test") else (b.name,)
        if kind == "moved":  # from one day on their invoices carry another name
            b.names = (b.name,)
            cut = span - r.randrange(260, 400)
            b.orders = {d: v for d, v in b.orders.items() if (d - zero).days < cut}
            twin = Buyer("moved to", f"{b.name} Holdings", f"D{10_000 + n}", names=(f"{b.name} Holdings",))
            twin.orders = {zero + timedelta(days=d): size for d in range(cut + 5, span, gap)}
            buyers.append(twin)
        if kind == "two records":  # orders go to either, until nobody uses this one any more: the customer never slowed
            b.names, other = (b.name,), _misspelled(r, b.name)
            twin = Buyer("other record", other, f"E{10_000 + n}", names=(other,))
            cut = span - r.randrange(200, 400)
            moved = r.choice((1, 0.8))  # all of the orders since, or most
            twin.orders = {d: v for d, v in b.orders.items() if r.random() < (moved if (d - zero).days >= cut else 0.4)}
            b.orders = {d: v for d, v in b.orders.items() if d not in twin.orders}
            buyers.append(twin)
        b.last = max(b.orders, default=None)
        buyers.append(b)
    planted = Counter(b.kind for b in buyers)
    files = {"flat": _flat, "lines": _lines, "quickbooks": _quickbooks}[style](r, buyers, end, planted)
    return Made(buyers, files, end, planted)


def _money(r: random.Random, cents: int) -> str:
    n = f"{abs(cents) / 100:.2f}"
    n = r.choice((n, n, f"${abs(cents) / 100:,.2f}"))
    return n if cents >= 0 else r.choice((f"-{n}", f"({n})"))


def _all(buyers: Sequence[Buyer]) -> list[tuple[date, Buyer, int]]:
    out = [(d, b, v) for b in buyers for d, v in b.orders.items()]
    out.sort(key=lambda x: (x[0], x[1].id))
    return out


def _flat(r: random.Random, buyers: list[Buyer], end: date, planted: Counter[str]) -> Files:
    """One row for each invoice, in two exports that overlap by months, with voids, drafts and credits among them."""
    head = ("Invoice Number", "Customer Name", "Customer ID", "Invoice Date", "Due Date", "Total", "Amount Due", "Status")
    rows: list[tuple[date, Sequence[str]]] = []
    n = 1000
    for day, b, cents in _all(buyers):
        n += 1
        who, when = r.choice(b.names), f"{day:%m/%d/%Y}"
        if r.random() < 0.02:  # billed too much, and the rest taken off again with a credit
            planted["credit"] += 1
            rows.append((day, (f"CR-{n}", who, b.id, when, "", _money(r, -5000), "0.00", "Paid")))
            cents += 5000
        rows.append((day, (f"INV-{n}", who, b.id, when, when, _money(r, cents), "0.00", r.choice(("Paid", "Overdue", "Open")))))
        if r.random() < 0.02:
            planted["void or draft"] += 1
            rows.append((day, (f"V-{n}", who, b.id, when, when, _money(r, cents), "0.00", r.choice(("Void", "Draft")))))
    split, again = end - timedelta(days=400), end - timedelta(days=460)
    foot = ("Exported by the accounting system",)
    return {"invoices-old.csv": [head, *(x for d, x in rows if d <= split), foot],
            "invoices-new.csv": [head, *(x for d, x in rows if d >= again)]}  # fmt: skip


def _lines(r: random.Random, buyers: list[Buyer], end: date, planted: Counter[str]) -> Files:
    """One row for each line, with the invoice's total repeated on it, and credit notes."""
    rows: list[Sequence[str]] = [("ContactName", "EmailAddress", "InvoiceNumber", "InvoiceDate", "DueDate", "Total",
                                  "InvoiceAmountDue", "Description", "Quantity", "LineAmount", "Currency", "Type", "Status")]
    for n, (day, b, cents) in enumerate(_all(buyers), 1):
        who, when, extra = r.choice(b.names), f"{day:%d %b %Y}", 0
        if r.random() < 0.02:
            planted["credit"] += 1
            extra = 7000
            rows.append((who, "", f"CN-{n}", when, "", "70.00", "", "Return", "1", "70.00", "USD", "Sales credit note", "Paid"))
        parts = r.randrange(1, 4)
        each = [(cents + extra) // parts] * (parts - 1)
        each.append(cents + extra - sum(each))
        rows += [(who, "", f"INV-{n}", when, when, f"{(cents + extra) / 100:.2f}", "0", f"Item {k}", "1", f"{v / 100:.2f}",
                  "USD", "Sales invoice", "Paid") for k, v in enumerate(each)]  # fmt: skip
    return {"xero.csv": rows}


def _quickbooks(r: random.Random, buyers: list[Buyer], end: date, planted: Counter[str]) -> Files:
    """A report by customer: names on lines of their own, jobs inside some, totals, payments and a footer. One that is longer
    than an Excel sheet can be is exported in parts, each with some of the customers."""
    top: list[Sequence[object]] = [("Sales by Customer Detail",), ("Acme Supply",), (f"January 1, 2020 - {end:%B %d, %Y}",), (),
                                 ("", "Date", "Transaction Type", "Num", "Product/Service", "Amount", "Balance")]  # fmt: skip
    foot: list[Sequence[object]] = [("TOTAL", "", "", "", "", workbook.Formula("F6+F7", "1.0"), ""), (),
                                    ("Friday, Dec 25, 2026 10:22 AM GMT-8 - Accrual Basis",)]  # fmt: skip
    rows, n = [*top], 0
    files: dict[str, Sequence[Sequence[object]]] = {}

    together: dict[str, list[Buyer]] = defaultdict(list)
    for b in buyers:
        together[b.name].append(b)
    for name, same in sorted(together.items()):
        orders = sorted((d, v) for b in same for d, v in b.orders.items())
        jobs = r.random() < 0.1 and len(orders) > 1
        cut = len(orders) // 2 if jobs else len(orders)
        rows.append((name,))
        for k, (day, cents) in enumerate(orders):
            if jobs and k == cut:
                planted["job"] += 1
                rows.append(("Site 2",))
            n += 1
            when = f"{day:%m/%d/%Y}"
            half = cents // 2
            rows.append(("", when, "Invoice", str(n), "Parts", half / 100, ""))
            rows.append(("", when, "Invoice", str(n), "Labor", (cents - half) / 100, ""))
            if r.random() < 0.05:
                planted["payment"] += 1
                rows.append(("", when, "Payment", str(n), "", -cents / 100, ""))
        if jobs:
            rows.append(("Total for Site 2", "", "", "", "", workbook.Formula("F6+F7", "1.0"), ""))
        rows.append((f"Total for {name}{' with sub-customers' * jobs}", "", "", "", "",
                     workbook.Formula("F6+F7", "1.0"), ""))  # fmt: skip
        if len(rows) > 1_000_000:
            files[f"quickbooks-{len(files) + 1}.xlsx"] = [*rows, *foot]
            rows = [*top]
    return {**files, "quickbooks.xlsx": [*rows, *foot]}


def check(made: Made, rows: Sequence[dict[str, str]]) -> tuple[list[str], Counter[str]]:
    """What is wrong with a list, and how many of each kind of customer it holds."""
    wrong: list[str] = []
    on: Counter[str] = Counter()
    listed = defaultdict(list)
    for x in rows:
        listed[x["Customer"].casefold().replace(", inc.", "").strip()].append(x)
    for b in made.buyers:
        found = listed.get(b.name.casefold(), [])
        if len(found) > 1:
            wrong.append(f"{b.kind} is listed twice")
            continue
        got = found[0] if found else None
        ready = got is not None and not got["Check First"]
        on[f"{b.kind}: {'ready' if ready else 'check' if got else 'not listed'}"] += 1
        if (want := WANT.get(b.kind)) and len(b.orders) >= 4:
            if got is None or got["What Happened"] != want:
                wrong.append(f"{b.kind}, last {b.last}, is not listed as that: {got and got['What Happened']}")
        elif got and b.kind in ("nobody", "test", "once", "gone", "new", "season", "moved to"):
            wrong.append(f"{b.kind} is listed: {got['Why It Is Here']}")
        elif ready and b.kind in ("moved", "big") and got:
            wrong.append(f"{b.kind} is not marked to check: {got['Why It Is Here']}")
        if got and got["What Happened"] == WANT["stopped"] and b.last:
            amount, right = round(float(got["Amount"]) * 100), b.billed(b.last, 365)
            if amount != right or got["Last Order"] != b.last.isoformat():
                wrong.append(f"{b.kind}: billed {right} up to {b.last}, listed as {amount} up to {got['Last Order']}")
        elif got:
            against = [round((b.billed(made.end - timedelta(days=365), n) - b.billed(made.end, n)) / 100, 2)
                       for n in range(90, 183)]  # fmt: skip
            if "year earlier" in got["Why It Is Here"] and float(got["Amount"]) not in against:
                wrong.append(f"{b.kind}: {got['Amount']} less is in no stretch")
    return wrong, on
