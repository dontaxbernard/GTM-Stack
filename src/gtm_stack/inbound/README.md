# Inbound qualification and routing

Runs on generated data (`make inbound`) or on a company's own form sign-ups against its synced CRM
(`make inbound-run`, see [docs/runbook.md](../../../docs/runbook.md) section 3c). An inbound form or email is qualified, given a rep and a
meeting slot, and handed over with a **context packet** (account brief, prior touchpoints, likely objection)
ready before the first call. The CRM assignment and calendar hold are proposed, then sent only after a
person's yes; in the demo nobody says yes, so nothing is written.

**Primary metric: time to first context, and routing latency.** On the 2,000-account sample (`make inbound`),
one day of 217 submissions with planted outages, the slowest lead has its packet in 4.25 s and its proposed rep
and slot in 4.4 s, inside the 6 s budget. The same day with reliability's batch retry settings and no budget takes
43.65 s, and 2 leads go over the budget: the two whose enrichment lookup hangs.

Times are simulated: each mock call costs a fixed latency (enrichment 0.35 s, calendar 0.15 s), a timeout costs
the full timeout, and backoff waits are counted. So the typical lead is just those latencies added up (packet
p50 and p95 0.35 s, rep and slot p50 0.5 s, p95 1.05 s); the result is the bound under failure. In-process work
and the wait for a person's yes are not timed.

## The problem

An inbound request is the warmest lead a team gets, and it goes cold while it waits for a person to look up
the company, find the owner, check a calendar and read the history. A slow or broken lookup should not hold
the lead, and the rep should not start the call blind.

**Internal customer:** inbound SDRs (sales development reps, who qualify new leads) and AEs (account executives,
who own accounts).

## How it works

```text
submission -> well formed? -> seen before? -> bot? -> valid address? -> already routed within 24 h? -> support?
           -> match account by domain -> enrich (mock, via Client) -> score -> qualified or existing account?
           -> context packet (the copilot) -> rep and first free slot (calendar, via Client)
           -> CRM assignment, then calendar hold (writes: need a person's yes) -> inbound_leads + touches
```

Each submission stops at one stage and is counted there, so the counts add up.

- **Intake**: `email-validator` checks the address. Only its SHA-256 hash and domain are kept; the address and
  the message text are never stored. A filled hidden form field marks a bot.
- **Dedupe and idempotency**: `inbound_leads` is keyed on the submission id, so a redelivery or a re-run
  changes nothing. A submission from someone already routed within 24 hours either side is a repeat; one after a
  nurtured or support request is looked at again.
- **Score**: intent from the message (demo 45, pricing 35, general 15) plus outbound's fit and timing points.
  Qualified at 50. A customer, an open deal or an owned account is routed whatever the score (to the owner, or
  an SDR when it has none). A demo or pricing request is never nurtured because enrichment had no answer.
- **Routing**: the account's owner, else an SDR picked by a hash of the address, so the same person always
  gets the same SDR. No slot is offered twice.
- **Latency budget**: every outside call is cut to the tries that fit the time left (one shorter try if a full
  one does not fit), or skipped with under 0.5 s left.
- **Fallbacks**: enrichment down: warehouse headcount, and the lookup is queued in the DLQ (dead-letter queue:
  failed items kept for replay). An SDR calendar
  down: the next SDR. No slot: the rep books by hand. New company: a partial packet with enrichment data and
  the warehouse-wide most common loss reason.
- **Writes**: the CRM assignment first; the calendar hold only once the CRM has the lead. Both are writes, so
  `core` (the guard) asks a person (rule GG6). Each lead's write state (`pending_approval`, `failed`, `assigned`,
  `done`) is saved, and `retry_writes` sends whatever is unfinished, assignment or hold, again with the same
  idempotency key, after a person's yes or once a system is back. Before a hold it checks the slot again and
  replaces one that has passed or been taken.
- **Closing the loop**: every outcome lands in the warehouse (`inbound_leads`). A known contact's
  submission is saved as a touch (a record that we were in contact), so outbound does not cold-email
  someone who just wrote in. All calls go through `core.client.Client` (guard, retry,
  idempotency key, monitor, alerts).

One packet, abridged from `out/inbound_packets.json`:

```text
brief:        Alder Labs 0000 won a $97,000 deal on 2026-09-23. [opp-00000] ... hiring signal ... [sig-00000]
touchpoints:  Engine lesson: Question subjects lift replies from technical buyers ... [les-20261128-...]
              Alder Labs 0000 was emailed: the Head of Growth, step 2, on 2026-11-27. [tch-00001]
objection:    likely "price": Pine Supply 0435 lost a $119,000 deal ... too expensive. [opp-00435] ...
```

## Results (2,000-account sample)

- 217 submissions: 131 routed (108 to the account's rep, 23 to an SDR), 34 nurture, 40 support, 3 repeats,
  3 redeliveries, 2 bots, 2 bad addresses, 2 malformed. Every planted case is found in its planted amount.
- Fallbacks: 2 enrichment timeouts (both still routed with a slot), 7 leads moved off the down SDR calendar.
  DLQ 4 (the 2 lookups and the 2 malformed submissions). Alerts, exactly the planted ones: R1 (DLQ not empty),
  R2 (an outside call failed), R4 (the intake check failed). Clean data uses no fallback and fires none.
- 111 known-account packets with 333 copilot answers (2 briefs refused: no deal or fresh signal to cite);
  20 new-company packets are partial.
- 131 CRM assignments proposed and, with no person's yes, refused and audited (GG6), as designed; no hold
  sent. Nothing is applied; a retry still waits for a person.
- A re-run adds 0 rows and 0 touches. Outbound picks none of the 5 known contacts who wrote in.

## Run it

```
make inbound
make demo
make test
```

`make inbound` runs this step alone (it rebuilds the warehouse first), and `make demo` runs every step. `make test`
runs ruff, mypy strict, Bandit, pip-audit and pytest with 100% line + branch coverage.

Outputs: `out/inbound_plan.json` (counts, latency, fallbacks, monitor report, leads, `applied: false`) and
`out/inbound_packets.json`. Real mode does not exist yet: enrichment, calendar and CRM are mocks.

## Known limits

- Latency is simulated from fixed mock timings; there is no listener, no queue wait, and the wait for a
  person's yes is not measured.
- One writer at a time: there is no claim row, so two workers could handle the same submission.
- A person's yes covers an operation, not one named lead: the approval step sees the call, not which lead.
- An offered slot is not reserved until its hold is approved; `retry_writes` re-checks it then.
- Email arrives already parsed into the form's fields. Topic is phrase matching (English, plus common Spanish,
  German and French words). On messages it was never tuned on it is right on 26 of 30
  (`fixtures/inbound/topics-heldout.json`, 87%) and 64 of 80 (`topics-heldout-v2.json`, written independently,
  80%). On 50 pitches and short buyer messages written before the rules for them (`topics-heldout-v3.json`), it is
  right on 37: 3 of 20 pitches still reach a rep, and 5 of 30 buyers are still held as low interest. On a newer set
  (`tests/cli/test_fresh_rows_2.py`, scored once) 9 of 15 pitches and scams reach a rep and 9 of 15 buyers are held, so
  read the ones it names as held. Sales intent wins over support, so no held-out sales request goes to support. The score weights and the
  6 s budget are hand-picked.
- An address matches its account by exact domain, then by base domain (`jo@eu.acme.example`), unless two live
  accounts share that base domain.
- The packet holds a topic, not the buyer's words, since message text is never stored; the rep reads the
  message in the form or email tool, which also keeps the address.
- The address hash is plain SHA-256, so it is pseudonymous, not anonymous: a known address can be matched.
- SDR choice ignores load, territory and hours; the calendar mock is UTC working hours.
- The duplicate rule is per address (a `+tag` makes a new address), so two people at one company are two
  leads, and only known contacts become touches, so outbound can still email other contacts at that account.
- The sender of an email is not verified, so a forged one could create a touch that pauses outbound for a
  contact.
- The likely objection is the segment's most common loss reason, not what the buyer said.

## How this connects to the GTM Engine

The packet's call prep cites the engine's lessons for the account's segment, read through the engine's own
schema check. Nothing here writes to the engine.
