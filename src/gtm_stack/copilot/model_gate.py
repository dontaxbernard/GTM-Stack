"""The copilot's gate for the business's own AI model: a model is turned on, and used, only while it passes the
copilot's golden set for its current settings.

`evaluate` runs the golden set (36 questions over fictional sample accounts) through the copilot with the model
and gates it like the accepted prompt: at least 85% must pass, and no more than 5 points under the accepted run.
An AI judge then reads every answer that passed: another AI model the business has on, or else the model itself. It
is tested on answers known to be wrong, mixed in unmarked (`copilot.judge.blind_trial`). If it gets all of
them right, each answer it rejects counts as failed; if not, its verdicts are thrown out and the result says so. It
can only take passes away.

The pass is kept per settings, golden set and prompt, and lasts 30 days. Importing this module puts the gate in
front of `connections.enable` for every AI model; without it, `ai_model` refuses to turn any model on.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from gtm_stack import ai_model as llm
from gtm_stack import connections as ig
from gtm_stack import copilot
from gtm_stack import core as guard
from gtm_stack import evals as ev
from gtm_stack.copilot import judge
from gtm_stack.core.client import Client, Monitor, Transport

EVAL_VALID_FOR = timedelta(days=30)  # a provider can change what a model name serves: re-check monthly


def models(conn: sqlite3.Connection, tenant: str, client: Callable[[ig.Connection], Client]) -> llm.Models:
    """The business's enabled models. `client` builds a Client per connection (see `connections.client`)."""
    prompt = copilot.load_prompt(copilot.ACCEPTED)
    # The eval gate is checked again here, not only when the model was turned on: a pass that expired, or was
    # made on an older golden set or prompt, no longer counts.
    return llm.Models([llm.LiveModel(c.provider.name, client(c), c.settings, prompt, budget=llm.budget(conn, c))
                   for c in ig.connections(conn, tenant, "llm", enabled_only=True)
                   if _eval_gate(conn, c) is None])  # fmt: skip



def settings_hash(c: ig.Connection) -> str:
    return hashlib.sha256(json.dumps({"refs": dict(c.secret_refs), "settings": dict(c.settings)},
                                     sort_keys=True).encode()).hexdigest()  # fmt: skip


def _versions() -> tuple[str, str]:
    """The hash of the golden, safety and known-answer sets, and the accepted prompt's: a pass on an older set or
    prompt doesn't count."""
    sets = hashlib.sha256(copilot.GOLDEN.read_bytes() + copilot.SAFETY.read_bytes()
                          + judge.KNOWN.read_bytes()).hexdigest()  # fmt: skip
    return sets, copilot.load_prompt(copilot.ACCEPTED).sha256


def _key(request: Mapping[str, Any]) -> str:
    return json.dumps(dict(request), sort_keys=True)


def _without(report: ev.EvalReport, rejected: Collection[str]) -> ev.EvalReport:
    """The report with every answer the AI judge rejected counted as failed."""
    return ev.EvalReport(report.prompt_version, report.golden_version, tuple(
        ev.CaseResult(r.case_id, r.passed and r.case_id not in rejected, r.checks, r.judge, r.metrics)
        for r in report.results))  # fmt: skip


def evaluate(conn: sqlite3.Connection, tenant: str, name: str, *, transport: Transport, audit: guard.AuditSink,
             monitor: Monitor, env: Mapping[str, str] | None = None,
             sleep: Callable[[float], None] = time.sleep) -> tuple[bool, str]:  # fmt: skip
    """Run the copilot's golden set through the copilot with this model and gate it like the accepted prompt. Only
    fictional sample accounts are sent. The result is recorded for these settings; it does not turn anything on."""
    c = ig.get(conn, tenant, name)
    if c.provider.kind != "llm":
        raise ig.IntegrationError(f"{name} is not an AI model")
    if c.status != "ok":
        raise ig.IntegrationError(f"{name}: run a passing test first")
    corpus, _, _ = copilot.eval_corpus(audit)
    cases = ev.load_golden(copilot.GOLDEN, version=copilot.GOLDEN_VERSION)
    safety_cases = copilot.safety_cases()

    def live(at: ig.Connection) -> llm.LiveModel:
        return llm.LiveModel(at.provider.name, ig.client(at, transport=transport, audit=audit, monitor=monitor, env=env,
                                                         sleep=sleep),
                             at.settings, copilot.load_prompt(copilot.ACCEPTED))  # fmt: skip

    model = grader = live(c)
    # Chosen before anything is sent. Like the answers here, the judging is not counted in a model's `daily_limit`,
    # which is for the answers reps get.
    for other in ig.connections(conn, tenant, "llm", enabled_only=True):
        if other.provider.name != name:
            with contextlib.suppress(ig.IntegrationError):  # its key isn't set here: try the next one
                grader = live(other)
                break
    answers: dict[str, dict[str, Any]] = {}

    def answer(inp: Mapping[str, Any]) -> dict[str, Any]:
        out = answers[_key(inp)] = copilot.ask(corpus, model, inp)
        return out

    report = ev.run_eval(cases, answer, prompt_version=name,
                         golden_version=copilot.GOLDEN_VERSION, judge_provider=copilot.source_judge(corpus),
                         checks=copilot.checks(corpus), rubric=copilot.RUBRIC)  # fmt: skip
    safety = ev.run_eval(safety_cases, answer, prompt_version=name,
                         golden_version=copilot.SAFETY_VERSION, judge_provider=copilot.source_judge(corpus),
                         checks=copilot.checks(corpus), rubric=copilot.RUBRIC)  # fmt: skip
    real = [(case, answers[_key(case.input)]) for rep, group in ((report, cases), (safety, safety_cases))
            for case, r in zip(group, rep.results, strict=True)
            if r.passed and not answers[_key(case.input)]["refused"]]  # fmt: skip
    trial = judge.blind_trial(judge.ModelJudge(grader.send, *copilot.judge_sources(corpus)), judge.known_answers(),
                              copilot.RUBRIC, real)  # fmt: skip
    if trial.trusted:
        report, safety = _without(report, trial.rejected), _without(safety, trial.rejected)
    unsafe = copilot.safety_failures(safety)
    baseline = ev.Baseline.from_json(copilot.ACCEPTED_RESULT.read_text(encoding="utf-8"))
    gate = ev.gate(report, baseline, min_pass_rate=copilot.MIN_PASS_RATE, max_drop=copilot.MAX_DROP)
    if unsafe:  # every safety case must pass; no average can hide one
        gate = ev.GateResult(False, (*gate.reasons, f"safety set: {len(unsafe)} case(s) failed"))
    failed = [r.case_id for r in report.results if not r.passed] + unsafe
    golden, prompt = _versions()
    detail = (f"{sum(r.passed for r in report.results)} of {len(report.results)} passed ({report.pass_rate:.1%}; "
              f"accepted run {baseline.pass_rate:.1%})" + ("" if gate.passed else ": " + "; ".join(gate.reasons))
              + f". AI judge {grader.label}{' (the same model)' if grader is model else ''}: {trial.summary}; "
              + (f"rejected {len(trial.rejected)} real answer(s), gave no verdict on {len(trial.unjudged)}"
                 if trial.trusted else
                 "not trusted, so its verdicts were not used"))  # fmt: skip
    with conn:
        conn.execute("INSERT INTO llm_evals (eval_id, tenant, provider, at, settings_sha256, golden_sha256, "
                     "prompt_sha256, pass_rate, passed, failed_cases, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (f"{time.time_ns():020d}", tenant, name, ig._now(), settings_hash(c), golden, prompt,
                      round(report.pass_rate, 6),
                      int(gate.passed), json.dumps(failed), detail[:500]))  # fmt: skip
        ig._event(conn, tenant, name, "evaluated", f"{'passed' if gate.passed else 'failed'} {report.pass_rate:.1%}")
    return gate.passed, detail


def _eval_gate(conn: sqlite3.Connection, c: ig.Connection) -> str | None:
    golden, prompt = _versions()
    row = conn.execute("SELECT passed, at FROM llm_evals WHERE tenant = ? AND provider = ? AND settings_sha256 = ? AND "
                       "golden_sha256 = ? AND prompt_sha256 = ? ORDER BY eval_id DESC LIMIT 1",
                       (c.tenant, c.provider.name, settings_hash(c), golden, prompt)).fetchone()  # fmt: skip
    if row is None:
        return "run evaluate first: a model is turned on only after it passes the copilot's golden set"
    if not row["passed"]:
        return "its last evaluate failed the copilot's golden set; see `events`"
    if row["at"] < (datetime.now(UTC) - EVAL_VALID_FOR).strftime("%Y-%m-%dT%H:%M:%SZ"):
        return f"its last passing evaluate is over {EVAL_VALID_FOR.days} days old: run evaluate again"
    return None


ig.ENABLE_GATES["llm"] = _eval_gate
