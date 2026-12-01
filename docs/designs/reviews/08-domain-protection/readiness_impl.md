# EGM implementation readiness review: spec 08 draft 1

Implementation Readiness, REVIEW: docs/designs/08-domain-protection.md. Question asked of each item: could I
write this code from the text alone?

**1. Major. No file list with Create / Modify**
- Scope: whole Design section.
- Finding: the spec names `health.py`, `_checks`, migration 008 and `release.yml` in passing, but not
  `cli/connect.py`, `email_sending/__init__.py` (new `domain_hash`, `suppress_hash`, provider reads),
  `.github/CODEOWNERS`, `.github/pull_request_template.md`, docs/email.md or docs/delivery.md.
- Guidance: add a Files table with each path marked Create or Modify.

**2. Major. The pause boundary and denominator are left to the implementer**
- Scope: lines 27-28.
- Finding: "Over 50 sends" and "Under 50 sends" leave exactly 50 undefined (code: `>= 50` uses rates,
  health.py:94). "Sends" is undefined: code counts `sent` and `drafted` only (health.py:34), while the daily
  limits count `sending`, `unknown`, `drafted`, `sent`. Whether a pause is per provider or per tenant is not
  stated (code: per provider). Which reason wins when both limits trip is not stated (code: bounces).
- Guidance: write the rule as a formula, with the status set and the key of the pause row.

**3. Major. "Marks earlier events as cleared" does not say how late-arriving events are handled**
- Scope: line 29.
- Finding: an implementer must choose between a row flag (code) and a time cut-off. The flag lets an event dated
  before the resume, synced after it, count (see critic_design finding 3).
- Guidance: specify a `resumed_at` cut-off on event time.

**4. Major. Event identity for manual events is unspecified**
- Scope: line 25 ("once each").
- Finding: synced events use `provider:kind:hash:created`; manual ones use `kind:hash:<now to the second>`
  (health.py:55), so recording the same bounce twice a few seconds apart counts twice toward the pause. The spec
  promises "once each".
- Guidance: define the manual id (for example kind + hash + UTC day) or say manual events are not de-duplicated.

**5. Minor. The sync contract is incomplete**
- Scope: lines 30-33.
- Finding: not stated: page size (500), page cap (20 pages, 10,000 per list, health.py:35-36), SendGrid offset
  paging vs Mailgun `paging.next`, which list maps to which kind (both providers' bounce lists map to
  `bounce_hard`, so `bounce_soft` only comes from `email-event`), what happens to entries without a time.
- Guidance: add a small table: provider, list, path, kind, timestamp field, paging.

**6. Minor. Release rules are implied, not stated**
- Scope: lines 38-39.
- Finding: tag format (`v<version>+<YYYYMMDD>.<sha7>`), the version source (pyproject), the idempotency rule
  (skip if a release ends in the short SHA, last 100 only), the job's token scope, and what happens to a commit
  whose ci run was cancelled by the next merge (ci concurrency cancels in progress) are only in the YAML.
- Guidance: state them, and say that a cancelled ci run means that commit is never released.

**7. Minor. Migration and rollback**
- Scope: line 35; migration 008; docs/delivery.md:49.
- Finding: `ALTER TABLE email_sends ADD COLUMN to_domain_sha256 TEXT` is valid on SQLite and Postgres (nullable,
  no default, so no rewrite). The spec does not say: old rows have NULL and are never counted toward the
  per-company limit; 007 can still be applied later because the runner applies any unapplied file in name order
  (warehouse.py:28-44); no index on `email_sends (tenant, to_domain_sha256, at)` or `email_events (tenant,
  to_sha256, kind, at)` is added; rolling back to an older tag silently drops the pause and domain checks.
- Guidance: add these four points; add the two indexes or say why not.
