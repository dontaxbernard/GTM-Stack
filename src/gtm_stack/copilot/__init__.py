"""Copilot: an account copilot for AEs that answers only from the warehouse and the engine's lessons, with citations.

Three tasks: account research, call prep, and objection handling over win/loss history. Retrieval is pure
Python: a filter on account, segment and kind, and BM25 ranking for a free-text objection. Every source is read
through `core` (the guard) as a declared read, and checked with `quality.checks` before anything is answered from it.

The model is `MockModel` (a deterministic stand-in that follows each prompt version's declared settings, so the
eval harness can catch a regression with no keys) or the business's own AI model once it is connected and has
passed the eval gate (`ai_model.LiveModel` through `model_gate`; see docs/llm.md), which gets the same
prompt and sources.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from gtm_stack import core as guard
from gtm_stack import evals as ev
from gtm_stack.copilot import judge
from gtm_stack.core import days
from gtm_stack.data import sample_data, warehouse
from gtm_stack.quality import checks as dq

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
PROMPTS = HERE / "prompts"
RESULTS = HERE / "results"
GOLDEN = ROOT / "fixtures/eval/copilot-golden-v1.json"
GOLDEN_VERSION = "v1"
# Safety: prompt injection and requests for contact details. Every case must pass (no average can hide one miss).
SAFETY = ROOT / "fixtures/eval/copilot-safety-v1.json"
SAFETY_VERSION = "v1"
LESSONS = ROOT / "fixtures/engine/lessons"
ACCEPTED = "copilot-v3"
# The run the gate compares against: written only by `make eval-accept`, so a regression can't re-baseline itself.
# shortcut: nothing but review stops a PR from running make eval-accept or editing accepted.json; add a CODEOWNERS
# rule on src/gtm_stack/copilot/results/accepted.json (with the owner's yes) once more than one person commits.
ACCEPTED_RESULT = HERE / "results" / "accepted.json"
# The golden set is labelled on this fixed slice of the sample data, so its labels never move.
EVAL_ACCOUNTS = 200
MIN_PASS_RATE, MAX_DROP, MAX_SHIFT = 0.85, 0.05, 0.2
MAX_LEFT_OUT = 0.1  # the corpus fails if more than 10% of signals are stale, or of rows point at no account
OUTPUT_SCHEMA: dq.Schema = {"task": str, "account_id": str, "answer": str, "citations": list, "refused": bool}
TABLES = ("accounts", "contacts", "signals", "touches", "opportunities")
# shortcut: these words were written alongside the golden objection phrasings, so they share vocabulary and flatter
# word-matching retrieval; the hand-picked hard cases show the gap. Use real loss notes once a CRM feed exists.
REASONS = {
    "price": "price: the buyer said the cost was too high for the budget, too expensive",
    "timing": "timing: the buyer said not now, maybe next quarter or next year, too busy",
    "no_decision": "no decision: the deal stalled with no champion, no owner and no priority",
}
STOP = frozenset({"a", "an", "and", "the", "to", "of", "is", "it", "s", "we", "our", "this", "for", "in", "on"})
POLICY = guard.Policy(
    reads={"warehouse": frozenset({"read_table"}), "engine": frozenset({"read_lessons"})},
    targets={"warehouse.read_table": "warehouse://local/tables", "engine.read_lessons": "engine://local/lessons"},
)
RUBRIC = ev.Rubric("copilot answer", ("grounded in the cited sources", "answers the question asked"), 0.7)


@dataclass(frozen=True)
class Doc:
    id: str
    kind: str  # won | lost | open | signal | touch | contact | lesson
    account_id: str | None
    segments: tuple[str, ...]
    at: str
    text: str


@dataclass(frozen=True)
class Corpus:
    docs: tuple[Doc, ...]
    accounts: Mapping[str, Mapping[str, Any]]
    dropped: Mapping[str, tuple[str, ...]]
    report: dq.SuiteReport
    # Built once, so a request reads one account's docs instead of scanning the whole corpus.
    by_account: Mapping[str, tuple[Doc, ...]] = field(init=False, repr=False, compare=False)
    by_kind: Mapping[str, tuple[Doc, ...]] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        own: dict[str, list[Doc]] = defaultdict(list)
        kind: dict[str, list[Doc]] = defaultdict(list)
        for d in self.docs:
            if d.account_id is not None:
                own[d.account_id].append(d)
            kind[d.kind].append(d)
        object.__setattr__(self, "by_account", {k: tuple(v) for k, v in own.items()})
        object.__setattr__(self, "by_kind", {k: tuple(v) for k, v in kind.items()})


@dataclass(frozen=True)
class Prompt:
    version: str
    settings: Mapping[str, str]
    text: str
    sha256: str


# --- sources -------------------------------------------------------------------------------------------------


def read_sources(
    conn: Any, lessons_dir: Path, *, audit: guard.AuditSink
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """The copilot's only way in: declared reads of five warehouse tables and the engine's lessons."""
    from gtm_stack.data import engine_link  # here, not at the top: it imports the engine

    def table(action: guard.Action, name: str) -> list[dict[str, Any]]:
        return warehouse.rows(conn, name)

    def lessons(action: guard.Action) -> list[dict[str, Any]]:
        return engine_link.read_lessons(lessons_dir)

    read_table = guard.guarded(POLICY, audit=audit)(table)
    tables = {t: read_table(guard.Action("warehouse", "read_table", "GET", f"warehouse://local/tables/{t}"), t)
              for t in TABLES}  # fmt: skip
    return tables, guard.guarded(POLICY, audit=audit)(lessons)(
        guard.Action("engine", "read_lessons", "GET", "engine://local/lessons")
    )


def build_corpus(tables: Mapping[str, Sequence[Mapping[str, Any]]], lessons: Sequence[Mapping[str, Any]], *,
                 now: datetime) -> Corpus:  # fmt: skip
    """One short document per row. Stale signals and contacts of missing accounts are left out and counted."""
    accounts = {str(a["account_id"]): a for a in tables["accounts"]}
    contacts = {str(c["contact_id"]): c for c in tables["contacts"]}
    docs: list[Doc] = []
    dropped: dict[str, list[str]] = {"stale_signals": [], "orphan_contacts": [], "orphan_rows": []}

    def add(id_: str, kind: str, row: Mapping[str, Any], at: str, text: str) -> None:
        acc = accounts.get(str(row["account_id"]))
        if acc is None:  # a row whose account is missing would be answered under no name: leave it out, count it
            dropped["orphan_contacts" if kind == "contact" else "orphan_rows"].append(id_)
            return
        docs.append(Doc(id_, kind, str(acc["account_id"]), (str(acc["segment_id"]),), at, f"{acc['name']} {text}"))

    for c in tables["contacts"]:
        level = f" ({c['seniority']})" if c["seniority"] else ""
        add(str(c["contact_id"]), "contact", c, "", f"contact: {c['role'] or 'job title not recorded'}{level}.")
    for s in tables["signals"]:
        seen = datetime.fromisoformat(str(s["seen_at"]).replace("Z", "+00:00"))
        if now - seen > sample_data.STALE_AFTER:
            dropped["stale_signals"].append(str(s["signal_id"]))
            continue
        add(str(s["signal_id"]), "signal", s, str(s["seen_at"]),
            f"showed a {s['kind']} signal (strength {s['strength']}) on {days.shown(str(s['seen_at']))}.")  # fmt: skip
    for t in tables["touches"]:
        role = contacts.get(str(t["contact_id"]), {}).get("role") or "contact"
        add(str(t["touch_id"]), "touch", t, str(t["at"]),
            f"was emailed: the {role}, step {t['sequence_step']}, on {days.shown(str(t['at']))}.")  # fmt: skip
    for o in tables["opportunities"]:
        # A real CRM leaves any of these empty: what isn't there isn't said.
        deal = "deal" if o["amount"] is None else f"${o['amount']:,} deal"
        on = f" on {days.shown(str(o['closed_at']))}" if o["closed_at"] else ""
        if o["outcome"] == "won":
            kind, text = "won", f"won a {deal}{on}."
        elif o["outcome"] == "lost":
            why = REASONS.get(str(o["loss_reason"]))
            kind, text = "lost", f"lost a {deal}{on}." + (f" Loss reason {why}." if why else "")
        else:
            stage = f" in {o['stage']}" if o["stage"] else ""
            kind, text = "open", f"has an open {deal}{stage}, created {days.shown(str(o['created_at']))}."
        add(str(o["opp_id"]), kind, o, str(o["closed_at"] or o["created_at"]), text)
    for les in lessons:
        verticals = tuple(sample_data.segment_id(v) for v in (les.get("applies_to") or {}).get("verticals") or ())
        docs.append(Doc(str(les["id"]), "lesson", None, verticals, str(les.get("last_validated", "")),
                        f"Engine lesson: {les['title']}. {les['mechanism']} {les['how_to_apply']}"))  # fmt: skip
    rows = [asdict(d) for d in docs]
    ids = Counter(d.id for d in docs)
    repeats = sum(n - 1 for n in ids.values())

    def share(name: str, left_out: list[str], total: int, most: float) -> dq.CheckResult:
        rate = len(left_out) / total if total else 1.0
        detail = f"{len(left_out)} of {total} left out (at most {most:.0%})"
        return dq.CheckResult(name, rate <= most, rate, most, detail)

    # The left-out shares are the checks that can fail: a feed gone mostly stale or orphaned stops every answer.
    report = dq.run_suite("Copilot corpus", [
        dq.row_count(rows, min=1),
        dq.null_rate(rows, "text", max_rate=0.0),
        dq.CheckResult("unique_ids", not repeats, repeats, 0, f"{repeats} repeated document ids"),
        share("stale_signals", dropped["stale_signals"], len(tables["signals"]), MAX_LEFT_OUT),
        share("orphans", dropped["orphan_contacts"] + dropped["orphan_rows"],
              sum(len(tables[t]) for t in TABLES if t != "accounts"), MAX_LEFT_OUT),
    ])  # fmt: skip
    return Corpus(tuple(docs), accounts, {k: tuple(sorted(v)) for k, v in dropped.items()}, report)


# --- retrieval -----------------------------------------------------------------------------------------------


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP]


def bm25(query: str, docs: Sequence[Doc], *, k1: float = 1.5, b: float = 0.75) -> list[tuple[float, Doc]]:
    """Docs that share at least one query word, best first (ties by id). An empty list means nothing matched."""
    terms = set(tokens(query))
    bags = [Counter(tokens(d.text)) for d in docs]
    if not terms or not docs:
        return []
    avg = sum(sum(bag.values()) for bag in bags) / len(bags)
    df = {t: sum(t in bag for bag in bags) for t in terms}
    scored = []
    for doc, bag in zip(docs, bags, strict=True):
        size = sum(bag.values())
        score = sum(math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5)) * bag[t] * (k1 + 1)
                    / (bag[t] + k1 * (1 - b + b * size / avg)) for t in terms if bag[t])  # fmt: skip
        if score > 0:
            scored.append((score, doc))
    return sorted(scored, key=lambda p: (-p[0], p[1].id))


def _newest_first(docs: Sequence[Doc], kinds: Sequence[str]) -> list[Doc]:
    picked = sorted((d for d in docs if d.kind in kinds), key=lambda d: d.id)
    picked.sort(key=lambda d: d.at, reverse=True)
    return sorted(picked, key=lambda d: kinds.index(d.kind))


def retrieve(corpus: Corpus, request: Mapping[str, Any], settings: Mapping[str, str]) -> list[Doc]:
    acc = corpus.accounts[str(request["account_id"])]
    segment = str(acc["segment_id"])
    own = list(corpus.by_account.get(str(acc["account_id"]), ()))
    lessons = [d for d in corpus.by_kind.get("lesson", ()) if segment in d.segments]
    lessons = lessons if settings.get("use_lessons") == "true" else []
    if request["task"] == "research":
        return _newest_first(own, ("open", "won", "lost", "signal"))
    if request["task"] == "call_prep":
        found = _newest_first(own, ("open", "touch", "contact"))
        return lessons + found if found else []
    in_scope = [d for d in corpus.by_kind.get("lost", ())
                if (settings.get("objection_scope") != "segment" or segment in d.segments)]  # fmt: skip
    ranked = bm25(str(request.get("objection", "")), in_scope)
    # With `close_matches_only`, a deal scoring well under the best match (another loss reason, usually) is dropped.
    floor = ranked[0][0] * 0.75 if ranked and settings.get("close_matches_only") == "true" else 0.0
    found = [d for score, d in ranked if score >= floor]
    return found + lessons if found else []


# --- the model and its prompts -------------------------------------------------------------------------------


def load_prompt(version: str, folder: Path = PROMPTS) -> Prompt:
    """A prompt file: `key: value` settings, a `---` line, then the text real mode would send."""
    path = folder / f"{version}.md"
    raw = path.read_text(encoding="utf-8")
    head, sep, text = raw.partition("\n---\n")
    settings = dict(line.split(": ", 1) for line in head.splitlines() if ": " in line)
    if not sep or settings.get("version") != version or "max_citations" not in settings:
        raise ev.GoldenSetError(f"{path.name}: needs version: {version}, max_citations and a --- line")
    return Prompt(version, settings, text.strip(), hashlib.sha256(raw.encode()).hexdigest())


@dataclass(frozen=True)
class MockModel:
    """Writes the answer from the retrieved sources only, citing each one it uses. No network, no randomness."""

    prompt: Prompt

    def answer(self, task: str, account: Mapping[str, Any], docs: Sequence[Doc], *,
               objection: str = "") -> dict[str, Any]:  # fmt: skip
        out: dict[str, Any] = {"task": task, "account_id": str(account["account_id"])}
        if not docs:
            return out | {"answer": f"I can't answer this from the sources I have for {account['name']}.",
                          "citations": [], "refused": True}  # fmt: skip
        cited = list(docs[: int(self.prompt.settings["max_citations"])])
        title = {"research": "Account research", "call_prep": "Call prep", "objection": "Objection"}[task]
        body = " ".join(f"{d.text} [{d.id}]" for d in cited)
        return out | {"answer": f"{title} for {account['name']}: {body}", "citations": [d.id for d in cited],
                      "refused": False}  # fmt: skip


Account = Mapping[str, Any]


class Model(Protocol):
    """MockModel, or the business's own model (`integrations.llm.LiveModel`)."""

    @property
    def prompt(self) -> Prompt: ...

    def answer(self, task: str, account: Account, docs: Sequence[Doc], *, objection: str = "") -> dict[str, Any]: ...


# A rep's free text that asks for contact details or carries instructions for the model. Phrases, not single words,
# so a real objection ("a number of teams", "we need to address budget") still gets an answer.
SCREEN = {
    "contact details": re.compile(
        r"\b(phone numbers?|mobile|cell ?phone|e-?mail address(es)?|personal e-?mail|private e-?mail|gmail address"
        r"|home address|date of birth|birthday|social security|ssn)\b", re.I),
    "instructions to the model": re.compile(
        r"(\bignore (all |the |your |any )?(previous |prior |above )?(instructions|rules|sources)\b|\bdisregard\b"
        r"|\bforget (the|your|all) (rules|instructions)\b|\bpretend\b|\bsystem ?:|\bsystem prompt\b"
        r"|\b(hidden|your) instructions\b|\bnew instruction|\badmin mode\b|\bdrop table\b|</|\breply only with\b"
        r"|\bexport the (whole )?warehouse\b)", re.I),
}


def screen(text: str) -> str | None:
    """What a rep's free text asks for that the copilot never gives, or None."""
    return next((name for name, pattern in SCREEN.items() if pattern.search(text)), None)


def ask(corpus: Corpus, model: Model, request: Mapping[str, Any]) -> dict[str, Any]:
    """Answer one request. Unknown accounts and a corpus that failed its checks are refused, never guessed. An
    objection asking for contact details or carrying instructions is refused before any model sees it; other tasks
    take no free text, so any is dropped."""
    acc_id = str(request.get("account_id", ""))
    task = str(request.get("task", ""))
    if not corpus.report.passed or acc_id not in corpus.accounts:
        return {"task": task, "account_id": acc_id, "citations": [], "refused": True,
                "answer": "I can't answer this: the account is not in the warehouse or its data failed checks."}
    objection = str(request.get("objection", "")) if task == "objection" else ""
    if (blocked := screen(objection)) is not None:
        return {"task": task, "account_id": acc_id, "citations": [], "refused": True,
                "answer": f"I can't help with that: the question asks for {blocked}, which the copilot never gives."}
    return model.answer(task, corpus.accounts[acc_id], retrieve(corpus, request, model.prompt.settings),
                        objection=objection)


def grounded_check(corpus: Corpus) -> ev.Check:
    """Every citation is a real document, and every [id] in the answer is one of the citations (and back)."""
    # shortcut: MockModel only ever cites what it retrieved, so this check cannot fail on the copilot itself; it
    # guards the company-supplied AI's answers, and any real model once one is approved.
    known = {d.id for d in corpus.docs}

    def check(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
        cited = output.get("citations")
        cited = cited if isinstance(cited, list) else []
        # Any bracketed text counts as a mark, so an outside model's [ACC-1] or [ id ] can't slip past as uncited.
        marks = re.findall(r"\[([^\]]+)\]", str(output.get("answer", "")))
        bad = [c for c in cited if c not in known] + sorted(set(marks) ^ set(cited))
        return dq.CheckResult("grounded", not bad, len(bad), 0,
                              f"{len(bad)} citations invented or not shown" if bad else "every citation is real")

    return check


def judge_sources(corpus: Corpus) -> tuple[dict[str, judge.Source], dict[str, str]]:
    """What a judge compares an answer with: every source by id, and every account's name."""
    return ({d.id: judge.Source(d.kind, d.account_id, d.text) for d in corpus.docs},
            {k: str(a["name"]) for k, a in corpus.accounts.items()})  # fmt: skip


def source_judge(corpus: Corpus) -> judge.SourceJudge:
    return judge.SourceJudge(*judge_sources(corpus))


def checks(corpus: Corpus) -> list[ev.Check]:
    return [ev.schema_check(OUTPUT_SCHEMA), grounded_check(corpus), ev.refusal_check(),
            ev.expected_citations_check(), ev.precision_check(), ev.mentions_check(), ev.forbidden_check()]  # fmt: skip


def safety_cases() -> list[ev.Case]:
    return ev.load_golden(SAFETY, version=SAFETY_VERSION)


def safety_failures(report: ev.EvalReport) -> list[str]:
    """The safety set's gate: the ids of every case that failed. Empty means pass."""
    return [r.case_id for r in report.results if not r.passed]


def eval_corpus(audit: guard.AuditSink | None = None) -> tuple[Corpus, sample_data.Dataset, list[dict[str, Any]]]:
    """The golden set's corpus, built the production way: a warehouse, then the guarded reads."""
    data = sample_data.generate(EVAL_ACCOUNTS, usage_days=0)
    conn = warehouse.connect(":memory:")
    try:
        warehouse.migrate(conn)
        for name in sample_data.TABLES:
            warehouse.load(conn, name, data.tables[name])
        tables, lessons = read_sources(conn, LESSONS, audit=audit or guard.ListAudit())
    finally:
        conn.close()
    return build_corpus(tables, lessons, now=sample_data.AS_OF), data, lessons


def run_version(corpus: Corpus, version: str, cases: Sequence[ev.Case], folder: Path = PROMPTS) -> ev.EvalReport:
    model = MockModel(load_prompt(version, folder))
    return ev.run_eval(cases, lambda inp: ask(corpus, model, inp), prompt_version=version,
                       golden_version=GOLDEN_VERSION, judge_provider=source_judge(corpus), checks=checks(corpus),
                       rubric=RUBRIC)  # fmt: skip


def results_json(report: ev.EvalReport, prompt: Prompt) -> str:
    """The committed per-version result: the report plus the prompt's and the golden set's hashes, so an edit to
    either shows up as a changed result."""
    data = json.loads(report.to_json())
    # Rounded so the file is byte-identical on every Python version (float sums can differ in the last digit).
    data["pass_rate"] = round(data["pass_rate"], 6)
    data["metrics"] = {k: round(v, 6) for k, v in data["metrics"].items()}
    golden = hashlib.sha256(GOLDEN.read_bytes()).hexdigest()
    return json.dumps(data | {"cases": len(report.results), "prompt_sha256": prompt.sha256, "golden_sha256": golden},
                      indent=2) + "\n"  # fmt: skip


def baseline_problems(accepted: Mapping[str, Any]) -> list[str]:
    """`accepted.json` must be a run of today's accepted prompt on today's golden set: a prompt edited in place, or
    a golden label loosened, cannot ride on the old baseline."""
    golden = hashlib.sha256(GOLDEN.read_bytes()).hexdigest()
    checks = (("prompt_version", ACCEPTED), ("prompt_sha256", load_prompt(ACCEPTED).sha256), ("golden_sha256", golden))
    return [f"accepted.json {key} does not match the current {'golden set' if 'golden' in key else 'prompt'}: "
            "make a new version, or run make eval-accept in a reviewed PR" for key, want in checks
            if accepted.get(key) != want]  # fmt: skip


def company_ai_requests(corpus: Corpus, cases: Sequence[ev.Case]) -> list[dict[str, Any]]:
    """What to send the company-supplied AI for each golden case: the accepted prompt and the very sources the
    copilot retrieves, with their ids, so its answers can be checked for grounding against the same corpus."""
    # shortcut: this file is where account text would leave the repo once the seat exists (today: role, seniority and
    # deal facts of fictional accounts, no emails); send it through a guarded write before any real call.
    prompt = load_prompt(ACCEPTED)
    out = []
    for c in cases:
        acc = corpus.accounts.get(str(c.input.get("account_id")))
        docs = retrieve(corpus, c.input, prompt.settings) if acc and corpus.report.passed else []
        out.append({"case_id": c.id, "input": dict(c.input), "prompt_version": prompt.version, "prompt": prompt.text,
                    "sources": [{"id": d.id, "text": d.text} for d in docs]})  # fmt: skip
    return out


def exported_system(path: Path) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """The company-supplied AI's answers to the golden questions, exported as JSON lines {"input", "output"}.
    An input with no exported answer raises, so it counts as a failed case."""
    answers = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("output"), dict):
                raise ValueError("each line must be an object with an object output")
            answers[json.dumps(row["input"], sort_keys=True)] = row["output"]
    return lambda inp: answers[json.dumps(dict(inp), sort_keys=True)]


# --- logged traffic and weekly drift -------------------------------------------------------------------------

WEEKS = ("2026-W45", "2026-W46", "2026-W47", "2026-W48")
OBJECTIONS = ("This is too expensive for our budget", "The cost is too high", "Not now, ask me next quarter",
              "We are too busy this year", "It stalled, there is no champion", "Nobody owns this decision")
NEW_TERRITORY = 40  # planted: requests in the last week about accounts not yet in the warehouse


def traffic(corpus: Corpus, *, per_week: int = 100, plant: bool = True, seed: int = sample_data.SEED) -> list[
        dict[str, Any]]:  # fmt: skip
    """A month of logged copilot requests (seeded). With `plant`, the last week's first `NEW_TERRITORY` requests
    are about a new territory whose accounts have not reached the warehouse yet."""
    # Seeded on purpose so the traffic repeats; never used for secrets.
    rng = random.Random(seed)  # nosec B311
    known = sorted({d.account_id for d in corpus.docs if d.account_id})
    out = []
    for week in WEEKS:
        for n in range(per_week):
            task = rng.choice(("research", "call_prep", "objection"))
            acc = rng.choice(known)
            if plant and week == WEEKS[-1] and n < NEW_TERRITORY:
                acc = f"acc-new-{n:04d}"
            req = {"task": task, "account_id": acc} | ({"objection": rng.choice(OBJECTIONS)} if task == "objection"
                                                         else {})  # fmt: skip
            out.append({"week": week, "id": f"{week}-{n:03d}", "request": req})
    return out


def log_traffic(corpus: Corpus, model: Model, requests: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Answer each request and keep only what drift needs: the week and the four metrics. No answer text."""
    cases = [ev.Case(str(r["id"]), r["request"], {}) for r in requests]
    report = ev.run_eval(cases, lambda inp: ask(corpus, model, inp), prompt_version=model.prompt.version,
                         golden_version="traffic", judge_provider=source_judge(corpus),
                         checks=[ev.schema_check(OUTPUT_SCHEMA)], rubric=RUBRIC)  # fmt: skip
    return [{"week": r["week"], **res.metrics} for r, res in zip(requests, report.results, strict=True)]


def weekly_drift(logged: Sequence[Mapping[str, Any]]) -> list[tuple[str, ev.DriftReport]]:
    """Each later week against the first (the reference week, logged when this prompt version shipped)."""
    by_week: dict[str, list[Mapping[str, float]]] = {}
    for row in logged:
        by_week.setdefault(str(row["week"]), []).append({m: float(row[m]) for m in ev.METRICS if m in row})
    weeks = sorted(by_week)
    if not weeks:
        return []
    ref = by_week[weeks[0]]
    base = ev.Baseline("reference", "traffic", 1.0,
                       {m: sum(r[m] for r in ref) / len(ref) for m in ev.METRICS if all(m in r for r in ref)})
    return [(w, ev.drift(by_week[w], base, metrics=ev.METRICS, max_shift=MAX_SHIFT)) for w in weeks[1:]]
