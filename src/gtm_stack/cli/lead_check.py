"""`make lead-check LEADS=leads.csv ARGS="--proof proof.csv --price email=0.02 --price phone=0.05"`: which leads are
worth paying to look up, before any money is spent.

Reads a list of leads and the proof collected for them (`outbound.buy_gate` has the rules, docs/lead-check.md the
columns) and writes two files to `out/lead-check/`, with every lead in one of them:

    buy-list.csv    the leads whose proof holds, what to look up for each and the most it can cost
    not-buying.csv  the rest, each with why

It never opens a page, calls a service or buys anything: a person reads the buy list, says yes, and only then is it
looked up. Without `--proof`, no lead passes. `--price` names what to look up (email, phone or both) and the highest
price of one. Files hold names; the lines printed here hold counts and row numbers only. Both files are deleted before
anything is read, so a run that is refused can't leave an earlier list to buy from. Exits 1 when refused.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from gtm_stack import crm
from gtm_stack import email_sending as mail
from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.outbound import buy_gate as gate
from gtm_stack.quality import review_lists

ROOT = Path(__file__).resolve().parents[3]
FOLDER, BUY_LIST, REST = "lead-check", "buy-list.csv", "not-buying.csv"
BUY_HEADER = ("Account", "Website", "Contact Name", "Contact Title", "Contact LinkedIn URL", "Look Up",
              "Most It Can Cost", "Proof", "Note")  # fmt: skip
REST_HEADER = ("Row", "Account", "Contact Name", "Verdict", "Why")


def price(text: str) -> tuple[str, Decimal]:
    item, _, amount = text.partition("=")
    try:
        value = Decimal(amount)
    except InvalidOperation:
        value = Decimal(0)
    if item not in gate.ITEMS or not value.is_finite() or value <= 0:
        raise argparse.ArgumentTypeError("write it like email=0.02 or phone=0.05, above zero")
    return item, value


def stopped(db: Path) -> set[str]:
    """What is kept, as hashes, of people who asked not to be contacted; nothing before the first email or call."""
    if not db.is_file():
        return set()
    conn = warehouse.connect(db)
    try:
        warehouse.migrate(conn)
        return mail.stopped_digests(conn)
    finally:
        conn.close()


def _check(args: argparse.Namespace, folder: Path, now: datetime, say: Callable[[str], None]) -> None:
    prices = dict(args.price)
    leads = gate.read(args.leads, gate.LEAD)
    proof = gate.read(args.proof, gate.PROOF) if args.proof else []
    found, astray = gate.judge(leads, proof, today=now.astimezone().date(), want=prices,
                               stopped=stopped(args.out / "warehouse.db"))  # fmt: skip
    buy = [v for v in found if v.call == gate.BUY]
    review_lists.save(folder / REST, REST_HEADER, [
        (v.lead.number, v.lead["account"], v.lead["name"], v.call, "; ".join(v.why))
        for v in found if v.call != gate.BUY])  # fmt: skip
    partial = folder / (BUY_LIST + ".partial")
    review_lists.save(partial, BUY_HEADER, [
        (*(v.lead[f] for f in ("account", "website", "name", "title", "linkedin")), " and ".join(v.buy),
         f"{gate.cost([v], prices)}", "; ".join(v.proof), "; ".join(v.notes)) for v in buy])  # fmt: skip
    partial.replace(folder / BUY_LIST)
    calls = Counter(v.call for v in found)
    say(f"lead-check: {len(found)} leads: {calls[gate.BUY]} ready to buy, {calls[gate.CHECK]} to check first, "
        f"{calls[gate.STOP]} not to buy, {calls[gate.HAVE]} with nothing left to look up")  # fmt: skip
    if astray:
        say(f"  {len(astray)} proof row(s) fit no lead by company and contact name, so they count for nothing: "
            f"row {', '.join(map(str, astray[:10]))}{' and more' if len(astray) > 10 else ''}")
    if not args.proof:
        say("  no proof file was given, so no lead can pass (docs/lead-check.md says what to put in one)")
    if new := sum(bool(v.notes) for v in buy):
        say(f"  {new} of them started this job lately: a lookup may bring back their last employer's details")
    if buy:
        say(f"  the most it can cost: ${gate.cost(buy, prices)} for {sum(len(v.buy) for v in buy)} lookups")
        say(f"  nothing was bought: read {folder / BUY_LIST} and approve it first")
    say(f"  the rest, with why: {folder / REST}")


def main(argv: Sequence[str] | None = None, *, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--leads", type=Path, required=True)
    ap.add_argument("--proof", type=Path, help="one row per page or search that was looked at")
    ap.add_argument("--price", type=price, action="append", required=True, metavar="ITEM=PRICE",
                    help="what to look up and the highest price of one: email=0.02, phone=0.05")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    args = ap.parse_args(argv)
    if len(dict(args.price)) < len(args.price):
        ap.error("give each --price once")
    folder = args.out / FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            for name in (BUY_LIST, REST):
                (folder / name).unlink(missing_ok=True)
            _check(args, folder, clock(), say)
    except (crm.ImportFailed, lifecycle.LifecycleError, sync.Busy) as err:
        say(f"lead-check: refused: {err}")
        return 1
    except (OSError, sqlite3.Error) as err:
        say(f"lead-check: refused: unexpected {type(err).__name__}; check the files and the disk, then run it again")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
