"""`make integrations ARGS="..."`: connect, test, turn on, turn off and disconnect a business's own accounts.

    list                                             every provider, and what this business has connected
    connect PROVIDER --secret NAME=env:VAR ...       store references to the secrets (never the values), off
    test PROVIDER                                    one harmless read with the business's own key
    enable PROVIDER | disable PROVIDER               turn on (needs a passing test) or off
    disconnect PROVIDER                              offboarding: off, references, cached answers and evals deleted
    evaluate PROVIDER                                an AI model: run the copilot's golden set (needed to turn it on)
    email-test                                       one test message to the sender's own mailbox: a draft in
                                                     draft mode, a real send in live mode (each after a typed yes)
    calendar-test                                    one 30-minute hold on the first rep's calendar, then removed
                                                     (each after a typed yes)
    suppress EMAIL [--reason R] [--scope S] [--expires T]
                                                     add an address to the do-not-email list (kept as a hash);
                                                     reason unsubscribe (default), manual or a bounce or complaint
    suppress-export FILE                             the do-not-email list as JSON lines (hashes only)
    suppress-import FILE                             add JSON lines (plain addresses are hashed); all or nothing
    block-domain DOMAIN                              never email anyone at a domain (a customer, partner, competitor)
    email-sync                                       SendGrid, Mailgun: read their bounce, complaint and opt-out lists
    opt-outs-checked                                 Gmail, Outlook: the opt-out mailbox was read and each opt-out
                                                     recorded (live sending needs this within 24 hours)
    replies-checked                                  the sending mailbox was read and each reply recorded with
                                                     email-event reply (follow-ups need this within 24 hours);
                                                     --provider NAME for one you sent through before a change
    bounces-checked                                  Gmail, Outlook: each bounce in the mailbox was recorded (only the
                                                     results per test version need this)
    email-event KIND EMAIL                           record a bounce_hard, bounce_soft, complaint, unsubscribe or reply
    email-file FILE ...                              Gmail, Outlook: record the bounces and spam complaints in reports
                                                     saved from the mailbox as .eml files
    dns-check DOMAIN --records FILE --sender S       the sending domain's MX, SPF, DKIM and DMARC, from records
                                                     saved by `make dns-check` (S: gmail, outlook, sendgrid, mailgun)
    email-health                                     sends, bounce, complaint, opt-out and reply rates (7 and 30 days)
    resume                                           send again after a pause for bounces or complaints (all providers)
    sends                                            every email handled, by message id (recipients as hashes)
                                                     (the last 50; --all for every one)
    enrich DOMAIN ...                                look companies up through the enabled providers, in order
    events                                           what happened, in order

Secrets stay in the environment (or a vault that exports them): put `export GTM_DEFAULT_APOLLO_KEY=...` in the shell or
the scheduler's secret store, then `connect apollo --secret api_key=env:GTM_DEFAULT_APOLLO_KEY`. A value typed on the
command line is refused, because it would land in shell history. `--db` defaults to out/warehouse.db and
`--tenant` to "default". Exits 1 when a step is refused or a test fails.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack import calendar_booking, enrichment  # importing calendar_booking registers its providers
from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import email_sending as mail
from gtm_stack.copilot import model_gate
from gtm_stack.core.client import CallFailed, Monitor, Transport, UrllibTransport
from gtm_stack.crm_writeback import hubspot as _hubspot_write  # noqa: F401 (registers write-back providers)
from gtm_stack.crm_writeback import salesforce as _salesforce_write  # noqa: F401
from gtm_stack.data import warehouse
from gtm_stack.email_sending import dns, feedback, health
from gtm_stack.email_sending import suppression as sup

ROOT = Path(__file__).resolve().parents[3]
SENDS_LISTED = 50  # what `sends` prints: a year of sending is thousands of lines


def _pairs(values: Sequence[str], what: str) -> dict[str, str]:
    out = {}
    for item in values:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ig.IntegrationError(f"{what} must look like name=value")
        out[key] = value
    return out


def run(argv: Sequence[str], *, transport: Transport | None = None, env: Mapping[str, str] | None = None,
        say: Callable[[str], None] = print, ask: Callable[[str], str] = input) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(prog="connect")
    ap.add_argument("--db", default=str(ROOT / "out" / "warehouse.db"))
    ap.add_argument("--tenant", default="default")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sub.add_parser("events")
    c = sub.add_parser("connect")
    c.add_argument("provider")
    c.add_argument("--secret", action="append", default=[])
    c.add_argument("--setting", action="append", default=[])
    c.add_argument("--priority", type=int, default=100)
    for name in ("test", "evaluate", "enable", "disable", "disconnect"):
        sub.add_parser(name).add_argument("provider")
    sub.add_parser("enrich").add_argument("domains", nargs="+")
    sp = sub.add_parser("suppress")
    sp.add_argument("address")
    sp.add_argument("--reason", default="unsubscribe", choices=sup.REASONS)
    sp.add_argument("--scope", default="global")
    sp.add_argument("--expires", default=None)
    sub.add_parser("suppress-export").add_argument("file")
    sub.add_parser("suppress-import").add_argument("file")
    sub.add_parser("email-file").add_argument("files", nargs="+")
    sub.add_parser("block-domain").add_argument("domain")
    dc = sub.add_parser("dns-check")
    dc.add_argument("domain")
    dc.add_argument("--records", required=True)
    dc.add_argument("--sender", required=True, choices=sorted(dns.SENDERS))
    ev = sub.add_parser("email-event")
    ev.add_argument("kind", choices=health.KINDS)
    ev.add_argument("address")
    sub.add_parser("replies-checked").add_argument("--provider")
    for name in ("email-sync", "email-health", "resume", "opt-outs-checked", "bounces-checked"):
        sub.add_parser(name)
    sub.add_parser("sends").add_argument("--all", action="store_true")
    sub.add_parser("email-test")
    sub.add_parser("calendar-test")
    args = ap.parse_args(argv)
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(args.db)
    warehouse.migrate(conn)
    transport = transport or UrllibTransport()
    audit, monitor = guard.ListAudit(), Monitor()
    try:
        if args.cmd == "dns-check":
            return _dns_check(args, say)
        if args.cmd == "email-test":
            return _email_test(args.tenant, conn, transport, audit, monitor, env, say, ask)
        if args.cmd == "calendar-test":
            return _calendar_test(args.tenant, conn, transport, audit, monitor, env, say, ask)
        if args.cmd in ("suppress", "suppress-export", "suppress-import"):
            return _suppression(args, conn, say)
        if args.cmd in ("block-domain", "email-sync", "email-event", "email-file", "email-health", "resume",
                        "opt-outs-checked", "replies-checked", "bounces-checked"):  # fmt: skip
            return _protect(args, conn, transport, audit, monitor, env, say)
        return _step(args, conn, transport, audit, monitor, env, say)
    except ig.IntegrationError as err:
        say(f"refused: {err}")
        return 1
    finally:
        conn.close()


def _dns_check(args: Any, say: Callable[[str], None]) -> int:
    try:
        text = Path(args.records).read_text(encoding="utf-8")
    except OSError as err:
        raise mail.MailError(f"records file {args.records} can't be read; run make dns-check first") from err
    checks = dns.check(args.domain, dns.parse(text), args.sender)
    for c in checks:
        say(f"{c.status:4}  {c.name}: {c.detail}")
    ok = dns.passed(checks)
    say(f"{args.domain}: {'ready to send' if ok else 'not ready to send'} through {args.sender}")
    return 0 if ok else 1


def _step(args: Any, conn: Any, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
          env: Mapping[str, str] | None, say: Callable[[str], None]) -> int:  # fmt: skip
    t = args.tenant
    if args.cmd == "list":
        have = {c.provider.name: c for c in ig.connections(conn, t)}
        for name, p in sorted(ig.REGISTRY.items(), key=lambda kv: (kv[1].kind, kv[0])):
            c = have.get(name)
            state = "not connected" if c is None else f"{'on' if c.enabled else 'off'}, test {c.status}, " \
                f"priority {c.priority}"
            say(f"{p.kind:<10} {name:<10} {p.title:<18} {state}  (needs {', '.join(p.needs)}; test: {p.test_cost})")
        return 0
    if args.cmd == "events":
        for e in ig.events(conn, t):
            say(f"{e['at']}  {e['provider']:<10} {e['event']:<12} {e['detail'] or ''}".rstrip())
        return 0
    if args.cmd == "connect":
        c = ig.connect(conn, t, args.provider, _pairs(args.secret, "--secret"),
                       settings=_pairs(args.setting, "--setting"), priority=args.priority)  # fmt: skip
        say(f"{c.provider.name}: connected, off. Next: test {c.provider.name} (costs {c.provider.test_cost}).")
        return 0
    if args.cmd == "test":
        ok, detail = ig.test(conn, t, args.provider, transport=transport, audit=audit, monitor=monitor, env=env)
        say(("passed: " if ok else "failed: ") + detail)
        return 0 if ok else 1
    if args.cmd == "sends":
        rows = mail.sends(conn, t)
        if (earlier := len(rows) - SENDS_LISTED) > 0 and not args.all:
            say(f"  {earlier} earlier not shown: add --all")
            rows = rows[earlier:]
        for row in rows:
            say(f"{row['at']}  {row['message_id']:<24} {row['provider']:<12} {row['mode']:<8} {row['status']} "
                f"{row['detail'] or ''}".rstrip())
        return 0
    if args.cmd == "evaluate":
        ok, detail = model_gate.evaluate(conn, t, args.provider, transport=transport, audit=audit, monitor=monitor,
                                         env=env)
        say(("passed: " if ok else "failed: ") + detail + (f". Next: enable {args.provider}." if ok else ""))
        return 0 if ok else 1
    if args.cmd == "enable":
        ig.enable(conn, t, args.provider)
        say(f"{args.provider}: on")
        return 0
    if args.cmd == "disable":
        ig.disable(conn, t, args.provider)
        say(f"{args.provider}: off")
        return 0
    if args.cmd == "disconnect":
        ig.disconnect(conn, t, args.provider)
        say(f"{args.provider}: disconnected; revoke the key at the provider as well")
        return 0
    enricher = enrichment.Enricher(conn, t, lambda c: ig.client(c, transport=transport, audit=audit,
                                                                 monitor=monitor, env=env))  # fmt: skip
    if not enricher.order:
        raise ig.IntegrationError("no enrichment provider is on")
    for domain in args.domains:
        try:
            say(f"{domain}: {json.dumps(enricher.company(domain), sort_keys=True)}")
        except enrichment.Unavailable:
            say(f"{domain}: every provider failed; try again later")
    return 0


def _protect(args: Any, conn: Any, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
             env: Mapping[str, str] | None, say: Callable[[str], None]) -> int:  # fmt: skip
    """Protecting the sending domain: domain blocks, bounce and complaint events, health, and resuming a pause."""
    t = args.tenant
    if args.cmd == "block-domain":
        health.block_domain(conn, t, args.domain)
        say("domain and its subdomains added to the do-not-email list")
        return 0
    if args.cmd == "resume":
        health.resume(conn, t)
        say("sending resumed")
        return 0
    if args.cmd == "email-health":
        for days in (health.WINDOW_DAYS, 30):
            h = health.health(conn, t, days=days)
            rates = ", ".join(f"{k} {h[k]}" + (f" ({h[k + '_rate']:.2%})" if h["sent"] else "") for k in health.KINDS)
            say(f"last {days} days: {h['sent']} sent; {rates}")
    elif args.cmd == "replies-checked" and args.provider:
        if not conn.execute("SELECT 1 FROM email_sends WHERE tenant = ? AND provider = ? AND status = 'sent'",
                            (t, args.provider)).fetchone():  # fmt: skip
            raise ig.IntegrationError(f"nothing was sent through {args.provider}")
        with conn:
            ig.log_event(conn, t, args.provider, mail.REPLIES_CHECKED)
        say(f"{args.provider}: replies marked recorded")
    else:
        on = ig.connections(conn, t, "email", enabled_only=True)
        if not on:
            raise ig.IntegrationError("no email provider is on")
        name = on[0].provider.name
        if args.cmd == "opt-outs-checked":
            with conn:
                ig._event(conn, t, name, mail.OPT_OUTS_CHECKED)
            say(f"{name}: opt-out mailbox marked checked; live sending may run for the next 24 hours")
        elif args.cmd == "replies-checked":
            with conn:
                ig._event(conn, t, name, mail.REPLIES_CHECKED)
            say(f"{name}: replies marked recorded; follow-ups may go out for the next 24 hours")
        elif args.cmd == "bounces-checked":
            with conn:
                ig._event(conn, t, name, mail.BOUNCES_CHECKED)
            say(f"{name}: bounces marked recorded")
        elif args.cmd == "email-sync":
            new = health.sync(conn, t, lambda c: ig.client(c, transport=transport, audit=audit, monitor=monitor,
                                                           env=env))  # fmt: skip
            say(f"{name}: " + ", ".join(f"{new[k]} new {k}" for k in health.SUPPRESS))
        elif args.cmd == "email-file":
            _email_files(conn, t, name, args.files, say)
        else:
            taken = health.record(conn, t, name, args.kind, address=args.address)
            say(f"{args.kind} recorded" if taken else f"{args.kind} was already recorded today")
    reason = health.paused(conn, t)
    if reason:
        say(f"sending is paused: {reason}")
    return 0


def _suppression(args: Any, conn: Any, say: Callable[[str], None]) -> int:
    t = args.tenant
    if args.cmd == "suppress":
        mail.suppress(conn, t, args.address, args.reason, scope=args.scope, expires_at=args.expires)
        say("added to the do-not-email list")
    elif args.cmd == "suppress-export":
        text = sup.export(conn, t)
        Path(args.file).write_text(text, encoding="utf-8")
        say(f"{text.count(chr(10))} entries written to {args.file}")
    else:
        counts = sup.load(conn, t, Path(args.file).read_text(encoding="utf-8"))
        say(", ".join(f"{n} {k}" for k, n in counts.items()))
    return 0


def _email_files(conn: Any, t: str, provider: str, files: Sequence[str], say: Callable[[str], None]) -> None:
    """Record each report's bounces and complaints; a file that is not one is named and skipped."""
    for f in files:
        try:
            found = feedback.read(Path(f).read_bytes())
        except feedback.FeedbackError as err:
            say(f"{f}: skipped: {err}")
            continue
        if not found:
            say(f"{f}: no bounce or complaint in it (a delay or a not-spam report)")
        for fb in found:
            if fb.address is None:
                say(f"{f}: a {fb.kind} ({fb.code}) with the recipient removed by the mailbox provider: not recorded")
                continue
            taken = health.record(conn, t, provider, fb.kind, address=fb.address, event_id=fb.event_id, at=fb.at,
                                  code=fb.code)  # fmt: skip
            say(f"{f}: {fb.kind} ({fb.code}) " + ("recorded" if taken else "was already recorded"))


def _email_test(t: str, conn: Any, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
                env: Mapping[str, str] | None, say: Callable[[str], None],
                ask: Callable[[str], str]) -> int:  # fmt: skip
    """The first real call to a mail provider: one message addressed to the sender itself, after a yes typed here.
    In draft mode it lands in the sender's Drafts; in live mode it is sent, to the sender only."""
    mailer = mail.Mailer(conn, t, lambda c, **kw: ig.client(c, transport=transport, audit=audit, monitor=monitor,
                                                            env=env, **kw), env=env)  # fmt: skip
    how, name = mailer.mode, mailer.connection.provider.name
    if how == "preview":
        why = mailer.held() or f"{name} is in preview mode"
        say(f"refused: email-test makes a draft or sends one message, and {why}")
        return 1
    sender = mailer.connection.settings["from"]
    verb = "Put this draft in the Drafts folder of" if how == "draft" else "Send this message, live, to"

    def approve(action: guard.Action) -> bool:
        say(mailer.pending)
        return ask(f"{verb} {sender}? Type yes: ").strip().lower() in ("y", "yes")

    mailer.approve = approve
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%f")
    out = mailer.send(mail.Message(f"email-test.{stamp}", sender, "GTM Stack test message",
                                   "This message checks that GTM Stack can reach this mailbox. Delete it any time."))
    if out.status not in ("drafted", "sent"):
        say(f"not sent: {out.detail}")
        return 1
    where = f"Check the Drafts folder of {sender}." if out.status == "drafted" else f"Check the inbox of {sender}."
    say(f"{out.status}: {out.detail}. {where}")
    return 0


def _calendar_test(t: str, conn: Any, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
                   env: Mapping[str, str] | None, say: Callable[[str], None],
                   ask: Callable[[str], str]) -> int:  # fmt: skip
    """The first real write to a calendar: one 30-minute hold, then its removal, each after a yes typed here."""

    def approve(action: guard.Action) -> bool:
        what = "Put this test hold on the calendar" if action.operation == "create_event" else "Remove it now"
        return ask(f"{what}? Type yes: ").strip().lower() in ("y", "yes")

    try:
        rep, slot = calendar_booking.trial_hold(conn, t, transport=transport, audit=audit, monitor=monitor,
                                                approve=approve, env=env, say=say)  # fmt: skip
    except guard.GuardRefused:
        say("not held: you said no, so nothing was written")
        return 1
    except CallFailed as err:
        say(f"not held: the calendar answered HTTP {err.status}; run `test` on the calendar again to see why")
        return 1
    say(f"held and removed: {rep}'s calendar, {slot} (UTC). `events` lists it.")
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
