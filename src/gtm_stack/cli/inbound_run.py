"""`make inbound-run CRM=hubspot ARGS="--form <form id>"`: route the company's real website sign-ups, as a plan.

Reads submissions from the business's own form tools (see `gtm_stack.inbound.sources`): HubSpot Forms
(`--form`, repeat for each form; the HubSpot key in `HUBSPOT_TOKEN` needs the `forms` read scope) and any other
tool's CSV export (`--csv` with its column names). Then runs inbound against the warehouse `crm-sync` keeps
(`out/crm/<crm>/warehouse.db`), without records deleted in the CRM: each sign-up is matched to its account, scored,
given its account's owner (or one of the reps named with `--sdr`; by default every owner in the CRM), a free slot
on that rep's connected calendar, and a context packet. Reps are named as the calendar settings name them: the CRM
owner id with `:` as `-` (`hubspot:owner:77` is `reps=hubspot-owner-77=ana@example.com`).

Each run writes `out/inbound/<crm>/runs/<time>/`: `plan.json` (outcomes, counts and timings; no email or message),
`packets.json` (the rep's context: who signed up, by email address, and the company's own CRM facts) and
`audit.json` (every call the guard decided); `plan.json` and `packets.json` beside `runs/` are the latest run's.
Nothing is assigned in the CRM and no calendar hold is
made: both are writes that wait for a person's yes, counted as refused. Each sign-up is recorded once in the
warehouse (`inbound_leads`, by id), so a re-run skips what it has seen, and a known contact's sign-up is saved as
a touch, so outbound won't cold-email someone who just wrote in.

Companies the enrichment cache doesn't hold are looked up (paid) only with `--paid-lookups`; a webmail address
(gmail.com and the like) is never looked up. Exits 1 with no plan
when no good sync is newer than `--max-age-hours`, no source is named or one can't be read, or there are no reps.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gtm_stack import calendar_booking, copilot, crm, enrichment, inbound
from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.cli import outbound_run, run_health
from gtm_stack.core.client import Monitor, Request, Response, Transport, UrllibTransport
from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.inbound import sources

Refused = outbound_run.Refused


def rep_id(owner: str) -> str:
    """A CRM owner id as a rep name the calendar settings take (`hubspot:owner:77` -> `hubspot-owner-77`). An id
    with capitals (Salesforce's are case-sensitive) gets a short hash, so two owners can't become one name."""
    name = re.sub(r"[^a-z0-9_-]", "-", owner.lower())
    return name[:64] if owner == owner.lower() else f"{name[:57]}-{hashlib.sha256(owner.encode()).hexdigest()[:6]}"


class RealClock(inbound.SimClock):
    """Real seconds since the lead began (inbound sets `t` to 0 per lead), and real waits between retries."""

    def __init__(self, now: Callable[[], float] = time.monotonic, wait: Callable[[float], None] = time.sleep) -> None:
        self._now, self._wait, self._start = now, wait, now()

    @property
    def t(self) -> float:
        return self._now() - self._start

    @t.setter
    def t(self, value: float) -> None:
        self._start = self._now() - value

    def sleep(self, seconds: float) -> None:
        self._wait(seconds)


class NoCalendar:
    """Inbound's calendar when the business has none connected: every rep is "not found", so each lead keeps its
    rep with no slot, and the rep books by hand."""

    def send(self, request: Request, timeout: float) -> Response:
        return Response(404, {}, b"")


def submissions(args: argparse.Namespace, env: Mapping[str, str], transport: Transport, monitor: Monitor,
                now: datetime, audit: guard.AuditSink) -> list[dict[str, Any]]:  # fmt: skip
    if not args.form and not args.csv:
        raise Refused("name a source: --form <HubSpot form id> (repeat for each form), or --csv <export file>")
    got: list[dict[str, Any]] = []
    try:
        if args.form:
            got += sources.hubspot_forms(env.get("HUBSPOT_TOKEN", ""), args.form, since=now - timedelta(days=args.days),
                                         transport=transport, audit=audit, monitor=monitor,
                                         email_field=args.email_field, message_fields=args.message_field)  # fmt: skip
        for path in args.csv:
            got += sources.from_csv(path, id_column=args.id_column, time_column=args.time_column,
                                    email_column=args.email_column, message_columns=args.message_column,
                                    honeypot_column=args.honeypot_column, time_format=args.time_format,
                                    zone=ZoneInfo(args.time_zone))  # fmt: skip
    except ZoneInfoNotFoundError:
        raise Refused(f"unknown time zone {args.time_zone[:40]!r}: use a name such as America/Los_Angeles") from None
    except (sources.SourceError, crm.ImportFailed) as err:
        raise Refused(str(err)) from None
    return got


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC),
         timer: inbound.SimClock | None = None) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce"))
    ap.add_argument("--out", type=Path, default=outbound_run.ROOT / "out")
    ap.add_argument("--db", type=Path, help="the integrations database (default: <out>/warehouse.db)")
    ap.add_argument("--tenant", default="default")
    ap.add_argument("--max-age-hours", type=float, default=24.0, help="refuse a sync older than this")
    ap.add_argument("--form", action="append", default=[], help="a HubSpot form id (repeat for each form)")
    ap.add_argument("--days", type=float, default=7.0, help="read HubSpot form sign-ups this many days back")
    ap.add_argument("--email-field", default="email", help="the HubSpot form field holding the address")
    ap.add_argument("--message-field", action="append", help="HubSpot form fields read as the message (repeat)")
    ap.add_argument("--csv", action="append", type=Path, default=[], help="another form tool's CSV export")
    ap.add_argument("--id-column", help="the CSV's response id column (without one, a row's id is its hash)")
    ap.add_argument("--time-column", default="submitted_at")
    ap.add_argument("--time-format", help="the CSV's time format if not ISO-8601, such as '%%m/%%d/%%Y %%H:%%M:%%S'")
    ap.add_argument("--time-zone", default="UTC", help="the zone of CSV times that name none (America/New_York)")
    ap.add_argument("--email-column", default="email")
    ap.add_argument("--message-column", action="append", help="CSV columns read as the message (repeat)")
    ap.add_argument("--honeypot-column", help="the CSV's hidden spam-trap field, if the form has one")
    ap.add_argument("--sdr", action="append", help="a rep for sign-ups whose account has no owner, named as in the "
                    "calendar settings, such as hubspot-owner-77 (repeat; default: every owner in the CRM)")
    ap.add_argument("--paid-lookups", action="store_true",
                    help="look up companies the enrichment cache doesn't hold (paid, up to each daily limit)")
    args = ap.parse_args(argv)
    args.message_field = args.message_field or ["message"]
    args.message_column = args.message_column or ["message"]
    environ = os.environ if env is None else env
    wire = transport or UrllibTransport()
    monitor, job, now = Monitor(), f"inbound-run-{args.crm}", clock()
    folder = args.out / "crm" / args.crm
    integrations = warehouse.connect(args.db or args.out / "warehouse.db")
    out, audit = args.out / "inbound" / args.crm, guard.ListAudit()
    try:
        subs = submissions(args, environ, wire, monitor, now, audit)
        warehouse.migrate(integrations)
        enricher = enrichment.Enricher(integrations, args.tenant, lambda c: ig.client(
            c, transport=wire, audit=audit, monitor=monitor, env=environ), now=clock)  # fmt: skip
        try:
            calendar: Any = calendar_booking.CalendarTransport(integrations, args.tenant, transport=wire, audit=audit,
                                                               monitor=monitor, env=environ, now=clock)  # fmt: skip
        except ig.IntegrationError:
            calendar = NoCalendar()
        timer = timer or RealClock()
        clients = inbound.inbound_clients(timer, inbound.Outages(), audit=audit, monitor=monitor,
                                          crm=inbound.MockCRM(), calendar=calendar,
                                          enrichment=enricher.transport(paid=args.paid_lookups))  # fmt: skip
        out.mkdir(parents=True, exist_ok=True)
        dlq = guard.DeadLetterQueue(out / "dlq.json")
        model = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))
        # Under the sync's lock from the read on, so the rows matched are the rows the sign-ups are saved beside.
        folder.mkdir(parents=True, exist_ok=True)
        with sync.lock(folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            briefs.bind(args.out, args.tenant)
            excluded = briefs.erased(args.out)
            subs = [s for s in subs if email_hash(str(s.get("email", ""))) not in excluded]
            data = outbound_run.live_tables(folder / "warehouse.db", args.crm, ("signals", "touches"), now=now,
                                            max_age=timedelta(hours=args.max_age_hours))  # fmt: skip
            # Reps are named as the calendar settings name them (`reps=hubspot-owner-77=ana@...`).
            data["accounts"] = [a | {"owner_id": rep_id(a["owner_id"]) if a["owner_id"] else None}
                                for a in data["accounts"]]  # fmt: skip
            sdrs = [rep_id(r) for r in args.sdr or []] or sorted({a["owner_id"] for a in data["accounts"]
                                                                  if a["owner_id"]})  # fmt: skip
            if not sdrs:
                raise Refused("no reps: the CRM's accounts have no owners, so name who takes sign-ups with --sdr")
            conn = warehouse.connect(folder / "warehouse.db")
            try:
                warehouse.migrate(conn)
                if conn.execute("SELECT 1 FROM pending_briefs").fetchone():
                    recovered = briefs.publish(conn, out, args.tenant, subs)
                    say(f"inbound-run: recovered {recovered}, run again to process new submissions")
                    run_health.record(args.out, job, ok=True, monitor=monitor)
                    return 0
                run = now.strftime("%Y%m%dT%H%M%S%fZ")
                if (out / "runs" / run).exists():
                    run += "-" + str(time.time_ns())
                with conn:
                    conn.execute("BEGIN")
                    result = inbound.process(conn, subs, clients=clients, clock=timer, model=model, dlq=dlq,
                                             corpus=copilot.build_corpus(data, [], now=now), monitor=monitor,
                                             sdrs=sdrs, tables=data)
                    report = inbound.report(result, monitor, len(dlq.list()))
                    packets = []
                    for lead in result.leads:
                        digest = conn.execute("SELECT email_hash FROM inbound_leads WHERE submission_id = ?",
                                              (lead.submission_id,)).fetchone()[0]
                        packets.append({"submission_id": lead.submission_id, "digest": digest, **lead.packet})
                    payload = json.dumps({"plan": report, "packets": packets, "audit": audit.records})
                    conn.execute("INSERT INTO pending_briefs VALUES (1, ?, ?, ?)", (run, args.tenant, payload))
                run_dir = briefs.publish(conn, out, args.tenant, subs)
            finally:
                conn.close()
    except (Refused, sync.Busy, lifecycle.LifecycleError, OSError, json.JSONDecodeError) as err:
        why = str(err) if isinstance(err, (Refused, sync.Busy, lifecycle.LifecycleError)) else "check files and retry"
        say(f"inbound-run: refused: {why}")
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    finally:
        integrations.close()
    c = result.counts
    say(f"inbound-run: {args.crm}: {c['submissions']} sign-ups read, {c['routed']} routed to a rep")
    if stops := ", ".join(f"{k} {c[k]}" for k in inbound.COUNTS if c[k] and k != "routed"):
        say(f"  also: {stops}")
    booked = sum(1 for lead in result.leads if lead.slot)
    say(f"  {booked} with a free slot found; {result.writes['refused']} CRM assignments wait for a person's yes, "
        "and each calendar hold follows its assignment (nothing written)")
    if not isinstance(calendar, calendar_booking.CalendarTransport):
        say("  no calendar is connected, so reps book by hand (see docs/calendar.md)")
    run_health.record(args.out, job, ok=True, monitor=monitor)
    say(f"inbound-run: plan and rep context written to {run_dir} (and {out / 'plan.json'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
