"""`make inbound-run CRM=hubspot ARGS="--form <form id>"`: route the company's real website sign-ups, as a plan.

Reads submissions from the business's own form tools (see `gtm_stack.inbound.sources`): HubSpot Forms
(`--form`, repeat for each form; the HubSpot key in `HUBSPOT_TOKEN` needs the `forms` read scope) and any other
tool's CSV export (`--csv` with its column names). Then runs inbound against the warehouse `crm-sync` keeps
(`out/crm/<crm>/warehouse.db`), without records deleted in the CRM: each sign-up is matched to its account, scored,
given its account's owner (or one of the reps named with `--sdr`, at least one), a free slot
on that rep's connected calendar, and a context packet. Reps are named as the calendar settings name them: the CRM
owner id with `:` as `-` (`hubspot:owner:77` is `reps=hubspot-owner-77=ana@example.com`).

Each run writes `out/inbound/<crm>/runs/<time>/`: `plan.json` (outcomes, counts and timings; no email or message),
`packets.json` (the rep's context: who signed up, by email address, and the company's own CRM facts) and
`audit.json` (every call the guard decided); `plan.json` and `packets.json` beside `runs/` are the latest run's.
`held.jsonl` names the sign-ups held back as low interest, by email address, for a person to read.
`packets.jsonl` gets each routed lead's packet before the lead is saved as handled, so a run that fails part-way
still leaves every handled lead's packet. The rep briefs in a packet are written by the business's own AI model when
one is on and passed its quality test (docs/llm.md), else by GTM Stack's built-in template. A run where any sign-up
failed exits 1 and is recorded as failed; those sign-ups are tried again by the next run.
Nothing is assigned in the CRM and no calendar hold is
made: both are writes that wait for a person's yes, counted as refused. Each sign-up is recorded once in the
warehouse (`inbound_leads`, by id), so a re-run skips what it has seen, and a known contact's sign-up is saved as
a touch, so outbound won't cold-email someone who just wrote in.

Companies the enrichment cache doesn't hold are looked up (paid) only with `--paid-lookups`; a webmail address
(gmail.com and the like) is never looked up. Exits 1 with no plan
when no good sync is newer than `--max-age-hours`, no source is named or one can't be read, or no `--sdr` is named.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gtm_stack import ai_model as llm
from gtm_stack import calendar_booking, copilot, crm, enrichment, inbound, revenue
from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.cli import outbound_run, run_health
from gtm_stack.copilot import model_gate
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response, Transport, UrllibTransport
from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.inbound import sources

Refused = outbound_run.Refused
LOST = {"price or budget": "price", "timing": "timing", "no decision or no answer": "no_decision"}


def loss_reason(written: object) -> str | None:
    """Which of `copilot.REASONS` a CRM's own words are about ("Went over budget" is price), or None. The words
    themselves stay in the CRM: people type names and numbers there."""
    return str(written) if written in copilot.REASONS else LOST.get(revenue.reason_kind(written))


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


class PacketModel:
    """Writes the rep briefs in each packet: the business's own AI models when one is on and passed its quality test
    (`model_gate.models`), else GTM Stack's built-in template. A brief no model can write (down, cut off, over its
    daily limit) is written by the template, so the lead still gets one. A call the guard refuses is raised, never
    hidden. `used` counts who wrote each brief."""

    def __init__(self, conn: Any, tenant: str, client: Callable[[ig.Connection], Client]) -> None:
        self.template = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))
        self.prompt = self.template.prompt
        try:
            self.models: llm.Models | None = model_gate.models(conn, tenant, client)
        except ig.IntegrationError:  # none is on, or none passes the gate now
            self.models = None
        self.used: Counter[str] = Counter()

    def answer(self, task: str, account: Mapping[str, Any], docs: Sequence[Any], *,
               objection: str = "") -> dict[str, Any]:  # fmt: skip
        if self.models is not None:
            try:
                out = self.models.answer(task, account, docs, objection=objection)
            except guard.GuardRefused:  # a PermissionError, so it would otherwise pass as an OSError below
                raise
            except (ig.IntegrationError, CallFailed, OSError):
                pass
            else:
                self.used[f"your AI model ({self.models.last.get('answered_by')})"] += 1
                return out
        self.used["the built-in template"] += 1
        return self.template.answer(task, account, docs, objection=objection)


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
    ap.add_argument("--sdr", action="append", default=[], help="a rep for sign-ups whose account has no owner, named "
                    "as in the calendar settings, such as hubspot-owner-77 (repeat; at least one)")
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
    run_dir = out / "runs" / now.strftime("%Y%m%dT%H%M%S%fZ")
    try:
        if not args.sdr:  # never every owner in the CRM: that would hand leads to executives and former staff
            raise Refused("name who takes sign-ups from companies with no owner in the CRM: --sdr <rep>, the rep's "
                          "name in the calendar settings, such as hubspot-owner-77 (repeat for each rep)")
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
        model = PacketModel(integrations, args.tenant, lambda c: ig.client(
            c, transport=wire, audit=audit, monitor=monitor, env=environ))  # fmt: skip
        # Each routed lead's packet is on disk before the lead is saved as handled, so no failure part-way can
        # leave a lead marked handled with no packet (`packets.jsonl`, one lead a line, kept with the run).
        emails = {str(x.get("submission_id")): str(x.get("email", "")).strip() for x in subs}

        held: list[str] = []

        def keep(lead: inbound.Lead) -> None:
            run_dir.mkdir(parents=True, exist_ok=True)
            with (run_dir / "packets.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(_packet(lead, emails)) + "\n")

        def held_back(submission_id: str) -> None:
            held.append(submission_id)
            run_dir.mkdir(parents=True, exist_ok=True)
            with (run_dir / "held.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"submission_id": submission_id, "email": emails[submission_id]}) + "\n")

        # Under the sync's lock from the read on, so the rows matched are the rows the sign-ups are saved beside.
        folder.mkdir(parents=True, exist_ok=True)
        # The export lock is held until the packets are written, so an erasure can't run between and miss them.
        with sync.lock(folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            briefs.bind(args.out, args.tenant)
            gone = briefs.erased(args.out)
            subs = [x for x in subs if email_hash(str(x.get("email", ""))) not in gone]
            data = outbound_run.live_tables(folder / "warehouse.db", args.crm, ("signals", "touches"), now=now,
                                            max_age=timedelta(hours=args.max_age_hours))  # fmt: skip
            # Reps are named as the calendar settings name them (`reps=hubspot-owner-77=ana@...`).
            data["accounts"] = [a | {"owner_id": rep_id(a["owner_id"]) if a["owner_id"] else None}
                                for a in data["accounts"]]  # fmt: skip
            data["opportunities"] = [o | {"loss_reason": loss_reason(o["loss_reason"])}
                                     for o in data["opportunities"]]  # fmt: skip
            sdrs = [rep_id(r) for r in args.sdr]
            conn = warehouse.connect(folder / "warehouse.db")
            try:
                result = inbound.process(conn, subs, clients=clients, clock=timer, model=model, dlq=dlq,
                                         corpus=copilot.build_corpus(data, [], now=now), monitor=monitor,
                                         sdrs=sdrs, tables=data, on_lead=keep, on_held=held_back, now=now)  # fmt: skip
            finally:
                conn.close()
            # Each run keeps its own files: a sign-up is handled once, so a later run must not replace the plan that
            # holds it. plan.json and packets.json beside them are the latest run's.
            report = inbound.report(result, monitor, len(dlq.list()))
            # The address is in the brief so the rep knows who to call (the owner's choice, Dec 6 2026); only the packet
            # files hold it, on the business's own machine. The plan, warehouse and printed lines keep only its hash.
            run_dir.mkdir(parents=True, exist_ok=True)
            report["packets_written_by"] = dict(sorted(model.used.items()))
            packets = [_packet(lead, emails) for lead in result.leads]
            for folder_ in (run_dir, out):
                briefs.write(folder_ / "plan.json", report)
                briefs.write(folder_ / "packets.json", packets)
            briefs.write(run_dir / "audit.json", audit.records)
    except (Refused, sync.Busy, lifecycle.LifecycleError) as err:
        say(f"inbound-run: refused: {err}")
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    except Exception as err:  # the packets of leads already handled are in the run's packets.jsonl
        say(f"inbound-run: FAILED: unexpected {type(err).__name__}; the packets of leads handled before it are in "
            f"{run_dir / 'packets.jsonl'}")  # fmt: skip
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    finally:
        integrations.close()
    c = result.counts
    say(f"inbound-run: {args.crm}: {c['submissions']} sign-ups read, {c['routed']} routed to a rep")
    if stops := ", ".join(f"{k} {c[k]}" for k in inbound.COUNTS if c[k] and k != "routed"):
        say(f"  also: {stops}")
    if held:  # held by its words alone, and a buyer can word it in ways nobody listed
        say(f"  {len(held)} held back as low interest: read them, a buyer may be among them ({run_dir / 'held.jsonl'})")
    booked = sum(1 for lead in result.leads if lead.slot)
    say(f"  {booked} with a free slot found; {result.writes['refused']} CRM assignments wait for a person's yes, "
        "and each calendar hold follows its assignment (nothing written)")
    if model.used:
        say("  rep briefs written: " + ", ".join(f"{v} by {k}" for k, v in sorted(model.used.items())))
    if not isinstance(calendar, calendar_booking.CalendarTransport):
        say("  no calendar is connected, so reps book by hand (see docs/calendar.md)")
    if c["failed"]:
        say(f"  {c['failed']} sign-up(s) FAILED and will be tried again next run (see {out / 'dlq.json'})")
    run_health.record(args.out, job, ok=not c["failed"], monitor=monitor)
    say(f"inbound-run: plan and rep context written to {run_dir} (and {out / 'plan.json'})")
    return 1 if c["failed"] else 0


def _packet(lead: inbound.Lead, emails: Mapping[str, str]) -> dict[str, Any]:
    return {"submission_id": lead.submission_id, "email": emails.get(lead.submission_id, ""), **lead.packet}


if __name__ == "__main__":
    raise SystemExit(main())
