"""`make crm-cleanup TENANT=<t> CRM=hubspot|salesforce|csv ARGS="..."`: clean the CRM, with a yes on every change.

    --list                  make the two lists to work through, `merges.csv` and `fixes.csv`, from the last sync
    --plan                  read the answers (only yes counts), save every affected record to a before file, and work
                            out the after file. The CRM is only read
    --ask RUN --by NAME     write the page that asks the manager. Send it to them from your own mailbox. They
                            approve or skip each merge, and sign with their passcode
    --answer RUN --file F   take their signed answer, from a text file you pasted it into
    --apply RUN             only what the manager approved: whoever starts it types their name, reads what becomes
                            permanent, and confirms. Then the corrections are written and the companies, contacts,
                            leads and deals merged, one pair at a time. It suggests a trial of a few merges first,
                            to look at in the CRM.
                            After a trial, or when it was cut off, the same command goes on where it stopped
    --check RUN             read the CRM to settle merges a stopped run left unsettled, and save what it holds now
    --approvals             save the audit trail: who approved each merge, when, and what came of it
    --forget-passcode       when the manager lost theirs. Their next answer sets a new one, and the page tells them

Run it once a month, after a full `make crm-sync`. Write-back must be connected, tested and turned on first, with
`approver` and, to merge, `max_merges` set (docs/runbook.md, "Monthly CRM cleanup"). A merge can't be undone. A
correction can: `make crm-writeback ... ARGS='--undo RUN'`. Files go to `out/cleanup/<tenant>/<crm>/`. They hold the
business's own CRM data, so they stay on this machine. Exits 1 when a step is refused or a run stops early.

With `CRM=csv` it cleans the files of the last `make csv-import`: `--plan` makes a clean copy of each, and `--apply`
hands them over once someone confirms. The business's own files are never changed, so there is nothing to `--check`.
"""

from __future__ import annotations

import argparse
import getpass
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import run_health
from gtm_stack.core.client import Monitor, Transport
from gtm_stack.crm_writeback import cleanup, csv_desk, desk, review, salesforce, trail, worklist

ROOT = Path(__file__).resolve().parents[3]
SHOWN = 20
ASK = '--ask {} --by "Your Name"'
LISTED = 50  # merges shown one by one; with more, the doubtful ones come first and a file has them all
EVERY = 25  # with many merges, how often it says how far it is
NAME_TRIES = 3  # a mistyped name is asked for again; an empty one stops at once
Say = Callable[[str], None]


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Say = print, ask: Callable[[str], str] = input,
         interactive: Callable[[], bool] = lambda: sys.stdin.isatty(),
         sleep: Callable[[float], None] = time.sleep) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", required=True, choices=(*sorted(wb.ADAPTERS), csv_desk.CRM))
    ap.add_argument("--db", type=Path, default=ROOT / "out" / "warehouse.db")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    how = ap.add_mutually_exclusive_group(required=True)
    how.add_argument("--list", action="store_true")
    how.add_argument("--plan", action="store_true")
    how.add_argument("--apply", metavar="RUN")
    how.add_argument("--check", metavar="RUN")
    how.add_argument("--ask", metavar="RUN")
    how.add_argument("--answer", metavar="RUN")
    how.add_argument("--approvals", action="store_true")
    how.add_argument("--forget-passcode", action="store_true")
    ap.add_argument("--by", default="", help="with --ask: your full name")
    ap.add_argument("--file", type=Path, help="with --answer: the text file the manager's answer is in")
    args = ap.parse_args(argv)
    audit, monitor, ok = guard.ListAudit(), Monitor(), False

    def command(step: str) -> str:
        return f"make crm-cleanup TENANT={args.tenant} CRM={args.crm} ARGS='{step}'"

    try:
        if args.crm == csv_desk.CRM:
            ok = _files(args, say, ask, interactive, command)
            return 0 if ok else 1
        with desk.opened(args.tenant, args.crm, db=args.db, out=args.out, env=env, transport=transport, sleep=sleep,
                         audit=audit, monitor=monitor) as d:  # fmt: skip
            d.pace.tell = lambda said: say(f"  {datetime.now():%H:%M} {said}") if said else None
            if args.list:
                ok = _list(d, say, command)
            elif args.plan:
                ok = _plan(d, say, command)
            elif args.ask:
                ok = _ask(d, args.ask, args.by, say, command)
            elif args.answer:
                ok = _answer(d, args.answer, args.file, say, command)
            elif args.approvals:
                say(f"crm-cleanup: who approved what, and when: {trail.save(d.conn, d.tenant, d.crm, d.folder)}")
                ok = True
            elif args.forget_passcode:
                review.clear(d.conn, d.tenant, who := cleanup.approver(d.connection.settings))
                say(f"crm-cleanup: {who} has no passcode now. Their next answer sets a new one.")
                ok = True
            elif args.check:
                ok = _report(d, d.check(args.check), say, command)
            else:
                ok = _apply(d, args.apply, say, ask, interactive, command)
    except wb.WritebackError as err:
        say(f"crm-cleanup: refused: {err}")
    finally:
        run_health.record(args.out, "crm-cleanup", ok=ok, monitor=monitor,
                          refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip
    return 0 if ok else 1


def _list(d: desk.Desk | csv_desk.CsvDesk, say: Say, command: Callable[[str], str]) -> bool:
    merges, fixes = d.make_lists()
    say(f"crm-cleanup: {merges} possible merge(s) and {fixes} field(s) to look at; "
        f"{'your files were' if isinstance(d, csv_desk.CsvDesk) else 'the CRM was'} only read")  # fmt: skip
    say(f"  {d.folder / worklist.MERGES}: type yes or no in the decision column. The keep_ record stays and its "
        "values win; the merge_ record stops being a record of its own, for good. To keep the other one, swap every "
        "keep_ cell with its merge_ cell")  # fmt: skip
    say(f"  {d.folder / worklist.FIXES}: type yes where change_to is right. Where it is empty, type the right value "
        "there first: guess holds what we think it is, when your records give a hint")  # fmt: skip
    say("  type no when two records are really separate: we remember it. An empty decision changes nothing, and we "
        "ask again next time")  # fmt: skip
    _say_left_out(d, say)
    if d.crm == salesforce.NAME:
        say(f"  {salesforce.NO_DEALS}")
    if isinstance(d, csv_desk.CsvDesk) and (n := csv_desk.look_alikes(d.folder)):
        say(f"  {d.folder / csv_desk.ALIKE}: {n} more pair(s) of rows look alike, but one row "
            "can't hold what both say, so both stay. It says why for each")  # fmt: skip
    say(f"  then: {command('--plan')}")
    return True


def _say_left_out(d: desk.Desk | csv_desk.CsvDesk, say: Say) -> None:
    for line in worklist.left_out(d.folder):
        say(f"  WARNING: {line}")


def _files(args: argparse.Namespace, say: Say, ask: Callable[[str], str], interactive: Callable[[], bool],
           command: Callable[[str], str]) -> bool:  # fmt: skip
    """The same steps for CSV files, which end in a clean copy of each."""
    if args.check:
        raise wb.WritebackError("clean files are made whole or not at all, so there is nothing to check")
    if args.ask or args.answer or args.approvals or args.forget_passcode:
        raise wb.WritebackError("a manager approves what changes a CRM. Cleaning files makes copies, and changes none "
                                "of yours")  # fmt: skip
    with csv_desk.opened(args.tenant, db=args.db, out=args.out) as d:
        if args.list:
            return _list(d, say, command)
        if args.plan:
            p = d.plan()
            say(f"crm-cleanup: plan {p.run_id}: {len(p.fixes)} correction(s) and {len(p.pairs)} merge(s); your files "
                "were only read")  # fmt: skip
            for line in p.left_out:
                say(f"  not correcting {line}")
            for pair, why in p.blocked:
                say(f"  not merging {pair.merge_name or pair.merge} into {pair.keep_name or pair.keep}: {why}")
            folder = d.run_folder(p.run_id)
            say(f"  your files as they are: {folder / csv_desk.BEFORE}")
            say(f"  the clean copies:       {folder / csv_desk.DRAFT}")
            say(f"  every change:           {folder / cleanup.AFTER_CSV}")
            if p.fixes or p.pairs:
                say(f"  when they look right, within {wb.PREVIEW_HOURS} hours: {command(f'--apply {p.run_id}')}")
            return True
        name, phrase, c = _asked(d.confirmation(args.apply), args.tenant, "your files", say, ask, interactive, command)
        d.apply(c.run_id, name=name, phrase=phrase, digest=c.digest, user=getpass.getuser())
        folder = d.run_folder(c.run_id)
        say(f"crm-cleanup: done. The clean files are in {folder / csv_desk.CLEAN}")
        say(f"  what happened to each answer: {folder / cleanup.RESULT_CSV}")
        say("  use the clean files from now on, or load them where the old ones were used. Next month, start from them")
        return True


def _plan(d: desk.Desk, say: Say, command: Callable[[str], str]) -> bool:
    p = d.plan()
    say(f"crm-cleanup: plan {p.run_id}: {len(p.fixes)} correction(s) and {len(p.pairs)} merge(s); nothing in the CRM "
        "changed")  # fmt: skip
    if other := ", ".join(f"{k} {v}" for k, v in sorted(p.counts.items()) if v and k != "planned"):
        say(f"  corrections not needed or not possible: {other}")
    _say_left_out(d, say)
    for line in p.left_out:
        say(f"  not correcting {line}")
    if p.waiting:
        say(f"  {p.waiting} more merge(s) with a yes wait for the next cleanup, because max_merges is set to a number: "
            "plan again after this one, or set it to all")  # fmt: skip
    for pair, why in p.blocked:
        say(f"  not merging {pair.merge} into {pair.keep}: {why}")
    say(f"  before: {d.folder / 'runs' / p.run_id / cleanup.BEFORE_CSV}")
    say(f"  after:  {d.folder / 'runs' / p.run_id / cleanup.AFTER_CSV}")
    if p.replaced:
        say(f"  {p.replaced} value(s) differ between the records of a pair and will not be in the merged record: see "
            "value_replaced in the after file")  # fmt: skip
    if p.fixes or p.pairs:
        say(f"  when both files look right, ask your manager: {command(ASK.format(p.run_id))}")
    return True


def _ask(d: desk.Desk, run_id: str, by: str, say: Say, command: Callable[[str], str]) -> bool:
    r, path = d.ask(run_id, by)
    say(f"crm-cleanup: {r.asks} wait for {r.manager}. Nothing is sent to {d.crm}, or to them.")
    say(f"  email them this file, from your own mailbox: {path}")
    say("  they open it on a computer, and reply with a signed answer. Paste that into a text file, then: "
        f"{command(f'--answer {run_id} --file answer.txt')}")  # fmt: skip
    return True


def _answer(d: desk.Desk, run_id: str, path: Path | None, say: Say, command: Callable[[str], str]) -> bool:
    if path is None:
        raise wb.WritebackError("say which text file the answer is in: --file answer.txt")
    try:
        pasted = path.read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        raise wb.WritebackError(f"{path} can't be read ({type(err).__name__})") from None
    r = d.hear(run_id, pasted)
    if r.status == "returned":
        say(f"crm-cleanup: {r.manager} sent it back: {r.note}")
        say(f"  change the answers in the two lists, then: {command('--plan')}")
        return True
    say(f"crm-cleanup: {r.manager} approved {r.said(yes=True)} and skipped {r.said(yes=False) or 'none'}")
    say(f"  to start, within {cleanup.GO_ON_DAYS} days of the plan: {command(f'--apply {run_id}')}")
    return True


def _apply(d: desk.Desk, run_id: str, say: Say, ask: Callable[[str], str], interactive: Callable[[], bool],
           command: Callable[[str], str]) -> bool:  # fmt: skip
    c = d.confirmation(run_id)
    name, phrase, c = _asked(c, d.tenant, f"{d.crm} account {c.account}", say, ask, interactive, command)
    say("Working on it. A merge can take a minute. Leave this window open until it says what happened.")

    def tell(n: int, of: int) -> None:
        if of <= LISTED or n % EVERY == 1 or n == of:
            say(f"  merge {n} of {of} ...")

    try:
        done = d.apply(run_id, name=name, phrase=phrase, digest=c.digest, user=getpass.getuser(), tell=tell)
    except KeyboardInterrupt:
        say("")
        raise wb.WritebackError(f"stopped part way. What was merged stays merged, and the rest is as it was. After "
                                f"{wb.SETTLE_MINUTES} minutes, look what the last one did: "
                                f"{command(f'--check {run_id}')}. Then go on where it stopped: "
                                f"{command(f'--apply {run_id}')}") from None  # fmt: skip
    return _report(d, done, say, command)


def _asked(c: desk.Confirmation, tenant: str, where: str, say: Say, ask: Callable[[str], str],
           interactive: Callable[[], bool],
           command: Callable[[str], str]) -> tuple[str, str, desk.Confirmation]:  # fmt: skip
    """Both questions, and what a person typed for each. A refusal says that the command is over and how to start again,
    so nobody types an answer at the plain prompt."""
    if not interactive():
        raise wb.WritebackError("a person must confirm at a terminal; this input is not one")
    say(f"crm-cleanup: {c.run_id}: {len(c.corrections)} correction(s) and {len(c.merges)} merge(s) in {where}")
    for x in c.corrections[:SHOWN]:
        say(f"  correct {cleanup.RECORD[x['object']]} {x['name']} (id {x['record_id']}), {x['field']}: "
            f"{x['before']!r} -> {x['after']!r}")  # fmt: skip
    if len(c.corrections) > SHOWN:
        say(f"  ... and {len(c.corrections) - SHOWN} more in {cleanup.AFTER_CSV}")
    doubtful_first = sorted(c.merges, key=lambda line: desk.DOUBT not in line)
    for line in c.merges if len(c.merges) <= LISTED else doubtful_first[:LISTED]:
        say(f"  {line}")
    if len(c.merges) > LISTED:
        say(f"  ... and {len(c.merges) - LISTED} more. Every merge, on a line of its own: {c.listed}")
    say(f"  before: {c.before}")
    say(f"  after:  {c.after}")
    return *ask_twice(c, tenant, say, ask, command(f"--apply {c.run_id}")), c


def ask_twice(c: desk.Confirmation, tenant: str, say: Say, ask: Callable[[str], str], again: str) -> tuple[str, str]:
    """The name of who goes ahead, and the exact change they typed after reading what it does."""
    over = f"The command has stopped. To start again: {again}"

    def typed(words: str) -> str:
        try:
            return ask(words)
        except (EOFError, KeyboardInterrupt):  # Ctrl-D and Ctrl-C mean no
            raise wb.WritebackError(f"stopped, and nothing was sent. {over}") from None

    question = (f"Step 1 of 2. {c.approver} approved this. If you have read both files and will start it, type your "
                "full name: ") if c.reviewed else (
        f"Step 1 of 2. If you have read both files and may approve this for {tenant}, type your full name: ")
    tries = 0
    while True:
        name, tries = typed(question), tries + 1
        try:
            c.check_name(name)
            break
        except wb.WritebackError as err:
            if tries == NAME_TRIES or not name.strip():
                raise wb.WritebackError(f"{err}. {over}") from None
            say(f"  {err}. Try again, or press Enter to stop.")
    say("")
    say("ARE YOU SURE?")
    for line in c.warning:
        say(f"  {line}")
    if c.trial:
        say(f"  WE SUGGEST A SMALL TRIAL FIRST. Type {c.trial} and only {desk.TRY} merges are made, so you can open "
            "them in your CRM. Then the same command does the rest. You can try any number, or skip this.")  # fmt: skip
    say("  Nothing has changed yet. To stop, press Enter.")
    phrase = typed(f"Step 2 of 2. To go ahead, type {c.phrase}{f' (or {c.trial})' * bool(c.trial)}: ")
    try:
        c.check_phrase(phrase)
    except wb.WritebackError as err:
        raise wb.WritebackError(f"{err}. {over}") from None
    return name, phrase


def _report(d: desk.Desk, done: cleanup.Outcome, say: Say, command: Callable[[str], str]) -> bool:
    f, m = done.fixes, done.merges
    say(f"crm-cleanup: {done.status} {done.run_id}: {f.get('written', 0)} corrected, {m['merged']} merged, "
        f"{f.get('skipped_changed', 0) + m['skipped_changed']} skipped (changed since approval), "
        f"{f.get('failed', 0) + m['failed']} failed, {f.get('planned', 0) + m['planned']} not reached")  # fmt: skip
    if done.reason:
        say(f"  stopped: {done.reason}")
    if m["failed"]:
        say(f"  {m['failed']} merge(s) did not happen, so those records are as they were. Why: {cleanup.RESULT_CSV}")
    unsettled = f.get("sending", 0) + m["sending"] + m["merged_check"]
    if unsettled:
        say(f"  {unsettled} change(s) need a look, listed in {cleanup.RESULT_CSV}. "
            f"After {wb.SETTLE_MINUTES} minutes: {command(f'--check {done.run_id}')}")
    result, live, read = d.save_result(done.run_id)
    if not read:
        say(f"  the CRM could not be read for {live.name}: {command(f'--check {done.run_id}')}")
    say(f"  what happened to each change: {result}")
    say(f"  the records as the CRM holds them now: {live}")
    if left := desk.rest(d.conn, d.tenant, d.crm, done.run_id):
        if done.status == "tried" and not m["merged"]:
            say(f"  None of the merges you tried could be made. Why: {cleanup.RESULT_CSV}")
        elif done.status == "tried":
            say("  The trial is done. Open these in your CRM and look whether they are as you want them:")
            made = desk.left_by(d.conn, d.tenant, done.run_id, result.parent)
            for name, page in made[:LISTED]:
                say(f"    {name}: {page}")
        say(f"  {'When they are right, do the' if done.status == 'tried' else 'To go on with the'} other "
            f"{left} within {cleanup.GO_ON_DAYS} days: {command(f'--apply {done.run_id}')}")  # fmt: skip
        return done.status == "tried" and read
    if m["planned"] and not unsettled:
        say(f"  This cleanup can't go on, and {m['planned']} merge(s) were not made. The next list asks about them "
            "again")  # fmt: skip
    say(f"  then bring GTM Stack up to date: make crm-sync CRM={d.crm} SYNC_ARGS='--mode full'")
    return done.status == "applied" and read and not (unsettled or f.get("failed") or m["failed"])


if __name__ == "__main__":
    sys.exit(main())
