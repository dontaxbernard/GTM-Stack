# Design Critic report

Target: docs/designs/03-reliability.md (draft 1), lines 1-292.

Verified: ran `sample_data.generate()`: 400 October rows; 402 rows over 9 pages, bad rows on pages 3 and 7, 249 good rows on pages 2, 3, 5, 6, 8; 3,000 touches, first 70 by id have real-account contacts; one campaign id; 6,000 unique email hashes; R3 = 9/21 = 0.43.

## Blocker
1. The "before" baseline does not match the schema: `touch_id` is a primary key, so a `wh-<event_id>` redelivery fails rather than doubles, and malformed or contact-less events cannot land as touches. Run a real baseline or drop the claims.

## Major
2. The guard records the real URL but does not check it: `list_campaigns` to any path or host is allowed, so the live proof's "any other call is refused" is false. Declare host and path per operation and refuse a mismatch (GG7).
3. `plants=False` data already holds the 2026-11-01 billing rows, so a clean pull inserts 0, not 400. State expected rows per case.
4. Page 8 is a 404 (permanent) yet replay recovers it. Script the outage as 503s; keep 404 permanent.
5. DLQ is one JSON file rewritten per `put` with no lock; concurrent writers lose items. Name it as a shortcut or move it.
6. Webhook receiver fails open on an empty secret; needs case-insensitive headers, ASCII-digit timestamp, a body size cap before HMAC.
7. DLQ contents for refusals at steps 2-5 unspecified. Store reason, body SHA-256 and `event_id`, never the raw body.
8. `with_retry` has no Retry-After input; capping at 30 s retries before the server's wait. Fail the attempt above the cap.
9. Step 5 checks the contact exists but not its account (60 orphan contacts in the sample). Refuse `orphan contact`.
10. Alternatives lack trade-offs and miss DLQ storage, webhook auth and the dedupe key.

## Nit
11. `webhook_events` PK should be `(system, event_id)`. 12. Page 6 wording. 13. `headers` mutable default; state the verifying TLS context.
14. Say what happens above the 10 MB cap. 15. Say whether the 6 redeliveries are `email_sent` copies.
