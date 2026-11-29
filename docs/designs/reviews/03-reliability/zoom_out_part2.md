# Inventive Catalyst report (Stage 5, Mode: REVIEW)

Target: docs/designs/03-reliability.md (draft 1), full file.

False compromises found: the pipeline guards against doubling in the warehouse but accepts it in the DLQ, and uses one queue as both work queue and alarm sink.

## Blocker
1. Demo re-run contradicts its pass check: `DeadLetterQueue.put` uses a fresh uuid4, so a re-run dead-letters the 9 bad items again (18). Use a content-derived id (optional `key` on `put`) so the same item is put once.

## Major
2. Unsigned deliveries go into the DLQ and trip R1/R4, so anyone can grow the file and keep alerts lit. Count unauthenticated refusals in the Monitor; keep the DLQ for items a person or replay can act on.
3. "0 lost" counts items that cannot be recovered (hash-only, no replay path). Redefine lost honestly, or keep verified bodies for replay.
4. Campaign ids are read once per run, so a webhook for a campaign launched after the read is refused for good. Refresh and replay.
5. R1 can never clear: no resolve call for `billing_row` items. Add `resolve`, or count open items only.
6. "Recorded" events store only id, kind, time; Build 5 cannot act on them.

## Nit
7. Retry-After above the cap: retrying early wastes attempts; fail to the DLQ instead.
8. Page 6 wording: one replay absorbs the leftover 503.
9. Bypass scan should also catch `from urllib import request`, `ssl`, `smtplib`, `ftplib`.
10. Say whether the re-run reuses the Monitor.
