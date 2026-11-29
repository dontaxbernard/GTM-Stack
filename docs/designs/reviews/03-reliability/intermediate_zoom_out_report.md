# Intermediate Zoom Out report (Stage 8)

Target: docs/designs/03-reliability.md (draft 2), full file.

Verdict: draft 2 fixes all draft-1 Blockers (content-keyed DLQ, one name `plan`, every DLQ reason listed, "before" numbers with assumptions). Still small; reuses `with_retry`, `DeadLetterQueue`, `dq_checks`, `warehouse.load`. Some fixes created contradictions.

## Blocker
None.

## Major
1. "Lost" is defined as neither in the warehouse nor the DLQ, so the 3 forged deliveries are "lost". Define lost over authenticated records; forged ones are accounted for by R5.
2. The body-size check runs before `verify` and dead-letters, so anyone can grow the DLQ with oversized bodies. Count it like forged deliveries.
3. A second `make reliability` fails: the step writes `out/warehouse.db` and `--only reliability` skips the rebuild, so Build 2 picks 5 new contacts and the touch count becomes 70. Rebuild the warehouse whenever `reliability` runs.
4. SonarQube, which the owner asked for, is declined as out of scope; record the decision or name the smallest local option.

## Nit
1. GG7 order: doc says after GG2, code checks after GG3. 2. State campaign, arm and `at` for `sent_to` events.
3. Say where the clean run's `sent_to` comes from. 4. DLQ glossary "kept until replayed" vs never-replayed items.
5. Client: record before returning. 6. Pin the `email_replied` event's campaign and contact. 7. Pin a Semgrep version. 8. Section 1 repeats the Interface.

Verified: 400 October rows, none for November in planted data, 400 in clean; bad rows on pages 1 and 7; 200 good rows on pages 2, 3, 5, 6; first 60 qualifying touches are `tch-00000`-`tch-00059`; R3 = 9/20; GG7, Retry-After and DLQ content key already in code; demo rebuilds only when the warehouse is missing.
