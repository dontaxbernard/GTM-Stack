# Signal-based outbound

Runs on generated data (`make outbound`) or on a company's synced CRM (`make outbound-run`, see
[docs/runbook.md](../../../docs/runbook.md) section 3b). A **lead** is an account with a fresh buying signal, a
good enough score, a rep who owns it, a contact we may email, and a ready three-email sequence.

**Primary metric: leads, meaning qualified accounts routed to a rep with a ready sequence, from fresh signals.**
Before this build: none. On the 2,000-account sample: 223 (`make outbound` prints it).

## The problem

Reps should start the day with qualified work, not a cold list. The warehouse holds buying-intent signals
(funding, hiring, product usage, onchain activity), but nothing turned them into work. Some signals are
months old, and some accounts have no owner, so even a good signal could go nowhere.

**Internal customer:** SDRs and AEs.

## How it works

```text
signals -> valid? -> fresh? -> strongest for its account? -> account usable? -> not a customer or open deal?
        -> can reach 60? -> enrich (mock, via core) -> score >= 60? -> a contact not emailed in 30 days?
        -> list checks (stale contacts, one company's share) -> owner (CRM, or round robin) -> 3-step sequence
        -> copy checks -> CRM sync (via core) -> plan
```

Every signal that stops is counted under the stage where it stopped, so the counts add up. The full rules,
with every threshold, are in the spec: [docs/designs/02-signal-outbound.md](../../../docs/designs/02-signal-outbound.md).

- **List checks** (`lists.py`): a contact whose `last_verified_at` is more than 90 days old is a warning; more
  than 180 days, or never verified, refuses the whole run (`lists.StaleList`) unless `allow_stale=True`. Ages are
  whole days, so day 90 and day 180 are still inside. A company (registrable domain) over 10% of the list is a
  warning; over 20%, its lowest-scored leads are dropped back to 20% and counted as `crowded`. Shares are taken
  over at least 20 leads. Warnings name contacts and accounts by id.
- **Score**: intent `round(60 × strength)`, plus 25 for a headcount of 50 to 1,000, plus 15 for a Series A or
  B company. Qualified at 60.
- **Enrichment**: a mock shaped like a Clay "enrich company" column (domain in, headcount and funding stage
  out). It is a declared read in `core` (the guard), so it is allowed and audited.
- **CRM sync**: a mock CRM. Enrolling a contact is a declared write, so `core` (the guard) asks a person. The demo
  never says yes for a person: all writes are refused and audited, and `out/outbound_plan.json` holds the
  plan with `applied: false`.

## Run it

```
make outbound
make demo
make test
```

`make outbound` runs this step alone (it builds the warehouse first if needed), and `make demo` runs every step.
`make test` runs ruff, mypy strict, pytest with 100% line + branch coverage.

That is the sample run: the enrichment vendor and CRM are mocks, and no keys are read. On real data,
`make outbound-run` plans leads from the synced CRM, or everyone in imported CSV files with the business's own emails
(`own_copy.py`: one text for all, or each lead's own, with an A/B version), and `make outbound-send` sends their first emails after a typed
yes ([docs/email.md](../../../docs/email.md)). `make by-hand` lists the LinkedIn notes and calls a person does, and records
the answers ([docs/by-hand.md](../../../docs/by-hand.md)). `make lead-check` says which leads are real enough to pay for an email
or phone lookup ([docs/lead-check.md](../../../docs/lead-check.md)), and `make triggers` says which companies to contact first,
from what changed there lately ([docs/triggers.md](../../../docs/triggers.md)).

## Why this and not X

| Step | Choice | Why not the others |
| --- | --- | --- |
| Schedule | n8n, as an exported file: [n8n/signal-outbound.json](n8n/signal-outbound.json) | Scheduling and run history are what a workflow tool is for. Cron in code would rebuild them. |
| Signals, enrichment, scoring, routing, copy | Python | This logic must be versioned, unit-tested and covered at 100%. n8n Code nodes cannot be. |
| Scoring | A rule | No model SDK is approved, there are no outcomes to learn from yet, and a rep can read the rule in one line. |
| Copy | Templates plus checks | No model is approved. The four copy checks look only at the output, so model-written copy can reuse them. |
| Routing and sending | Not a native CRM workflow | CRM assignment rules and sequences cannot see the warehouse signals or enrichment. A real CRM would still send the emails once writes are approved. |
| CRM writes | Python via `core` (the guard), never n8n | Writes need a person's yes and an audit record. |

**About the n8n file.** It is never installed or run here. It has two nodes: a daily 06:00 Schedule Trigger
and an Execute Command node running `cd "$GTM_STACK_DIR" && make outbound`, where `GTM_STACK_DIR` is this
repo's folder on the n8n host. The Execute Command node fails on a non-zero exit, so a failed run shows in
n8n's execution list. Current n8n excludes the Execute Command node by default (the `NODES_EXCLUDE`
setting), so importing this file needs that node allowed. The schedule runs the demo step, which also checks
the planted answers; a pipeline-only entry point comes with real signal feeds. **Do not import or activate
it yet:** enrollments are not saved back as touches, so once CRM writes are approved, each morning's run would
pick the same contacts again. Reliability saves the email platform's "sent" webhooks as touches, which closes that
gap in code (its demo proves a contact just emailed is not picked again). The file stays inactive until a live
webhook handler and approved CRM writes exist.

## What this proves, and what it doesn't

It proves the rules run end to end on known data: exactly the 100 planted stale signals are dropped, the 4
qualifying accounts with no owner get one, no customer or open deal is contacted, no contact the engine
emailed in the last 30 days is picked again, and no CRM write happens without a person. It does not prove
the rules find buyers: the signals and enrichment are generated, and the weights were picked by hand.

## What I learned

The sample's engine campaign had touched every account, so a "skip any account in a campaign" rule would
have left zero leads. Skipping only the touched contacts was the smallest rule that stops double emails.

## How this connects to the GTM Engine

The engine decides what to test and whether it won. Its running campaign shows up in the warehouse as
`touches`, and this build reads them so it never emails a contact the engine is testing on. Leads join the
engine through `segment_id` on the account, the same key the engine link uses. Sending these sequences into
the engine as test variants is later work; nothing here writes to the engine.
