"""`make integrations ARGS="..."`: connect, test, turn on, turn off and disconnect a business's own accounts.

    list                                             every provider, and what this business has connected
    connect PROVIDER --secret NAME=env:VAR ...       store references to the secrets (never the values), off
    test PROVIDER                                    one harmless read with the business's own key
    enable PROVIDER | disable PROVIDER               turn on (needs a passing test) or off
    disconnect PROVIDER                              offboarding: off, references, cached answers and evals deleted
    evaluate PROVIDER                                an AI model: run the copilot's golden set (needed to turn it on)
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
from pathlib import Path
from typing import Any

import gtm_guard as guard
import integrations as ig
import warehouse
from gtm_guard.client import Monitor, Transport, UrllibTransport
from integrations import calendar as _calendar  # noqa: F401 (registers the calendar providers)
from integrations import enrichment, llm

ROOT = Path(__file__).resolve().parent.parent


def _pairs(values: Sequence[str], what: str) -> dict[str, str]:
    out = {}
    for item in values:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ig.IntegrationError(f"{what} must look like name=value")
        out[key] = value
    return out


def run(argv: Sequence[str], *, transport: Transport | None = None, env: Mapping[str, str] | None = None,
        say: Callable[[str], None] = print) -> int:  # fmt: skip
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
    args = ap.parse_args(argv)
    Path(args.db).parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(args.db)
    warehouse.migrate(conn)
    transport = transport or UrllibTransport()
    audit, monitor = guard.ListAudit(), Monitor()
    try:
        return _step(args, conn, transport, audit, monitor, env, say)
    except ig.IntegrationError as err:
        say(f"refused: {err}")
        return 1
    finally:
        conn.close()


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
    if args.cmd == "evaluate":
        ok, detail = llm.evaluate(conn, t, args.provider, transport=transport, audit=audit, monitor=monitor, env=env)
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


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
