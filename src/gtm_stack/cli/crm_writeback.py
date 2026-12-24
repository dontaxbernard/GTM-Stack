"""`make crm-writeback TENANT=<t> CRM=hubspot|salesforce ARGS="..."`: write GTM Stack's answers into the CRM, gated.

    --from-outbound FILE    preview: each account's best outbound score into `score_field`, and the owner GTM Stack
                            picked (round robin) into `owner_field` (out/outbound/<crm>/plan.json)
    --changes FILE          preview: any allow-listed fields, from {"crm": ..., "changes": [{"object": "accounts",
                            "record_id": "hubspot:123", "field": "gtm_score", "value": 42}]}
    --apply RUN             send that preview's rows, after the number of fields is typed at this terminal
    --undo RUN              preview putting back what RUN wrote (then --apply the new run)

A preview sends nothing. Write-back must be connected, tested and turned on first (`make integrations`, providers
`hubspot-write` and `salesforce-write`; see docs/runbook.md, "CRM write-back"). Each run writes
`out/writeback/<tenant>/<crm>/runs/<run>/` (`preview.json` with before and after values, `audit.json`). Values are
printed only in a preview's first rows; every other line is counts and names. Exits 1 when a step is refused.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import run_health
from gtm_stack.core.client import CallFailed, Monitor, Transport, UrllibTransport
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import hubspot, salesforce  # noqa: F401 (registers both providers)
from gtm_stack.data import warehouse

ROOT = Path(__file__).resolve().parents[3]
SHOWN = 20
WARNING = ("Undo puts values back, but not what a write set off in the CRM (workflows, assignment rules, owner "
           "notifications).")  # fmt: skip


def from_outbound(plan: Mapping[str, Any], crm: str, settings: Mapping[str, str]) -> list[wb.Change]:
    """Changes from an outbound plan: per account the highest lead score, and a round-robin owner."""
    if plan.get("crm") != crm:
        raise wb.WritebackError(f"the outbound plan is for {plan.get('crm')!r}, not {crm}")
    leads = plan.get("leads")
    if not isinstance(leads, list) or not all(isinstance(x, dict) for x in leads):
        raise wb.WritebackError("the outbound plan has no leads list")
    if "score_field" not in settings and "owner_field" not in settings:
        raise wb.WritebackError("set score_field or owner_field on the write-back connection first")
    best: dict[str, int] = {}
    owners: dict[str, str] = {}
    for lead in leads:
        acc, score, owner = lead.get("account_id"), lead.get("score"), lead.get("owner_id")
        if not isinstance(acc, str) or not acc.startswith(f"{crm}:"):
            raise wb.WritebackError("a lead in the outbound plan has no account id of this CRM")
        # A lead with no score leaves the field alone: a missing score is never written as a clear.
        if "score_field" in settings and isinstance(score, int) and not isinstance(score, bool):
            best[acc] = max(score, best.get(acc, score))
        if "owner_field" in settings and lead.get("owner_source") == "round_robin" and isinstance(owner, str):
            owner = owner.removeprefix(f"{crm}:owner:")
            if owners.setdefault(acc, owner) != owner:
                raise wb.WritebackError("two leads of one account were given different owners: make a new plan")
    return ([wb.Change("accounts", a, settings["score_field"], s) for a, s in sorted(best.items())]
            + [wb.Change("accounts", a, settings["owner_field"], o) for a, o in sorted(owners.items())])  # fmt: skip


def from_file(data: Mapping[str, Any], crm: str) -> list[wb.Change]:
    if data.get("crm") != crm:
        raise wb.WritebackError(f"the changes file is for {data.get('crm')!r}, not {crm}")
    changes = data.get("changes")
    if not isinstance(changes, list) or not all(isinstance(x, dict) and {"object", "record_id", "field", "value"}
                                                <= set(x) for x in changes):  # fmt: skip
        raise wb.WritebackError("changes must be a list of {object, record_id, field, value}")
    return [wb.Change(str(x["object"]), str(x["record_id"]), str(x["field"]), x["value"]) for x in changes]


def _json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise wb.WritebackError(f"{path} can't be read as JSON") from None


def _show(say: Callable[[str], None], rows: Sequence[Mapping[str, Any]], counts: Mapping[str, int]) -> None:
    per: dict[str, int] = {}
    for r in rows:
        per[f"{r['object']}.{r['field']}"] = per.get(f"{r['object']}.{r['field']}", 0) + 1
    say("  " + (", ".join(f"{k} {v}" for k, v in sorted(per.items())) or "nothing to change"))
    if cleared := sum(1 for r in rows if r["after"] is None):
        say(f"  {cleared} field(s) would be cleared")
    if other := ", ".join(f"{k} {v}" for k, v in sorted(counts.items()) if v and k != "planned"):
        say(f"  also: {other}")
    for r in rows[:SHOWN]:
        say(f"  {r['object']} {r['record_id']} {r['field']}: {r['before']!r} -> {r['after']!r}")
    if len(rows) > SHOWN:
        say(f"  ... and {len(rows) - SHOWN} more in preview.json")


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print, ask: Callable[[str], str] = input,
         interactive: Callable[[], bool] = lambda: sys.stdin.isatty()) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", required=True, choices=sorted(wb.ADAPTERS))
    ap.add_argument("--db", type=Path, default=ROOT / "out" / "warehouse.db")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    how = ap.add_mutually_exclusive_group(required=True)
    how.add_argument("--from-outbound", type=Path)
    how.add_argument("--changes", type=Path)
    how.add_argument("--apply", metavar="RUN")
    how.add_argument("--undo", metavar="RUN")
    args = ap.parse_args(argv)
    adapter, transport = wb.ADAPTERS[args.crm], transport or UrllibTransport()
    audit, monitor = guard.ListAudit(), Monitor()
    args.db.parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(args.db)
    warehouse.migrate(conn)
    folder = args.out / "writeback" / args.tenant / args.crm
    run_id, ok = args.apply or "", False
    try:
        if not ig.NAME.fullmatch(args.tenant):
            raise wb.WritebackError("bad tenant id")
        folder.mkdir(parents=True, exist_ok=True)
        with sync.lock(folder / "writeback.lock"):
            c = ig.get(conn, args.tenant, wb.provider_name(args.crm))
            if args.apply:
                ok = _apply(conn, args, adapter, c, transport, audit, monitor, env, say, ask, interactive)
            else:
                client = ig.client(c, transport=transport, audit=audit, monitor=monitor, env=env)
                if args.undo:
                    p = wb.undo(conn, args.tenant, adapter, args.undo, client=client)
                else:
                    changes = (from_outbound(_json(args.from_outbound), args.crm, c.settings) if args.from_outbound
                               else from_file(_json(args.changes), args.crm))  # fmt: skip
                    p = wb.preview(conn, args.tenant, adapter, changes, client=client)
                run_id, ok = p.run_id, True
                (folder / "runs" / p.run_id).mkdir(parents=True)
                (folder / "runs" / p.run_id / "preview.json").write_text(json.dumps(
                    {"run_id": p.run_id, "kind": p.kind, "crm": p.crm, "counts": dict(sorted(p.counts.items())),
                     "rows": p.rows}, indent=2) + "\n", encoding="utf-8")  # fmt: skip
                say(f"crm-writeback: {p.kind} preview {p.run_id}: {len(p.rows)} field(s) would change; nothing sent")
                _show(say, p.rows, p.counts)
                if p.dropped:
                    say(f"  {p.dropped} change(s) were left out (see also: above): fix the input before applying")
                elif p.rows:
                    say(f"  to write them: make crm-writeback TENANT={args.tenant} CRM={args.crm} "
                        f"ARGS='--apply {p.run_id}'")  # fmt: skip
    except (wb.WritebackError, ig.IntegrationError, sync.Busy) as err:
        say(f"crm-writeback: refused: {err}")
    except CallFailed as err:
        say(f"crm-writeback: refused: a CRM read failed ({wb.error_code(err)})")
    finally:
        conn.close()
        if run_id and (folder / "runs" / run_id).is_dir():
            (folder / "runs" / run_id / "audit.json").write_text(json.dumps(audit.records, indent=2) + "\n",
                                                                 encoding="utf-8")  # fmt: skip
        run_health.record(args.out, "crm-writeback", ok=ok, monitor=monitor,
                          refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip
    return 0 if ok else 1


def _apply(conn: Any, args: Any, adapter: wb.Adapter, c: ig.Connection, transport: Transport,
           audit: guard.ListAudit, monitor: Monitor, env: Mapping[str, str] | None, say: Callable[[str], None],
           ask: Callable[[str], str], interactive: Callable[[], bool]) -> bool:  # fmt: skip
    r, planned = wb.check_apply(conn, args.tenant, adapter, args.apply)
    if not planned:
        raise wb.WritebackError(f"run {args.apply} has nothing to write")
    if not interactive():
        raise wb.WritebackError("a person must type the yes at a terminal; this input is not one")
    say(f"crm-writeback: {r['kind']} {args.apply}: {len(planned)} field(s) to write to {args.crm} account "
        f"{r['account']}")  # fmt: skip
    _show(say, planned, {})
    say(f"  {WARNING}")
    answer = ask(f"Type yes {len(planned)} to write {len(planned)} field(s): ").strip().lower()
    if answer != f"yes {len(planned)}":
        say("crm-writeback: not approved; nothing sent (the preview can be applied for 24 hours)")
        return False
    calls = len(wb.batches(adapter, planned))
    ops = set(c.provider.writes)
    client = ig.client(c, transport=transport, audit=audit, monitor=monitor, env=env,
                       approve=guard.approver(ops, calls))  # fmt: skip
    done = wb.apply(conn, args.tenant, adapter, args.apply, client=client, who=getpass.getuser())
    n = done.counts
    say(f"crm-writeback: {done.status} {args.apply}: {n.get('written', 0)} written, {n.get('failed', 0)} failed, "
        f"{n.get('skipped_changed', 0)} left alone (changed since the preview), {n.get('sending', 0)} unknown")
    if done.reason:
        say(f"  stopped: {done.reason}")
    if n.get("sending"):
        say(f"  whether {n['sending']} field(s) landed is unknown: undo settles it (ARGS='--undo {args.apply}')")
    return done.status == "applied" and not n.get("failed")


if __name__ == "__main__":
    sys.exit(main())
