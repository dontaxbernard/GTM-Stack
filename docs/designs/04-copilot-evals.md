# Build 4: account copilot with evals and drift

Status: draft 2, revised after EGM review (summary at the end). Governed by Ponytail (below): the smallest
change that solves the problem. Every known limit is named in a code comment of the form
`shortcut: <the limit>, <when to upgrade>`.

Build 4 in [builds/README.md](../../src/gtm_stack/README.md) is `04_copilot_evals`: an account copilot for account
executives (AEs) that answers with citations, an eval harness around it, and weekly drift detection. The
harness is **dual-target**: it also checks the AI-written lesson write-ups from the engine's `/gtm` sessions
against the engine's rules, and it accepts a file of exported answers from the company-supplied AI
([section 10](#10-the-company-supplied-ai)). **No AI model is called anywhere in this build.** The copilot's
"model" is a deterministic stand-in, so every number here measures retrieval and prompt settings, and proves
that the harness catches what it claims to catch. None of it measures how a real model writes.

## Words used here

- **Ponytail**: the house coding rule (DietrichGebert/ponytail at `ebd8654`, full mode: its default level).
- **EGM**: the Elephant-Goldfish Model spec review (google/elephant-goldfish-model at `4693375`): fresh
  reviewers read the spec with no prior context.
- **The brief**: the owner's project brief (in the project files). Rules used here: Python standard library
  plus approved dev tools; "LLM SDK: one provider, real mode only; demo uses `MockJudge`"; "No LLM added to the
  engine"; no vector database or embedding library without approval; no company data.
- **The engine**: the GTM Engine, a separate private repo, read-only here, pinned at `70bbce4` (before engine
  PR 25 merges; the bump is a later PR, which also regenerates this build's results).
- **AE**: account executive, the copilot's user. **CRM**: the customer database (a mock here).
- **`gtm_guard`** ([packages/gtm_guard](../../src/gtm_stack/core/__init__.py)): the shared fail-closed check for
  outside calls. A **declared read** is an operation listed under `reads` in a policy: rule GG5 allows it. Rule
  GG7 holds each operation to its declared URL prefix. Anything undeclared is refused (GG3). Every decision is
  audited.
- **`dq_checks`** ([packages/dq_checks](../../src/gtm_stack/quality/checks.py)): data checks. A **suite** passes
  only if every check passes.
- **Planted**: `sample_data` deliberately plants known bad rows with an answer key (stale signals, contacts of
  missing accounts, duplicate accounts with no history of their own), so checks can be proven against them.
- **Source**: one row of the warehouse or one engine lesson, turned into one short text with an id
  (`opp-00012`, `sig-00004`, `tch-00031`, `con-00003-1`, `les-...`). The **corpus** is all of them.
- **Citation**: a source id in square brackets in the answer, also listed in `citations`.
- **Golden set**: a committed, versioned list of labelled cases. A **label** says what a correct answer must
  do: refuse or not, which sources it must or may cite, which words it must mention.
- **Prompt version**: a file `prompts/<version>.md` with the settings the stand-in follows and the prompt text
  a future real-model path would send. The **accepted** version is the one the copilot uses by default and the
  gate checks (`ACCEPTED` in `copilot.py`).
- **MockModel**: the deterministic stand-in model. **MockJudge**: the existing fixed-score judge.
- **The company-supplied AI**: the AI model the owner's company will supply, on a paid seat that does not
  exist yet. Not named further, not called, not installed.
- **Gate**: fails a run under a floor pass rate, or more than an allowed drop below a baseline.
- **Drift**: compares logged traffic numbers with a baseline; an **alert** is one metric that moved too far.
- **BM25**: a standard word-matching score that ranks texts by the rare words they share with a question.
- **SHA-256**: a fingerprint of a file; any edit changes it. **JSON lines**: one JSON object per line.
- **ISO week**: a week numbered Monday to Sunday, written `2026-W48`. **CI**: the checks GitHub runs on every
  pull request (Python 3.11, 3.12 and 3.13).

## Problem

AEs prepare for calls by reading CRM history by hand: past deals, why they were lost, who was emailed, what
the engine learned about this kind of buyer. A copilot can gather that quickly, but an answer with no source
is a liability: an invented loss reason ends up in a customer call. An AI system can also get worse quietly,
after a prompt edit, a model update, or a new kind of question it was never tested on.

The engine has the same exposure one level up: its `/gtm` sessions write lesson write-ups with an AI
assistant, and nothing checks them against the engine's rules. A lesson with a vague mechanism or no
evidence gets applied to the next campaign as if it were proven.

**Internal customer:** AEs and sales leadership.

## Primary metric

**Eval pass rate on the golden set**, with **drift alerts per week** beside it. Measured by `make eval`:

All numbers come from a deterministic stand-in model (MockModel never reads the prompt text, only its
settings), so v1 to v3 compare retrieval settings, not wording, and the pass rate is retrieval on golden
wording the same author wrote. They prove the harness, not a real model.

- Accepted prompt `copilot-v3`: **94.4% (34 of 36)** on golden v1. Floor 85%, at most 5 points under the
  accepted run (`results/accepted.json`).
- Earlier prompts, gated the same way: `copilot-v2` 88.9% (blocked: 5.6 points down), `copilot-v1` 55.6%
  (blocked: under the floor). Putting either back makes `make eval` fail. The 5-point allowance is less than
  two cases on 36 (one case is 2.8 points), so one regressed case passes the gate and two do not.
- Lesson write-ups: 8 of 14 golden write-ups meet the rules as the brief states them, and the checks match
  their labels on 12 of 12 (labels written by the same author as the checks, so this shows the checks do what
  their author meant, not that they are right). 2 more are known misses: seller-side text built to game the
  word lists, which the checks let through. The engine's one committed
  lesson meets all three.
- Drift, on simulated traffic: 4 weeks, 400 requests, **1 alert**, in the planted week only
  (`2026-W48 refusal_rate moved 31 points`). Clean traffic: 0 alerts.

## Goals

1. Answer three AE tasks (account research, call prep, objection handling) from the warehouse and engine
   lessons only, with a citation for every fact, and refuse rather than guess.
2. Read every source through `gtm_guard` as a declared read, and check the corpus with `dq_checks` first.
3. A versioned golden set of 30-50 labelled cases, deterministic checks plus `MockJudge`, and a CI gate.
4. Prompt versioning: one file per version, a changelog, a committed result per version, and a gate
   baseline that only a deliberate step can move.
5. Weekly drift detection on logged traffic: length, refusal rate, schema-valid rate and judge score
   (the last two cannot move under the stand-in; see section 8), with alerts written to a file.
6. Dual target: check lesson write-ups against the engine's rules ([section 9](#9-the-lesson-write-ups)), and
   gate the company-supplied AI's exported answers on the same golden set ([section 10](#10-the-company-supplied-ai)).

## Non-goals

- Calling any AI model, installing an LLM SDK, or adding any model call to the engine.
- A vector database or an embedding library.
- A chat interface or an API server. The copilot is a function the demo and the tests call.
- Writing anywhere. The copilot only reads.
- A scheduled weekly drift job. There is no real traffic yet; drift runs in `make eval` on simulated logs.

## Design

```text
warehouse (5 tables) --guard: declared read--\
engine lessons -------guard: declared read----+--> 2. corpus + checks --> 3. retrieval --> 4. MockModel --> answer
request --> unknown account or failed corpus? --> refusal (no retrieval, no model)
5. golden set --> 6. six checks + MockJudge --> report --> 7. gate vs results/accepted.json --> CI
10. company-supplied AI's exported answers --> the same six checks and gate
8. simulated traffic log --> each week vs the reference week --> alerts (out/drift_report.json)
9. lesson write-ups --> three rule checks --> report + agreement with the labels
```

### 1. Sources and the guard (`copilot.read_sources`)

The copilot reads five warehouse tables (`accounts`, `contacts`, `signals`, `touches`, `opportunities`) and
the engine's lessons. Each read goes through `gtm_guard.guarded` with a policy of two declared reads and no
writes: `warehouse.read_table`, held by GG7 to `warehouse://local/tables`, and `engine.read_lessons`, held to
`engine://local/lessons`. A write (GG6, no approver), an undeclared operation (GG3) or a URL off its prefix
(GG7) is refused. Lessons are read with the engine's own schema check (`engine_link.read_lessons`, split out
of `read_engine`): one bad lesson file stops every lesson from being read, the read raises, and the copilot
step fails rather than answer without lessons.

### 2. The corpus and its checks (`copilot.build_corpus`)

One short text per row, each starting with the account's name: a won, lost or open deal (a lost deal carries
its loss reason in words), a signal, a touch (with the contact's role), a contact (role and seniority; never an
email hash), and each engine lesson (title, mechanism, how to apply), tagged with its segments.

Left out and counted: signals older than 90 days, contacts whose account is missing, and any other row whose
account is missing. On the demo warehouse these are exactly the planted 100 stale signals and 60 orphan
contacts, and no other rows.

The corpus suite: at least one source, no empty text, unique ids, at most 10% of signals left out as stale,
at most 10% of rows left out as orphans. The last two can fail: a feed gone mostly stale stops every answer.
If the suite fails, every request is refused.

### 3. Retrieval (`copilot.retrieve`)

- **Research**: the account's open, won and lost deals, then its signals, newest first in each group.
- **Call prep**: the account's open deals, touches and contacts; with `use_lessons: true`, the engine lessons
  for its segment first. If the account has none of the three, nothing is retrieved.
- **Objection**: lost deals ranked by BM25 against the objection text (pure Python; 15 stop words such as
  "the" and "is"; ties by id). Only deals sharing a word with the objection count. With
  `objection_scope: segment`, only the account's own segment. With `close_matches_only: true`, only deals
  scoring at least 75% of the best match. Then the segment's lessons.

The loss-reason wording (`copilot.REASONS`) was written alongside the golden phrasings, so it shares their
words: a named shortcut. The hard cases (section 5) show what word matching misses.

### 4. Prompt versions and the stand-in model (`copilot.load_prompt`, `copilot.MockModel`)

A prompt file is `key: value` settings, a `---` line, then the prompt text. Loading refuses a file whose
`version` does not match its file name, or that lacks `max_citations` or the `---` line.

`MockModel.answer` refuses when nothing was retrieved. Otherwise it cites the first `max_citations` sources and
writes each one's text followed by its `[id]`. It invents nothing, so a failed case comes from retrieval, the
prompt's settings or the label. `ask` refuses an unknown account or a failed corpus before any retrieval.
Output: `{"task": str, "account_id": str, "answer": str, "citations": list, "refused": bool}`, nothing else.

| Version | max_citations | objection_scope | use_lessons | close_matches_only | Golden v1 |
| --- | --- | --- | --- | --- | --- |
| copilot-v1 | 1 | all | false | no | 55.6% (20 of 36) |
| copilot-v2 | 3 | segment | true | no | 88.9% (32 of 36) |
| copilot-v3 (accepted) | 3 | segment | true | true | 94.4% (34 of 36) |

### 5. The golden set (`fixtures/eval/copilot-golden-v1.json`)

36 cases on a fixed slice of the sample data: `copilot.eval_corpus()` generates 200 accounts (default seed,
no usage rows), loads them into an in-memory SQLite warehouse, and reads them back through `read_sources`,
with lessons from the repo's `fixtures/engine/lessons`. So the eval takes the production read path, on a
smaller warehouse than `make copilot` uses.

Labels come from the tables by fixed rules in
[scripts/make_copilot_golden.py](../../scripts/make_copilot_golden.py), never from the copilot's retrieval, so
a retrieval bug is unlikely to label itself correct (the rules can still share a blind spot, which is why the
hard cases are picked by hand). A test checks the script still writes the committed file.

- 12 research: 10 accounts (cite one of its deals or fresh signals; mention its name), 1 planted duplicate
  with no history of its own and 1 unknown account (both: refuse).
- 10 call prep: 4 in fintech (also cite the fintech engine lesson, `cite_all`) and 6 elsewhere (cite one of
  its open deals, touches or contacts; mention its name).
- 14 objection: 6 phrasings, each asked for 2 accounts (cite a deal lost for that reason in the account's
  segment, `cite_any`; the segment's lessons are also allowed, `allow`; mention the reason; refuse when the
  segment has no such loss, 3 cases), and 2 hard ones for accounts that do have such a loss, worded with no
  word in common with any lost-deal source ("Feels pricey to me", "Leadership has other priorities"). They are labelled
  answerable because a rep expects an answer; word matching misses both. They are the two known misses.

### 6. Checks and the judge

Six deterministic checks per case (all must pass), then `MockJudge` (default 0.9, pass at 0.7):

1. `schema_check`: exactly the five fields, with the types in section 4.
2. `grounded_check(corpus)`: every citation is a real source, and the `[id]` marks equal the citations.
3. `refusal_check()`: refused exactly when the label says `refuse`.
4. `expected_citations_check()`: cites one of `cite_any` and all of `cite_all`.
5. `precision_check()`: cites nothing outside `cite_any`, `cite_all` and `allow`, so citing everything fails
   (a `copilot-v2` with `max_citations: 1000` falls under the floor).
6. `mentions_check()`: every `mention` phrase appears in the answer, ignoring case.

**Replaced (December 23, 2026).** The fixed-score `MockJudge` described in this design is no longer the copilot's judge.
`SourceJudge` compares facts in code on every eval, and `ModelJudge` is an AI judge used by `evaluate` once it passes a
blind test on known-wrong answers: see [judge.py](../../src/gtm_stack/copilot/judge.py).

### 7. Results per version and the CI gate

`results/<version>.json` holds each version's report (pass rate, metrics, failed cases), the case count and
the SHA-256 of the prompt file and of the golden file. Pass rate and metrics are rounded to 6 places, so the
file is byte-identical on Python 3.11 to 3.13. `length` is the length of the whole output as sorted JSON; call
prep embeds lesson text read by the engine's parser, so results are produced with the pinned engine installed.

`make eval` reruns every version (in numeric order) and fails if any committed result differs from a fresh
run. It then gates the accepted version against **`results/accepted.json`**, the run recorded when that
version was accepted, and fails if `accepted.json` names another version, records another prompt hash or
another golden hash (so a prompt or label edited in place can't ride on the old baseline), or is missing or
unreadable (fail closed). Other versions are gated the same
way and printed ("blocked by the gate (...)" or "would pass the gate"), which does not fail the run; a test
asserts v1 and v2 are blocked.

`make eval-results` rewrites the per-version results after a reviewed change, never `accepted.json`. So a
change that makes the accepted version worse shows as a smaller fresh result that the gate compares with the
unchanged accepted run: more than 5 points down fails. `make eval-accept` rewrites `accepted.json` too, and is
run only in a reviewed PR that accepts a new version. A PR can still rewrite `accepted.json` itself; what
stops that is the diff and the one person who merges (no CODEOWNERS file yet; adding one is a follow-up to ask
about), and CI prints a warning on any PR that changes it. CI runs `make eval` as its own named step after the tests
(the demo step runs it again; it takes about a second).

### 8. Weekly drift (`copilot.traffic`, `copilot.log_traffic`, `copilot.weekly_drift`)

Simulated traffic: 100 requests a week for 4 ISO weeks (2026-W45 to W48), seeded, a random task for a random
account that has sources. The log keeps only the week and the four metrics, never answer text. The planted
problem: in the last week, the first 40 requests are about a new territory whose accounts have not reached
the warehouse (`acc-new-0000` ...), so the copilot refuses them, as designed.

Each later week is compared with the first, the reference week (in real use, the week the version shipped).
Rates and scores (refusal rate, schema-valid rate, judge score) are measured in points and length in percent,
because a relative change makes a small rate's move look large (10% to 15% refusals reads as "50%"). Allowed
shift: 20 points or 20%. Weeks 46 and 47 pass; week 48 alerts on refusal rate (31 points; length moved 11.2%).
Clean traffic passes every week. `test_the_planted_week_alerts_and_clean_weeks_do_not_on_other_seeds` repeats
this on 4 more seeds, with the accepted version `copilot-v3`. Schema-valid rate and judge score never move under the stand-in, so drift today watches
refusals and length.

### 9. The lesson write-ups

[lessons.py](../../src/gtm_stack/copilot/lessons.py) has three checks, as the brief states the engine's
rules. A lesson's **mechanism** is its one-sentence "why it worked"; its **evidence** is a list of rows, one
per engine test (a **decision**, id `dec-...`) with how many messages each variant (**arm**) delivered.

- `mechanism_length`: at least 80 characters.
- `buyer_side_cause`: names a buyer (`{{persona}}`, the placeholder lessons use for the buyer's role, or a word
  such as "buyer", "prospect", "they", "their", or a sample role) and a cause word ("when", "because", "since",
  "after", "while", "once", "if"). A word list, not understanding: a named shortcut.
- `cites_evidence`: at least one evidence row, each with a `dec-` decision id and a positive delivered count.

The golden set ([fixtures/eval/lessons-golden-v1.json](../../fixtures/eval/lessons-golden-v1.json)) holds 14
fictional write-ups in the engine's lesson shape: 6 good, 6 that break one or more rules, each labelled with
exactly the rules it breaks, and 2 tagged `known-miss`: seller-side text that games the word lists ("they ...
when", "buyers ... because"), labelled as failing `buyer_side_cause`, which the checks let through. `agreement`
passes only if the checks break exactly the labelled rules on the 12; the known misses are reported beside it,
not counted.

Real write-ups come in with `make eval EVAL_ARGS="--lessons-dir <engine lessons folder>"`: every lesson there
is read with the engine's schema check and must meet all three rules, or the run fails and names the rule.
Without it, the run checks the repo's engine fixture lessons (1 at `70bbce4`). The rules come from the brief,
not the engine's source (private, not readable here): a named shortcut, to confirm at the next pin bump.

### 10. The company-supplied AI

`make eval` writes `out/company_ai_requests.jsonl`: for each golden case, its input, the accepted prompt text
and the exact sources the copilot retrieves (id and text). Once the seat exists, those requests go to the
company-supplied AI, and its answers come back as JSON lines `{"input": <the case input>, "output": <an answer
in the five-field shape, citing those ids>}`, passed with `make eval EVAL_ARGS="--company-ai-outputs <file>"`.
They run through the same six checks and the same gate against `accepted.json`, and a failed gate fails the
run. A case with no exported answer is a failed case. A missing or unreadable file fails the run with
"answers file refused". Without the file, the run prints "not yet configured" and counts nothing as a pass.

## Alternatives considered

- **Embeddings and a vector database** vs **BM25 in Python** (chosen): embeddings would find the two hard
  objections, but need a new library and a model to make them, neither approved. Filters plus BM25 cover
  questions keyed on an account; the two misses show the cost.
- **A real model call** vs **a deterministic stand-in** (chosen): a real model needs an approved provider and
  keys, and changes run to run. The stand-in makes every number repeatable, so the harness can be proven. The
  cost: the numbers measure retrieval and settings, not writing.
- **No judge until one is approved** vs **a fixed-score `MockJudge`** (chosen): keeping the judge in every run
  keeps the seam a real judge plugs into, at the cost of one metric that cannot move.
- **Hand-written labels** vs **labels from rules over the tables** (chosen): rules are reproducible and
  reviewable; hand-picked hard cases cover what the rules share with the copilot.
- **Gate against the version's own result** (draft 1) vs **a frozen accepted run** (chosen): the first can
  never fail on a drop, since the stale check forces the two to be equal.
- **A live adapter for the company-supplied AI** vs **an exported answers file** (chosen): no seat, no SDK and
  no approval yet; a file keeps the harness ready without calling anything.
- **Drift baseline from the golden set** vs **a reference week** (chosen): the golden set is curated (planned
  refusals), so its numbers differ from traffic before anything drifts.
- **A hosted eval tool, or a CRM's built-in AI assistant**: either sends account data outside the repo and adds
  a service for about 500 lines of Python here; neither is approved.

## Risks and mitigations

- *An invented citation reaches an AE.* `grounded_check` and `precision_check` on every golden case; `ask`
  cites only retrieved ids.
- *A prompt or golden edit ships without new results.* Both hashes are in each result and in `accepted.json`;
  a mismatch with today's files fails CI, and a missing or malformed `accepted.json` fails closed.
- *A regression lowers its own bar.* `accepted.json` moves only with `make eval-accept` in a reviewed PR.
- *The golden set flatters the copilot.* Shared wording with `REASONS` is a named shortcut; hard cases stay in
  as known misses; any change is a new golden version.
- *MockJudge hides judge regressions; the lesson rules or word lists differ from the engine's.* Named
  shortcuts.
- *One bad lesson file stops all lessons.* Intended (fail closed); the copilot step fails visibly.
- *The company-AI file is outside input.* Unreadable file: refused, run fails. Missing case: failed case.
- *Scale.* BM25 recomputes word counts per request in pure Python: fine for the demo's 11,906 sources and
  about a second for `make eval`; an index is needed for a real CRM. The golden set covers 200 accounts, and
  drift is tested on 400 simulated requests; real traffic will need its own thresholds.
- *Results differ between local and CI.* Results are produced with the pinned engine; CI is the arbiter.
- *Sensitive data in logs.* The traffic log keeps the week and four numbers only; no email hash in any text.

## Implementation Plan

### Phases

Each phase ends with `make lint` and the tests it touches passing.

1. `eval_harness`: `Summary` and `Baseline`, `refusal_check`, `expected_citations_check`, `precision_check`,
   `mentions_check`, drift in points for rates (`POINTS`), gate reasons in points. Tests in
   `tests/test_eval_harness.py` (existing drift and gate tests keep passing).
2. `engine_link.read_lessons`; `read_engine` uses the same loader. Test in `tests/test_warehouse.py`.
3. `copilot.py`, prompts v1-v3, changelog, results and `accepted.json`; `lessons.py`; both golden sets and the
   golden script. Tests in `tests/test_copilot.py` and `tests/test_lessons.py`.
4. Demo: `step_eval` replaces the skeleton's stub eval (`stub_brief` and `fixtures/eval/golden-v1.json`
   deleted); new `step_copilot`; flags `--company-ai-outputs`, `--lessons-dir`, `--write-results`, `--accept`.
   Makefile targets `eval` (with `EVAL_ARGS`), `eval-results`, `eval-accept`, `copilot`; the PYTHONPATH in the
   Makefile and `pyproject.toml` (pytest and mypy) gains `builds/04_copilot_evals`. In `tests/test_demo.py`: the
   full-demo test asserts the new eval and copilot lines, `test_stub_brief_refuses_without_sources` is deleted,
   and `test_audit_runs_without_the_engine` adds the new build folder to its path.
5. CI step "Eval regression gate" (`make eval PY=python`) after the tests; README, builds README and the build
   README. Full `make test` and `make demo`.

### Files

- Changed: `packages/eval_harness/__init__.py`, `packages/warehouse/engine_link.py`, `scripts/demo.py`,
  `Makefile`, `pyproject.toml`, `.github/workflows/ci.yml`, `README.md`, `builds/README.md`,
  `tests/test_eval_harness.py`, `tests/test_demo.py`, `tests/test_warehouse.py`.
- New: `builds/04_copilot_evals/{copilot.py, lessons.py, README.md}`, `prompts/{copilot-v1,v2,v3}.md`,
  `prompts/CHANGELOG.md`, `results/{copilot-v1,v2,v3}.json`, `results/accepted.json`,
  `fixtures/eval/{copilot-golden-v1.json, lessons-golden-v1.json}`, `scripts/make_copilot_golden.py`,
  `tests/test_copilot.py`, `tests/test_lessons.py`.
- Deleted: `fixtures/eval/golden-v1.json`.

### Demo step

`make eval` prints the golden size and whether every committed result is current, each version's pass rate
and gate verdict, the accepted gate, the known misses, the lesson lines, the company-supplied AI line, and the
drift alerts. It exits 1 unless results are current, the accepted gate passes, the company AI's gate passes
(when given), the lesson checks match their labels, every checked lesson meets the rules, and drift alerts
exactly the planted week with none on clean traffic. The two known misses are part of the accepted result and
do not fail the run. `make copilot` builds the warehouse first if needed, answers one research, one call prep
and one objection request, and writes `out/copilot_answers.json`.

### Tests

Named in `tests/test_copilot.py`, `test_lessons.py`, `test_demo.py`, `test_eval_harness.py`: the corpus leaves
out exactly the plants; orphan rows are left out and a mostly stale feed fails the corpus; unknown accounts,
failed corpus and nothing-retrieved refuse; prompt settings change citations; grounded and precision checks
catch invented, unshown and extra citations; bad prompt files are refused; every version has a changelog entry
and a matching result; an edited prompt no longer matches; v3 passes and v1, v2 are blocked; a regression
cannot re-baseline itself and `--accept` can; the golden script reproduces the file; the company AI's answers
gate both ways and a bad file is refused; its request file carries the retrieved sources; guarded reads only;
drift (on `copilot-v3`) alerts only W48 (31 points) on the default seed and 4 more, and fails closed on missing metrics; each lesson rule fails on
its own, seller-side text fails, and agreement fails on a wrong label; a lessons folder is checked by name.

## EGM review summary

Draft 1 was reviewed by eight fresh reviewers (zoom out, inventive catalyst, comprehension, design critic,
structural, style, implementation readiness, codebase details); reports are in
[reviews/04-copilot-evals](reviews/04-copilot-evals/). Blockers fixed in draft 2:

- The drop gate compared the accepted version with its own result and could never fire (found by three
  reviewers): the baseline is now `results/accepted.json`, moved only by `make eval-accept`.
- The company-supplied AI's failed gate did not fail the run: it does now, and a bad file is refused.
- A hard golden case had nothing to cite, so only a guess could pass it: hard cases now use accounts whose
  segment has such a loss.
- The spec no longer matched the evolving prototype: rewritten from the current `make eval` output.

Majors fixed: a precision check (citing everything passed at 86%), which found `copilot-v2`'s real miss and led
to `copilot-v3`; corpus checks that could not fail are replaced by left-out shares, and orphan rows no longer
crash; the eval takes the warehouse and guard path; golden hash in each result; numeric version order; "every
other version is blocked" no longer fails a run with a good successor; the company AI gets a request file with
the sources it must cite; `--lessons-dir` brings real write-ups in; "them" and "as" dropped from the word lists;
terms defined; claims calibrated (no model runs, self-labelled agreement, simulated traffic, the pin).

Declined: removing pronouns from the buyer word list (it would fail real mechanisms like "they reply");
rewording the golden phrasings away from `REASONS` (named as a shortcut instead, with the hard cases kept);
removing cases that pass under every version (the set tests correctness, not only version differences).
