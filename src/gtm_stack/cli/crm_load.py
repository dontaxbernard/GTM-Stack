"""`make crm-load TENANT=<t> CRM=hubspot|salesforce ARGS="..."`: load CSV files into the CRM, after a person's yes.

    --plan FILE ...         match every row to the CRM as it is now, and save what would be added and changed. The CRM
                            is only read. Rows that may be someone the CRM already has go to `check.csv`: type same or
                            new in its decision column and plan again, or leave them out
    --apply RUN             the approver types their name, reads what will happen, and confirms. Then the new companies,
                            people and deals are added and the empty fields filled, and each one is read back
    --check RUN             read the CRM to settle records a stopped run left unsettled

Beside `--plan`: `--replace accounts.industry` lets the file replace that column's values in the CRM, `--fill-details`
fills empty emails and phone numbers of people the CRM has, `--dates mdy|dmy` says how dates like 03/04/2026 read,
`--currency USD` says what a CRM with no currency field counts in, and `--mapping FILE` names columns and deal stages.

Write-back must be connected, tested and turned on first, with `approver` and `max_adds` set (docs/runbook.md, "Load a
file into the CRM"). Nothing is ever deleted: `added.csv` lists each new record. Changed fields can be undone:
`make crm-writeback ... ARGS='--undo RUN'`. Files go to `out/load/<tenant>/<crm>/` and stay on this machine. Exits 1
when a step is refused or a run stops early.
"""

from __future__ import annotations

import argparse
import getpass
import itertools
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import run_health
from gtm_stack.cli.crm_cleanup import ROOT, SHOWN, Say, ask_twice
from gtm_stack.core.client import Monitor, Transport
from gtm_stack.crm import csv_files
from gtm_stack.crm_writeback import cleanup, desk, load, load_run

TELL = 20  # batches between two lines on the screen


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Say = print, ask: Callable[[str], str] = input,
         interactive: Callable[[], bool] = lambda: sys.stdin.isatty(),
         sleep: Callable[[float], None] = time.sleep) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", required=True, choices=sorted(load.LOADERS))
    ap.add_argument("--db", type=Path, default=ROOT / "out" / "warehouse.db")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--replace", action="append", default=[], choices=load_run.columns(), metavar="COLUMN")
    ap.add_argument("--fill-details", action="store_true")
    ap.add_argument("--dates", choices=csv_files.ORDERS)
    ap.add_argument("--currency", default="")
    ap.add_argument("--mapping", type=Path)
    how = ap.add_mutually_exclusive_group(required=True)
    how.add_argument("--plan", nargs="+", type=Path, metavar="FILE")
    how.add_argument("--apply", metavar="RUN")
    how.add_argument("--check", metavar="RUN")
    args = ap.parse_args(argv)
    audit, monitor, ok = guard.ListAudit(), Monitor(), False

    def command(step: str) -> str:
        return f"make crm-load TENANT={args.tenant} CRM={args.crm} ARGS='{step}'"

    try:
        with desk.opened(args.tenant, args.crm, db=args.db, out=args.out, env=env, transport=transport, sleep=sleep,
                         audit=audit, monitor=monitor, area=load_run.AREA) as d:  # fmt: skip
            if args.plan:
                options = load_run.Options(tuple(args.replace), args.fill_details, args.dates, args.currency,
                                           args.mapping)  # fmt: skip
                ok = _plan(d, load_run.plan(d, args.plan, options), say, command)
            elif args.check:
                ok = _report(d, load_run.check(d, args.check), say, command)
            else:
                ok = _apply(d, args.apply, say, ask, interactive, command)
    except wb.WritebackError as err:
        say(f"crm-load: refused: {err}")
    finally:
        run_health.record(args.out, "crm-load", ok=ok, monitor=monitor,
                          refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip
    return 0 if ok else 1


def _plan(d: desk.Desk, p: load_run.Plan, say: Say, command: Callable[[str], str]) -> bool:
    folder = d.run_folder(p.run_id)
    say(f"crm-load: plan {p.run_id}; nothing in the CRM changed")
    for obj in wb.OBJECTS:
        n = {a: p.answers.get((obj, a), 0) for a in load.ANSWERS}
        if any(n.values()):
            say(f"  {cleanup.PLURAL[obj]}: {n['add']} to add, {n['fill'] + n['same']} already there, {n['check']} need "
                f"your answer, {n['skip']} not loaded")  # fmt: skip
    say(f"  {p.changes} field(s) of records already there would change; {p.differences} value(s) differ and stay as "
        f"they are: {folder / load_run.DIFFERENT_CSV}")  # fmt: skip
    if p.quiet:
        say(f"  WARNING: {p.quiet} row(s) that ask to be left alone are not loaded. If your CRM has those people, mark "
            f"them there by hand: they are in {load_run.ROWS_CSV}")  # fmt: skip
    if p.unknown:
        more = f" and {len(p.unknown) - SHOWN} more" if len(p.unknown) > SHOWN else ""
        say(f"  columns not loaded: {', '.join(p.unknown[:SHOWN])}{more}")
    if sum(p.answers.get((obj, "check"), 0) for obj in wb.OBJECTS):
        say(f"  to answer: {d.folder / load_run.CHECK_CSV}: type same or new in the decision column, then plan again. "
            "Rows left empty are not loaded")  # fmt: skip
    say(f"  every row and why: {folder / load_run.ROWS_CSV}")
    say(f"  new records:       {folder / load_run.ADD_CSV}")
    say(f"  before and after:  {folder / load_run.BEFORE_CSV}, {load_run.AFTER_CSV}")
    if p.changes or sum(p.answers.get((obj, "add"), 0) for obj in wb.OBJECTS):
        say(f"  when they look right, within {wb.PREVIEW_HOURS} hours: {command(f'--apply {p.run_id}')}")
    return True


def _apply(d: desk.Desk, run_id: str, say: Say, ask: Callable[[str], str], interactive: Callable[[], bool],
           command: Callable[[str], str]) -> bool:  # fmt: skip
    c = load_run.confirmation(d, run_id)
    if not interactive():
        raise wb.WritebackError("a person must confirm at a terminal; this input is not one")
    say(f"crm-load: {run_id}: {len(c.some)} new record(s) and {len(c.corrections)} changed field(s) in {d.crm} account "
        f"{c.account}")  # fmt: skip
    changed = [f"change {cleanup.RECORD[x['object']]} {x['name']} (id {x['record_id']}), {x['field']}: "
               f"{x['before']!r} -> {x['after']!r}" for x in c.corrections]  # fmt: skip
    for lines, file in ((c.some, load_run.ADD_CSV), (changed, load_run.AFTER_CSV)):
        for line in lines[:SHOWN]:
            say(f"  {line}")
        if len(lines) > SHOWN:
            say(f"  ... and {len(lines) - SHOWN} more in {file}")
    say(f"  the files: {d.run_folder(run_id)}")
    name, phrase = ask_twice(c, d.tenant, say, ask, command(f"--apply {run_id}"))
    say("Working on it. Leave this window open until it says what happened.")
    batches = itertools.count(1)
    done = load_run.apply(d, run_id, name=name, phrase=phrase, digest=c.digest, user=getpass.getuser(),
                          tell=lambda n, of: say(f"  {n} of {of} ...") if next(batches) % TELL == 0 else None)
    return _report(d, done, say, command)


def _report(d: desk.Desk, done: load_run.Outcome, say: Say, command: Callable[[str], str]) -> bool:
    a, f = done.adds, done.fixes
    say(f"crm-load: {done.status} {done.run_id}: {a.get('checked', 0)} added and read back whole, "
        f"{f.get('written', 0)} field(s) changed, {a.get('skipped_changed', 0) + f.get('skipped_changed', 0)} skipped "
        f"(changed since the plan), {a.get('failed', 0) + f.get('failed', 0)} refused by the CRM, "
        f"{a.get('blocked', 0)} not tried, {a.get('planned', 0) + f.get('planned', 0)} not reached")  # fmt: skip
    if done.reason:
        say(f"  {'stopped: ' if done.status == 'stopped' else ''}{done.reason}")
    look, unsure = a.get("added_check", 0), a.get("sending", 0) + a.get("added", 0) + f.get("sending", 0)
    if look:
        say(f"  {look} added record(s) need a look: the CRM holds something else than was sent")
    if unsure:
        say(f"  {unsure} change(s) are not settled. After {wb.SETTLE_MINUTES} minutes: "
            f"{command(f'--check {done.run_id}')}")  # fmt: skip
    result, added = load_run.save_result(d, done.run_id)
    say(f"  what became of each row: {result}")
    say(f"  the new records: {added}")
    if a.get("planned") or f.get("planned"):
        say("  to go on, plan the same files again: what was added is left as it is")
    say(f"  then bring GTM Stack up to date: make crm-sync CRM={d.crm}")
    return done.status == "applied" and not (done.reason or look or unsure or a.get("failed") or f.get("failed"))


if __name__ == "__main__":
    sys.exit(main())
