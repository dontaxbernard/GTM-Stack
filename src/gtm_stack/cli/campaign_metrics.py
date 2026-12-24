"""`python -m gtm_stack.cli.campaign_metrics --tenant <t>`: a local, read-only program that gives a campaign's totals.

It speaks the Model Context Protocol (MCP) over standard input and output, one JSON message per line, and has one tool:

    campaign_metrics(campaign_ref)    {"campaign_ref": "opener:email", "arms": [{"arm_ref": "A", ...}]}

Totals to date for one business (`--tenant`, set when it is started, never by the caller), as `outbound.metrics` counts
them: counts only, never names, and a count nobody has looked for is left out. The warehouse is opened read-only for
each question, and nothing goes over a network.

`--launcher PATH` (`make metrics-launcher TENANT=<t> TO=<path>`) writes a small program that starts it for one business,
and stops there. The GTM Engine's `gtm connect` takes such a path, with no arguments. The Engine also passes a key in
GTM_SENDING_KEY; the launcher drops it unread.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sqlite3
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack.outbound import metrics

ROOT = Path(__file__).resolve().parents[3]
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")  # newest first
EVERY = sorted({f for fields in metrics.FIELDS.values() for f in fields})
COUNT = {"type": "integer", "minimum": 0}
TOOL: dict[str, Any] = {
    "name": "campaign_metrics",
    "title": "Campaign totals per test version",
    "description": "Totals to date for one campaign, named <test>:<channel> (channel: email, linkedin or phone), "
                   "for each version of its test. Counts only, never names. A count that is missing was not "
                   "measured; it is not 0.",
    "inputSchema": {"type": "object", "properties": {"campaign_ref": {"type": "string"}},
                    "required": ["campaign_ref"], "additionalProperties": False},
    "outputSchema": {
        "type": "object", "required": ["campaign_ref", "arms"], "additionalProperties": False,
        "properties": {"campaign_ref": {"type": "string"}, "arms": {"type": "array", "items": {
            "type": "object", "required": ["arm_ref", "contacted"], "additionalProperties": False,
            "properties": {"arm_ref": {"type": "string"}, **dict.fromkeys(EVERY, COUNT)}}}}},
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}  # fmt: skip


def answer(db: Path, tenant: str, args: Any, now: datetime) -> dict[str, Any]:
    """The tool's result; a question it can't answer is a result too, marked as an error."""
    ref = args.get("campaign_ref") if isinstance(args, Mapping) and len(args) == 1 else None
    if not isinstance(ref, str):
        return _said("campaign_metrics takes one text argument, campaign_ref", error=True)
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            found = metrics.totals(conn, tenant, ref, now)
        finally:
            conn.close()
    except metrics.NoCampaign as err:
        return _said(str(err), error=True)
    except sqlite3.Error:
        return _said(f"no results to read yet: run make by-hand TENANT={tenant} ARGS=results", error=True)
    return _said(json.dumps(found)) | {"structuredContent": found}


def _said(text: str, *, error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def reply(message: Any, db: Path, tenant: str, now: datetime) -> dict[str, Any] | None:
    """The answer to one message, or None for a notification."""
    if not isinstance(message, Mapping) or not isinstance(message.get("method"), str):
        return _error(None, -32600, "not a request")
    if "id" not in message:
        return None
    asked, method = message["id"], message["method"]
    given = message.get("params")
    params: Mapping[str, Any] = given if isinstance(given, Mapping) else {}
    result: dict[str, Any]
    if method == "initialize":
        wanted = params.get("protocolVersion")
        result = {"protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0], "capabilities": {"tools": {}},
                  "serverInfo": {"name": "gtm-stack", "version": "0.1.0"}}  # fmt: skip
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL]}
    elif method == "tools/call" and params.get("name") == TOOL["name"]:
        result = answer(db, tenant, params.get("arguments"), now)
    elif method == "tools/call":
        return _error(asked, -32602, "no such tool: the only one is campaign_metrics")
    else:
        return _error(asked, -32601, "no such method")
    return {"jsonrpc": "2.0", "id": asked, "result": result}


def _error(asked: Any, code: int, text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": asked, "error": {"code": code, "message": text}}


def _launcher(path: Path, tenant: str, db: Path, say: Callable[[str], None]) -> int:
    run = shlex.join([sys.executable, "-P", "-m", "gtm_stack.cli.campaign_metrics", "--tenant", tenant, "--db",
                      str(db)])  # fmt: skip
    return write_program(path, "# Read-only campaign totals from GTM Stack, for one business.\nunset GTM_SENDING_KEY",
                         run, say)  # fmt: skip


def write_program(path: Path, first: str, run: str, say: Callable[[str], None]) -> int:
    """A new small program at `path` that starts one of these commands; an existing file is never replaced."""
    text = f"#!/bin/sh\n{first}\nPYTHONPATH={shlex.quote(str(ROOT / 'src'))} exec {run}\n"
    try:
        with path.open("x", encoding="utf-8") as f:
            f.write(text)
    except OSError as err:
        say(f"refused: {path} can't be written ({type(err).__name__}): give a new file in a folder that exists")
        return 1
    path.chmod(0o700)
    say(f"written: {path.resolve()}")
    return 0


def main(argv: Sequence[str] | None = None, *, lines: Iterable[str] = sys.stdin,
         say: Callable[[str], None] = lambda line: print(line, flush=True),
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--db", type=Path, default=ROOT / "out" / "warehouse.db")
    ap.add_argument("--launcher", type=Path, metavar="PATH", help="write a program that starts this, and stop")
    args = ap.parse_args(argv)
    if args.launcher:
        return _launcher(args.launcher.expanduser(), args.tenant, args.db.resolve(), say)
    for line in lines:
        if not line.strip():
            continue
        try:
            out = reply(json.loads(line), args.db, args.tenant, clock())
        except (ValueError, RecursionError):
            out = _error(None, -32700, "not JSON")
        if out is not None:
            say(json.dumps(out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
