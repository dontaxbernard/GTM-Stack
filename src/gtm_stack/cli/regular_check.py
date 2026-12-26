"""`make regular-check TENANT=<t> CRM=hubspot|salesforce|csv ARGS=...`: look the CRM over on a schedule, by itself.

A check reads the customers in, finds what is new since the last one, makes the lists of fixes ready to answer, and, for
a business that turned it on, emails its own people how many there are. It never changes the CRM: it holds no yes for
any write, and the key saved for it is refused unless the CRM says it can only read (`crm/key_check.py`). Merging
still starts with a person and waits for the manager, every time.

`scripts/regular_check.sh` starts it every hour from launchd or cron, and keeps the keys. Most hours nothing is due and
it stops. So a computer that was off or asleep catches up within an hour of being on again, with one check however
many it missed. A check that fails is tried again each hour, three times, then once a day.

    --every month --day 1 --hour 9    set it (or --every week --day monday); --email ana@acme.example gets the summary
    --status                          when the last one was, what it found, and what is wrong if something is
    --needs, --due, --check-key       what the script asks: which keys, whether now, and whether a key only reads
    --run, --now                      the check, when it is due, or in any case
    --start-over                      forget the last check: today is the new starting point
    --off                             forget the schedule. The script's own `off` removes the timer and the keys too

Exits 0; 1 when it failed; 2 when nothing is due; 3 with no schedule; 4 when the key can write, so must be deleted.
Lines, files and emails here hold counts, never a customer's name.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import campaign_metrics, crm_watch, run_health
from gtm_stack.cli.page_work import NAMES, Work
from gtm_stack.cli.regular_state import FILES, LOCK, SCHEDULE, STATE, Failed, home, schedule, state, turn_off, valid
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import key_check, sync
from gtm_stack.crm_writeback import cleanup, csv_desk, worklist
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.email_sending import MailError, notice
from gtm_stack.quality import new_problems as watch

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "regular_check.sh"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
TRIES = 3  # once an hour; after that once a day, and the business's people are told
AGAIN = timedelta(hours=23)
WAIT = timedelta(days=cleanup.GO_ON_DAYS)  # how long a cleanup under way holds a check up
ANSWERING = timedelta(hours=1)
MAIL_FOR = timedelta(days=1)
QUIET = timedelta(hours=2)  # the timer comes every hour while the computer is on
STAMP = "%Y-%m-%dT%H:%M:%SZ"
DONE, FAILED, NOT_DUE, NO_SCHEDULE, KEY_WRITES = range(5)
AGAIN_ON = "Press Save on the Regular check page, then double-click the file it leaves"
# What each of `key_check.KEYS` is called when it is asked for.
ASK = {"hubspot": ("HubSpot key (read only)",),
       "salesforce": ("Salesforce address", "Salesforce consumer key", "Salesforce consumer secret")}  # fmt: skip
LOOK = {"sudden_change": "So much changed at once that the list of new problems can't be trusted. A person should "
                         "check that nothing went missing in the CRM, or that a field wasn't renamed.",
        "bad_last_check": "The record of the last check is damaged, so nobody can say what is new."}  # fmt: skip


class Waits(RuntimeError):
    """Someone is in the middle of a cleanup, so the lists stay as they are for now."""


# --- the schedule ---------------------------------------------------------------------------------------------------


def when(st: Mapping[str, Any], key: str, now: datetime) -> datetime | None:
    """A time noted before, or None for one that can't be right: from a clock that ran ahead, or not a time."""
    try:
        at = datetime.strptime(st[key], STAMP).replace(tzinfo=UTC)
    except (KeyError, TypeError, ValueError):
        return None
    return at if at <= now else None


def slots(s: Mapping[str, Any], now: datetime) -> tuple[datetime, datetime]:
    """The last time a check was meant for, and the next, by this computer's own clock and time zone."""
    local = now.astimezone()
    if s["every"] == "week":
        first = (local - timedelta(days=(local.weekday() - s["day"]) % 7)).date()
        dates = [first - timedelta(days=7), first, first + timedelta(days=7)]
    else:
        this = local.date().replace(day=s["day"])
        dates = [(this.replace(day=1) - timedelta(days=1)).replace(day=s["day"]), this,
                 (this.replace(day=1) + timedelta(days=32)).replace(day=s["day"])]  # fmt: skip
    times = [datetime(d.year, d.month, d.day, s["hour"]).astimezone() for d in dates]
    return max(t for t in times if t <= now), min(t for t in times if t > now)


def due(s: Mapping[str, Any], st: Mapping[str, Any], now: datetime) -> datetime | None:
    """Since when a check has been due, or None. The first is due as soon as it is set up. One that failed stays due
    until it is made, also after the schedule changes."""
    done, made = when(st, "done_at", now), when(s, "set_at", now)
    if done is None:
        return made or now
    last, _ = slots(s, now)
    return last if last > max(done, made or done) else when(st, "due_at", now)


def now_due(s: Mapping[str, Any], st: Mapping[str, Any], now: datetime) -> bool:
    """Whether to try at this hour, or to send what couldn't be sent."""
    if st.get("mail"):
        return True
    tried = when(st, "tried_at", now)
    wait = st.get("tries", 0) >= TRIES and tried is not None and now - tried < AGAIN
    return due(s, st, now) is not None and not wait


def set_up(w: Work, crm: str, now: datetime, *, every: str, day: int, hour: int, emails: Sequence[str] = (),
           dates: str = "") -> Path:  # fmt: skip
    """Save the schedule. Whoever saves one with `emails` says yes to a summary to those people after each check."""
    if not valid(every, day, hour):
        raise Failed("choose a day of the week, or a day of the month from 1 to 28, and an hour from 0 to 23")
    to, own = list(dict.fromkeys(e.strip().lower() for e in emails if e.strip())), ""
    if to:
        with closing(_db(w)) as conn:
            c = notice.sender(conn, w.tenant)
            notice.check(conn, c, to)
            own = c.settings["from"]
    folder = home(w.out, w.tenant, crm)
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    _try_again(folder)
    if crm == csv_desk.CRM:
        files(w).mkdir(parents=True, exist_ok=True)
        files(w).chmod(0o700)
    briefs.write(folder / SCHEDULE, {"every": every, "day": day, "hour": hour, "emails": to, "from": own,
                                     "dates": dates, "set_at": now.strftime(STAMP)})  # fmt: skip
    return folder


def _try_again(folder: Path) -> None:
    """Someone just put something right: a failed check is tried at the next hour, not a day after the last try."""
    if (st := state(folder)).get("tries"):
        briefs.write(folder / STATE, st | {"tries": 0, "told": False})


def timer_on(st: Mapping[str, Any], now: datetime) -> bool:
    seen = when(st, "seen_at", now)
    return seen is not None and now - seen <= QUIET


def files(w: Work) -> Path:
    return w.out / FILES / w.tenant


def _db(w: Work) -> sqlite3.Connection:
    w.db.parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(w.db)
    try:
        warehouse.migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def needs(w: Work, crm: str, s: Mapping[str, Any]) -> list[tuple[str, str]]:
    """The settings the timer has to give a check, each with what to call it when asking for it."""
    out = list(zip(key_check.KEYS.get(crm, ()), ASK.get(crm, ()), strict=True))
    if s["emails"]:
        try:
            with closing(_db(w)) as conn:
                c = notice.sender(conn, w.tenant)
        except MailError:  # turned off since: the check goes on, and says why no summary went out
            return out
        out += [(ref.removeprefix("env:"), f"{c.provider.name} {k.replace('_', ' ')}, to send the summary")
                for k, ref in sorted(c.secret_refs.items())]  # fmt: skip
    return out


# --- one check ------------------------------------------------------------------------------------------------------


def busy(w: Work, crm: str, since: datetime, now: datetime) -> None:
    """Raise when someone is in the middle of a cleanup: new lists would throw away what a manager is looking at.
    `since`: when this check began to wait."""
    if (lock := w.out / "writeback" / w.tenant / crm / "writeback.lock").is_file():
        try:
            with sync.lock(lock):
                pass
        except sync.Busy:
            raise Waits("a cleanup is running now") from None
    last = w.last(crm)
    if last and last.open:
        raise Failed("a cleanup stopped part-way. Open GTM Stack and let it check what happened")
    if now - since > WAIT:
        return
    r = w.asked(crm)
    asked = when({"at": r.asked_at}, "at", now) if r and r.status in ("asked", "approved") else None
    if asked and now - asked < WAIT:
        raise Waits("your manager has been asked about the last list")
    if last and last.rest:
        raise Waits("the last cleanup isn't finished: the rest of its merges are still to do")
    here = [w.folder(crm) / n for n in (worklist.MADE, worklist.MERGES, worklist.FIXES)]
    if all(p.is_file() for p in here):
        made, *answers = (p.stat().st_mtime for p in here)
        if max(answers) > made + 60 and now.timestamp() - max(answers) < ANSWERING.total_seconds():
            raise Waits("someone is answering the last list")


def check(w: Work, crm: str, s: Mapping[str, Any], st: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Read the CRM, compare, and make the lists. Returns the summary: counts only."""
    if crm != csv_desk.CRM:
        if gone := [k for k in key_check.KEYS[crm] if not w.env.get(k)]:
            raise Failed(f"the saved key is missing ({', '.join(gone)}). {AGAIN_ON}")
        key_check.only_reads(crm, w.env, transport=w.transport or UrllibTransport(), audit=guard.ListAudit(),
                             monitor=Monitor(), sleep=w.sleep)  # fmt: skip
        w.read(crm, {})
    elif not any(files(w).glob("*.[cC][sS][vV]")):
        raise Failed(f"there is no CSV file in {files(w)}. Put your newest export there")
    else:
        w.read_files(files(w), dates=s.get("dates", ""), end_follow_ups=False)
    while w.running():
        w.sleep(0.2)
    if w.bad:
        raise Failed(w.said.rstrip("."))
    folder, before = w.out / "crm" / crm, st.get("source")
    done = when(st, "done_at", now) or _checked_by_hand(folder, now)
    days = max(1, min(watch.HISTORY_DAYS, (now.date() - done.date()).days - 1)) if done else 1
    log: list[str] = []
    found = {"at": now.strftime(STAMP), "first": not (folder / crm_watch.STATE).exists(), "look": "", "same": False,
             "short": "Missing details could not be looked up" in w.said}  # fmt: skip
    if crm_watch.main(["--crm", crm, "--out", str(w.out), "--days", str(days)], say=log.append, clock=lambda: now):
        said = json.loads((w.out / "health" / f"crm-watch-{crm}-latest.json").read_text(encoding="utf-8"))
        why = LOOK.get(str(said["detail"]).removeprefix("check refused: "))
        if why is None:  # nothing a person has to decide: it is tried again
            raise Failed("what is new could not be worked out")
        found["look"] = why
    else:
        kept = crm_watch.load(folder) or {}
        start = watch.since(now, days)
        dupes, fixes = watch.fresh(kept, start)
        found |= {"dupes": len(dupes), "fixes": len(fixes), "fixed": watch.closed(kept, start)["fixed"],
                  "open": watch.count(kept), "same": bool(kept["source"]) and kept["source"] == before}  # fmt: skip
        st["source"] = kept["source"]
    asked = [p for p in worklist.proposals(w.folder(crm)) if not p.decision]
    merges = sum(p.kind == "merge" for p in asked)
    return found | {"merges": merges, "details": len(asked) - merges}


def _checked_by_hand(folder: Path, now: datetime) -> datetime | None:
    """When `crm-watch` last ran without a schedule, for the first check that has one."""
    try:
        return when(crm_watch.load(folder) or {}, "data_at", now)
    except watch.Refused:
        return None


def _n(n: int, what: str) -> str:
    return f"{n:,} {what}{'s' * (n != 1)}"


def day(at: datetime) -> str:
    at = at.astimezone()
    return f"{at:%A}, {at:%B} {at.day}"


def clock_time(hour: int) -> str:
    return f"{hour % 12 or 12} {'AM' if hour < 12 else 'PM'}"


def words(crm: str, found: Mapping[str, Any]) -> list[str]:
    """What a check found, for the page and the email."""
    where = NAMES[crm]
    out = []
    if found["look"]:
        out.append(found["look"])
    elif found["first"]:
        out.append(f"This was the first check of {where}. It found {_n(found['open'], 'problem')}. From now on you'll "
                   "also hear what is new.")  # fmt: skip
    else:
        out += [f"New since the last check: {_n(found['dupes'], 'possible duplicate')} and "
                f"{_n(found['fixes'], 'missing or odd detail')}.",
                f"Fixed since then: {found['fixed']:,}. Still open: {found['open']:,}."]  # fmt: skip
    if found["same"]:
        out.append("The files are the same as last time. Export your customers again to see what changed.")
    if found["short"]:
        out.append("Missing details could not be looked up this time, so that list is not complete.")
    out.append(f"Waiting for an answer: {_n(found['merges'], 'possible merge')} and {_n(found['details'], 'detail')}.")
    out.append("Nothing was changed. Your files stay as they are." if crm == csv_desk.CRM else
               f"Nothing in {where} was changed. Nothing is merged or corrected until your manager approves it.")
    return out


def _mail(st: dict[str, Any], s: Mapping[str, Any], now: datetime, subject: str, lines: Sequence[str]) -> None:
    if s["emails"]:
        end = "Someone at your company turned on GTM Stack's regular check for you. To stop it, open GTM Stack."
        st["mail"] = {"to": list(s["emails"]), "subject": subject, "body": "\n\n".join([*lines, end]),
                      "at": now.strftime(STAMP)}  # fmt: skip


def _deliver(w: Work, st: dict[str, Any], s: Mapping[str, Any], now: datetime) -> None:
    """Send what waits. What the mail provider turned down is tried again for a day; what may have arrived is not."""
    mail = st["mail"]
    to = [a for a in mail["to"] if a in s["emails"]]  # as the schedule is now
    try:
        with closing(_db(w)) as conn:
            client = partial(ig.client, transport=w.transport or UrllibTransport(), audit=guard.ListAudit(),
                             monitor=Monitor(), env=w.env, sleep=w.sleep)  # fmt: skip
            left, unsure = notice.send(conn, w.tenant, to, mail["subject"], mail["body"], client=client, env=w.env,
                                       said_yes_to=s["from"]) if to else ([], 0)  # fmt: skip
        why = f"{len(left)} of {len(to)} could not be sent" if left else (
            f"{unsure} of {len(to)} may not have arrived" if unsure else "")  # fmt: skip
    except (ig.IntegrationError, guard.GuardRefused) as err:
        left, why = to, str(err)
    st["mail_why"] = why
    at = when(mail, "at", now)
    if left and at and now - at < MAIL_FOR:
        mail["to"] = left
    else:
        del st["mail"]


def run(w: Work, crm: str, s: Mapping[str, Any], now: datetime, say: Callable[[str], None], *,
        anyway: bool = False) -> int:  # fmt: skip
    folder = home(w.out, w.tenant, crm)
    with sync.lock(folder / LOCK):
        st, code = state(folder), DONE
        since = now if anyway else due(s, st, now) if now_due(s, st | {"mail": None}, now) else None
        if since is None and not st.get("mail"):
            return NOT_DUE
        if since is not None:
            code = _one(w, crm, s, st, since, now, say)
            briefs.write(folder / STATE, st)  # before the email: a crash while sending must not repeat the check
        if st.get("mail"):
            _deliver(w, st, s, now)
            if st["mail_why"]:
                say(f"regular-check: the summary was not emailed: {st['mail_why']}")
        briefs.write(folder / STATE, st)
        return code


def _one(w: Work, crm: str, s: Mapping[str, Any], st: dict[str, Any], since: datetime, now: datetime,
         say: Callable[[str], None]) -> int:  # fmt: skip
    writes, st["waits"] = False, ""
    try:
        try:
            busy(w, crm, when(st, "waiting_at", now) or now, now)
            found = check(w, crm, s, st, now)
        except key_check.KeyRefused as err:
            writes = err.can_write
            raise Failed(f"{err}{f'. It was deleted from this computer. {AGAIN_ON}' if writes else ''}") from None
        except (wb.WritebackError, watch.Refused, lifecycle.LifecycleError, sync.Busy) as err:
            raise Failed(str(err)) from None
        except warehouse.MigrationError:
            raise Failed("your saved data was made by another version of GTM Stack") from None
        except (OSError, sqlite3.Error, ValueError, KeyError) as err:
            raise Failed(f"a file could not be read or saved ({type(err).__name__})") from None
    except Waits as err:
        st["waits"], st["waiting_at"] = str(err), st.get("waiting_at") or now.strftime(STAMP)
        say(f"regular-check: {crm}: waiting: {err}")
        return DONE
    except Failed as err:
        st |= {"why": str(err), "tried_at": now.strftime(STAMP), "tries": st.get("tries", 0) + 1,
               "due_at": since.astimezone(UTC).strftime(STAMP)}  # fmt: skip
        if writes:
            st.pop("seen_at", None)  # the script takes the timer away with the key
        say(f"regular-check: {crm}: FAILED: {err}")
        if (writes or st["tries"] >= TRIES) and not st.get("told"):
            st["told"] = True
            _mail(st, s, now, f"GTM Stack could not check {NAMES[crm]}", [
                f"The regular check of {NAMES[crm]} that was due on {day(since)} has not been made.",
                "Open GTM Stack and choose Regular check to see why. It keeps trying once a day.",
                "Nothing was changed."])  # fmt: skip
        run_health.record(w.out, f"regular-check-{crm}", ok=False, monitor=Monitor(),
                          detail=f"check refused: {'key_writes' if writes else 'not_made'}")  # fmt: skip
        return KEY_WRITES if writes else FAILED
    for gone in ("why", "tried_at", "tries", "told", "due_at", "waiting_at"):
        st.pop(gone, None)
    st |= {"done_at": now.strftime(STAMP), "found": found}
    lines = words(crm, found)
    if now - since > timedelta(days=1):
        lines.append(f"This check was due on {day(since)}. It was late because this computer was off or asleep, or "
                     "because someone was in the middle of a cleanup.")  # fmt: skip
    lines += ["To go through the list, open GTM Stack on the computer it runs on.",
              f"Next check: {day(slots(s, now)[1])}."]  # fmt: skip
    fresh = 0 if found["look"] or found["first"] else found["dupes"] + found["fixes"]
    subject = "a person should look" if found["look"] else (
        f"{_n(found['open'], 'problem')} found" if found["first"] else f"{_n(fresh, 'new problem')}")  # fmt: skip
    _mail(st, s, now, f"GTM Stack checked {NAMES[crm]}: {subject}", lines)
    run_health.record(w.out, f"regular-check-{crm}", ok=True, monitor=Monitor())
    say(f"regular-check: {crm}: done. " + " ".join(words(crm, found)))
    return DONE


def trouble(s: Mapping[str, Any], st: Mapping[str, Any], now: datetime) -> str:
    """What someone should know when the checks aren't being made, or nothing. A silent stop must not look like a clean
    CRM."""
    seen = when(st, "seen_at", now)
    if (since := due(s, st, now)) and st.get("why"):
        return f"The check that was due on {day(since)} has not been made: {st['why'].rstrip('.')}."
    if seen is None:
        return "The timer is not on yet, so no checks are being made."
    if not timer_on(st, now):
        return (f"The timer last ran on {day(seen)}. If this computer has been on for more than an hour since, it has "
                f"stopped. {AGAIN_ON}.")  # fmt: skip
    if since and now - since > timedelta(days=1) and not st.get("waits"):
        return f"The check that was due on {day(since)} was started and never finished. {AGAIN_ON}."
    return f"The last summary was not emailed: {st['mail_why']}." if st.get("mail_why") else ""


def status(w: Work, crm: str, now: datetime) -> list[str]:
    folder = home(w.out, w.tenant, crm)
    s, st = schedule(folder), state(folder)
    if s is None:
        return ["No regular check is set up."]
    each = DAYS[s["day"]].capitalize() if s["every"] == "week" else f"month, on day {s['day']},"
    out = [f"Every {each} at {clock_time(s['hour'])}. Next: {day(slots(s, now)[1])}.", trouble(s, st, now)]
    if st.get("waits"):
        out.append(f"The next check is waiting: {st['waits']}.")
    if st.get("found") and (done := when(st, "done_at", now)):
        out += [f"Last check: {day(done)}.", *words(crm, st["found"])]
    return [x for x in out if x]


# --- the command ----------------------------------------------------------------------------------------------------


def start_over(w: Work, crm: str, say: Callable[[str], None], now: datetime) -> int:
    """After a change so big that a check stopped: a person looked, and today is the new starting point."""
    code = crm_watch.main(["--crm", crm, "--out", str(w.out), "--start-over"], say=say, clock=lambda: now)
    folder = home(w.out, w.tenant, crm)
    if code == 0 and "found" in (st := state(folder)):
        briefs.write(folder / STATE, {k: v for k, v in st.items() if k != "found"})
    return code


def launcher(w: Work, crm: str, path: Path, say: Callable[[str], None], *, off: bool = False) -> int:
    """A file to double-click that turns the timer on, or off."""
    line = [str(SCRIPT), "off" if off else "on", w.tenant, crm, str(w.out), str(w.db), str(w.mapping or "")]
    return campaign_metrics.write_program(
        path, f"# Turns GTM Stack's regular check {'off' if off else 'on'}.",
        shlex.join(["/usr/bin/env", f"GTM_PYTHON={sys.executable}", "bash", *line]), say)  # fmt: skip


def _day(text: str) -> int:
    if text.lower() in DAYS:
        return DAYS.index(text.lower())
    if not text.isascii() or not text.isdecimal():
        raise argparse.ArgumentTypeError("a day of the week, or a day of the month")
    return int(text)


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None, transport: Transport | None = None,
         say: Callable[[str], None] = print, ask: Callable[[str], str] = input,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC),
         sleep: Callable[[float], None] = time.sleep) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", required=True, choices=tuple(NAMES))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, default=ROOT / "out" / "warehouse.db")
    ap.add_argument("--mapping", type=Path, help="the company's field mapping (TOML), as for crm-import")
    ap.add_argument("--day", type=_day, default=1)
    ap.add_argument("--hour", type=int, default=9)
    ap.add_argument("--email", action="append", default=[], help="someone at the business who gets the summary")
    ap.add_argument("--dates", choices=("mdy", "dmy"), default="", help="how to read 03/04/2026, for CSV files")
    do = ap.add_mutually_exclusive_group(required=True)
    do.add_argument("--every", choices=("month", "week"))
    for name in ("status", "needs", "due", "check-key", "run", "now", "start-over", "off"):
        do.add_argument(f"--{name}", action="store_true")
    a = ap.parse_args(argv)
    if not ig.NAME.fullmatch(a.tenant):
        say("regular-check: refused: bad tenant id")
        return FAILED
    w = Work(a.tenant, a.out, a.db, dict(os.environ if env is None else env), a.mapping, transport,
             sleep=sleep)
    try:
        return _do(a, w, clock(), say, ask)
    except sync.Busy:
        say("regular-check: another run is at work")
        return NOT_DUE
    except (Failed, MailError, key_check.KeyRefused, warehouse.MigrationError) as err:
        say(f"regular-check: refused: {err}")
        return KEY_WRITES if getattr(err, "can_write", False) else FAILED


def _do(a: argparse.Namespace, w: Work, now: datetime, say: Callable[[str], None], ask: Callable[[str], str]) -> int:
    folder = home(w.out, w.tenant, a.crm)
    if a.every:
        said = ask(f"Email {', '.join(a.email)} a summary after every check? Type yes: ") if a.email else "yes"
        if said.strip().lower() != "yes":
            raise Failed("not confirmed, so nothing was saved")
        set_up(w, a.crm, now, every=a.every, day=a.day, hour=a.hour, emails=a.email, dates=a.dates)
        say(f"regular-check: saved. Now turn the timer on: bash {SCRIPT} on "
            + shlex.join([w.tenant, a.crm, str(w.out.resolve()), str(w.db.resolve()),
                           *([str(w.mapping.resolve())] if w.mapping else [])]))  # fmt: skip
        return DONE
    if a.off:
        turn_off(w.out, w.tenant, a.crm)
        return DONE
    if a.start_over:
        return start_over(w, a.crm, say, now)
    if a.check_key:
        if a.crm != csv_desk.CRM:
            key_check.only_reads(a.crm, w.env, transport=w.transport or UrllibTransport(), audit=guard.ListAudit(),
                                 monitor=Monitor(), sleep=w.sleep)  # fmt: skip
        _try_again(folder)
        return DONE
    if a.status:
        for line in status(w, a.crm, now):
            say(line)
        return DONE
    s = schedule(folder)
    if s is None:
        return NO_SCHEDULE
    if a.needs:
        for name, label in needs(w, a.crm, s):
            say(f"{name}\t{label}")
        return DONE
    if a.due:
        with sync.lock(folder / LOCK):
            st = state(folder) | {"seen_at": now.strftime(STAMP)}
            briefs.write(folder / STATE, st)
        return DONE if now_due(s, st, now) else NOT_DUE
    return run(w, a.crm, s, now, say, anyway=a.now)


if __name__ == "__main__":
    sys.exit(main())
