"""A business's invoices, from the Excel or CSV files its accounting system exports (QuickBooks, Xero, Stripe and most
others), or a plain spreadsheet with a customer, a date and an amount.

What each row is worth is settled here, before anything is counted:

- **An invoice counts once.** Lines of one invoice are added up, a total repeated on each of its lines is taken once,
  and an invoice that is in two files is read from the file that goes on longest.
- **Only sales count.** Payments, estimates, bills, drafts and voided invoices are left out. A credit takes money off.
- **A report's own rows are no invoices.** Titles, a customer's name on a line of its own and the "Total for ..." under
  it are read as what they are. A customer's jobs (`Birch:Site 2`, or a heading inside a heading) are that customer's.
- **Nothing is guessed.** A row that can't be read is counted, and its customer noted (`Book.unclear`). Too many, dates
  that could be month or day first, a report about something else, or two files that may hold the same sales stop the
  read with a message that names the file and row, never a customer.

Files are read on this machine and never changed.
"""

from __future__ import annotations

import csv
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from gtm_stack import crm
from gtm_stack.crm import csv_files
from gtm_stack.revenue import excel

# Column headers, best first, compared without case, spaces or punctuation. So "Customer #" is also a plain "Customer",
# which beside a "Customer Name" holds the id in a Stripe export; alone it is both, and does no harm.
COLUMNS: dict[str, tuple[str, ...]] = {
    "customer": ("Customer Name", "Customer Full Name", "Customer", "Contact Name", "Client Name", "Client", "Bill To",
                 "Bill To Name", "Billing Name", "Sold To", "Sold To Name", "Buyer", "Account Name", "Company Name",
                 "Company", "Name", "Source Name"),
    "id": ("Customer ID", "Customer Number", "Customer No", "Customer No.", "Customer #", "Customer Code", "Cust ID",
           "Client ID", "Account Number", "Account No"),
    "date": ("Invoice Date", "Date", "Transaction Date", "Txn Date", "Order Date", "Issue Date", "Date Issued",
             "Issued", "Sale Date", "Posting Date", "Document Date", "Date (UTC)", "Created (UTC)", "Created At",
             "Created"),
    "amount": ("Line Amount", "Line Total", "Extended Amount", "Extended Price", "Invoice Total", "Total Amount",
               "Invoice Amount", "Grand Total", "Total", "Amount", "Net Amount", "Total Price", "Total Sales",
               "Net Sales", "Sales", "Subtotal"),
    "number": ("Invoice Number", "Invoice No", "Invoice No.", "Invoice #", "Invoice ID", "Num", "No.", "Number",
               "Invoice", "Document Number", "Doc Number", "Order Number", "Transaction Number", "Invoice/CM #",
               "Invoice/Credit Memo #", "Invoice Ref", "Doc No", "Reference Number", "Reference",
               "Ref No", "Ref", "ID"),
    "type": ("Transaction Type", "Type", "Document Type"),
    "status": ("Invoice Status", "Financial Status", "Status"),
    "canceled": ("Cancelled At", "Canceled At", "Voided At", "Date Voided"),
    "refunded": ("Refunded Amount", "Amount Refunded"),
    "currency": ("Currency", "Currency Code", "Invoice Currency"),
}  # fmt: skip
LINE = frozenset({"lineamount", "linetotal", "extendedamount", "extendedprice"})  # always one line's, never repeated
TOTAL = frozenset({"total", "invoicetotal", "grandtotal", "totalamount", "invoiceamount"})  # may be, on every line
# A column of the things sold: each row is then a line of an invoice, not the whole of it.
SOLD = re.compile(r"qty|quantity|price(?!level|list|group|tier|book)|(?<!business)unit|hours|item|descri|product"
                  r"|sku|stockcode|uom|service(?!address|area|location|cent|rep)"
                  r"|\A(?:rate|parts?|part(?:no|num|number|code|id))\Z")  # fmt: skip
SALE = frozenset({"invoice", "salesreceipt", "salesinvoice", "taxinvoice", "cashsale", "sale", "sales", "charge",
                  "order", "statementcharge", "accrec", "inv", "si"})  # fmt: skip
CREDIT = frozenset({"creditmemo", "creditnote", "salescreditnote", "salescredit", "credit", "refund", "refundreceipt",
                    "salesreturn", "return", "accreccredit", "sc"})  # fmt: skip
NO_SALE = frozenset({"payment", "receivepayment", "deposit", "estimate", "quote", "salesorder", "purchaseorder", "bill",
                     "billpayment", "check", "cheque", "expense", "journal", "journalentry", "generaljournal",
                     "transfer", "vendorcredit", "purchase", "timeactivity", "delayedcharge", "inventoryadjustment",
                     "purchaseinvoice", "purchasecreditnote", "accpay",
                     # Sage's codes; its sales are SI and SC.
                     "sr", "sa", "pi", "pc", "pp", "pa", "pr", "br", "bp", "jc", "jd", "jr", "jp", "cr", "cp", "vr",
                     "vp"})  # fmt: skip
# An invoice nobody owes or was asked for. One that was never paid is still an order.
DROPPED = re.compile(r"\A(?:draft|proforma|quote|estimate)|void|delet|cancel|reject|declin|(?<!partially)(?<!partial)"
                     r"(?<!partly)refunded|fail|expire|uncaptured|incomplete|blocked|reversed|requires")  # fmt: skip
ORDERED = re.compile(r"(?:auto|un|not|part\w*?)?(?:paid|open|overdue|pastdue|due|sent|email|view|approved|authori[sz]ed"
                     r"|await|partial|refunded|closed|complete|succe|active|issued|uncollect|writ|baddebt|posted|pending"
                     r"|invoiced|fulfilled|shipped|delivered|printed|final|outstanding|disputed|billed"
                     r"|deposited)")  # fmt: skip
# A report whose rows are not grouped by customer, by the title above its columns.
OTHER_REPORT = re.compile(r"\b(?:by|per) (?:product|item|class|location|department|rep\b|sales rep|vendor|supplier"
                          r"|account|month)|\b(?:purchases?|bills?|expenses?|vendors?|general ledger|profit and loss"
                          r"|profit & loss)\b", re.IGNORECASE)  # fmt: skip
CODE = r"(?:[A-Z]{2,3}\s?[$]?|[$€£¥])"
AMOUNT = re.compile(rf"(\()?\s*(-)?\s*({CODE})?\s*(-)?\s*(\d[\d.,\s]*|\.\d+)\s*({CODE})?\s*(-)?\s*(\))?")
SYMBOLS = {"$": "", "€": "EUR", "£": "GBP", "¥": "JPY"}
FIRST = date(1990, 1, 1)
READ = (".csv", ".xlsx")
LINES = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+")  # as a file is split: `str.splitlines` ends lines elsewhere too
NOT_READ = frozenset({".xls", ".xlsm", ".ods", ".numbers", ".tsv", ".zip"})
SOME, SHARE = 3, 0.05  # unreadable rows a file may have: this many, or this part of its rows

LEFT = ("payments, quotes, bills and other rows that are no sale", "drafts, and voided, failed or canceled sales",
        "invoices for nothing", "a type or status this doesn't know", "no date that can be read",
        "a date before 1990", "a date still to come", "no amount that can be read", "no customer",
        "an invoice that is in the files twice")  # fmt: skip
NO_SALES, NOT_REAL, NOTHING, UNKNOWN, NO_DATE, TOO_OLD, AHEAD, NO_AMOUNT, NO_CUSTOMER, TWICE = LEFT
UNREAD = (UNKNOWN, NO_DATE, TOO_OLD, NO_AMOUNT, NO_CUSTOMER)


@dataclass(frozen=True)
class Invoice:
    customer: str  # as written, without the job after a colon
    id: str  # the accounting system's number for the customer, or ""
    day: date
    cents: int
    currency: str
    number: str = ""


@dataclass
class Book:
    invoices: list[Invoice] = field(default_factory=list)
    left_out: Counter[str] = field(default_factory=Counter)  # why -> rows or invoices
    unclear: set[str] = field(default_factory=set)  # customers with a row that couldn't be counted
    files: int = 0
    notes: list[str] = field(default_factory=list)  # what a person should know about how a file was read
    coins: dict[str, str] = field(default_factory=dict)  # a currency not written as a code -> what it is called here

    def coin(self, written: str) -> str:
        """The currency's code. Any other text gets a number instead, since it could be anything, a name included."""
        if not written or (written.isupper() and len(written) == 3 and written.isalpha()):
            return written
        if m := re.fullmatch(r"([A-Za-z]{3})(?:\s*[-(].*)?", written):
            return m[1].upper()
        return self.coins.setdefault(written.casefold(), f"currency {len(self.coins) + 1}")


@dataclass(frozen=True)
class _Row:
    number: int  # as a spreadsheet shows it
    cells: Mapping[str, str]
    customer: str  # from its column, or the heading it is under
    whole: tuple[str, ...]


def _worth(one: Invoice, cents: int) -> Invoice:
    return Invoice(one.customer, one.id, one.day, cents, one.currency, one.number)


def refuse(name: str, why: str) -> crm.ImportFailed:
    return crm.ImportFailed("bad_file", f"{name}: {why}")


@lru_cache(maxsize=65_536)  # the same prices come again and again
def cents(raw: str, *, point: bool = False) -> tuple[int, str] | None:
    """An amount and the currency it names: `$1,200.50`, `(45.00)`, `-€3`, `1.200,50 EUR`. With `point`, the file writes
    decimals after a point, so `1.234` is not a thousand."""
    m = AMOUNT.fullmatch(raw.strip().replace("\u2212", "-").replace("\u00a0", " "))
    if m is None or bool(m[1]) != bool(m[8]) or sum(bool(m[i]) for i in (1, 2, 4, 7)) > 1:
        return None
    digits = m[5].strip()
    if not (point and re.fullmatch(r"\d+\.\d+", digits)) and not digits.startswith("."):
        digits = csv_files.money(digits)
    if not re.fullmatch(r"\d*\.?\d+|\d+\.", digits):
        return None
    code = (m[3] or m[6] or "").replace(" ", "")
    code = SYMBOLS.get(code, code.rstrip("$"))
    value = int((Decimal(digits) * 100).to_integral_value())
    return (-value if any(m[i] for i in (1, 2, 4, 7)) else value), {"US": ""}.get(code, code)


def find_columns(header: Sequence[str], named: Mapping[str, str]) -> dict[str, list[int]]:
    keys, out = [csv_files.squash(h) for h in header], {}
    for name, wanted in COLUMNS.items():
        want = [csv_files.squash(w) for w in ((named[name],) if name in named else wanted)]
        if at := [i for w in want if w for i, k in enumerate(keys) if k == w]:
            out[name] = at
    if {"billingname", "name"} <= set(keys) and not {"customer", "number"} & set(named):
        # Shopify, where "Name" is the order's.
        out |= {"customer": [keys.index("billingname")], "number": [keys.index("name")]}
    return out


def _header(top: Sequence[Sequence[str]], named: Mapping[str, str], rows: list[list[str]],
            delimiter: str = "") -> list[tuple[int, int, dict[str, list[int]], list[list[str]], str]]:  # fmt: skip
    """The first of these rows that names the most columns, with how many and which; none when no row has a date and an
    amount."""
    known = [(len(cols), at, cols, rows, delimiter) for at, cells in enumerate(top)
             if {"date", "amount"} <= set(cols := find_columns(cells, named))]  # fmt: skip
    return [max(known, key=lambda k: k[0])] if known else []


def _table(path: Path, named: Mapping[str, str]) -> tuple[list[list[str]], int, dict[str, list[int]]]:
    """The file's rows, which one is the header, and where its columns are."""
    try:
        raw = path.read_bytes()
    except OSError:
        raise refuse(path.name, "can't be read (is the path right? several files go in one folder)") from None
    found: list[tuple[int, int, dict[str, list[int]], list[list[str]], str]] = []
    if excel.is_workbook(raw):
        for rows in excel.sheets(raw, path.name):
            found += _header(rows[: csv_files.HEADER_ROWS], named, rows)
        if len(found) > 1:
            raise refuse(path.name, "more than one of its sheets holds invoices; save each as a file of its own")
    else:
        text, _ = csv_files.decode(raw, path.name)
        for delimiter in ",;\t|":
            found += _header(csv_files._top_rows(text, delimiter), named, [], delimiter)
    if not found:
        raise refuse(path.name, "no row of headers has both a date and an amount, such as Invoice Date and Total; name "
                     "them with --column date=... and --column amount=...")  # fmt: skip
    _, at, cols, rows, delimiter = max(found, key=lambda f: f[0])
    if delimiter:
        try:
            # A line at a time, and each word kept once: years of sales say the same few things on millions of rows.
            lines = (m[0] for m in LINES.finditer(text))
            rows = [[*map(sys.intern, r)] for r in csv.reader(lines, delimiter=delimiter, strict=True)]
        except csv.Error:
            raise refuse(path.name, "a broken quote, so its rows can't be told apart; export it again") from None
    if missing := next((n for n in named if n not in cols), None):
        raise refuse(path.name, f"no column is called what --column {missing}=... says")
    return rows, at, cols


def _headed(rows: Sequence[Sequence[str]], start: int,
            cols: Mapping[str, list[int]]) -> Iterator[tuple[int, list[str], str]]:  # fmt: skip
    """Each row of a report that gives a customer's name on a line of its own, with the name it is under. A heading
    stays open until its own total, so one inside it is a job of that customer; one with no total ends at the next."""
    totals: Counter[str] = Counter()
    for cells in rows[start:]:
        if name := _total(cells, cols):
            totals[name] += 1
    open_: list[str] = []
    for number, cells in enumerate(rows[start:], start + 1):
        filled = [c.strip() for c in cells if c.strip()]
        if name := _total(cells, cols):
            totals[name] -= 1
            if name in map(str.casefold, open_):
                while open_.pop().casefold() != name:
                    pass
        elif len(filled) == 1 and not _at(cells, cols["date"]):
            open_ = [n for n in open_ if totals[n.casefold()] > 0] + [filled[0]]
        elif filled:
            yield number, list(cells), open_[0] if open_ else ""


def _at(cells: Sequence[str], columns: Sequence[int]) -> str:
    """The first of a field's columns that holds something."""
    for i in columns:
        if i < len(cells) and (v := cells[i].strip()) and v.lower() not in csv_files.EMPTY:
            return v
    return ""


def _total(cells: Sequence[str], cols: Mapping[str, list[int]]) -> str:
    """Whose total a report's own row is, in lower case ("total" for the whole report's), or "" for any other row."""
    first = next((c.strip() for c in cells if c and not c.isspace()), "")
    if first[:5].casefold() not in ("total", "grand", "subto", "sub t"):
        return ""
    if _at(cells, cols["date"]) or len([c for c in cells if c.strip()]) < 2:
        return "" if first.casefold() not in ("total", "grand total", "totals") else "total"
    m = re.fullmatch(r"(?:grand |sub ?)?totals?(?:\s+for)?\s*[:-]?\s*(.*?)(?:\s+with sub-customers)?", first,
                     re.IGNORECASE)  # fmt: skip
    return (m[1].casefold() or "total") if m else ""


def _rows(path: Path, named: Mapping[str, str]) -> tuple[list[_Row], frozenset[str], bool]:
    """The file's rows of data; whether its amounts are each one `LINE`'s, may be a `TOTAL`, or nobody can say; and
    whether each row is a line of an invoice."""
    rows, at, cols = _table(path, named)
    title = " ".join(c for cells in rows[:at] for c in cells)
    if "customer" not in cols and OTHER_REPORT.search(title):
        raise refuse(path.name, "its title says it is not a list of sales by customer; export the invoices, or a sales "
                     "by customer detail report")  # fmt: skip
    names = {n: ix for n, ix in cols.items() if n != "amount"}
    column = cols["amount"][0]  # one column: two are never added up or swapped row by row
    flat = [(n, cells) for n, cells in enumerate(rows[at + 1 :], at + 2) if any(c.strip() for c in cells)]
    dated = [cells for _, cells in flat if _at(cells, cols["date"])]
    own = cols.get("customer") or cols.get("id", [])
    grouped = not own or sum(bool(_at(c, own)) for c in dated) * 2 < len(dated)
    found = _headed(rows, at + 1, cols) if grouped else (
        (n, cells, "") for n, cells in flat
        if not _total(cells, cols) and sum(bool(c.strip()) for c in cells) > 1)  # fmt: skip
    out = [_Row(n, {k: _at(cells, ix) for k, ix in names.items()} | {"amount": _at(cells, [column])},
                _at(cells, own) or under, tuple(cells)) for n, cells, under in found]  # fmt: skip
    if grouped and out and not any(r.customer for r in out):
        raise refuse(path.name, "no column names the customer; name it with --column customer=...")
    header = csv_files.squash(rows[at][column])
    lines = grouped or any(SOLD.search(csv_files.squash(h)) for i, h in enumerate(rows[at])
                           if not any(i in ix for ix in cols.values()))  # fmt: skip
    kind = LINE if grouped else next((k for k in (LINE, TOTAL) if header in k), frozenset())
    return out, kind, lines or kind == LINE


def _order(path: Path, rows: Sequence[_Row], given: str | None) -> str | None:
    pairs = [(int(m[1]), int(m[3])) for r in rows if (m := csv_files.NUMERIC_DATE.fullmatch(r.cells.get("date", "")))]
    day_first, month_first = any(a > 12 >= b for a, b in pairs), any(b > 12 >= a for a, b in pairs)
    if day_first and month_first:
        raise refuse(path.name, "some of its dates are month first and some day first; export it again")
    if day_first or month_first:
        return "dmy" if day_first else "mdy"
    if any(a != b for a, b in pairs) and given is None:
        raise refuse(path.name, "its dates (like 03/04/2026) could be month first or day first; add --dates mdy or "
                     "--dates dmy")  # fmt: skip
    return given


def customer_of(name: str) -> str:
    """The customer a job is for: `Birch Labs:Site 2` is Birch Labs'."""
    name = " ".join(name.split())
    return re.split(r"(?<=\S):(?=\S)(?!//)", name, maxsplit=1)[0] if ":" in name else name


def _file(path: Path, book: Book, *, today: date, dates: str | None, named: Mapping[str, str]) -> list[Invoice]:
    rows, amounts, lines = _rows(path, named)
    order = _order(path, rows, dates)
    point = any(re.search(r"\d\.\d{1,2}\)?-?\s*(?:[A-Z]{3})?\Z", r.cells["amount"]) for r in rows)
    kinds = {csv_files.squash(r.cells.get("type", "")) for r in rows}
    typed = bool(kinds & (SALE | CREDIT | NO_SALE))  # else "Type" is about something else, such as the product
    states = {csv_files.squash(r.cells.get("status", "")) for r in rows} - {""}
    known = {s for s in states if DROPPED.search(s) or ORDERED.match(s)}
    for what, unread_words in (("type", kinds - {""} if not typed else ()), ("status", states if not known else ())):
        if unread_words:
            book.notes.append(f"{path.name}: its {what} column has no word this knows, so its rows were all counted")
    bad: dict[str, list[int]] = defaultdict(list)
    parts: dict[tuple[str, str, date], list[tuple[Invoice, int]]] = defaultdict(list)
    billed = {r.cells.get("number") for r in rows if r.cells["amount"]}  # invoices with an amount on some row
    days: dict[str, date | None] = {}
    first: dict[tuple[str, str, str], str] = {}
    # An invoice with two amounts has lines, whatever the columns are called.
    lines = lines or any(first.setdefault((r.cells.get("number", ""), r.customer, r.cells["date"]), r.cells["amount"])
                         != r.cells["amount"] for r in rows if r.cells.get("number") and r.cells["amount"])  # fmt: skip
    before: set[tuple[str, ...]] = set()
    same_lines = 0
    alone: list[Invoice] = []  # no number, so each row is an invoice

    def skip(why: str, r: _Row) -> None:
        book.left_out[why] += 1
        if why in (UNKNOWN, AHEAD, *UNREAD):
            bad[why].append(r.number)
            book.unclear.add(customer_of(r.customer))

    for r in rows:
        kind = csv_files.squash(r.cells.get("type", "")) if typed else "sale"
        if kind in NO_SALE:
            skip(NO_SALES, r)
            continue
        state = csv_files.squash(r.cells.get("status", "")) if known else ""
        if DROPPED.search(state) or r.cells.get("canceled"):
            skip(NOT_REAL, r)
            continue
        written, worth = r.cells["date"], cents(r.cells["amount"], point=point)
        number = r.cells.get("number", "")
        returned = r.cells.get("refunded")
        back = cents(returned, point=point) if returned else (0, "")
        if not r.cells["amount"] and (number in billed if number else not written):
            continue  # a second line of an order that has its total on the first, or a note
        if written not in days:  # the same few hundred days, over and over
            stamp = csv_files.read_date(written, order) if written else None
            days[written] = date.fromisoformat(stamp[:10]) if stamp else None
        day = days[written]
        why = (UNKNOWN if kind not in SALE | CREDIT or (state and state not in known) else NO_DATE if day is None else
               AHEAD if day > today + timedelta(days=1) else TOO_OLD if day < FIRST else
               NO_AMOUNT if worth is None or back is None else
               NO_CUSTOMER if not (r.customer or r.cells.get("id")) else "")  # fmt: skip
        if why or day is None or worth is None or back is None:
            skip(why, r)
            continue
        value, symbol = worth
        customer, cid = customer_of(r.customer or r.cells["id"]), r.cells.get("id", "")
        one = Invoice(customer, cid, day, -abs(value) if kind in CREDIT else value,
                      book.coin(r.cells.get("currency") or symbol), number)  # fmt: skip
        if number and r.whole in before:
            if not lines:  # one row for each invoice, and this one is there again, or two lines nobody can tell apart
                skip(TWICE, r)
                book.unclear.add(customer)
                continue
            same_lines += 1
        elif number:
            before.add(r.whole)
        refund = abs(back[0]) if one.cents > 0 else 0
        if number:
            parts[customer.casefold(), number, day].append((one, refund))
        else:
            alone.append(_worth(one, one.cents - refund))
    repeats = len(alone) - len({(i.customer, i.day, i.cents) for i in alone})
    if repeats > max(SOME, SHARE * len(alone)):
        book.notes.append(f"{path.name}: {repeats:,} rows repeat another's customer, day and amount, and no column has "
                          "invoice numbers; name it with --column number=...")  # fmt: skip
    if same_lines > 0.4 * len(rows):
        book.notes.append(f"{path.name}: {same_lines:,} rows are the same as another one of their invoice, and "
                          "were added up; check that nothing was pasted in twice")  # fmt: skip
    if len(bad[AHEAD]) > max(SOME, SHARE * len(rows)):
        book.notes.append(f"{path.name}: {len(bad[AHEAD]):,} rows are dated after today and were not counted")
    unread = [n for why in UNREAD for n in bad[why]]
    if len(unread) > max(SOME, SHARE * len(rows)):
        why = max(UNREAD, key=lambda w: len(bad[w]))
        if any(r.cells["amount"].startswith("=") for r in rows):
            raise refuse(path.name, "its amounts are formulas that were never worked out; open it in Excel, click "
                         "Enable Editing, save it, and use it again")  # fmt: skip
        raise refuse(path.name, f"{len(unread)} of {len(rows)} rows can't be used, most for {why} (row "
                     f"{', '.join(map(str, bad[why][:5]))}); fix the file, or name its "
                     "columns with --column, or take out rows that are no sale")  # fmt: skip
    # One invoice on several rows: its lines, to add up, or its total written on each, to take once.
    several = [p for p in parts.values() if len(p) > 1]
    same = sum(len({i.cents for i, _ in p}) == 1 for p in several)
    alike = same >= 0.95 * len(several)
    repeated = alike and amounts == TOTAL
    if several and alike and amounts != LINE:
        done = "counted once, as the invoice's total" if repeated else "added up, as its lines"
        book.notes.append(f"{path.name}: invoices on several rows have one amount on all of them; it was {done}")
    for p in parts.values():
        gross, refunds = [i.cents for i, _ in p], [n for _, n in p]
        value = gross[0] if repeated and len(set(gross)) == 1 else sum(gross)
        # A refund written on every row is the invoice's, once.
        alone.append(_worth(p[0][0], value - (refunds[0] if len(set(refunds)) == 1 else sum(refunds))))
    return alone


def _in(folder: Path) -> list[Path]:
    """The files in a folder that are read, once nothing else there would be passed over."""
    there = [f for f in sorted(folder.iterdir()) if not f.name.startswith((".", "~"))]
    if bad := next((f for f in there if f.suffix.lower() in NOT_READ or f.is_dir()), None):
        raise refuse(bad.name, "is in the folder but is no CSV or .xlsx file; save it as one of those there, or take "
                     "it out")  # fmt: skip
    if not (files := [f for f in there if f.suffix.lower() in READ]):
        raise refuse(folder.name, "holds no CSV or .xlsx file")
    return files


def read(paths: Sequence[Path], *, today: date, dates: str | None = None,
         named: Mapping[str, str] | None = None) -> Book:  # fmt: skip
    """Every sale in the files. `named`: this business's own header for a field of `COLUMNS`."""
    book = Book()
    each: list[Path] = []
    for p in paths:
        each += _in(p) if p.is_dir() else [p]
    found = [(p.name, _file(p, book, today=today, dates=dates, named=named or {})) for p in csv_files.find(each)]
    book.files = len(found)
    seen: set[tuple[str, str, date]] = set()
    bare: dict[tuple[str, date, int], str] = {}  # sales with no number -> the file they are in
    for name, sales in sorted(found, key=lambda f: max((i.day for i in f[1]), default=FIRST), reverse=True):
        mine = set()
        for i in sales:
            who = i.customer.casefold()
            if i.number and (who, i.number, i.day) in seen:
                book.left_out[TWICE] += 1
                continue
            if i.cents and not i.number and bare.get((who, i.day, i.cents), name) != name:
                raise refuse(name, f"some of its sales are in {bare[who, i.day, i.cents]} too, and with no invoice "
                             "numbers nobody can say if they are the same; give files that don't overlap")  # fmt: skip
            if i.number:
                mine.add((who, i.number, i.day))
            else:
                bare.setdefault((who, i.day, i.cents), name)
            if i.cents:
                book.invoices.append(i)
            else:
                book.left_out[NOTHING] += 1
        seen |= mine
    if not book.invoices:
        raise refuse(" and ".join(sorted(n for n, _ in found)), "no row is an invoice or a sale")
    book.unclear.discard("")
    return book
