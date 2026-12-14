# Build 2: signal-based outbound

Status: revised after EGM review (see the review summary at the end). Governed by Ponytail
(DietrichGebert/ponytail at `ebd8654`, full mode): build the smallest change that fully solves the problem.
Every known limit is named in a code comment of the form `shortcut: <the limit>, <when to upgrade>`.

Build 2 in [builds/README.md](../../src/gtm_stack/README.md) is `02_signal_outbound`. It has six pieces: signals
(sections 1-3), enrichment (4), scoring (5), contact and routing (6-7), sequences (8-9) and CRM sync (10).
This spec covers all six in their smallest form.

## Words used here

- **Signal**: a row in the `signals` table: one sign of buying intent for one account. Columns: `signal_id`,
  `account_id`, `kind` (`funding`, `hiring`, `usage` or `onchain`), `strength` (0 to 1), `seen_at`
  (ISO-8601 text), `source`.
- **Qualified**: an account that scores 60 or more (section 5) and has a contact we may email (section 6).
- **Lead**: a qualified account with an owner and a ready sequence. `qualified` always equals the number of
  leads.
- **Rep** or **owner**: the same thing, an `owner_id` value on an account.
- **Sequence**: three short emails sent on days 0, 3 and 7.
- **`gtm_guard`** ([packages/gtm_guard](../../src/gtm_stack/core/__init__.py)): the shared fail-closed check
  for every outside call. A call declared as a read is allowed (rule GG5). A call declared as a write is held
  until a person says yes (rule GG6), and with no person to ask it is refused. Anything undeclared is
  refused. Every decision is written to an audit log that holds the system, operation, method, URL path and
  decision, never query strings or payloads.
- **The engine**: the GTM Engine, the separate repo this stack is built around. It runs sealed A/B tests on
  outreach. Its running campaign shows up here as rows in `touches`.
- **The brief**: the owner's project brief for this repo. It locks the tools: n8n as an exported file only,
  a Clay-shaped mock only, a mock CRM, and no model SDK.

## Problem

Reps should start the day with qualified work: a short list of accounts showing fresh intent, each with an
owner and a ready first sequence. Today the warehouse has one signal per account, and nothing turns signals
into work.

The sample data ([packages/sample_data](../../src/gtm_stack/data/sample_data.py)) plants two problems this
flow must handle. Their answers are in `answer_key`:

- `stale_signals`: 100 of 2,000 signals are older than `STALE_AFTER` (90 days). Acting on them means
  writing about news that is months old.
- `missing_owner`: 60 of 2,000 accounts have no `owner_id`. A qualified account with no owner is work
  nobody picks up.

## Primary metric

**Leads: qualified accounts routed to a rep with a ready sequence, from fresh signals.** Before this build
there are none. After, on the 2,000-account sample: 223 (the demo prints it and the tests pin it). Pipeline in dollars is not estimated, because the sample has
no deal-size model for new accounts.

## Goals

1. Every stale signal is dropped. The dropped set equals `answer_key["stale_signals"]` exactly.
2. No customer, no account with an open deal and no contact emailed by the engine in the last 30 days gets
   a sequence.
3. Every lead has an owner: its CRM owner, or the next rep in a round robin when it has none. If there are
   no reps at all, the lead is marked `unassigned` and the demo fails.
4. Every sequence passes the four copy checks (section 9), run through `eval_harness`.
5. CRM writes go through `gtm_guard`. With no person's yes, nothing is written: every write is refused and
   audited. The run writes a plan for a person to read, with `applied: false`, like Build 1's merge plan.
6. On clean data (`generate(plants=False)`): no stale signals, no round-robin leads, every check passes.
7. The schedule is an exported n8n workflow file, never installed or run. The README says which steps are
   n8n and which are Python, and why.
8. `make test` stays at 100% line and branch coverage with negative tests, ruff and mypy strict.

## Non-goals

- Approving CRM writes in the demo. One test shows an approved write lands; the demo never approves on a
  person's behalf.
- Idempotent CRM writes, retry, a dead-letter queue and monitoring. `gtm_guard` already has
  `idempotency_key`, `with_retry` and `DeadLetterQueue`; Build 3 wires them in. Named as shortcuts.
- A real enrichment vendor, a real CRM, sending email, or any network call. No API keys.
- A model writing copy. Sequences come from fixed templates. The copy checks look only at the output, so
  Build 4 can reuse them for model-written copy.
- Sending sequences into the engine as variants to test. That is later work.
- Ingesting a live signal feed. The warehouse `signals` table (written by the sample data) stands in for the
  feed; a real feed client lands with Build 3's typed clients.
- TAM mapping beyond the one made-up ideal customer profile range in section 5.
- New tools or dependencies. sqlfluff and pandera stay out.

## Design

One module, `builds/02_signal_outbound/outbound.py`, using the standard library and the shared packages. It
is imported as `outbound`, the same way Build 1's `dedupe` is. One new demo step, `outbound`.

Each signal passes these stages in order. A signal that stops at a stage is counted under that stage's
name, so the counts always add up to the number of signals.

```text
signals -> valid? -> fresh? -> strongest for its account? -> account usable? -> not suppressed?
        -> enrich (via gtm_guard) -> score >= 60? -> contact we may email?
        -> route -> sequence -> copy checks -> CRM sync (via gtm_guard, needs a person) -> plan
```

| Count | Stops when |
| --- | --- |
| `invalid_signal` | the signal row fails validation (section 1) |
| `stale` | `seen_at` is too old or unreadable (section 1) |
| `superseded` | another fresh signal for the same account is stronger (section 1) |
| `unknown_account` | no account has that `account_id` (section 2) |
| `merged` | the account has `merged_into` set (section 2) |
| `suppressed` | the account is a customer or has an open deal (section 3) |
| `below_threshold` | the score is under 60 (section 5) |
| `not_enriched` | enrichment found nothing (section 4) |
| `bad_enrichment` | enrichment returned fields that fail validation (section 4) |
| `recently_touched` | every contact was emailed by the engine in the last 30 days (section 6) |
| `no_contact` | the account has no contacts (section 6) |
| `qualified` | it became a lead |

### 1. Signals

A signal is **valid** when `signal_id` and `account_id` are non-empty text, `kind` is one of the four kinds,
and `strength` is a number (not a bool) from 0 to 1. Signals come from an outside feed, so this is a trust
boundary: `strength = 5` must not score 300.

A valid signal is **fresh** when the shared check passes on it alone:
`dq.freshness([row], "seen_at", max_age=sample_data.STALE_AFTER, now=now, every_row=True).passed`. Reusing
the shared check keeps one rule: a `Z` suffix is UTC, a bare date such as `2026-11-01` is UTC midnight, and
an unreadable or timezone-less value is stale. The demo uses `now = sample_data.AS_OF` (Nov 29, 2026, 12:00
UTC). A `seen_at` in the future counts as fresh, as in the shared check.

The shared check also runs once over all valid signals, as the data-quality record of the step.

Per account, only the **strongest fresh signal** goes on (ties: lowest `signal_id`). The sample has one
signal per account, but real feeds will not.

### 2. Accounts

The signal's account is looked up by `account_id`. It stops as `unknown_account` when there is none, and as
`merged` when the account has `merged_into` set. On the sample neither happens: every signal points at a
real account, and Build 1 applies no merges.

### 3. Suppression

An account is suppressed when any of its opportunities has `outcome == "won"` (a customer) or
`stage != "closed"` (an open deal). Lost deals are not suppressed: a lost account showing new intent may be
contacted.

### 4. Enrichment (Clay-shaped mock)

Clay-style enrichment takes a company domain and returns facts such as headcount and funding stage. The mock
keeps that shape, as exact code:

```python
STAGES = ("none", "seed", "series_a", "series_b", "series_c")

def company(self, action, domain):
    d = hashlib.sha256(domain.encode()).digest()
    if d[0] % 25 == 0:
        return None  # not found, about 1 domain in 25
    return {"headcount": 10 + int.from_bytes(d[1:3], "big") % 4991, "funding_stage": STAGES[d[3] % 5]}
```

The headcount it returns does not match the CRM's `employees`. That is on purpose: the reason to enrich is
that CRM firmographics are stale, and the score uses one source only.

Every call goes through `gtm_guard` as `Action("enrichment", "company_lookup", "GET",
"https://enrich.test/v1/companies?domain=" + quote(domain))`, with the domain URL-encoded. The policy
declares `company_lookup` a read, so the guard allows it (GG5) and audits it. The audit drops the query
string, so no domain is logged.

A response is valid when it is `None`, or a mapping whose `headcount` is an int (not a bool) of 0 or more
and whose `funding_stage` is one of `STAGES`. Anything else stops as `bad_enrichment`. `None` stops as
`not_enriched`.

The shared check `dq.null_rate(lookups, "headcount", max_rate=0.10)` runs on one row per lookup, with
`headcount` set to `None` for a miss or a bad response. Above 10% the demo fails: at that rate too many
accounts drop out unscored to act on the list. With no lookups at all the shared check fails too ("no rows to
check").

`shortcut: no retry, dead-letter queue or monitoring on enrichment, and an exception stops the run; Build 3
wires in gtm_guard.with_retry and DeadLetterQueue.`

### 5. Scoring

A rule, not a model: points out of 100, qualified at **60**.

| Part | Points |
| --- | --- |
| Intent | `int(60 × strength + 0.5)` (a half rounds up) |
| Fit | 25 when `50 ≤ headcount ≤ 1000` (the made-up ideal customer profile), else 0 |
| Timing | 15 when `funding_stage` is `series_a` or `series_b`, else 0 |

In plain words: with both fit and timing, a strength of about 0.33 qualifies. With fit only, about 0.58.
With timing only, about 0.74. With neither, only 0.99 or more.

Every account that reaches this stage is enriched, even one whose intent is too weak to reach 60. Skipping
those would save lookups (credits, with a real vendor) but couples a bound to the weights; it is left out.

`shortcut: weights and threshold chosen by hand; fit them to won/lost history once real outcomes exist.`

### 6. Contact

The engine's campaign writes rows to `touches` (`contact_id`, `at`). A contact is **recently touched** when
it has a touch in the 30 days before `now`, or a touch whose `at` cannot be read (when in doubt, do not
email). We never pick a contact who is in, or just finished, one of the engine's sequences.

The contact is the most senior contact that is not recently touched: `vp`, then `director`, then `manager`,
then anything else or empty; ties go to the lowest `contact_id`. An account with contacts, all recently
touched, stops as `recently_touched`. An account with no contacts stops as `no_contact`. Only `contact_id`,
`seniority` and `role` are read; `email_hash` never leaves the warehouse.

Accounts are not skipped just because a colleague is in the engine's campaign. In the sample the engine
touched every account, so that rule would leave no leads at all. Skipping only the touched contacts is the
smallest rule that stops double emails.

`shortcut: written enrollments are not saved back as touches, so tomorrow's run picks the same contacts
again; once CRM writes are approved for real, each enrollment becomes a touch and this cooldown stops
repeats.`

### 7. Routing

The reps are the sorted, distinct, non-empty `owner_id` values on accounts with no `merged_into`. Each lead
keeps its CRM owner (`owner_source: "crm"`). Leads with no owner (`None` or `""`) are taken in `account_id`
order and given reps in turn, starting with the first rep (`owner_source: "round_robin"`). With no reps,
the owner stays empty (`owner_source: "unassigned"`) and the demo fails. Round robin runs over leads only,
so an account that stopped earlier never takes a rep's turn.

`shortcut: round robin ignores rep load and territory, and an unowned account can get a different rep on
another day; route by territory and capacity, and save the owner, once those exist.`

### 8. Sequence

`write_sequence({"account": str, "kind": str, "role": str | None})` returns
`{"steps": [{"day": int, "subject": str, "body": str}, ...]}`. Templates use `{account}` and `{role}`,
filled with plain string replacement. So a typo such as `{acount}` stays in the text and the checks catch it,
instead of crashing. An empty role becomes "a leader there". Every subject template is at most 30 characters
without `{account}`.

| Day | Subject | Body |
| --- | --- | --- |
| 0, `funding` | `{account}: congrats on the round` | `Hi, I saw that {account} just raised a new round. Teams at this stage often find their account data falls behind as they hire. As {role}, is clean account data on your list this quarter? Happy to share how others handle it.` |
| 0, `hiring` | `{account} is hiring` | `Hi, I noticed {account} is hiring. New reps ramp faster when they start with qualified accounts instead of a cold list. As {role}, would a short look at how that works be useful?` |
| 0, `usage` | `More activity at {account}` | `Hi, your team at {account} has been more active in the product lately. As {role}, would it help to see what similar teams set up next?` |
| 0, `onchain` | `Onchain activity at {account}` | `Hi, we saw new onchain activity linked to {account}. As {role}, are you looking at how that activity turns into pipeline? Glad to share what we have seen work.` |
| 3 | `Re: {account}` | `Hi, following up on my last note. If now is not the right time for {account}, just say so and I will check back later.` |
| 7 | `Closing the loop` | `Hi, I will close this out for now. If it becomes a priority for {account}, reply here and I will pick it up.` |

### 9. Copy checks (`eval_harness`)

Four checks in the shape `eval_harness.Check` (a function of `(output, case)` returning a
`dq.CheckResult`). `check_copy(lead, account_name)` runs them with
`ev.deterministic({"steps": list(lead.steps)}, ev.Case(lead.account_id, {"account": account_name, "kind":
lead.signal_kind, "role": lead.role}, {}), COPY_CHECKS)`. The empty `{}` is the case's expected answer,
which these checks do not need. A malformed output (missing keys, wrong types) makes a check fail, never
raise.

| Check | Fails when |
| --- | --- |
| `copy_shape` | not exactly 3 steps; days not 0 then strictly increasing; a subject empty or over 70 characters; a body empty or over 700 |
| `copy_filled` | any subject or body still contains `{` or `}` |
| `copy_personal` | the account name is in neither the subject nor the body of the first step |
| `copy_safe` | any subject or body contains `@`, `http` (any case), or a control character such as a newline (no addresses, no links, no header injection) |

No judge runs. With templates there is nothing for a judge to add, and the only judge allowed without an
approved provider is `MockJudge`, whose fixed score would test nothing.

### 10. CRM sync (mock)

`MockCRM` stands in for a CRM behind the small interface a real one would get:
`enroll_sequence(action, body) -> bool`. It appends `dict(body)` to `records` and returns `True`. The body is
`{"account_id", "contact_id", "owner_id", "steps"}`, with `steps` as plain dicts.

`sync(leads, enroll)` sends one call per lead through `gtm_guard`, as `Action("crm", "enroll_sequence",
"POST", "https://crm.test/v1/accounts/<account_id>/sequence-enrollments")`. The account id is in the path so
a person approving the call can see which account it is for, and the audit log shows it too. The policy
declares `enroll_sequence` a write, so the guard asks a person (GG6). With no approver, each call is refused
(`GuardRefused`), audited and counted, and the run goes on. The result counts `written` and `refused`.

`shortcut: no idempotency key, so an approved retry would enroll twice; Build 3 adds gtm_guard.idempotency_key
over the business identity (account, contact, signal), not over the copy or the owner, which can change.`

### 11. Plan file

`plan(result, synced)` returns `{"leads": [...], "counts": {...}, "crm_sync": {"written": int, "refused":
int}, "applied": false}`. `applied` is always `false` in this build, as in Build 1, so no reader can mistake
the file for writes done. Each lead has `account_id`, `contact_id`, `role`, `owner_id`, `owner_source`,
`score`, `signal_id`, `signal_kind` and `steps`. `counts` has every key in the counts table above, plus
`signals`.

### 12. n8n and Python: who does what

| Step | Where | Why |
| --- | --- | --- |
| Run every morning | n8n Schedule Trigger | n8n keeps the schedule and a run history |
| Validate, enrich, score, route, write copy, check copy, build the plan | Python (`outbound.py`) | Logic that must be versioned, unit-tested and covered at 100% |
| Fail loudly | n8n Execute Command | The node errors on a non-zero exit code, so a failed run shows in n8n's execution list |
| CRM writes | Python via `gtm_guard` | Writes need a person's yes and an audit record, so n8n never writes to the CRM |

The file is `builds/02_signal_outbound/n8n/signal-outbound.json` (full text in the Implementation Plan). It
has two nodes: a Schedule Trigger (`n8n-nodes-base.scheduleTrigger`, daily at 06:00) connected to an Execute
Command node (`n8n-nodes-base.executeCommand`) that runs `cd "$GTM_STACK_DIR" && make outbound`.
`GTM_STACK_DIR` is the repo folder on the n8n host. It holds no credentials and is saved inactive.

Checked against the n8n source at commit `fc2fd3a3bb3e` (`master`, Nov 29, 2026):
`packages/nodes-base/nodes/Schedule/ScheduleTrigger.node.ts` (type name, versions 1 to 1.4,
`rule.interval[].field` and `triggerAtHour`) and `ExecuteCommand/ExecuteCommand.node.ts` (version 1; it
throws on a non-zero exit). `packages/@n8n/config/src/configs/nodes.config.ts` excludes the Execute Command
node by default (`NODES_EXCLUDE`). The README says so, because importing the file needs that node allowed.

`shortcut: the schedule runs the demo step, which also checks planted answers; point it at a pipeline-only
entry point once real signal feeds exist.`

## Alternatives considered

| Option | Why not |
| --- | --- |
| The whole flow as n8n nodes (Code nodes for scoring) | The logic could not be unit-tested or held to the coverage gate, and the brief locks n8n to an exported file that is never run. |
| A native CRM workflow (assignment rules and CRM sequences) | It cannot read the warehouse signals or the enrichment, and its logic lives in a CRM screen with no tests. A real CRM would still enforce owners and send the emails once writes are approved. |
| A model scoring accounts | No model SDK is approved, the rule fits in one line for a rep, and there are no outcomes to learn from yet. |
| A model writing sequences | Same approval gap. Build 4 can reuse the copy checks when a model writes copy. |
| Enrichment fields taken from the CRM row (`employees`) | Then enrichment does nothing; the reason to enrich is stale or missing CRM data. |
| Unowned accounts to a manager's queue | It leaves the planted missing-owner accounts unworked. |
| Skipping whole accounts the engine touched | The engine touched every sample account, so no leads would remain. |
| A golden set file for the copy | Checking every generated sequence is stronger than checking a fixed sample, and needs no new fixture. |

## Risks and mitigations

- **The demo proves the rules run, not that they find buyers.** The data is generated. Mitigation: the
  weights are a named shortcut, and the README says so.
- **Daily repeats.** Nothing saves enrollments, so the same contacts come back each morning. Mitigation:
  nothing is written without a person's yes; the cooldown shortcut (section 6) names the fix.
- **Approving one by one.** A person sees one prompt per lead. Mitigation: the account id is in each prompt.
  Approving the plan file as a batch is a later step.
- **Duplicates still waiting for review.** Build 1 never applies merges, so on real data a duplicate and its
  original could each get a sequence. On the sample, duplicates have no signals. Mitigation: once merges are
  applied, the `merged` rule skips them.
- **Missing deals.** An account whose deal is missing from the CRM would get a sequence. The audit step's
  referential check (`referential:account_id->account_id`) covers contacts, not deals. Nothing in this build
  checks for missing deals.
- **Failure modes.** The run stops on an exception from enrichment or the CRM other than a guard refusal.
  The demo fails on: a wrong stale set, a lead with no owner, a failed copy check, a null rate over 10%,
  any CRM write, or no leads.
- **Scale.** One pass over the signals plus dictionaries for accounts, deals, contacts and touches: linear in
  rows. One guarded call per lookup and per lead. Fine far beyond the sample.
- **Data exposure.** The plan holds no email hashes, domains or enrichment fields (sections 6 and 11; tested). Audit records hold account ids in CRM paths, never query strings or
  payloads.

## Implementation Plan

### Phases

Each phase ends with `make test` passing. `make test` needs the private engine (`make setup`), which cloud
sessions cannot reach, so there the checkpoint is ruff, mypy and the new tests; CI runs the full suite. The
neutrality gate (`GTM_BANNED_DIGESTS`) holds only a placeholder digest until an email vendor is onboarded, and
the brief itself names n8n and Clay, so naming them here does not trip it.

1. `outbound.py`, `tests/test_outbound.py`, and the `pyproject.toml` and `Makefile` path changes.
2. The demo step, the `make outbound` target and `tests/test_demo.py`.
3. The n8n file and its test, the build README and the `builds/README.md` line.

### Files

| File | Change |
| --- | --- |
| `builds/02_signal_outbound/outbound.py` | New: the module below |
| `builds/02_signal_outbound/n8n/signal-outbound.json` | New: the workflow below |
| `builds/02_signal_outbound/README.md` | New: problem, customer, flow, how to run, why this and not X, metric, what was learned, how it connects to the engine |
| `tests/test_outbound.py` | New: unit tests, negative tests, one Hypothesis property, the n8n file |
| `scripts/demo.py` | New `outbound` step after `dedupe`, a sixth line in the docstring, `--only outbound` |
| `tests/test_demo.py` | Full-demo test checks the outbound lines; new tests for the step alone and its failures |
| `pyproject.toml` | Add `builds/02_signal_outbound` to pytest `pythonpath` and mypy `mypy_path` (coverage already covers `builds`) |
| `Makefile` | `PYTHONPATH` gains `builds/02_signal_outbound`; new target `outbound: $(PY) scripts/demo.py --out out --only outbound`, added to `.PHONY` |
| `builds/README.md` | Build 2's line links its README |

### Interface

```python
POLICY = guard.Policy(reads={"enrichment": frozenset({"company_lookup"})},
                      writes={"crm": frozenset({"enroll_sequence"})})
QUALIFY_AT = 60
TOUCH_COOLDOWN = timedelta(days=30)
COUNTS = ("invalid_signal", "stale", "superseded", "unknown_account", "merged", "suppressed",
          "below_threshold", "not_enriched", "bad_enrichment", "recently_touched", "no_contact", "qualified")

@dataclass(frozen=True)
class Lead:
    account_id: str
    contact_id: str
    role: str | None
    owner_id: str | None
    owner_source: str   # "crm" | "round_robin" | "unassigned"
    score: int
    signal_id: str
    signal_kind: str
    steps: tuple[dict[str, Any], ...]

@dataclass(frozen=True)
class Result:
    leads: tuple[Lead, ...]             # sorted by account_id
    stale: tuple[str, ...]              # dropped signal ids, sorted
    counts: Mapping[str, int]           # "signals" plus every name in COUNTS
    checks: tuple[dq.CheckResult, ...]  # (freshness over all valid signals, null rate over lookups)
    lookups: int

class MockEnrichment:                   # no state
    def company(self, action: guard.Action, domain: str) -> dict[str, Any] | None: ...

class MockCRM:
    def __init__(self) -> None: self.records: list[dict[str, Any]] = []
    def enroll_sequence(self, action: guard.Action, body: Mapping[str, Any]) -> bool: ...

def score(strength: float, company: Mapping[str, Any]) -> int: ...
def write_sequence(inp: Mapping[str, Any]) -> dict[str, Any]: ...
COPY_CHECKS: tuple[ev.Check, ...]
def check_copy(lead: Lead, account_name: str) -> list[dq.CheckResult]: ...

def build_leads(tables: Mapping[str, Sequence[Mapping[str, Any]]],
                enrich: Callable[[guard.Action, str], Mapping[str, Any] | None], *, now: datetime) -> Result: ...

@dataclass(frozen=True)
class Synced:
    written: int
    refused: int

def sync(leads: Sequence[Lead], enroll: Callable[[guard.Action, Mapping[str, Any]], bool]) -> Synced: ...
def plan(result: Result, synced: Synced) -> dict[str, Any]: ...
```

`tables` needs `accounts`, `contacts`, `signals`, `opportunities` and `touches`. The caller wraps the clients
with one shared audit sink: `audit = guard.ListAudit()`,
`guard.guarded(POLICY, audit=audit)(MockEnrichment().company)` and
`guard.guarded(POLICY, audit=audit, approve=approve)(crm.enroll_sequence)`. `sync` catches only
`guard.GuardRefused`; other errors propagate. An approver must return exactly `True` (the guard's rule).

### n8n file

```json
{
  "name": "Signal outbound (daily)",
  "nodes": [
    {
      "parameters": {"rule": {"interval": [{"field": "days", "triggerAtHour": 6}]}},
      "id": "6f1c2d3e-0000-4000-8000-000000000001",
      "name": "Every morning at 06:00",
      "type": "n8n-nodes-base.scheduleTrigger",
      "typeVersion": 1.2,
      "position": [0, 0]
    },
    {
      "parameters": {"command": "cd \"$GTM_STACK_DIR\" && make outbound"},
      "id": "6f1c2d3e-0000-4000-8000-000000000002",
      "name": "Run the outbound step",
      "type": "n8n-nodes-base.executeCommand",
      "typeVersion": 1,
      "position": [240, 0]
    }
  ],
  "connections": {
    "Every morning at 06:00": {"main": [[{"node": "Run the outbound step", "type": "main", "index": 0}]]}
  },
  "active": false,
  "settings": {"executionOrder": "v1"},
  "pinData": {}
}
```

### Demo step

`step_outbound(out, n_accounts, say)` follows the dedupe step's pattern. `say` is the print function the
demo passes to every step.

1. In `main()`, `outbound` joins `engine` and `dedupe` in the steps that run `audit` first when
   `out/warehouse.db` or `out/csv/answer_key.json` is missing. (`audit` generates the sample data, loads
   the warehouse and writes the answer key.)
2. Read `accounts`, `contacts`, `signals`, `opportunities` and `touches` from `out/warehouse.db`, and the
   answer key from `out/csv/answer_key.json`.
3. One `ListAudit`. `build_leads` with the guarded mock enrichment, `check_copy` on every lead, then `sync`
   with the guarded mock CRM and no approver. Write `out/outbound_plan.json`.
4. Run steps 3's `build_leads` and `check_copy` on `sample_data.generate(n_accounts, plants=False).tables`.
5. Build a list of named checks, print one line per group, and return `all(...)`. Lines at 2,000 accounts
   (the demo test pins the 200-account lines):

```text
outbound: 2000 signals, 100 stale dropped, exactly the planted ones: yes
outbound: 760 suppressed, 37 of 1140 lookups found nothing (3.2%, max 10%): yes
outbound: 878 scored under 60, 223 leads, 4 routed by round robin (no CRM owner), every lead has an owner: yes
outbound: every sequence passes the copy checks: yes
outbound: CRM sync without a person's yes: 0 written, 223 refused and audited: yes
outbound: plan written to outbound_plan.json (nothing applied)
outbound: clean data has no stale signals or round-robin leads, and its copy passes: yes
```

At 200 accounts: 10 stale, 75 suppressed, 8 of 115 lookups not found, 87 under 60 and 20 leads, with 0 round
robin. So round robin is proved in `test_outbound.py` at 2,000 accounts, not in
`test_demo`.

The named checks, all of which must be true:
- `stale_exact`: the dropped ids equal `answer_key["stale_signals"]`.
- `owned`: every lead has an owner, and a lead is `round_robin` exactly when its account is in
  `answer_key["missing_owner"]`.
- `copy`: every copy check passes.
- `enrichment`: the null-rate check passes.
- `crm`: `written == 0`, `refused == len(leads)`, `MockCRM.records` is empty, and the audit holds exactly
  `len(leads)` CRM records, all `deny` / `GG6`.
- `some_leads`: there is at least one lead.
- `clean`: the clean run has no stale ids, no `round_robin` or `unassigned` leads, and all its copy passes.

### Tests (`tests/test_outbound.py`)

- 2,000 planted accounts: stale ids equal the answer key; every count as printed (223 leads, 1,140 lookups);
  the counts add up to `signals`; 4 planted missing-owner leads are `round_robin`.
- Clean data: no stale signals, no `round_robin` or `unassigned` leads.
- Validation: each invalid signal (empty id, unknown kind, `strength` of 1.5, -0.1, `True` or text) is
  counted `invalid_signal`.
- Freshness: unreadable and `2026-11-01T00:00:00` (no timezone) are stale; `2026-11-01` (bare date, inside
  90 days) is fresh, as in `dq_checks`; the strongest fresh signal beats a stronger stale one; a tie takes
  the lowest `signal_id`; the weaker one is `superseded`.
- Unknown and merged accounts are counted, not used.
- Suppression: won and open-deal accounts are skipped; a lost-deal account can qualify.
- Enrichment: `None` is `not_enriched`; a negative, bool or text headcount and an unknown stage are
  `bad_enrichment`; the null-rate check fails above 10% and with no lookups; the mock gives the same answer
  twice.
- Score boundaries: 59 vs 60; a half rounds up (0.325 gives 20); headcount 49, 50, 1000, 1001; each funding stage.
- Contact: most senior untouched contact wins; unknown and empty seniority rank last; ties take the lowest
  id; all touched is `recently_touched`; a touch 31 days old does not count; an unreadable, timezone-less or
  missing `at` counts as touched; no contacts is `no_contact`.
- Routing: round-robin order is deterministic and starts at the first rep; `""` counts as no owner; with no
  reps the owner is empty and `unassigned`.
- Copy: generated copy passes; each check fails on a crafted bad output (2 steps, days 0/0/7, a 71-character
  subject, a 701-character body, `{acount}`, no account name, `x@y`, `HTTP://`, a newline in a subject);
  `{"steps": "nope"}` and a step with missing keys fail without raising; an empty role reads "a leader
  there".
- Sync: no approver refuses every write, leaves `records` empty and audits each as `deny` / `GG6` with the
  account id in the path; an approver returning `True` writes each lead once; an approver that raises is a
  refusal.
- Guard: enrichment calls are audited `allow` / `GG5` with no query string.
- Plan: `applied` is false; no `email_hash`, `domain` or `headcount` anywhere in it.
- n8n file: equals the JSON above key for key on node names, types, versions, parameters and connections;
  no `credentials` key; `active` is false; the `Makefile` has an `outbound` target running
  `scripts/demo.py --out out --only outbound`.
- Hypothesis: for any name of one to four words drawn from `sample_data.WORDS` and `sample_data.SUFFIXES`,
  title-cased and joined with spaces, any kind, and any role from `sample_data.ROLES` or `None`,
  `write_sequence` passes every copy check.

Demo tests (`tests/test_demo.py`):
- The full demo prints the 200-account outbound lines, and `outbound_plan.json` has `applied: false`.
- `--only outbound` alone runs `audit` first.
- Failures, each making the step return false: drop one id from `stale_signals` in `answer_key.json`
  (`stale_exact`); add a CRM-owned lead's account to `missing_owner` (`owned`); monkeypatch
  `outbound.write_sequence` to leave `{acount}` (`copy` and `clean`); monkeypatch `MockEnrichment.company`
  to return `None` (`enrichment` and `some_leads`); monkeypatch `outbound.sync` to report one write (`crm`);
  monkeypatch `outbound.build_leads` so the clean run returns a `round_robin` lead (`clean`).

## EGM review summary

EGM's review stages 5 to 9 (zoom out, inventive catalyst, comprehension, design, structural, style,
implementation readiness, codebase details) ran on draft 1 with the pinned reviewer files from
google/elephant-goldfish-model at `4693375`, each reviewer in a fresh context. Reports:
[reviews/02-signal-outbound/](reviews/02-signal-outbound/). This revision fixes:

- Contacts the engine emailed in the last 30 days are no longer picked (every sample account had a touch).
- Signals and enrichment responses are validated at the trust boundary; copy rejects control characters.
- The enrichment mapping is exact code, and every number is restated from it (223 leads, not 193).
- Freshness reuses the shared check row by row, so bare dates agree with `dq_checks`.
- The CRM path carries the account id, so an approver sees which account; idempotency moved to Build 3 as a
  named shortcut (the reviewers split: keep it with a better key, or drop it; the smaller option won).
- `applied` is always false; the n8n command uses a new `make outbound` target (the bare command could not
  import the modules); the full n8n JSON is in the plan with its source commit.
- The stage order, the full counts table, "active", the scoring thresholds, the Hypothesis alphabet, the
  templates, the 200-account numbers, phases, a native-CRM alternative, and risks with mitigations.

The stage 8 re-check of draft 2 found no Blockers. Its fixes are in this version: an unreadable touch time now
counts as touched (it failed open); the pre-enrichment filter was dropped instead of given its own count (it
changed no lead, and its bound was tied to the weights); intent rounds a half up; ingestion and TAM mapping
are named non-goals; the `owned` check runs both ways; `outbound` joins `.PHONY`.
Stage 9's re-check of draft 2 found no Blockers. Its first two Majors went away with the dropped filter; the
checkpoint note now says `make test` needs the engine; the vendor-name gate is addressed in Phases; an approved
`enroll` call that returns `False` counts as neither written nor refused; a touch exactly 30 days old counts.
