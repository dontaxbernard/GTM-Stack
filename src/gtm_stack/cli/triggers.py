"""`make triggers TENANT=<t>`: which companies to contact first, from what changed there lately.

Internal: not part of what customers buy, and left out of the customer package (packaging/build.sh).

    ARGS="--add seen.csv"              keep what was seen, one row for each change (docs/triggers.md has the columns)
    ARGS="--contacted acme.example"    they were contacted today, or on the day in --on 2026-12-31: they leave the top
                                       of the list until something new is recorded
    ARGS="--hold acme.example --why 'confirm their size'"
                                       listed under Check first with the reason, whatever its points
    ARGS="--leave-alone acme.example"  not a fit, or they asked not to be contacted: off the list for good
    ARGS="--put-back acme.example"     undo all of these
    ARGS=--made-up                     a banner saying the companies aren't real, for practice

Every run writes the list again, to `out/triggers/`: `contact-first.html` to read and `contact-first.csv` with every
company. It opens no page, contacts nobody, sends nothing and buys nothing: a person decides who to call.
`outbound.triggers` has the rules and points. The files name companies, so the lines printed here hold counts only.
Exits 1 when refused, and then the earlier list and everything kept so far stay as they were.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from pathlib import Path

from gtm_stack import crm
from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.outbound import triggers
from gtm_stack.quality import review_lists

ROOT = Path(__file__).resolve().parents[3]
FOLDER, PAGE, LIST = "triggers", "contact-first.html", "contact-first.csv"
HEADER = ("Order", "Group", "Points", "Account", "Website", "What Changed", "When", "Source URL", "Also", "Last Looked",
          "Contacted On")  # fmt: skip


def _marks(args: argparse.Namespace, conn: sqlite3.Connection, today: date, now: datetime) -> None:
    for site in args.contacted:
        triggers.mark(conn, args.tenant, site, now, contacted=args.on or today)
    for site in args.hold:
        triggers.mark(conn, args.tenant, site, now, held=args.why.strip())
    for site in args.leave_alone:
        triggers.mark(conn, args.tenant, site, now, alone=today)
    for site in args.put_back:
        triggers.mark(conn, args.tenant, site, now)


def _run(args: argparse.Namespace, now: datetime, say: Callable[[str], None]) -> None:
    today = now.astimezone().date()
    rows = [triggers.read(p, today) for p in args.add]  # every file is read before any is kept
    conn = warehouse.connect(args.out / "warehouse.db")
    try:
        warehouse.migrate(conn)
        with conn:  # all of it, or none
            added = [triggers.add(conn, args.tenant, seen, now) for seen in rows]
            _marks(args, conn, today, now)
        found, alone = triggers.rank(conn, args.tenant, today)
    finally:
        conn.close()
    folder = args.out / FOLDER
    folder.mkdir(exist_ok=True)
    halves = {name: folder / f"{name}.partial" for name in (LIST, PAGE)}
    review_lists.save(halves[LIST], HEADER, [
        (n, c.group, c.points, c.account, c.site,
         "; ".join(f"{triggers.KINDS[x.kind].label}: {x.what}" for x in c.changes),
         "; ".join(x.happened_on for x in c.changes), " ".join(x.url for x in c.changes), "; ".join(triggers.notes(c)),
         c.looked, c.contacted) for n, c in enumerate(found, 1)])  # fmt: skip
    halves[PAGE].write_text(triggers.to_html(found, today, made_up=args.made_up), encoding="utf-8")
    for name, half in halves.items():
        half.replace(folder / name)
    for path, (kept, late) in zip(args.add, added, strict=True):
        say(f"  {path.name}: {kept} rows kept" + (f", {late} left out: a later look is already here" if late else ""))
    many = Counter(c.group for c in found)
    say(f"triggers: {len(found)} companies: " + ", ".join(f"{many[g]} {g.lower()}" for g in triggers.GROUPS))
    if alone:
        say(f"  {alone} more are left alone, as you asked")
    if old := sum(today - date.fromisoformat(c.looked) > triggers.LOOKED for c in found):
        say(f"  {old} were last looked at over {triggers.LOOKED.days} days ago, so nothing seen there "
            "counts until you look again")
    say(f"triggers: read {folder / PAGE}")


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("write the day like 2026-12-31") from None


def main(argv: Sequence[str] | None = None, *, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--add", type=Path, action="append", default=[], metavar="FILE")
    ap.add_argument("--contacted", action="append", default=[], metavar="WEBSITE")
    ap.add_argument("--on", type=_day, metavar="DAY")
    ap.add_argument("--hold", action="append", default=[], metavar="WEBSITE")
    ap.add_argument("--why", default="", metavar="REASON")
    ap.add_argument("--leave-alone", action="append", default=[], metavar="WEBSITE")
    ap.add_argument("--put-back", action="append", default=[], metavar="WEBSITE")
    ap.add_argument("--made-up", action="store_true")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    args = ap.parse_args(argv)
    now = clock()
    if not args.tenant.strip():
        ap.error("--tenant names the business")
    if args.on and (not args.contacted or args.on > now.astimezone().date()):
        ap.error("--on is the past day they were contacted, and goes with --contacted")
    if bool(args.hold) != bool(args.why.strip()):
        ap.error("--hold and --why go together: say what has to be settled first")
    args.out.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            briefs.bind(args.out, args.tenant)
            _run(args, now, say)
    except (crm.ImportFailed, triggers.UnknownCompany, lifecycle.LifecycleError, sync.Busy) as err:
        say(f"triggers: refused: {err}")
        return 1
    except (OSError, sqlite3.Error, warehouse.MigrationError) as err:
        say(f"triggers: refused: unexpected {type(err).__name__}; check the files and the disk, then run it again")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
