# Build 5: inbound qualification and routing

A demo on generated data (no real companies, no keys). An inbound form or email is qualified, routed to a rep
with a meeting slot, and handed over with a **context packet** (account brief, prior touchpoints, likely
objection) ready before the first call.

**Primary metric: time to first context, and routing latency.** On the 2,000-account sample (`make inbound`),
217 submissions in one day:

| | p50 | p95 | max |
| --- | --- | --- | --- |
| Time to first context (received to packet ready) | 0.5 s | 1.05 s | 4.25 s |
| Routing latency (received to rep chosen) | 0.35 s | 0.35 s | 4.25 s |

Every lead lands inside the 6 s budget. The same day with Build 3's batch retry settings and no budget takes
up to 43.65 s for a lead whose enrichment lookup hangs. Times are simulated: each mock call costs a fixed
latency, timeouts cost the full timeout, and backoff waits are counted. In-process work is not timed.

## The problem

An inbound request is the warmest lead a team gets, and it goes cold while it waits for a person to look up
the company, find the owner, check a calendar and read the history. A slow or broken lookup should not hold
the lead, and the rep should not start the call blind.

**Internal customer:** inbound SDRs and AEs.

## How it works

```text
submission -> well formed? -> seen before? -> bot? -> valid address? -> same person within 24 h? -> support?
           -> match account by domain -> enrich (mock, via Client) -> score -> qualified or existing account?
           -> rep (account owner, or SDR) -> first free calendar slot -> context packet (Build 4's copilot)
           -> CRM assignment and calendar hold (writes: need a person's yes) -> inbound_leads + touches
```

Each submission stops at one stage and is counted there, so the counts add up.

- **Intake**: `email-validator` checks the address. Only its SHA-256 hash and domain are kept; the address and
  the message text are never stored. A filled hidden form field marks a bot.
- **Dedupe and idempotency**: `inbound_leads` is keyed on the submission id, so a redelivery or a re-run
  changes nothing. The same address within 24 hours, on either channel, is a repeat of the first.
- **Score**: intent from the message (demo 45, pricing 35, other 15) plus Build 2's fit (25) and timing (15)
  points. Qualified at 50. A customer, an open deal or an owned account always goes to its rep.
- **Routing**: the account's owner, else an SDR picked by a hash of the address, so the same person always
  gets the same SDR with no state to lose.
- **Latency budget**: every outside call has a worst case (all tries time out, every wait at its cap). A call
  that could push the lead past 6 s is skipped for its fallback.
- **Fallbacks**: enrichment down: score from warehouse headcount, never nurture a demo or pricing request, and
  queue the lookup in the DLQ. An SDR calendar down: the next SDR. No slot or no time left: the rep books by
  hand. A new company: a partial packet with enrichment data and the warehouse-wide most common loss reason.
- **Context packet**: Build 4's copilot answers three requests (research, call prep, and the segment's most
  common loss reason as the objection), each cited and checked with its grounded check.
- **Closing the loop**: every outcome lands in Build 1's warehouse (`inbound_leads`). A known contact's
  submission is saved as a touch, so Build 2 does not cold-email someone who just wrote in. All calls go
  through Build 3's `gtm_guard.client.Client` (guard, retry, idempotency key, monitor, alerts).

## Results (2,000-account sample)

- 217 submissions: 130 routed (108 to the account's rep, 22 to an SDR), 35 nurture, 40 support, 3 repeats,
  3 redeliveries, 2 bots, 2 bad addresses, 2 malformed. Every planted case is found in its planted amount.
- Fallbacks: 2 enrichment timeouts (still routed), 2 calendars skipped to stay in budget, 7 leads moved off the
  down SDR calendar. DLQ 4. Alerts R1, R2 and R4, exactly the planted ones. Clean data uses no fallback.
- 352 copilot answers in 130 packets, every citation real. 2 briefs are refused because the account has no deal
  or fresh signal to cite.
- 258 CRM and calendar writes, all refused and audited without a person's yes (GG6). Nothing is applied.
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

- Latency is simulated from fixed mock timings, not measured; there is no HTTP listener or queue wait.
- Topic is keyword matching on the message, and score weights are hand-picked.
- SDR choice ignores load, territory and working hours; the calendar mock is UTC working hours.
- Only known contacts become touches, so Build 2 can still email other contacts at an account that wrote in.
- The likely objection is the segment's most common loss reason, not something the buyer said.

## How this connects to the GTM Engine

The packet's call prep cites the engine's lessons for the account's segment, read through the engine's own
schema check. Inbound outcomes join engine campaigns through the account's `segment_id`. Nothing here writes to
the engine.
