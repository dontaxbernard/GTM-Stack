# Account copilot with evals and drift

A demo on generated data (no real companies, no keys, **no AI model called**). An account copilot for account
executives (AEs) answers three kinds of request from the warehouse and the engine's lessons, citing a source
for every fact or refusing. Around it sits the part that matters: an eval harness that blocks a worse prompt
in CI, checks the engine's AI-written lesson write-ups against the engine's own rules, and flags drift week by
week. The "model" is a deterministic stand-in, so the numbers below measure retrieval and prompt settings and
prove the harness works; they say nothing yet about how a real model writes.

**Primary metric: eval pass rate on the golden set, and drift alerts per week** (`make eval` prints both).

All copilot numbers are from the stand-in model. It never reads the prompt text, only its settings, so v1 to v3
compare retrieval settings, and the pass rate is retrieval on golden wording written by the same author.
The judge compares every amount, date, outcome, reason, stage, signal and job title with the cited source; it can
fail an answer, never pass one the checks failed.

| | Result |
| --- | --- |
| Accepted prompt `copilot-v3` on 36 golden cases (stand-in model) | **94.4% (34 of 36)**; floor 85%, at most 5 points under the accepted run (one case is 2.8 points, so one regressed case passes and two do not) |
| Earlier prompt settings, gated against the accepted run | `copilot-v2` 88.9% (32 of 36), blocked (5.6 points down); `copilot-v1` 55.6% (20 of 36), blocked |
| Lesson write-ups vs the engine's rules (as the brief states them) | 8 of 14 golden write-ups pass; the checks match their labels on 12 of 12 (labels written by the same author); 2 seller-side write-ups built to game the word lists get through (known misses) |
| The judge on 37 answers with a known verdict | Caught **24 of 27** known-wrong answers and passed 10 of 10 known-right. The 3 misses are facts invented in plain words, which only an AI judge can catch (answers and judge written by the same author) |
| Drift on 4 weeks of simulated traffic (400 requests) | 1 alert, in the planted week only: `2026-W48 refusal_rate moved 31 points`; clean traffic: 0. The judge score is 1.0 under the stand-in, which copies its sources; a test changes the amounts in one week and the judge score is the only metric that alerts |
| The company-supplied AI | not yet configured (no seat yet); nothing counted as a pass |

## The problem

AEs prepare for calls by reading CRM history by hand: past deals, why they were lost, who was emailed, what
the engine learned about this kind of buyer. A copilot can do it in seconds, but an answer with no source is a
liability: an invented loss reason ends up in a customer call. And an AI system can quietly get worse after a
prompt edit or a model update, with nobody noticing. The engine has the same exposure: its `/gtm` sessions
write lesson write-ups with an AI assistant, and nothing checked them against the engine's rules for a lesson.

**Internal customer:** AEs and sales leadership.

## How it works

```text
warehouse (5 tables) --core: declared reads--> corpus, one source per row --quality.checks--> retrieval
engine lessons ------core: declared read----/   (stale signals and orphan rows left out, counted)
request {task, account_id, objection?} --> unknown account or failed corpus? --> refuse
                                       --> retrieve --> MockModel (follows the prompt version's settings)
                                       --> {"task", "account_id", "answer", "citations", "refused"}

golden set (36) --> 7 checks + source judge --> pass rate --> gate vs results/accepted.json --> CI red or green
exported answers of the company-supplied AI --> the same checks, judge and gate
lesson write-ups --> 3 engine-rule checks --> pass rate + agreement with the labels
simulated traffic log (week + 4 numbers) --> each week vs the reference week --> alerts (out/drift_report.json)
```

- **Three tasks.** Research: the account's deals, then its fresh signals. Call prep: its open deals, touches
  and contacts, led by the engine lesson for its segment. Objection: deals lost for the reason the buyer gave,
  in the same segment, ranked by BM25 (a standard word-matching score), with the segment's lesson.
- **Prompt versions** ([prompts/](prompts/)): one file per version with its settings and the text real mode
  would send, a [changelog](prompts/CHANGELOG.md), and a committed result per version in
  [results/](results/) that records the prompt's and the golden set's SHA-256 hashes. An edit to either
  without new results fails `make eval`, and so does an `accepted.json` whose hashes don't match today's files.
- **The gate's baseline** is [results/accepted.json](results/accepted.json), the run recorded when the
  current version was accepted. `make eval-results` never rewrites it, so a regression can't lower its own bar;
  only `make eval-accept` does, in a reviewed PR that accepts a new version. A missing or unreadable
  `accepted.json` fails the run. A PR can still edit `accepted.json` by hand: the diff and the person who
  merges are the control (CI warns on any PR that changes it; no CODEOWNERS file yet).
- **Seven checks per case:** exact output shape; every citation is a real source and every `[id]` in the answer is
  cited; refused exactly when the label says so; cites what the label expects; cites nothing the label does not
  allow (so citing everything fails); mentions the expected words; says nothing the label forbids. Then the source judge.
- **Two judges** ([judge.py](judge.py)). The source judge is code: it needs no key and runs on every eval. The AI judge
  runs in `evaluate`, when a business tests its own model, and reads plain words too. Its word is not taken on trust:
  the 37 [known answers](../../../fixtures/eval/copilot-judge-v1.json) are mixed in unmarked with the real ones, and
  its verdicts count only if it gets all 37 right.
- **Golden labels** come from the tables by fixed rules in
  [scripts/make_copilot_golden.py](../../../scripts/make_copilot_golden.py), not from the copilot's retrieval,
  plus two hand-picked hard objections ("Feels pricey to me", "Leadership has other priorities") that word
  matching misses. They are the two known misses.
- **Drift** compares each week of the log with the first week: rates in points, length in percent, 20 allowed.
  The planted week has 40 of 100 requests about a new territory not yet in the warehouse, so refusals jump.

Full design and its review: [docs/designs/04-copilot-evals.md](../../../docs/designs/04-copilot-evals.md).

## Run it

| Command | What it does |
| --- | --- |
| `make eval` | The CI gate: every prompt version, the accepted run, lesson rules, drift |
| `make copilot` | Three AE requests over the demo warehouse, answers in `out/copilot_answers.json` |
| `make eval-results` | After a reviewed prompt or golden change: rewrites the per-version results |
| `make eval-accept` | Only when accepting a new version: also rewrites `results/accepted.json` |
| `make eval EVAL_ARGS="--lessons-dir <engine lessons folder>"` | Checks real /gtm lesson write-ups |
| `make eval EVAL_ARGS="--company-ai-outputs <answers.jsonl>"` | Gates the company-supplied AI's answers |

**The business's own model.** `make integrations ARGS="... evaluate PROVIDER"` runs this golden set and gate
live against the business's own Claude, OpenAI, Gemini, Azure OpenAI or self-hosted model, and the model can be
turned on only after it passes: see [docs/llm.md](../../../docs/llm.md).

**Exported answers.** `make eval` writes `out/company_ai_requests.jsonl`: for each golden case, the
accepted prompt and the exact sources the copilot retrieved, with their ids. Once the seat exists, those go to
the company-supplied AI, and its answers come back as JSON lines `{"input": <case input>, "output": <answer
in the five-field shape>}`. A missing answer is a failed case; an unreadable file fails the run.

## Why this and not X

| Step | Choice | Why |
| --- | --- | --- |
| Retrieval | Code: filters plus BM25 in plain Python | Embeddings would catch the two hard objections, but need a new library and a model to make them, neither approved. |
| Writing the answer | A deterministic stand-in model | A real model needs an approved provider and keys, and its output changes run to run; the stand-in makes the harness provable. |
| Judging | Checks and a judge in code; an AI judge only in `evaluate`, and only once it passes the known answers | Code is free, exact and explainable. An AI judge reads plain words but can be wrong or say what it thinks is wanted, so it can only take passes away. |
| Golden labels | Rules over the tables, plus hand-picked hard cases | Reproducible and reviewable; the hard cases catch what the rules share with the copilot. |
| Gate baseline | A frozen accepted run | Comparing a run with its own fresh result can never fail; a frozen run makes "at most 5 points down" real. |
| Drift baseline | A reference week of traffic | The golden set is curated (planned refusals), so its numbers differ from real traffic before anything drifts. |
| Native or no-code tools | Not used | A hosted eval or CRM AI tool would send account data outside the repo and add a service for a few hundred lines. |

## What this proves, and what it doesn't

- Proves: the gate blocks a worse prompt; a regression can't re-baseline itself; invented or extra citations fail;
  drift flags the planted week and nothing else; the lesson checks reach their labels.
- Doesn't prove: how a real model writes or reasons. Judge score and schema-valid rate never move under the
  stand-in, so on the demo's traffic drift watches refusals and length. 37 known answers show that a judge is careless,
  not that it is honest: one that goes wrong once in a thousand answers would pass. The lesson rules are the brief's wording, not
  read from the engine (named in code as a shortcut). The lesson labels and checks share one author, and the
  buyer-side check is a word list. Objection wording in the golden set shares vocabulary with the corpus.
- Engine pin: built on `70bbce4`, now `ebd4373`. The committed results depend on the
  engine's lesson parser; CI's eval gate re-checks them against the new pin.

## What I learned

- The first gate compared the accepted version with its own fresh result, which can never fail. Fresh
  reviewers found it; the fix is a baseline that only a deliberate, reviewed step can move.
- A precision check (nothing cited beyond what the label allows) found a real miss in the version that looked
  best: `copilot-v2` cited a deal lost for another reason. `copilot-v3` fixed it, and the changelog says why.
- On a small rate, relative change exaggerates: 10% to 15% refusals reads as "50%". Rates drift in points.

## How this connects to the GTM Engine

The copilot reads the engine's lessons read-only, through the engine's own schema check
(`engine_link.read_lessons`), and cites them in call prep. The lesson eval is the start of "I eval my own AI":
the engine makes no AI calls, but its `/gtm` sessions write lessons with an AI assistant, and this harness
checks those write-ups against the engine's rules. So far it is proven on synthetic write-ups; 1 real lesson
(the engine's committed fixture) has been checked. No AI model was added to the engine.
