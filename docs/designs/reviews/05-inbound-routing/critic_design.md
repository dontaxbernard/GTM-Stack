# EGM critic design review: Build 5 spec draft 1

Design Critic, REVIEW: docs/designs/05-inbound-routing.md against the Build 5 brief

I checked by reading the code, running the demo (it exits 0: 217 submissions, 130 routed) and running probe scripts under /tmp/claude-0/egm5/scratch-design/. The 100% line and branch coverage claim holds (347 statements, 70 branches). A second run produced byte-identical plan and packet files. No "@" appears in the plan, the packets or either DLQ file, and audit records drop the query string. The findings below are the problems, most severe first.

**1. Blocker. A hot lead is dropped as a "duplicate" when the earlier one was nurtured or support**
- Scope: spec lines 24 and 56; inbound.py 276-282 and 362-365.
- Finding: `_recent_from` matches any earlier non-duplicate row with the same hash, whatever that row's outcome. I probed it twice:
  - "Tell me more" (nurtured), then "Can we get a demo?" 30 minutes later, ended `nurture`, `duplicate`.
  - "login broken" (support), then a demo request, ended `support`, `duplicate`.
  - In both cases the demo request never reaches a rep, and nothing alerts. Goal 2 ("a repeat") hides this, and every planted repeat follows a lead that was already routed, so the demo never hits it.
- Recommendation: count a repeat as a duplicate only when the earlier lead was routed. Otherwise evaluate it again and route it, keeping `duplicate_of` as a link. When the earlier lead was routed, add the new intent to that lead's packet or tell its owner. Add a planted case for nurture then demo, and for support then demo.

**2. Blocker. A lead is saved as `routed` before its writes take effect, and nothing ever retries them**
- Scope: spec lines 11, 28 and 85; inbound.py 405-420.
- Finding: the row is saved `routed` whether the CRM write was refused (always, in the demo) or failed. A re-run then counts the submission as `redelivered`, so a person's later yes, or a CRM that has recovered, has no path to the write.
  - In a probe with approval on and a CRM returning 503, the hold was written but the CRM assignment failed. That leaves a calendar hold for a lead the CRM never received.
  - The DLQ item is only `{kind, submission_id}`: no rep, no route, no slot. The slot is not stored in `inbound_leads` at all, so the item cannot be replayed.
  - On re-run the lead counts as `redelivered` and has 0 writes. The hot lead is lost unless someone reads the DLQ by hand.
- Recommendation:
  - Store a state such as `pending_approval` or `write_failed`, plus the slot, and have the re-run pick those rows up again.
  - Make the hold depend on a successful CRM assignment, or add a step that undoes it.
  - Put the full write body in the DLQ item.
  - Spell out the apply step: who says yes, and how the plan turns into writes.

**3. Major. Calendar routing double-books**
- Scope: spec line 65; inbound.py 98-125 and 227-236.
- Finding: the calendar mock keeps no state, and nothing marks a slot as offered within a batch. In the demo run, 128 leads with a slot share only 15 (rep, slot) pairs.
  - 14 leads are offered `rep-03` at 2026-11-30T09:00Z.
  - 12 leads are offered `sdr-01` at 09:30Z.
  - The verification passes this.
- Recommendation: mark each offered slot as taken for the rest of the batch, or have the mock calendar take holds into account. Add a check that no rep has two leads on one slot.

**4. Major. The budget check costs the hot leads their slots, and the verification gives it credit for what the timeout settings do**
- Scope: spec lines 68-73, 83 and 112; inbound.py 152-154, 320-321 and 389-392.
- Finding: `worst_case` is 5 s against a 6 s budget, so after anything longer than 1 s no second call is allowed.
  - Both leads whose lookup timed out (in-00005, in-00008, both demo requests) were cut off at 4.25 s. Their 0.15 s calendar call was skipped with 1.75 s of budget left, so they got no slot. These are exactly the leads the fallback exists to protect.
  - The check "every lead is inside the budget, and the batch-retry, no-budget run is not" changes two things at once: the retry settings (4 tries, 10 s timeout) and the budget.
  - With the inbound settings and no budget, the worst lead finishes in about 4.4 s, still under 6 s. The skip is not what keeps leads inside the budget.
- Recommendation:
  - Pass the remaining time down to each call: timeout = min(timeout, remaining − waits), with fewer attempts when time is short.
  - Make the comparison run keep the inbound retry settings and turn off only the budget.

**5. Major. The two latency numbers overstate what they measure**
- Scope: spec lines 17-18, 72 and 122; inbound.py 371, 388 and 404-420.
- Finding: these are what each number actually captures.
  - `route_s` is stamped before the calendar loop, and that loop can change the rep. The 7 leads moved from sdr-04 to sdr-01 had their rep chosen at 1.05 s but report 0.35 s.
  - Routing p50 and p95 are both 0.35 s, which is just the enrichment mock's latency.
  - Both stamps come before the CRM assignment and the hold. Those calls are not checked against the budget, and the rep only learns of the lead once the CRM assignment happens.
  - The CRM assignment is gated on a person's yes, and that wait has no bound and is not in either number.
  - The clock resets to 0 for each submission, so "received to" leaves out the queue time of a sequential batch.
- Recommendation:
  - Stamp routing when the rep is final.
  - Name the metrics "processing time", or stamp at the CRM assignment and include the writes in the budget.
  - State the approval wait as a separate, unmeasured part of the latency.

**6. Major. A demo request from a company enrichment doesn't know is nurtured, while the same request during an outage is routed**
- Scope: spec lines 60-63 and 80; inbound.py 380.
- Finding: when the lookup answers 200 `null`, the score is intent alone: demo 45, under the threshold of 50, so `nurture` (probe on newco-0032.test: score 45, nurture). If the lookup had timed out instead, the same request would have been routed.
- Recommendation: route demo and pricing requests whatever enrichment says, or make the demo intent score at least 50. Treat "not found" no worse than "unavailable".

**7. Major. Out-of-order deliveries across batches create two leads**
- Scope: spec line 56; inbound.py 279-281.
- Finding: the duplicate query only looks back (`received_at <= received`), and sorting only orders submissions within a batch. In a probe, a submission received at 11:00 was processed in one batch and the same person's 10:30 submission in the next. Both were routed.
- Recommendation: match within ±24 h of `received_at`, against routed leads.

**8. Major. "Idempotent routing" only holds for a single writer that never crashes**
- Scope: spec lines 24 and 46-47; inbound.py 341 and 405-420.
- Finding:
  - Check-then-act: `_seen`, then the outside calls, then the writes, then `_save` at the end, with no claim row and no transaction around them.
  - Two workers, or a crash after the writes but before the save, would repeat the writes.
  - The idempotency key covers `owner_id` and `slot`, which depend on live calendar state; a retry after the calendar recovers picks a different SDR. The key changes and the lead is assigned twice.
  - The spec never states this single-writer, no-crash assumption.
- Recommendation: claim the submission first (`INSERT … ON CONFLICT DO NOTHING`, then check whether a row was inserted). Key the CRM assignment on `submission_id` alone. Write the single-writer assumption into Known limits.

**9. Major. A routed lead cannot be contacted**
- Scope: spec lines 55, 82 and 92-95; inbound.py 406-407.
- Finding: the address is not stored, and the CRM body is only `{submission_id, owner_id, route}`. The hold has no attendee. "The rep books by hand", but the rep has no way to reach the buyer, and the spec never says which system keeps the address.
- Recommendation: name the system of record (for example, the form vendor, looked up by `submission_id`), or send the address only in the approved CRM write and never store it.

**10. Major (shared code: `packages/sample_data`). Storing "only the hash" does not keep the address private**
- Scope: spec line 54; `sample_data.email_hash`.
- Finding: the hash is plain unsalted SHA-256 of the lowercased address, and the domain is stored beside it. A dictionary attack reverses it, and `inbound.address_of` (lines 458-465) does exactly that.
- Recommendation: use a keyed HMAC whose key lives outside the warehouse, or say plainly in Known limits that this is pseudonymous, not anonymous.

**11. Nit. The demo checks less than the verification section implies**
- Scope: spec lines 109-118.
- Finding: the demo does not check:
  - that `duplicate_of` points at the right original;
  - the repeat-after-nurture or repeat-after-support cases;
  - out-of-order deliveries;
  - double-booking;
  - any approved-write path (0 writes, so write latency, failure and orphan holds are covered only by unit tests).
  - The `enrichment unavailable` DLQ entries have no replay meaning, so R1 stays on until someone clears it by hand.
- Recommendation: add these checks, or narrow the claims to match what is checked.

**12. Nit. Which rep ends up with the lead depends on calendar results**
- Scope: spec lines 64 and 82; inbound.py 395-401.
- Finding: when every SDR's calendar fails, the lead stays with the last SDR tried, not the one picked from the hash. The spec does not say which rep gets it.
- Recommendation: fall back to the SDR picked from the hash and say so in the spec.
