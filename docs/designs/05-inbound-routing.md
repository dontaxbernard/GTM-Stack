# Build 5: inbound qualification and routing

Status: draft 2, revised after EGM review (summary at the end). Governed by Ponytail (DietrichGebert/ponytail at `ebd8654`, full mode): the smallest change
that solves the problem. Every known limit is named in a code comment or listed under Known limits.

## Problem

An inbound form or email is the warmest lead a team gets, and it goes cold while someone looks up the company,
finds the owner, checks a calendar and reads the history. A slow or broken lookup should not hold the lead, a
redelivered webhook or a repeat submission should not create a second lead, and the rep should not start the
first call blind.

**Internal customer:** inbound SDRs and AEs.

## Primary metric

**Time to first context** (received to context packet ready) and **routing latency** (received to rep and
slot final), p50, p95 and max, in simulated seconds, against a 6 s budget. The headline is the worst case under
planted outages, compared with the same day run with Build 3's batch retry settings and no budget.

## Goals

1. Every submission ends in exactly one counted outcome: `bad_shape`, `redelivered`, `spam`, `invalid_email`,
   `duplicate`, `support`, `nurture` or `routed`. The counts add up.
2. A redelivery or a re-run changes nothing (idempotent routing). A submission from someone already routed
   within 24 hours either side is a repeat; after a nurtured or support request it is looked at again.
3. Every routed lead has a rep and, where a calendar answers in budget, a slot never offered twice; every lead
   is inside the budget.
4. Every packet answer is Build 4's copilot output and cites only real sources; a new account gets a packet
   marked partial, never an invented one.
5. No CRM or calendar write happens without a person's yes; every refusal is audited, and an unfinished write
   can be sent again with the same idempotency key.
6. Outcomes feed Build 1's warehouse; a known contact's submission becomes a touch Build 2 respects.

## Non-goals

An HTTP listener, real vendors, model-written copy, rep load balancing, more than one worker.

## Design

One module, `builds/05_inbound_routing/inbound.py`, one migration, one demo step (`make inbound`).

**Systems** (all mocks, all called through Build 3's `gtm_guard.client.Client`):

| System | Operation | Kind | Guard |
| --- | --- | --- | --- |
| enrichment | `company_lookup` GET `/v1/companies?domain=` | read | GG5 allow |
| calendar | `free_slots` GET `/v1/calendars/<rep>/free?from=&to=` | read | GG5 allow |
| calendar | `hold_slot` POST `/v1/calendars/<rep>/holds` | write | GG6 ask |
| crm | `assign_lead` POST `/v1/leads` | write | GG6 ask |

Each operation is bound to its URL prefix (GG7). Writes carry Client's idempotency key, built from the body.
The bodies come from the saved row (submission id, rep, route; submission id, slot), so a retry sends the
same key.

**Stages**, oldest submission first:

1. Shape: the six string fields, a known channel (`form`, `email`), and a received time with a time zone,
   stored as UTC text. Otherwise DLQ `bad submission shape`, not stored.
2. `submission_id` already in `inbound_leads`: `redelivered`.
3. The hidden `website` field filled: `spam`. Address fails `email-validator` (syntax only): `invalid_email`.
4. The address is lowercased and hashed (`sample_data.email_hash`); only the hash and domain are kept. The
   message is reduced to a topic (`support`, `demo`, `pricing`, `general`, first keyword match).
5. A routed row with the same hash within 24 hours either side (deliveries can arrive out of order):
   `duplicate`, with `duplicate_of`.
6. Topic `support`: `support` (no rep).
7. Account by exact domain; with several, the oldest id, following `merged_into` one hop. Enrich the domain.
8. Score: intent (demo 45, pricing 35, general 15) plus Build 2's `fit_timing`: 25 for headcount 50 to 1,000
   (enrichment first, warehouse employees when enrichment has no answer) and 15 for Series A or B. An account
   that is a customer, has an open deal, or has an owner is routed regardless. Otherwise under 50 is `nurture`,
   except a demo or pricing request whose enrichment had no answer (not found or unavailable): it is routed.
9. Packet (see below); time to first context is read here.
10. Rep: the account's owner, else `sdr_for(hash)`: `SDRS[int(hash[:8], 16) % 4]`, then the rest in order.
11. Slot: the first free 30-minute slot at least 15 minutes out, within 5 days (it spans a weekend), not
    already offered in this batch or saved in `inbound_leads`. Routing latency is read here.
12. The CRM assignment; the calendar hold only if the assignment went through. Save the row with its write
    state (and a touch for a known contact).

**Latency budget.** A `SimClock` holds simulated seconds per submission: mocks advance it by their latency
(enrichment 0.35 s, calendar 0.15 s), a timeout by the full timeout, and Client's backoff sleeps on it.
`worst_case(client) = attempts × timeout + (attempts − 1) × max_delay` (5 s with the inbound settings: 2 tries,
2 s timeout, waits capped at 1 s). Before each read, `within(client, 6 s − elapsed)` keeps the most tries
that fit; if not even one full try fits, one try with the time left as its timeout; with under 0.5 s left,
the call is skipped for its fallback. Writes are not timed against the budget. The packet is in-process
and costs 0 s.

**Fallbacks.**

| Failure | What happens |
| --- | --- |
| Enrichment times out, fails, or answers malformed | Score from warehouse headcount; demo/pricing still routed; DLQ `enrichment unavailable` |
| Enrichment finds nothing (200, `null`) | Warehouse headcount if known; demo/pricing still routed; not queued |
| An SDR's calendar fails or has no slot | The next SDR in order |
| Owner's calendar fails or has no slot, or every SDR tried | No slot; the lead stays with its first rep, who books by hand |
| Under 0.5 s left for a calendar call | Skipped; the rep books by hand |
| New account, or the copilot refuses | Packet marked partial, with what is known |
| A write is refused (no person's yes) | `crm_status = pending_approval`; no hold; `retry_writes` sends it again later |
| An approved write fails | `failed`, DLQ item with its body; `retry_writes` sends it again |

**Context packet.** Topic and enrichment, then three `copilot.ask` calls with the accepted prompt:
`research` (brief), `call_prep` (touchpoints and the segment's engine lessons), and `objection` with the
segment's most common loss reason (ties by name; the warehouse-wide one as fallback) as the query. A new
account gets the warehouse-wide reason with no citations, and `partial: new account`.

**Data.** Migration `003_inbound_leads.sql`: `inbound_leads` (primary key `submission_id`; `email_hash` NULL
or 64 chars; `domain`, `account_id`, `topic`, `score`, `outcome`, `owner_id`, `route`, `slot`, `crm_status`,
`duplicate_of`), indexed on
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
qualifying new company so the outage is always hit. The repeats follow demo requests from owned accounts, so
their first is always routed. A clean day has none of these.

## Verification

`make inbound` exits 1 unless: the counts add up and match the planted ones; every lead has a rep, the
account's own when it has one; no slot is offered twice; every lead is inside the budget and the batch-retry,
no-budget run is not; the
DLQ holds exactly the planted reasons and the timed-out domains are exactly the leads marked unavailable; no
lead ends on the down calendar; every packet answer passes the copilot's grounded check and known accounts are
partial only for a refused brief; 0 writes reach a mock, each CRM assignment is refused and audited GG6, no
hold is sent, and every lead is `pending_approval`; a re-run adds 0 rows and 0 touches and its write retry is
refused again; Build 2 picks none of the known contacts; alerts are exactly R1, R2, R4; a clean day uses no
fallback, leaves the DLQ empty and fires no alert. `tests/test_inbound.py` covers every stage and fallback with
negative tests, at 100% line and branch coverage.

## Known limits

- Latency is simulated from fixed mock timings; there is no listener or queue wait, in-process work is free,
  and the wait for a person's yes is not measured.
- One writer at a time: check, call, then save, with no claim row.
- Email arrives already parsed into the form's fields.
- The packet holds a topic, not the buyer's words (message text is never stored).
- The address hash is plain SHA-256 (shared `sample_data.email_hash`): pseudonymous, not anonymous.
- Topic is keyword matching; score weights and the 6 s budget are hand-picked.
- SDR choice ignores load, territory and hours; the calendar mock is UTC working hours.
- Only known contacts become touches, so Build 2 can still email other contacts at that account.
- The likely objection is the segment's most common loss reason, not what the buyer said.
- The duplicate rule is per address, so two people at one company are two leads.

## EGM review summary

Three fresh reviewers (design critic, structural, implementation readiness with zoom-out) read draft 1 and the
code; reports in [reviews/05-inbound-routing](reviews/05-inbound-routing/). Changes in draft 2:

- A repeat counts only against a routed lead, within 24 hours either side; a nurtured or support request no
  longer swallows a later demo request, and an out-of-order delivery is caught.
- Writes: the hold waits for the CRM assignment; each lead's write state and slot are saved; `retry_writes`
  resends unfinished writes with the same key; a failed write's DLQ item carries its body.
- No slot is offered twice. "Not found" is treated like "unavailable" for demo and pricing requests. A lead
  whose calendars all fail stays with its first SDR.
- The budget cuts tries to fit the time left instead of skipping whole calls, so both timed-out leads keep a
  slot. Routing latency is read once the rep and slot are final; `route_max` is reported.
- Build 2's fit and timing rule and company check are now public (`fit_timing`, `valid_company`) and reused.
  `process` is split into `_intake`, `_book`, `_write` and `_assign`.
- Docs: the copilot answer count counts only copilot output; the headline is the bound under failure; the
  limits above were added.

Left as named limits: one writer at a time, pseudonymous hashes, no buyer text in the packet, per-address
duplicates.
