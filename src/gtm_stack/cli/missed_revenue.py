"""`make missed-revenue TENANT=acme CRM=hubspot|salesforce|csv`: the money already in the CRM that nobody is working.

Reads the copy the last import or sync made (`out/crm/<crm>/warehouse.db`) and writes two files beside it:

    missed_revenue.csv    the call list: open deals gone quiet, lost deals worth another try and leads nobody followed
                          up with, the ones to check first last, each with its value, why it is there and its record
    missed_revenue.json   counts, totals per currency, and everything left out with why; no names

`gtm_stack.revenue` has the rules. It calls no service, changes nothing in the CRM and contacts nobody. A value is the
deal's own amount in the CRM, never an estimate, and is money that may be won, not money won.

Optional: --quiet-days, --lost-after-days, --lead-days and --oldest-days change the rules. HUBSPOT_PORTAL_ID (the number
at the top right of HubSpot) or SALESFORCE_INSTANCE_URL in the environment adds a link that opens each record. The first
time a record is listed is kept in the business's own database (`revenue_listed`). Files are deleted before anything is
read, so a run that is refused leaves no earlier list. Printed lines hold counts and totals only. Exits 1 when refused,
which includes a copy of the CRM read more than 7 days ago.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gtm_stack import crm, revenue
from gtm_stack.core import days
from gtm_stack.crm import salesforce, sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.quality import review_lists
from gtm_stack.revenue import listed

ROOT = Path(__file__).resolve().parents[3]
MAX_AGE = timedelta(days=7)
HEADER = ("Call Order", "Why It Is Here", "Company", "Value", "Currency", "What Happened", "Days", "Reach By", "Stage",
          "Owner", "Check First", "Record", "Open It")  # fmt: skip
NAMES = {revenue.QUIET: "Deal gone quiet", revenue.LOST: "Lost, worth another try",
         revenue.NEW_LEAD: "Lead nobody followed up with"}  # fmt: skip


NO_CALLS = {"hubspot": "section 3b: map do_not_call", "salesforce": "section 1: let the user read contacts' DoNotCall",
            "csv": "section 2c: add a Do Not Call column to every file of people"}  # fmt: skip


class Refused(RuntimeError):
    """The list can't be made safely; the message says what to do."""


def link_base(name: str, env: Mapping[str, str]) -> str:
    """What `listed.links` needs, checked, since it ends up in an address people click."""
    if name == "salesforce" and env.get("SALESFORCE_INSTANCE_URL"):
        return salesforce.instance(env["SALESFORCE_INSTANCE_URL"])
    portal = env.get("HUBSPOT_PORTAL_ID", "").strip() if name == "hubspot" else ""
    if portal and not re.fullmatch(r"[0-9]{1,20}", portal):
        raise Refused("HUBSPOT_PORTAL_ID must be a number (the one at the top right of HubSpot)")
    return portal


def money(value: Mapping[str, int]) -> str:
    return " + ".join(f"{n:,}{f' {c}' if c else ''}" for c, n in value.items()) or "no amounts"


def tables(db: Path, name: str, now: datetime) -> tuple[dict[str, list[dict[str, object]]], str, bool]:
    """The CRM copy's rows, when it was read, and whether that covered a "do not call" field."""
    again = "make csv-import" if name == "csv" else f"make crm-import CRM={name} or make crm-sync CRM={name}"
    if not db.is_file():
        raise Refused(f"nothing has been read from {name} yet; run {again} first")
    conn = warehouse.connect(db)
    try:
        warehouse.migrate(conn)
        row = conn.execute("SELECT at, no_calls_read, not_read FROM crm_reads WHERE crm = ?", (name,)).fetchone()
        if row is None:
            raise Refused(f"this copy of {name} was read before the list needed activity dates; run {again} first")
        if now - sync.when(row["at"]) > MAX_AGE:
            raise Refused(f"{name} was last read on {days.stamped(row['at'])}, so the list would name deals people "
                          f"have worked since; run {again} first")  # fmt: skip
        if sync.runs(conn, name) and sync.needs_recovery(conn, name):
            raise Refused(f"the last {name} sync didn't finish, so deals and people may be missing or out of date; run "
                          f"make crm-sync CRM={name} and check it passes first")  # fmt: skip
        out = {t: warehouse.rows(conn, t) for t in sync.OBJECTS}
        if "leads" in json.loads(row["not_read"] or "{}"):  # who among them asked to be left alone is not known
            out["leads"] = [p for p in out["leads"] if not p["is_lead"]]
        return out, row["at"], bool(row["no_calls_read"])
    finally:
        conn.close()


def _list(args: argparse.Namespace, rules: revenue.Rules, env: Mapping[str, str], now: datetime,
          say: Callable[[str], None]) -> None:  # fmt: skip
    folder = args.out / "crm" / args.crm
    base = link_base(args.crm, env)
    data, read_at, no_calls_read = tables(folder / "warehouse.db", args.crm, now)
    conn = warehouse.connect(args.db or args.out / "warehouse.db")
    try:
        warehouse.migrate(conn)
        found = revenue.find(data, now=now, rules=rules, contacted=listed.contacted(conn, args.tenant),
                             stopped=listed.stopped(conn))  # fmt: skip
        owner = f"{args.crm}:owner:"
        opens = listed.links(args.crm, found.rows, base)
        rows = [(n, NAMES[r.kind], r.company, r.amount, r.currency, r.why, r.days, " or ".join(r.reach), r.stage,
                 (r.owner_id or "").removeprefix(owner), "; ".join(r.check), r.record_id, link)
                for n, (r, link) in enumerate(zip(found.rows, opens, strict=True), 1)]
        summary = {
            "crm": args.crm, "made_at": sync.iso(now), "crm_read_at": read_at,
            "ready": {k: {"records": len(found.ready(k)), "value": found.value(k)} for k in revenue.KINDS},
            "check_first": sum(bool(r.check) for r in found.rows),
            "with_an_activity_date": {k: {"records": n, "of": of} for k, (n, of) in found.logged.items()},
            "do_not_call_read": no_calls_read,
            "left_out": [{"kind": k, "why": w, "records": n} for (k, w), n in sorted(found.left_out.items())],
        }  # fmt: skip
        halves = {f: folder / half for f, half in zip(listed.FILES, listed.HALVES, strict=True)}
        review_lists.save(halves[listed.CALL_LIST], HEADER, rows)
        halves[listed.SUMMARY].write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        new = listed.remember(conn, args.tenant, args.crm, found.rows, now)
        for f, half in halves.items():
            half.replace(folder / f)
    finally:
        conn.close()
    quiet, lost, leads = (found.ready(k) for k in revenue.KINDS)
    say(f"missed-revenue: {args.crm}, as read on {days.stamped(read_at)}")
    say(f"  open deals gone quiet: {len(quiet)}, worth {money(found.value(revenue.QUIET))}")
    say(f"  lost deals worth another try: {len(lost)}, worth {money(found.value(revenue.LOST))} when they were lost")
    say(f"  leads nobody followed up with: {len(leads)} (no value: a lead has no amount in the CRM)")
    if blank := sum(not r.amount for r in (*quiet, *lost)):
        say(f"  {blank} of those deals have no amount, so the totals leave them out")
    if n := summary["check_first"]:
        say(f"  {n} more to check before calling, at the end of the list and in no total")
    say("  this is what the deals say they are worth, not money won")
    (deals, all_deals), (people, all_people) = found.logged["deals"], found.logged["leads"]
    say(f"  {deals} of {all_deals} deals and {people} of {all_people} people have an activity date; a call nobody "
        "wrote down looks like silence")  # fmt: skip
    if not no_calls_read:
        say("  WARNING: no \"do not call\" field was read for everyone, so check each record before you call "
            f"(runbook {NO_CALLS[args.crm]})")  # fmt: skip
    for (kind, why), n in sorted(found.left_out.items()):
        say(f"  left out: {n} {'leads' if kind == revenue.NEW_LEAD else f'{kind} deals'}: {why}")
    if args.crm == "salesforce" and not any(p["is_lead"] for p in data["leads"]):
        say("  no Salesforce leads were read whole; if you use leads, let the integration user see them and every "
            "field of theirs that runbook section 1 lists")
    if args.crm == "salesforce" and not any(d["currency"] for d in data["opportunities"]):
        say("  the totals take every amount to be in one currency; if your org uses more, map currency (runbook 3b)")
    if lost and not any(d["loss_reason"] for d in data["opportunities"]):
        say("  no lost deal has a reason, so any lost for good are here too; map loss_reason (runbook 3b)")
    if args.crm == "hubspot" and not base:
        say("  set HUBSPOT_PORTAL_ID to add a link that opens each record")
    say(f"  {new} of these were never on this list before")
    say(f"missed-revenue: the call list is {folder / listed.CALL_LIST}")


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce", "csv"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, help="the business's own database (default: <out>/warehouse.db)")
    usual = revenue.Rules()
    ap.add_argument("--quiet-days", type=int, default=usual.quiet)
    ap.add_argument("--lost-after-days", type=int, default=usual.lost_after)
    ap.add_argument("--lead-days", type=int, default=usual.lead_after)
    ap.add_argument("--oldest-days", type=int, default=usual.oldest)
    args = ap.parse_args(argv)
    if not args.tenant.strip():
        ap.error("--tenant names the business")
    try:
        rules = revenue.Rules(args.quiet_days, args.lost_after_days, args.lead_days, args.oldest_days)
    except ValueError as err:
        ap.error(str(err))
    folder = args.out / "crm" / args.crm
    folder.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            if (args.out / "brief-owner.json").exists():
                briefs.bind(args.out, args.tenant)
            for name in (*listed.FILES, *listed.HALVES):
                (folder / name).unlink(missing_ok=True)
            try:
                _list(args, rules, os.environ if env is None else env, clock(), say)
            finally:
                for name in listed.HALVES:
                    (folder / name).unlink(missing_ok=True)
    except (Refused, crm.ImportFailed, lifecycle.LifecycleError, sync.Busy) as err:
        say(f"missed-revenue: refused: {err}")
        return 1
    except (OSError, sqlite3.Error, warehouse.MigrationError) as err:
        say(f"missed-revenue: refused: unexpected {type(err).__name__}; check the files and disk, then run it again")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
