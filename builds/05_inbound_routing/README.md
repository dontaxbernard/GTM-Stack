# Build 5: inbound qualification and routing

A demo on generated data (no real companies, no keys). An inbound form or email is qualified, routed to a rep
with a meeting slot, and handed over with a **context packet** (account brief, prior touchpoints, likely
objection) ready before the first call.

**Primary metric: time to first context, and routing latency.** On the 2,000-account sample (`make inbound`),
one day of 217 submissions with planted outages:

- **Worst case bounded:** the slowest lead has its rep and slot in 4.4 s (budget 6 s). The same day with
  Build 3's batch retry settings and no budget takes 43.65 s for a lead whose enrichment lookup hangs.
- **Typical:** time to first context (received to packet ready) p50 0.35 s, p95 0.35 s; routing (received to
  rep and slot final) p50 0.5 s, p95 1.05 s.

Times are simulated: each mock call costs a fixed latency (enrichment 0.35 s, calendar 0.15 s), a timeout costs
the full timeout, and backoff waits are counted. So the typical numbers are sums of mock latencies; what they
show is the bound under failure. In-process work is not timed.

## The problem

An inbound request is the warmest lead a team gets, and it goes cold while it waits for a person to look up
the company, find the owner, check a calendar and read the history. A slow or broken lookup should not hold
the lead, and the rep should not start the call blind.

**Internal customer:** inbound SDRs and AEs.

## How it works

```text
submission -> well formed? -> seen before? -> bot? -> valid address? -> already routed within 24 h? -> support?
           -> match account by domain -> enrich (mock, via Client) -> score -> qualified or existing account?
           -> context packet (Build 4's copilot) -> rep and first free slot (calendar, via Client)
           -> CRM assignment, then calendar hold (writes: need a person's yes) -> inbound_leads + touches
```

Each submission stops at one stage and is counted there, so the counts add up.

- **Intake**: `email-validator` checks the address. Only its SHA-256 hash and domain are kept; the address and
  the message text are never stored. A filled hidden form field marks a bot.
- **Dedupe and idempotency**: `inbound_leads` is keyed on the submission id, so a redelivery or a re-run
  changes nothing. A submission from someone already routed within 24 hours either side is a repeat; one after a
  nurtured or support request is looked at again.
- **Score**: intent from the message (demo 45, pricing 35, general 15) plus Build 2's fit and timing points.
  Qualified at 50. A customer, an open deal or an owned account always goes to its rep. A demo or pricing
  request is never nurtured because enrichment had no answer.
- **Routing**: the account's owner, else an SDR picked by a hash of the address, so the same person always
  gets the same SDR. No slot is offered twice.
- **Latency budget**: every outside call is cut to the tries that fit the time left (one shorter try if a full
  one does not fit), or skipped with under 0.5 s left.
- **Fallbacks**: enrichment down: warehouse headcount, and the lookup is queued in the DLQ. An SDR calendar
  down: the next SDR. No slot: the rep books by hand. New company: a partial packet with enrichment data and
  the warehouse-wide most common loss reason.
- **Writes**: the CRM assignment first; the calendar hold only once the CRM has the lead. Each lead's write
  state (`pending_approval`, `assigned`, `failed`) is saved, and `retry_writes` sends the unfinished ones
  again with the same idempotency key, after a person's yes or once the CRM is back.
- **Closing the loop**: every outcome lands in Build 1's warehouse (`inbound_leads`). A known contact's
  submission is saved as a touch, so Build 2 does not cold-email someone who just wrote in. All calls go
  through Build 3's `gtm_guard.client.Client` (guard, retry, idempotency key, monitor, alerts).

## Results (2,000-account sample)

- 217 submissions: 131 routed (108 to the account's rep, 23 to an SDR), 34 nurture, 40 support, 3 repeats,
  3 redeliveries, 2 bots, 2 bad addresses, 2 malformed. Every planted case is found in its planted amount.
- Fallbacks: 2 enrichment timeouts (both still routed with a slot), 7 leads moved off the down SDR calendar.
  DLQ 4. Alerts R1, R2 and R4, exactly the planted ones. Clean data uses no fallback.
- 111 known-account packets with 333 copilot answers (2 briefs refused: no deal or fresh signal to cite);
  20 new-company packets are partial.
- 131 CRM assignments, all refused and audited without a person's yes (GG6), and no hold sent. Nothing is
  applied; a retry still waits for a person.
- A re-run adds 0 rows and 0 touches. Build 2 picks none of the 5 known contacts who wrote in.

## Run it

```
make inbound   # this step alone (rebuilds the warehouse first)
make demo      # every step, including this one
make test      # ruff, mypy strict, Bandit, pip-audit, pytest with 100% line + branch coverage
```

Outputs: `out/inbound_plan.json` (counts, latency, fallbacks, monitor report, leads, `applied: false`) and
`out/inbound_packets.json`. Real mode does not exist yet: enrichment, calendar and CRM are mocks.

## Known limits

- Latency is simulated from fixed mock timings; there is no listener, no queue wait, and the wait for a
  person's yes is not measured.
- One writer at a time: there is no claim row, so two workers could handle the same submission.
- Email arrives already parsed into the form's fields. Topic is keyword matching, and the score weights and
  the 6 s budget are hand-picked.
- The packet holds a topic, not the buyer's words, since message text is never stored; the rep reads the
  message in the form or email tool, which also keeps the address.
- The address hash is plain SHA-256, so it is pseudonymous, not anonymous: a known address can be matched.
- SDR choice ignores load, territory and hours; the calendar mock is UTC working hours.
- The duplicate rule is per address, so two people at one company are two leads, and only known contacts
  become touches, so Build 2 can still email other contacts at that account.
- The likely objection is the segment's most common loss reason, not what the buyer said.

## How this connects to the GTM Engine

The packet's call prep cites the engine's lessons for the account's segment, read through the engine's own
schema check. Nothing here writes to the engine.
