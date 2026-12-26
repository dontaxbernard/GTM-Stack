"""`make slipping TENANT=acme FILES="invoices.csv"`: which customers are ordering less or have stopped, in dollars.

Reads the invoices a business exports from its accounting system (`revenue.invoices` says what counts as a sale;
`revenue.slipping` has the rules) and writes two files to `out/slipping/`:

    slipping_customers.csv    who stopped, who orders less, and who to check first, each with the most money first
    slipping_customers.html   the same as one page to read, print or show: the totals and the largest of each kind

It calls no service, changes nothing, contacts nobody and never changes the invoice files. The files it writes hold
customers' names; the lines printed here hold counts and totals only. Both are deleted before the invoices are read, so
a run that is refused for its files leaves no earlier list. Exits 1 when refused.

Optional: --dates mdy|dmy when a date like 03/04/2026 can't be told; --column customer="Bill To Name" when a column
has a name this doesn't know; --quiet-days, --drop and --oldest-days change the rules; --allow-gap accepts files with a
month in which nobody was billed; --name is the business's name on the page.
"""

from __future__ import annotations

import argparse
import html
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from types import MappingProxyType

from gtm_stack import crm
from gtm_stack.cli import page_view
from gtm_stack.crm import csv_files, sync
from gtm_stack.data import briefs, lifecycle
from gtm_stack.outbound import monthly
from gtm_stack.quality import review_lists
from gtm_stack.revenue import invoices, slipping

ROOT = Path(__file__).resolve().parents[3]
FOLDER, LIST, PAGE = "slipping", "slipping_customers.csv", "slipping_customers.html"
HALVES = (f"{LIST}.partial", f"{PAGE}.partial")
HEADER = ("Rank", "What Happened", "Customer", "Amount", "Currency", "What The Amount Is", "Why It Is Here",
          "Last Order", "Days Since", "Usual Days Between Orders", "Billed In Their Last 12 Months",
          "Check First")  # fmt: skip
NAMES = {slipping.STOPPED: "Stopped ordering", slipping.LESS: "Ordering less"}
OLD, TOO_OLD = 7, 45  # days since the last invoice in the files: say so, and refuse
SHOWN = 25  # rows of each kind on the page
LAST, BILLED, CHECK = "Last order", "Billed in their last 12 months", "Check first"
STYLE = """.wide{overflow-x:auto}table{border-collapse:collapse;width:100%;min-width:600px;margin:6px 0 14px}
th,td{text-align:left;vertical-align:top;padding:5px 8px;border-top:1px solid #d5dbe1}td.n{white-space:nowrap}"""


class Refused(RuntimeError):
    """The list can't be made safely; the message says what to do."""


def column(text: str) -> tuple[str, str]:
    name, _, header = text.partition("=")
    if name not in invoices.COLUMNS or not csv_files.squash(header):
        raise argparse.ArgumentTypeError("write it like customer=\"Bill To\"; the names are "
                                         + ", ".join(invoices.COLUMNS))  # fmt: skip
    return name, header


def money(value: Mapping[str, int]) -> str:
    return " + ".join(slipping.money(n, c) for c, n in value.items()) or "nothing"


def rows(found: slipping.Found) -> list[tuple[object, ...]]:
    """The ones to check first have no rank: they are in no total, and nobody should call them yet."""
    rank = {id(r): n for k in slipping.KINDS for n, r in enumerate(found.ready(k), 1)}
    return [(rank.get(id(r), ""), NAMES[r.kind], r.customer, f"{r.cents / 100:.2f}", r.currency,
             r.about, r.why, r.last.isoformat(), r.days, r.usual, f"{r.year / 100:.2f}",
             "; ".join(r.check)) for r in found.rows]  # fmt: skip


def _table(some: Sequence[slipping.Slipping], last: str) -> str:
    """`last` is the header of the last column, and says what goes in it."""
    head = ("Customer", "Amount", "Why", last)
    cell: dict[str, Callable[[slipping.Slipping], str]] = {
        LAST: lambda r: html.escape(r.last.isoformat()), CHECK: lambda r: page_view.text("; ".join(r.check)),
        BILLED: lambda r: html.escape(slipping.money(r.year, r.currency))}  # fmt: skip
    wrap = "" if last == CHECK else "n"
    body = "".join(
        f'<tr><td>{page_view.text(r.customer)}</td><td class="n">{html.escape(slipping.money(r.cents, r.currency))}'
        f"</td><td>{html.escape(r.why)}</td>"
        f'<td class="{wrap}">{cell[last](r)}</td></tr>'
        for r in some[:SHOWN])  # fmt: skip
    more = f"<p>And {len(some) - SHOWN:,} more in {LIST}.</p>" if len(some) > SHOWN else ""
    return (f'<div class="wide"><table><tr>{"".join(f"<th>{h}</th>" for h in head)}</tr>{body}</table></div>{more}'
            if some else "<p>Nobody.</p>")  # fmt: skip


def _people(n: int) -> str:
    return f"{n:,} customer{'s' * (n != 1)}"


def to_html(found: slipping.Found, name: str, *, warnings: Sequence[str] = (),
            not_counted: Mapping[str, int] = MappingProxyType({}), made_up: bool = False) -> str:
    """The page: self-contained, and it loads nothing."""
    said = "".join(f"<li>{page_view.text(w)}</li>" for w in warnings)
    rest, rows_out = ("".join(f"<li>{n:,}: {html.escape(why)}</li>" for why, n in sorted(some.items()))
                      for some in (found.left_out, not_counted))  # fmt: skip
    title = html.escape(f"{name}: customers who are slipping")
    stopped, less = (found.ready(k) for k in slipping.KINDS)
    check = [r for r in found.rows if r.check]
    tiles = "".join(f'<div class="tile">{label}<b>{html.escape(big)}</b><span class="why">{note}</span></div>'
                    for label, big, note in (
        ("Stopped ordering", money(found.value(slipping.STOPPED)),
         f"{_people(len(stopped))}, by what they were billed in the 12 months up to their last order"),
        ("Ordering less", money(found.value(slipping.LESS)), f"{_people(len(less))}, by how much less in their last "
         "3 to 6 months than a year earlier"),
        ("To check first", _people(len(check)), "in neither amount")))  # fmt: skip
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width='
        f'device-width,initial-scale=1"><title>{title}</title><style>{monthly.STYLE}{STYLE}</style></head><body>\n'
        + ('<p class="made-up">Made-up data: these are not real customers.</p>' if made_up else "")
        + (f'<ul class="made-up">{said}</ul>' if said else "")
        + f'<h1>{title}</h1><p class="when">From invoices dated {found.start} to {found.end}. “Today” on this page is '
        f'{found.end}.</p><div class="tiles">{tiles}</div>\n<h2>Stopped ordering</h2>{_table(stopped, LAST)}\n'
        f"<h2>Ordering less</h2>{_table(less, BILLED)}\n<h2>Check first</h2>{_table(check, CHECK)}\n"
        f"<h2>Not on the list</h2><ul>{rest}</ul>\n"
        + (f"<h2>Rows of the files that were not counted</h2><ul>{rows_out}</ul>\n" if rows_out else "") +
        "<footer><p>Every amount is added up from the invoices; nothing is estimated, and none of it is money sure to "
        "come back. This list does not know who asked not to be called, so look that up first. Each customer is "
        "compared with their own past, never with others. A steady customer can still land here after an unusual "
        "month, so ask before you assume.</p></footer>\n</body>"
        "</html>\n")  # fmt: skip


def look(args: argparse.Namespace, rules: slipping.Rules,
         today: date) -> tuple[invoices.Book, slipping.Found, list[str]]:  # fmt: skip
    """The invoices, who is slipping, and what to warn about; `make win-back` starts from the same."""
    book = invoices.read(args.files, today=today, dates=args.dates, named=dict(args.column))
    found = slipping.find(book, rules)
    old = (today - found.end).days
    if old > TOO_OLD:
        raise Refused(f"the last invoice in the files is from {found.end}, so the list would name customers who have "
                      "ordered since; export them again up to today")  # fmt: skip
    if (gap := slipping.missing_stretch(book)) and not args.allow_gap:
        raise Refused(f"nobody was billed between {gap[0]} and {gap[1]}, so a file may be missing; add it, or add "
                      "--allow-gap if the business was closed")  # fmt: skip
    warnings = list(book.notes)
    if old > OLD:
        warnings.append(f"the last invoice is {old} days old; anyone who ordered since is still on the list")
    if (found.end - found.start).days < slipping.LOOK_BACK:
        warnings.append("the files hold less than two years, so a customer who buys only in one season can look like "
                        "one who stopped, and fewer who buy less are found; export two years or more")  # fmt: skip
    if found.judged and len([r for r in found.rows if r.kind == slipping.STOPPED]) * 2 > found.judged:
        warnings.append("over half of the customers with a pattern look like they stopped; check that the files hold "
                        "every invoice up to their last day")  # fmt: skip
    return book, found, warnings


def _list(args: argparse.Namespace, rules: slipping.Rules, folder: Path, today: date,
          say: Callable[[str], None]) -> None:  # fmt: skip
    book, found, warnings = look(args, rules, today)
    review_lists.save(folder / HALVES[0], HEADER, rows(found))
    (folder / HALVES[1]).write_text(to_html(found, args.name or args.tenant, warnings=warnings,
                                            not_counted=book.left_out, made_up=args.made_up),
                                    encoding="utf-8")  # fmt: skip
    for half, whole in zip(HALVES, (LIST, PAGE), strict=True):
        (folder / half).replace(folder / whole)
    stopped, less = (found.ready(k) for k in slipping.KINDS)
    say(f"slipping: {len(book.invoices):,} invoices and credits of {found.customers:,} customers, dated {found.start} "
        f"to {found.end}, from {book.files} file(s)")  # fmt: skip
    say(f"  stopped ordering: {len(stopped):,}, billed {money(found.value(slipping.STOPPED))} in the 12 months up to "
        "their last order")  # fmt: skip
    say(f"  ordering less: {len(less):,}, billed {money(found.value(slipping.LESS))} less than before")
    if n := sum(bool(r.check) for r in found.rows):
        say(f"  {n:,} more to check first, at the end of the list and in no total")
    say("  every amount is added up from the invoices, and is not money sure to come back")
    for why, n in sorted(found.left_out.items()):
        say(f"  not on the list: {n:,} customers: {why}")
    for why, n in sorted(book.left_out.items()):
        say(f"  not counted: {n:,} rows: {why}")
    for warning in warnings:
        say(f"  WARNING: {warning}")
    say(f"slipping: the list is {folder / LIST}, and the page to show is {folder / PAGE}")


def options(ap: argparse.ArgumentParser) -> None:
    usual = slipping.Rules()
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--files", type=Path, nargs="+", required=True, help="CSV files, or a folder that holds them")
    ap.add_argument("--dates", choices=csv_files.ORDERS)
    ap.add_argument("--column", type=column, action="append", default=[], metavar="NAME=HEADER")
    ap.add_argument("--quiet-days", type=int, default=usual.quiet)
    ap.add_argument("--drop", type=int, default=usual.drop, metavar="PERCENT")
    ap.add_argument("--oldest-days", type=int, default=usual.oldest)
    ap.add_argument("--allow-gap", action="store_true")
    ap.add_argument("--name")
    ap.add_argument("--made-up", action="store_true")
    ap.add_argument("--out", type=Path, default=ROOT / "out")


def chosen(ap: argparse.ArgumentParser, args: argparse.Namespace) -> slipping.Rules:
    if not args.tenant.strip():
        ap.error("--tenant names the business")
    try:
        return slipping.Rules(args.quiet_days, args.drop, args.oldest_days)
    except ValueError as err:
        ap.error(str(err))


def main(argv: Sequence[str] | None = None, *, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    options(ap)
    args = ap.parse_args(argv)
    rules = chosen(ap, args)
    folder = args.out / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            briefs.bind(args.out, args.tenant)
            if any(folder.resolve() in (p.resolve(), *p.resolve().parents) for p in args.files):
                raise Refused(f"the invoice files are in {folder}, which every run empties; move them")
            for name in (LIST, PAGE):
                (folder / name).unlink(missing_ok=True)
            try:
                _list(args, rules, folder, clock().astimezone().date(), say)
            finally:
                for name in HALVES:
                    (folder / name).unlink(missing_ok=True)
    except (Refused, crm.ImportFailed, lifecycle.LifecycleError, sync.Busy) as err:
        say(f"slipping: refused: {err}")
        return 1
    except OSError as err:
        say(f"slipping: refused: unexpected {type(err).__name__}; check the files and the disk, then run it again")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
