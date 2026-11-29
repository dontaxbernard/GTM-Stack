# EGM review of Build 5: what changed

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
