"""`make outbound-run CRM=hubspot|salesforce|csv`: today's outbound leads from the company's own CRM, as a plan.

Reads the warehouse `crm-sync` keeps (`out/crm/<crm>/warehouse.db`, opened read-only), leaves out records deleted
in the CRM, and runs outbound on the rest: signals and contacts' verified dates from the fields the mapping file
names (`funding_at`, `hiring_at`, `usage_at`, `onchain_at`, `verified_at`; see `gtm_stack.crm.mapping`), and
headcount and funding stage from the business's own enrichment providers (`make integrations`).

Writes `out/outbound/<crm>/runs/<time>/plan.json`, and the same as `out/outbound/<crm>/plan.json` for the latest
run: ids, scores and the sequence copy, never an email; a lead whose copy fails the checks is left out and named.
Nothing is enrolled, sent or written to the CRM. Companies the enrichment cache doesn't hold are looked up (paid)
only with `--paid-lookups`, and only those that would become a lead if they fit; without it, cached answers only.

With `CRM=csv` it reads the last `make csv-import` instead of a sync. `--copy emails.toml` (CSV only) plans every
contact in the files with the business's own emails (`gtm_stack.outbound.own_copy`): no signal, enrichment or
score is needed, because the business chose the list. The emails are one text for everyone, or each lead's own from
the files' columns. When the file names a test, a lead with no version (A or B) is left out, and so is one whose
version changed after its first contact.

Exits 1, writing no plan and paying for nothing, when no good sync exists or the last one is older than
`--max-age-hours`, the synced data holds no signals (none mapped), no enrichment provider is on, or the list check
refuses contacts not verified in 180 days (`--allow-stale` overrides it). Every
printed line is a fixed template plus counts and CRM ids, so no record text reaches a log.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm as crm_data
from gtm_stack import enrichment, outbound
from gtm_stack.cli import run_health
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import csv_send, sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.outbound import by_hand, humanizer, lists, own_copy, pitch, sequences
from gtm_stack.outbound import names as people
from gtm_stack.quality import plausible

ROOT = Path(__file__).resolve().parents[3]
DELETABLE = ("accounts", "contacts", "opportunities")
TEST_COMPANY = "its company looks like a test record"
WARNINGS = 20  # printed; a long list nobody verified would warn once per person
FITS = {"headcount": 100, "funding_stage": "series_a"}  # the best fit there is (see scoring.fit_timing)


class Refused(RuntimeError):
    """The run stopped before making a plan; the message says what to do."""


def live_tables(path: Path, crm: str, extra: Sequence[str], *, now: datetime,
                max_age: timedelta) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
    """Accounts, contacts, opportunities and the `extra` tables from a synced warehouse, opened read-only, without
    records deleted in the CRM. Refused when no good sync is newer than `max_age`. Inbound reads the same way."""
    if crm == "csv":
        last_import = csv_send.last(path.parent)
        if last_import is None or not csv_send.age_ok(last_import, now - max_age) or not path.exists():
            raise Refused(f"no CSV import in the last {max_age.total_seconds() / 3600:g} hours: run `make csv-import` "
                          "first, with every file you want")  # fmt: skip
    elif not sync.has_history(path, crm):
        raise Refused(f"no {crm} sync yet: run `make crm-sync CRM={crm} MAPPING=<your mapping file>` first")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        ok = [str(r["finished_at"]) for r in sync.runs(conn, crm) if r["status"] == "ok"]
        if crm != "csv" and (not ok or now - sync.when(max(ok)) > max_age):
            raise Refused(f"the last good {crm} sync is older than {max_age.total_seconds() / 3600:g} hours "
                          f"(or there is none): run `make crm-sync CRM={crm} MAPPING=<your mapping file>` and check "
                          "it passes")  # fmt: skip
        if crm != "csv" and sync.needs_recovery(conn, crm):  # a CSV import replaces the file whole or fails
            raise Refused(f"incomplete {crm} sync: run a successful full sync before planning")
        out = {t: warehouse.rows(conn, t) for t in (*DELETABLE, *extra)}
    finally:
        conn.close()
    for t in DELETABLE:
        out[t] = [r for r in out[t] if not r["deleted_in_crm_at"]]
    return csv_send.stable(out, outbound.in_a_deal) if crm == "csv" else out


def tables(path: Path, crm: str, *, now: datetime, max_age: timedelta,
           signals: bool = True) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
    """This CRM's rows outbound reads; with `signals`, refused when it holds none (none mapped)."""
    out = live_tables(path, crm, ("signals", "touches"), now=now, max_age=max_age)
    live = {a["account_id"] for a in out["accounts"]}
    out["signals"] = [s for s in out["signals"] if s["account_id"] in live]
    if signals and not out["signals"] and crm == "csv":
        raise Refused("no buying signals in the CSV files: to email everyone in them, write your emails and add "
                      "ARGS='--tenant <your business id> --copy emails.toml' "
                      "(docs/email.md); or name your signal date columns in the mapping file")
    if signals and not out["signals"]:
        raise Refused(f"no buying signals in the synced {crm} data: name your signal date fields (funding_at, "
                      "hiring_at, usage_at, onchain_at) in the mapping file, then run `make crm-sync "
                      f"CRM={crm} MAPPING=<your mapping file>` (runbook section 3b)")  # fmt: skip
    return out


def who(lead: outbound.Lead, crm: str) -> str:
    """A CSV list can hold several people at one company, so there the contact is named too."""
    return f"account {lead.account_id}" + (f", contact {lead.contact_id}" if crm == "csv" else "")


class LeftOut:
    """Says who is left out and why: the first `pitch.NAMED` for each reason, then how many more."""

    def __init__(self, say: Callable[[str], None], name: Callable[[outbound.Lead], str]) -> None:
        self.say, self.name, self.counts = say, name, Counter[str]()

    def __call__(self, lead: outbound.Lead, why: str) -> None:
        kind = why.partition(': "')[0]  # the words a text is held for differ from person to person
        self.counts[kind] += 1
        if self.counts[kind] <= pitch.NAMED:
            self.say(f"  left out: {self.name(lead)}: {why}")

    def rest(self) -> None:
        for why, n in self.counts.items():
            if n > pitch.NAMED:
                self.say(f"  left out: {n - pitch.NAMED} more: {why}")


def own_emails(copy: own_copy.Copy, result: outbound.Result, cells: Mapping[str, Mapping[str, set[str]]],
               data: Mapping[str, list[dict[str, Any]]], conn: sqlite3.Connection, tenant: str,
               now: datetime, known: people.Names) -> tuple[outbound.Result, dict[str, str], set[str]]:  # fmt: skip
    """The leads with their own emails and test version, and why some are left out, by contact id, and which of
    those only wait for their day or for new wording, so can still be written to or called by hand. A lead someone has
    already contacted (its `[after]` date has come) has its version kept here, for good."""
    names = {a["account_id"]: a["name"] for a in data["accounts"]}
    hashes = {c["contact_id"]: c["email_hash"] for c in data["contacts"]}
    leads, why, waiting = [], dict[str, str](), set[str]()
    companies = own_copy.Companies(names.values())
    for lead in result.leads:
        person = hashes[lead.contact_id]
        w = copy.write(cells.get(person, {}), names[lead.account_id], lead.role, now,
                       by_hand.noted_at(conn, tenant, person) if copy.after_note else None)
        own: dict[str, Any] = {"steps": w.steps, "test": copy.test, "version": w.version, "wording_ok": copy.wording_ok,
                               "signal_kind": outbound.OWN if copy.per_lead else lead.signal_kind}  # fmt: skip
        lead = outbound.Lead(**(vars(lead) | own))
        leads.append(lead)
        texts = [s[k] for s in w.steps for k in ("subject", "body")] if copy.per_lead else []
        reason = w.why
        if companies.other(texts, names[lead.account_id]):
            reason = "its emails name another company on the list"
        elif any(known.greeting(person, t)[0] for t in texts):
            reason = "its emails greet another person on the list"
        elif w.version is not None:  # nothing is kept for a row that may be another person's
            fits = (sequences.keep_version(conn, tenant, person, lead, now) if w.touched else
                    sequences.version_fits(conn, tenant, person, lead))  # fmt: skip
            if not fits:
                reason = sequences.VERSION_CHANGED
        if (reason is None or (w.waiting and reason == w.why)) and (ai := humanizer.held(
                texts, (*copy.wording_ok, names[lead.account_id]))):
            reason = ai
            waiting.add(lead.contact_id)  # their LinkedIn note and call have their own check
        if reason:
            why[lead.contact_id] = reason
            if w.waiting and reason == w.why:
                waiting.add(lead.contact_id)
    return outbound.Result(tuple(leads), result.stale, result.counts, result.checks, result.lookups,
                           result.warnings), why, waiting  # fmt: skip


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce", "csv"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, help="the integrations database (default: <out>/warehouse.db)")
    ap.add_argument("--tenant", default="default")
    ap.add_argument("--max-age-hours", type=float, default=24.0, help="refuse a sync older than this")
    ap.add_argument("--paid-lookups", action="store_true",
                    help="look up companies the enrichment cache doesn't hold (paid, up to each daily limit)")
    ap.add_argument("--allow-stale", action="store_true",
                    help="let contacts with no verified date in 180 days through (each is named as a warning)")
    ap.add_argument("--copy", type=Path, help="with --crm csv: your own emails (TOML), to everyone in the files")
    args = ap.parse_args(argv)
    if args.copy and args.crm != "csv":
        ap.error("--copy goes with --crm csv")
    monitor, job = Monitor(), f"outbound-run-{args.crm}"
    now = clock()
    integrations = warehouse.connect(args.db or args.out / "warehouse.db")
    try:
        folder = args.out / "crm" / args.crm
        folder.mkdir(parents=True, exist_ok=True)
        with sync.lock(folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            if (args.out / "brief-owner.json").exists():
                briefs.bind(args.out, args.tenant)
            copy = own_copy.load(args.copy) if args.copy else None
            data = tables(folder / "warehouse.db", args.crm, now=now, max_age=timedelta(hours=args.max_age_hours),
                          signals=not args.copy)
            own = bool(copy and copy.columns)
            cells = csv_send.cells(folder, copy.columns, copy.text_columns) if copy and own else {}
            astray = csv_send.off_site(folder) if args.crm == "csv" and not (copy and copy.text_columns) else set()
            known = people.Names(csv_send.names(folder) if own else {})
            files = csv_send.fingerprint(folder) if own else None
        if args.crm == "csv":
            say = csv_send.naming(say, data)
        warehouse.migrate(integrations)
        if args.crm == "csv":  # so a stop holds for these people under any address
            by_hand.know(integrations, args.tenant, folder, data["contacts"],
                         (copy.phone[1],) if copy and copy.phone else ())  # fmt: skip
        enricher = enrichment.Enricher(integrations, args.tenant, lambda c: ig.client(
            c, transport=transport or UrllibTransport(), audit=guard.ListAudit(), monitor=monitor, env=env), now=clock)
        if not copy and not enricher.order:
            raise Refused("no enrichment provider is on: connect one with `make integrations`")

        try:
            # Before anything is paid for: the leads there would be if every company fit. A stale contact among
            # them refuses the run here, and only their companies are worth a paid lookup.
            maybe = (outbound.list_leads(data, copy.fill, now=now, allow_stale=args.allow_stale) if copy else
                     outbound.build_leads(data, lambda action, domain: FITS, now=now, allow_stale=args.allow_stale))
        except lists.StaleList as err:
            raise Refused(str(err).rpartition(": verify")[0] + ": name the field holding each contact's verified "
                          "date (verified_at) in the mapping file, or add ARGS=--allow-stale") from None  # fmt: skip
        maybe_ids = {m.account_id for m in maybe.leads}
        worth = {a["domain"] for a in data["accounts"] if a["account_id"] in maybe_ids
                 and not plausible.test_record(a["name"], a["domain"])}  # fmt: skip

        def enrich(action: guard.Action, domain: str) -> dict[str, Any] | None:
            try:  # a budget of 0 starts no paid lookup: cached answers only
                return enricher.company(domain, budget=None if args.paid_lookups and domain in worth else 0)
            except enrichment.Unavailable:
                return None

        result = maybe if copy else outbound.build_leads(data, enrich, now=now, allow_stale=args.allow_stale)
        why: dict[str, str] = {}
        waiting: set[str] = set()
        if copy and own:
            result, why, waiting = own_emails(copy, result, cells, data, integrations, args.tenant, now,
                                             known)  # fmt: skip
    except (Refused, own_copy.BadCopy, crm_data.ImportFailed, sync.Busy, lifecycle.LifecycleError) as err:
        say(f"outbound-run: refused: {err}")
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    finally:
        integrations.close()
    held = {a["account_id"] for a in data["accounts"] if plausible.test_record(a["name"], a["domain"])}
    hashes = {c["contact_id"]: c["email_hash"] for c in data["contacts"]}
    for lead in result.leads:
        if lead.account_id in held or hashes[lead.contact_id] in astray:
            waiting.discard(lead.contact_id)
            why[lead.contact_id] = TEST_COMPANY if lead.account_id in held else own_copy.OFF_SITE["other"]
    # A lead whose copy fails the checks (a very long or empty company name) is kept out of the plan and named.
    names = {a["account_id"]: a["name"] for a in data["accounts"]}
    bad = []
    for lead in result.leads:
        failed_checks = [c.name for c in outbound.check_copy(lead, names[lead.account_id]) if not c.passed]
        if failed_checks and (lead.contact_id not in why or lead.contact_id in waiting):
            waiting.discard(lead.contact_id)
            bad.append(lead)
            why[lead.contact_id] = "its sequence fails the copy checks" + (
                f": {own_copy.LEAD_FIXES[failed_checks[0]]}" if lead.signal_kind == outbound.OWN else "")
    seen = {s["signal_id"]: s["seen_at"] for s in data["signals"]} | {outbound.LIST: None}
    plan = outbound.plan(result, outbound.Synced(0, 0))
    plan["leads"] = [p | {"signal_seen_at": seen[p["signal_id"]]} for p in plan["leads"]
                     if p["contact_id"] not in why]
    plan["counts"] |= {"qualified": len(plan["leads"]), "copy_failed": len(bad), "held_back": len(why) - len(bad)}
    plan |= {"crm": args.crm, "tenant": args.tenant, "made_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
             "copy_failed": [x.account_id for x in bad]}  # fmt: skip
    if files:  # the emails, versions and dates are the files' own: sent only while the last import holds the same
        plan["files"] = files
    if copy and (copy.linkedin or copy.phone):  # by hand: an email that waits doesn't hold anyone back
        plan["by_hand"] = [asdict(x) for x in result.leads if x.contact_id not in why or x.contact_id in waiting]
    # Each run keeps its own plan, so what was planned on a given day can be looked up later; plan.json beside
    # runs/ is the latest run's.
    folder = args.out / "outbound" / args.crm
    run_dir = folder / "runs" / now.strftime("%Y%m%dT%H%M%S%fZ")
    run_dir.mkdir(parents=True, exist_ok=True)
    for folder_ in (run_dir, folder):
        (folder_ / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    c = result.counts
    what = "contacts" if args.copy else "signals"
    say(f"outbound-run: {args.crm}: {c['signals']} {what}, {len(plan['leads'])} leads, nothing enrolled or sent")
    if stops := ", ".join(f"{k} {c[k]}" for k in outbound.COUNTS if c[k] and k != "qualified"):
        say(f"  stopped at: {stops}")
    skipped, failed = sum(enricher.skipped.values()), sum(enricher.failures.values())
    if skipped or failed:
        say(f"  enrichment: {skipped} lookups not sent, {failed} failed"
            + ("" if args.paid_lookups else "; cached answers only, ARGS=--paid-lookups sends them (paid)"))
    for w in result.warnings[:WARNINGS]:
        say(f"  warning: {w}")
    if (more := len(result.warnings) - WARNINGS) > 0:
        say(f"  and {more} more warnings like these")
    contacts = {c["contact_id"]: c for c in data["contacts"]}
    for p in plan["leads"]:
        if "confirmed" in cells.get(contacts[p["contact_id"]]["email_hash"], {}).get(csv_send.SITE, ()):
            say(f"  check: contact {p['contact_id']}: its address is on another domain, as confirmed in the file")
    first = [x.steps[0]["body"] for x in result.leads if x.steps] if copy else []  # of everyone, left out or not
    for part, n in Counter(m for body in first for m in humanizer.missing(body)).items():
        say(f"  check: {n} first emails have no {part} (docs/email.md, \"What a first email looks like\")")
    if copy and copy.per_lead and (n := humanizer.shared(first)):
        say(f"  check: {n} sentences of the first email are word for word the same for most people")
    if copy and copy.test:
        split = Counter(p["version"] for p in plan["leads"])
        say(f"  test {copy.test}: " + ", ".join(f"{v} {split[v]}" for v in own_copy.VERSIONS))
    if due := sum(r == own_copy.NOTE_DUE for r in why.values()):
        say(f"  waiting for their LinkedIn note: {due} (make by-hand shows who to write to)")
    left = LeftOut(say, lambda x: who(x, args.crm))
    for x in (lead for lead in result.leads if why.get(lead.contact_id, own_copy.NOTE_DUE) != own_copy.NOTE_DUE):
        left(x, why[x.contact_id])
    left.rest()
    run_health.record(args.out, job, ok=True, monitor=monitor)
    if copy:
        pitch.report(copy, cells, {hashes[x.contact_id]: x.contact_id for x in result.leads}, say,
                     {x.contact_id: names[x.account_id] for x in result.leads})
    say(f"outbound-run: plan written to {run_dir / 'plan.json'} (and {folder / 'plan.json'})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
