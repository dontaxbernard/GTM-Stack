# Build 5: inbound qualification and routing

Status: draft 1. Governed by Ponytail (DietrichGebert/ponytail at `ebd8654`, full mode): the smallest change
that solves the problem. Every known limit is named in a code comment or listed under Known limits.

## Problem

An inbound form or email is the warmest lead a team gets, and it goes cold while someone looks up the company,
finds the owner, checks a calendar and reads the history. A slow or broken lookup should not hold the lead, a
redelivered webhook or a repeat submission should not create a second lead, and the rep should not start the
first call blind.

**Internal customer:** inbound SDRs and AEs.

## Primary metric

**Time to first context** (received to context packet ready) and **routing latency** (received to rep
chosen), p50, p95 and max, in simulated seconds, against a 6 s budget. Before this build: no packet, no routing.

## Goals

1. Every submission ends in exactly one counted outcome: `bad_shape`, `redelivered`, `spam`, `invalid_email`,
   `duplicate`, `support`, `nurture` or `routed`. The counts add up.
2. A redelivery or a re-run changes nothing (idempotent routing). The same person within 24 hours is a repeat.
3. Every routed lead has a rep and, where a calendar answers in budget, a slot; every lead is inside the budget.
4. Every packet answer is Build 4's copilot output and cites only real sources; a new account gets a packet
   marked partial, never an invented one.
5. No CRM or calendar write happens without a person's yes; every refusal is audited.
6. Outcomes feed Build 1's warehouse; a known contact's submission becomes a touch Build 2 respects.

Non-goals: an HTTP listener, real vendors, model-written copy, rep load balancing.

## Design

One module, `builds/05_inbound_routing/inbound.py`, one migration, one demo step (`make inbound`).

**Systems** (all mocks, all called through Build 3's `gtm_guard.client.Client`):

| System | Operation | Kind | Guard |
| --- | --- | --- | --- |
| enrichment | `company_lookup` GET `/v1/companies?domain=` | read | GG5 allow |
| calendar | `free_slots` GET `/v1/calendars/<rep>/free?from=&to=` | read | GG5 allow |
| calendar | `hold_slot` POST `/v1/calendars/<rep>/holds` | write | GG6 ask |
| crm | `assign_lead` POST `/v1/leads` | write | GG6 ask |

Each operation is bound to its URL prefix (GG7). Writes carry Client's idempotency key, built from the body
(submission id, rep, route or slot), so an approved retry applies once.

**Stages**, oldest submission first:

1. Shape: the six string fields, a known channel (`form`, `email`), and a received time with a time zone,
   stored as UTC text. Otherwise DLQ `bad submission shape`, not stored.
2. `submission_id` already in `inbound_leads`: `redelivered`.
3. The hidden `website` field filled: `spam`. Address fails `email-validator` (syntax only): `invalid_email`.
4. The address is lowercased and hashed (`sample_data.email_hash`); only the hash and domain are kept. The
   message is reduced to a topic (`support`, `demo`, `pricing`, `general`, first keyword match).
5. An earlier non-duplicate row with the same hash within 24 hours: `duplicate` (with `duplicate_of`).
6. Topic `support`: `support` (no rep).
7. Account by exact domain; with several, the oldest id, following `merged_into`. Enrich the domain.
8. Score: intent (demo 45, pricing 35, general 15) + fit 25 (headcount 50 to 1,000, enrichment first,
   warehouse employees as fallback) + timing 15 (Series A or B). An account that is a customer, has an open
   deal, or has an owner is routed regardless. Otherwise under 50 is `nurture`, except a demo or pricing
   request whose enrichment was unavailable: it is routed, so an outage never hides a hot lead.
9. Rep: the account's owner, else `sdr_for(hash)`: `SDRS[int(hash[:8], 16) % 4]`, then the rest in order.
10. Slot: the first free 30-minute slot at least 15 minutes out, within 2 days.
11. Packet, then the two writes, then save the row (and a touch for a known contact).

**Latency budget.** A `SimClock` holds simulated seconds per submission: mocks advance it by their latency
(enrichment 0.35 s, calendar 0.15 s), a timeout by the full timeout, and Client's backoff sleeps on it.
`worst_case(client) = attempts × timeout + (attempts − 1) × max_delay` (5 s with the inbound settings: 2 tries,
2 s timeout, waits capped at 1 s). Before each call, if `elapsed + worst_case > 6 s`, the call is skipped for its
fallback. Routing latency is read after enrichment and scoring; time to first context after the slot search
and the packet. The packet itself is in-process and costs 0 s.

**Fallbacks.**

| Failure | What happens |
| --- | --- |
| Enrichment times out, fails, or answers malformed | Score from warehouse headcount; demo/pricing still routed; DLQ `enrichment unavailable` |
| Enrichment finds nothing (200, `null`) | Score on intent alone; not a failure, not queued |
| An SDR's calendar fails or has no slot | The next SDR in order |
| Owner's calendar fails or has no slot, or every SDR tried | No slot: the rep books by hand |
| The next calendar call could overrun the budget | Skipped: the rep books by hand |
| New account, or the copilot refuses | Packet marked partial, with what is known |
| An approved write fails | Counted `failed`, DLQ `<operation> failed`; the lead is still routed |

**Context packet.** Topic and enrichment, then three `copilot.ask` calls with the accepted prompt:
`research` (brief), `call_prep` (touchpoints and the segment's engine lessons), and `objection` with the
segment's most common loss reason (ties by name; the warehouse-wide one as fallback) as the query. A new
account gets the warehouse-wide reason with no citations, and `partial: new account`.

**Data.** Migration `003_inbound_leads.sql`: `inbound_leads` (primary key `submission_id`; `email_hash` NULL
or 64 chars; `domain`, `account_id`, `topic`, `score`, `outcome`, `owner_id`, `duplicate_of`), indexed on
`(email_hash, received_at)`. Inserts use `ON CONFLICT DO NOTHING`. A known contact's submission adds a touch
`inb-<submission_id>` with channel `inbound_form` or `inbound_email`, which Build 2's 30-day cooldown reads.

**Monitoring.** One intake seam: every submission well formed, and at least one (an empty feed is usually
broken). Client's monitor gives R1 (DLQ not empty), R2 (a call failed), R3 (retry rate), R4 (seam failed).

## Sample day and answer key

`inbound.sample(tables, plants=, known=)` builds one day from the warehouse: about one submission per ten
accounts, a third from new `.test` companies, topics in a fixed rotation, alternating channels. Planted (2,000
accounts): the 5 contacts Build 2 would email next, writing in; 3 redeliveries; 3 repeats on the other channel
30 minutes later; 2 bots; 2 bad addresses; 2 malformed; 2 new-company domains whose lookup always times out
(both asking for a demo or pricing); and one SDR calendar returning 503, chosen as the SDR of the first
qualifying new company so the outage is always hit. A clean day has none of these.

## Verification

`make inbound` exits 1 unless: the counts add up and match the planted ones; every lead has a rep, the
account's own when it has one; every lead is inside the budget and the batch-retry, no-budget run is not; the
DLQ holds exactly the planted reasons and the timed-out domains are exactly the leads marked unavailable; no
lead ends on the down calendar; every packet answer passes the copilot's grounded check and known accounts are
partial only for a refused brief; 0 writes reach a mock and each refusal is audited GG6; a re-run adds 0 rows
and 0 touches; Build 2 picks none of the known contacts; alerts are exactly R1, R2, R4; a clean day uses no
fallback, leaves the DLQ empty and fires no alert. `tests/test_inbound.py` covers every stage and fallback with
negative tests, at 100% line and branch coverage.

## Known limits

- Latency is simulated from fixed mock timings; there is no listener or queue wait, and in-process work is free.
- Topic is keyword matching; score weights and the 6 s budget are hand-picked.
- SDR choice ignores load, territory and hours; the calendar mock is UTC working hours.
- Only known contacts become touches, so Build 2 can still email other contacts at that account.
- The likely objection is the segment's most common loss reason, not what the buyer said.
- The duplicate rule is per address, so two people at one company are two leads.
