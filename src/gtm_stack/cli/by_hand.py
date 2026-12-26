"""`make by-hand TENANT=<t> ARGS="..."`: the steps a person does themselves, on LinkedIn and by phone.

    list --copy emails.toml                  who to contact today, with the text to use (`[linkedin]` and `[phone]`)
    log EVENT EMAIL ... [--channel C]        record what happened: sent, accepted, messaged, messaged-again,
        [--on 2026-12-31]                    no-answer, replied, interested, not-interested, meeting or stop; C is
                                             linkedin (default), phone or email
    undo EVENT EMAIL [--channel C]           take back an event recorded by mistake (never a stop)
    checked                                  you read your LinkedIn messages and recorded every answer
    results                                  totals to date for each version of each test, one campaign per channel

GTM Stack never opens LinkedIn and never dials. The list comes from the latest `make outbound-run CRM=csv` plan (at
most 24 hours old, from the same files) and leaves out anyone who opted out in the files, asked to stop, already
answered on any channel, has the same phone number or LinkedIn page as someone who asked to stop, or whose company
became a customer; anyone whose test version changed after the first contact;
and any row whose LinkedIn address is missing, isn't a person's profile, or is on two people's rows, or whose text or
LinkedIn address has another listed person's name. Three rows like that, or one in 50 on a
long list, mean a column slid, so then none are listed.
Text and addresses are shown only at a terminal. At most `--limit` LinkedIn notes in 24 hours (default 20), because
LinkedIn restricts accounts that send too many. At most `--calls` calls are listed at once (default 50), best leads
first.

LinkedIn opens with value, not a pitch (`outbound.pitch`): a note or first message that sells or asks for a meeting is
held. With a `message` column, someone who accepted is listed again with the message to send. Then nothing more is
listed for them on LinkedIn for two days, and after that the `second_message`, if there is one. Whoever replies gets no
more written messages: the list names them for you to answer yourself.

Calls stay off, not listed, until `GTM_CALLS_MODE=live` is set where GTM Stack runs: set it only once you
know the calling rules that apply to you. An answer is recorded either way.

An answer on any channel ends the person's emails; a stop also puts them on the do-not-email list for good. Exits 1 when
something was refused.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm, outbound
from gtm_stack import email_sending as mail
from gtm_stack.cli import outbound_run, outbound_send
from gtm_stack.cli.outbound_run import Refused
from gtm_stack.core import days
from gtm_stack.crm import csv_send
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm.person_ids import phone_keys, profile_key
from gtm_stack.data import warehouse
from gtm_stack.outbound import by_hand, metrics, own_copy, pitch, sequences
from gtm_stack.outbound import names as people

ROOT = Path(__file__).resolve().parents[3]
DAILY_NOTES = 20
CALLS_LISTED = 50  # about a day of calling for one person; a big list holds thousands
SHORT_NOTE = 200  # what a free LinkedIn account can put in a connection note; paid ones take about 300
CALLS_OFF = "calls are off (GTM_CALLS_MODE is not live): turn them on once you know the calling rules that apply to you"

KINDS = {"phone": "phone number", "linkedin": "LinkedIn page"}
KEPT = "is anyone with"
# What the list calls each thing to do. A message goes to someone who accepted, so it is a second one on LinkedIn.
WHAT = {"linkedin": "LinkedIn note", "message": "LinkedIn message", "second": "second LinkedIn message",
        "phone": "phone"}

LATER = ("message", "second")


def calls_on(env: Mapping[str, str]) -> bool:
    return env.get("GTM_CALLS_MODE") == "live"


def _when(typed: str | None, now: datetime) -> datetime:
    """The day an event happened, where GTM Stack runs, from its first minute."""
    if typed is None:
        return now
    try:
        day = datetime.strptime(typed, "%Y-%m-%d").astimezone()
    except ValueError:
        raise Refused("write the day like 2026-12-31") from None
    if not now - timedelta(days=own_copy.MAX_WAIT) <= day <= now:
        raise Refused("the day must be in the past year, not in the future")
    return day.astimezone(UTC)


def _log(conn: sqlite3.Connection, args: Any, env: Mapping[str, str], now: datetime,
         say: Callable[[str], None]) -> bool:  # fmt: skip
    """Each address on its own: one that is refused doesn't lose the rest."""
    event, ok = args.event.replace("-", "_"), True
    if event == "no_answer" and not calls_on(env):  # an answer is taken either way: it ends their emails
        raise Refused(CALLS_OFF)
    try:
        at = _when(args.on, now)
    except Refused as err:
        if event != "stop":
            raise
        at = now  # a stop is never lost to a mistyped day
        say(f"  {err}: recorded as of now")
    for n, address in enumerate(args.address, 1):
        try:
            done = by_hand.record(conn, args.tenant, args.channel, event, address, at)
        except by_hand.NotLogged as err:
            ok = False
            say(f"  {n}: refused: {err}")
            continue
        if event == "stop":
            kinds = " and ".join(KINDS[k] for k in by_hand.known(conn, args.tenant, address))
            done += ": on the do-not-email list for good" + (f", and so {KEPT} their {kinds}" if kinds else
                                                             ". No phone number or LinkedIn page of theirs is known")
        say(f"  {n}: {args.event} {done}")
    return ok


def _problem(channel: str, text: str, where: str, owners: Mapping[str, set[str]], person: str,
             known: people.Names) -> str | None:  # fmt: skip
    """Why this row's own text can't be used by hand, or None."""
    if not text or "{" in text or "}" in text:
        return "its text is empty or holds { or }"
    if why := known.greeting(person, text)[0]:
        return why
    if channel == "phone":
        return None if phone_keys(where) else "it has no phone number"
    if (key := profile_key(where)) is None:
        return "its LinkedIn address is empty or not a person's profile (linkedin.com/in/...)"
    if len(owners[key]) > 1:
        return "another person's row has the same LinkedIn profile"
    return known.page(person, key)[0]


def _list(conn: sqlite3.Connection, args: Any, env: Mapping[str, str], now: datetime, say: Callable[[str], None],
          interactive: Callable[[], bool]) -> None:  # fmt: skip
    copy = own_copy.load(args.copy)
    wanted = {"linkedin": copy.linkedin, "phone": copy.phone,
              "message": (copy.message, copy.linkedin[1]) if copy.linkedin and copy.message else None,
              "second": (copy.second_message, copy.linkedin[1]) if copy.linkedin and copy.second_message else None}
    if not any(wanted.values()):
        raise Refused(f"{args.copy.name} has no [linkedin] or [phone] table, so there is nothing to do by hand")
    folder, show = args.out / "crm" / "csv", say
    tables = outbound_run.live_tables(folder / "warehouse.db", "csv", ("leads",), now=now,
                                      max_age=outbound_send.MAX_AGE)  # fmt: skip
    say = csv_send.naming(say, tables)

    skip = outbound_run.LeftOut(lambda line: say(line.replace("in the CRM", "in the files")),
                                 lambda lead: outbound_run.who(lead, "csv"))  # fmt: skip

    leads, _ = outbound_send.read_plan(args.out / "outbound" / "csv" / "plan.json", "csv", args.tenant, now,
                                       lambda: csv_send.fingerprint(folder), key="by_hand")  # fmt: skip
    good = outbound_send.still_good(leads, tables, skip)
    numbers = (copy.phone[1],) if copy.phone else ()
    by_hand.know(conn, args.tenant, folder, tables["contacts"], numbers)
    found = csv_send.recipients(folder, [c for c in tables["contacts"] if c["contact_id"] in good], tables["accounts"],
                                no_column=args.no_opt_out_column, numbers=numbers)  # fmt: skip
    cells = csv_send.cells(folder, copy.columns, copy.text_columns)
    known = people.Names(csv_send.names(folder))
    names = {a["account_id"]: a["name"] for a in tables["accounts"]}
    companies = own_copy.Companies(names.values())
    owners: dict[str, set[str]] = defaultdict(set)  # profile -> people, over everyone in the files
    for person, held in cells.items():
        for url in held[copy.linkedin[1]] if copy.linkedin else ():
            if key := profile_key(url):
                owners[key].add(person)
    day = days.local_day(now)
    due: dict[str, list[tuple[outbound.Lead, str, str, str]]] = {"linkedin": [], "message": [], "second": [],
                                                                  "phone": []}
    strangers = dict.fromkeys(due, 0)  # rows with another listed person's text or page
    # For each column, how many rows showed whose it is, and how many showed somebody else's.
    looked, moved = Counter[str](), Counter[str]()
    yours: list[tuple[outbound.Lead, str, str]] = []  # replied on LinkedIn: a person answers, in their own words
    for contact_id, lead in good.items():
        who = found[contact_id]
        person = mail.email_hash(who.email)
        reason = ("they opted out in the files" if who.opted_out else
               by_hand.closed(conn, args.tenant, who.email) or
               ("" if sequences.version_fits(conn, args.tenant, person, lead) else
                sequences.VERSION_CHANGED))  # fmt: skip
        if copy.linkedin and not who.opted_out and by_hand.answer_yourself(conn, args.tenant, who.email):
            yours.append((lead, who.email, next(iter(cells[person][copy.linkedin[1]]), "")))
            continue
        if reason:
            skip(lead, reason)
            continue
        tried = by_hand.calls(conn, args.tenant, person)
        done = by_hand.rows(conn, args.tenant, person, "linkedin")
        over = {"linkedin": "sent" in done, "message": "accepted" not in done or "messaged" in done,
                "second": "messaged" not in done or "messaged_again" in done or by_hand.quiet(done, now),
                "phone": not calls_on(env) or day in tried or len(tried) >= by_hand.MAX_CALLS}  # fmt: skip
        for channel, columns in wanted.items():
            if columns is None or over[channel]:
                continue
            text, where = (next(iter(cells[person][c]), "") for c in columns)
            why = _problem(channel, text, where, owners, person, known)
            if why is None and companies.other([text], names[lead.account_id]):
                why = "its text names another company on the list"
            why = why or pitch.held(copy, cells[person], names[lead.account_id]).get(columns[0])
            strangers[channel] += why in (people.OTHER_TEXT, people.OTHER_PAGE)
            shown = {channel: known.greeting(person, text)} if known.greets(person, text) else {}
            if channel != "phone" and person in known.by_person and (key := profile_key(where)):
                shown["page"] = known.page(person, key)
            for column, (other, unsure) in shown.items():
                looked[column] += unsure is None
                moved[column] += other is not None
            if why:
                skip(lead, f"{WHAT[channel] if channel in LATER else channel}: {why}")
            else:
                due[channel].append((lead, who.email, where, text))
    # Each column is held against the rows where a slide would show: twenty messages that slid must not get lost
    # among 40,000 notes, nor among notes that greet nobody. The LinkedIn steps share one page column, and also count
    # together.
    steps = ("linkedin", *LATER, "page")
    slid = [c for c, columns in (("linkedin", [*((x,) for x in steps), steps]), ("phone", [("phone",)]))
            if any(people.slid(sum(moved[x] for x in some), sum(looked[x] for x in some)) for some in columns)]
    strangers["linkedin"] += sum(strangers[c] for c in LATER)
    for channel in slid:
        due[channel].clear()
        if channel == "linkedin":
            for later in LATER:
                due[later].clear()
    room = max(0, args.limit - by_hand.sent_since(conn, args.tenant, now - timedelta(days=1)))
    held_back = len(due["linkedin"]) - room
    due["linkedin"] = due["linkedin"][:room]
    more_calls = len(due["phone"]) - args.calls
    due["phone"] = due["phone"][:args.calls]
    skip.rest()
    say(f"by-hand: {len(due['linkedin'])} LinkedIn notes to send, "
        + (f"{len(due['message'])} messages to people who accepted, " if copy.message else "")
        + (f"{len(due['second'])} second messages, " if copy.second_message else "")
        + f"{len(due['phone'])} calls to make")  # fmt: skip
    for channel in slid:
        say(f"  {channel}: {strangers[channel]} rows hold another listed person's text or page, so a column probably "
            "slid up or down. None are listed, since other rows may be wrong too: fix the file and import again")
    if due["linkedin"] or due["message"]:
        say("  read each LinkedIn text before you send it: the check holds the pitches it knows, and "
            "new wording gets past")
    if yours:
        say(f"  {len(yours)} replied on LinkedIn: answer them yourself, then log interested, not-interested or stop")
    if held_back > 0:
        say(f"  {held_back} more notes wait: at most {args.limit} in 24 hours (--limit)")
    if more_calls > 0:
        say(f"  {more_calls} more calls wait: the best {args.calls} are listed (--calls)")
    if copy.phone and not calls_on(env):
        say(f"  {CALLS_OFF}")
    if not interactive():  # names and addresses belong on a person's screen, not in a scheduler's log
        say("by-hand: run it at a terminal to read them")
        return
    unnamed = len({x[1] for items in due.values() for x in items if not known.of(mail.email_hash(x[1]))})
    if unnamed:
        say(f"  check: {unnamed} of them have no name in the files, so nothing shows whether each note and page is "
            "theirs. Add a Contact Name column and import again, or compare each one yourself")  # fmt: skip
    for n, (lead, address, where) in enumerate(yours, 1):
        say(f"\n--- reply to answer {n} of {len(yours)}: {names[lead.account_id]}, account {lead.account_id}, contact "
            f"{lead.contact_id}")  # fmt: skip
        show(f"Profile: {where}\nEmail (for the log): {address}\n")
    for channel, items in due.items():
        for n, (lead, address, where, text) in enumerate(items, 1):
            test = f", test {lead.test} version {lead.version}" if lead.test else ""
            say(f"\n--- {WHAT[channel]} {n} of {len(items)}: {names[lead.account_id]}, account {lead.account_id}, "
                f"contact {lead.contact_id}{test}")  # fmt: skip
            person = mail.email_hash(address)
            before = by_hand.rows(conn, args.tenant, person, channel).get("shown")
            if before and (before["test"], before["version"]) != (lead.test, lead.version):
                say(f"  check: this was version {before['version']} when you last saw it. If that text already went "
                    "out, put the file back to that version")  # fmt: skip
            if channel == "linkedin" and len(text) > SHORT_NOTE:
                say(f"  check: {len(text)} characters; a free LinkedIn account takes about {SHORT_NOTE} in a "
                    "connection note, a paid one about 300")  # fmt: skip
            key = profile_key(where) if channel != "phone" else None
            for look in (known.greeting(person, text)[1], known.page(person, key)[1] if key else None):
                if look:
                    say(f"  check: {look}")
            label = "Phone" if channel == "phone" else "Profile"
            show(f"{label}: {where}\nEmail (for the log): {address}\n\n{text}\n")
            if channel not in LATER:  # they are counted with the note before them
                by_hand.show(conn, args.tenant, person, channel, lead.test, lead.version, now)
    if due["linkedin"]:
        say(f'Once a note is sent: make by-hand TENANT={args.tenant} ARGS="log sent <email>"')
    if due["message"] or due["second"]:
        say("Read the conversation before you send a message: they may have answered there. Once it is sent: "
            f'make by-hand TENANT={args.tenant} ARGS="log messaged <email>" (messaged-again for a second one)')
    if due["phone"]:
        say(f'After each call: make by-hand TENANT={args.tenant} ARGS="log no-answer <email> --channel phone"')


def _results(conn: sqlite3.Connection, tenant: str, now: datetime, say: Callable[[str], None]) -> None:
    refs = metrics.campaigns(conn, tenant)
    if not refs:
        say("by-hand: nobody in a test has been contacted yet")
    for ref in refs:
        say(ref)
        channel = ref.rpartition(":")[2]
        for arm in metrics.totals(conn, tenant, ref, now)["arms"]:
            say(f"  {arm['arm_ref']}: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in arm.items()
                                                    if k != "arm_ref"))  # fmt: skip
        if gone := [k.replace("_", " ") for k in metrics.FIELDS[channel] if k not in arm]:
            marks = ("ARGS=checked here" if channel == "linkedin" else
                     "replies-checked, bounces-checked and opt-outs-checked with make integrations")  # fmt: skip
            say(f"  not counted yet: {', '.join(gone)}. Record what came in, mark each reply interested or "
                f"not-interested, then run {marks}")  # fmt: skip


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         say: Callable[[str], None] = print,
         interactive: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty(),
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, help="the integrations database (default: <out>/warehouse.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    ls = sub.add_parser("list")
    ls.add_argument("--copy", type=Path, required=True, help="the emails file the plan was made with")
    ls.add_argument("--limit", type=int, default=DAILY_NOTES, help="most LinkedIn notes in 24 hours")
    ls.add_argument("--calls", type=int, default=CALLS_LISTED, help="most calls to list at once, best leads first")
    ls.add_argument("--no-opt-out-column", action="store_true",
                    help="nobody in the files that lack an opt-out column ever asked not to be contacted")
    events = sorted({e.replace("_", "-") for known in by_hand.EVENTS.values() for e in known})
    for name in ("log", "undo"):
        p = sub.add_parser(name)
        p.add_argument("event", choices=events)
        p.add_argument("address", nargs="+")
        p.add_argument("--channel", choices=tuple(by_hand.EVENTS), default="linkedin")
        if name == "log":
            p.add_argument("--on", metavar="DAY", help="the day it happened, like 2026-12-31 (default: now)")
    sub.add_parser("checked")
    sub.add_parser("results")
    args = ap.parse_args(argv)
    env, now, ok = os.environ if env is None else env, clock(), True
    args.out.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(args.db or args.out / "warehouse.db")
    try:
        warehouse.migrate(conn)
        if args.cmd == "list":
            _list(conn, args, env, now, say, interactive)
        elif args.cmd == "log":
            ok = _log(conn, args, env, now, say)
        elif args.cmd == "undo":
            for n, address in enumerate(args.address, 1):
                try:
                    by_hand.undo(conn, args.tenant, args.channel, args.event.replace("-", "_"), address)
                    say(f"  {n}: {args.event} taken back")
                except by_hand.NotLogged as err:
                    ok = False
                    say(f"  {n}: refused: {err}")
        elif args.cmd == "checked":
            by_hand.mark_checked(conn, args.tenant)
            say("LinkedIn marked checked: emails to people who got a note may go out for the next 24 hours")
        else:
            _results(conn, args.tenant, now, say)
    except (Refused, own_copy.BadCopy, crm.ImportFailed, fieldmap.MappingError,
            ig.IntegrationError) as err:  # fmt: skip
        say(f"by-hand: refused: {err}")
        ok = False
    finally:
        conn.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
