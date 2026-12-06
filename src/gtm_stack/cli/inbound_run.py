"""`make inbound-run CRM=hubspot ARGS="--form <form id>"`: route the company's real website sign-ups, as a plan.

Reads submissions from the business's own form tools (see `gtm_stack.inbound.sources`): HubSpot Forms
(`--form`, repeat for each form; the HubSpot key in `HUBSPOT_TOKEN` needs the `forms` read scope) and any other
tool's CSV export (`--csv` with its column names). Then runs inbound against the warehouse `crm-sync` keeps
(`out/crm/<crm>/warehouse.db`), without records deleted in the CRM: each sign-up is matched to its account, scored,
given its account's owner (or one of the reps named with `--sdr`; by default every owner in the CRM), a free slot
on that rep's connected calendar, and a context packet. Reps are named as the calendar settings name them: the CRM
owner id with `:` as `-` (`hubspot:owner:77` is `reps=hubspot-owner-77=ana@company.com`).

Writes `out/inbound/<crm>/plan.json` (outcomes, counts and timings; no email or message) and `packets.json` (the
rep's context, which holds the company's own CRM facts). Nothing is assigned in the CRM and no calendar hold is
made: both are writes that wait for a person's yes, counted as refused. Each sign-up is recorded once in the
warehouse (`inbound_leads`, by id), so a re-run skips what it has seen, and a known contact's sign-up is saved as
a touch, so outbound won't cold-email someone who just wrote in.

Companies the enrichment cache doesn't hold are looked up (paid) only with `--paid-lookups`. Exits 1 with no plan
when no good sync is newer than `--max-age-hours`, no source is named or one can't be read, or there are no reps.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import calendar_booking, copilot, crm, enrichment, inbound
from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.cli import outbound_run, run_health
from gtm_stack.core.client import Monitor, Request, Response, Transport, UrllibTransport
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from gtm_stack.inbound import sources

Refused = outbound_run.Refused


def rep_id(owner: str) -> str:
    """A CRM owner id as a rep name the calendar settings take (`hubspot:owner:77` -> `hubspot-owner-77`)."""
    return re.sub(r"[^a-z0-9_-]", "-", owner.lower())[:64]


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
                now: datetime) -> list[dict[str, Any]]:  # fmt: skip
    if not args.form and not args.csv:
        raise Refused("name a source: --form <HubSpot form id> (repeat for each form), or --csv <export file>")
    got: list[dict[str, Any]] = []
    try:
        if args.form:
            got += sources.hubspot_forms(env.get("HUBSPOT_TOKEN", ""), args.form, since=now - timedelta(days=args.days),
                                         transport=transport, audit=guard.ListAudit(), monitor=monitor,
                                         email_field=args.email_field, message_fields=args.message_field)  # fmt: skip
        for path in args.csv:
            got += sources.from_csv(path, id_column=args.id_column, time_column=args.time_column,
                                    email_column=args.email_column, message_columns=args.message_column)  # fmt: skip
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
    ap.add_argument("--id-column", default="id")
    ap.add_argument("--time-column", default="submitted_at")
    ap.add_argument("--email-column", default="email")
    ap.add_argument("--message-column", action="append", help="CSV columns read as the message (repeat)")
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
    try:
        data = outbound_run.live_tables(folder / "warehouse.db", args.crm, ("signals", "touches"), now=now,
                                        max_age=timedelta(hours=args.max_age_hours))  # fmt: skip
        # Reps are named as the calendar settings name them (`reps=hubspot-owner-77=ana@...`).
        data["accounts"] = [a | {"owner_id": rep_id(a["owner_id"]) if a["owner_id"] else None}
                            for a in data["accounts"]]  # fmt: skip
        sdrs = args.sdr or sorted({a["owner_id"] for a in data["accounts"] if a["owner_id"]})
        if not sdrs:
            raise Refused("no reps: the CRM's accounts have no owners, so name who takes sign-ups with --sdr")
        subs = submissions(args, environ, wire, monitor, now)
        warehouse.migrate(integrations)
        audit = guard.ListAudit()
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
        out = args.out / "inbound" / args.crm
        out.mkdir(parents=True, exist_ok=True)
        dlq = guard.DeadLetterQueue(out / "dlq.json")
        model = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))
        with sync.lock(folder / "sync.lock"):
            conn = warehouse.connect(folder / "warehouse.db")
            try:
                result = inbound.process(conn, subs, clients=clients, clock=timer, model=model, dlq=dlq,
                                         corpus=copilot.build_corpus(data, [], now=now), monitor=monitor,
                                         sdrs=sdrs, tables=data)  # fmt: skip
            finally:
                conn.close()
    except (Refused, sync.Busy) as err:
        say(f"inbound-run: refused: {err}")
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    finally:
        integrations.close()
    report = inbound.report(result, monitor, len(dlq.list()))
    (out / "plan.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    packets = [{"submission_id": lead.submission_id, **lead.packet} for lead in result.leads]
    (out / "packets.json").write_text(json.dumps(packets, indent=2) + "\n", encoding="utf-8")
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
    say(f"inbound-run: plan written to {out / 'plan.json'}, rep context to {out / 'packets.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
