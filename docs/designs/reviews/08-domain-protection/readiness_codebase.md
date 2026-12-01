# EGM codebase details review: spec 08 draft 1

Codebase Details, REVIEW: docs/designs/08-domain-protection.md against the diff vs origin/main.

Checked and accurate: `_checks` runs the domain block, the pause and `domain_daily_limit` (default 3) in all
modes (__init__.py:296-312); both limits are validated 1-10,000 for every provider, Mailgun via `_mailgun_check`
(__init__.py:89-91, 99-100); `record()` kinds and primary key (008:11-19); immediate suppression and 3 soft
bounces in 30 days (health.py:62-69); thresholds 2% / 0.1% / 5 / 2 (health.py:31-33); SendGrid and Mailgun list
paths (health.py:134-136, 153); `email-health` for 7 and 30 days (connect.py); release on `workflow_run` of ci,
push, success, tested SHA, `git archive` + `SHA256SUMS` via `gh`. Every SQL statement in the diff filters on
`tenant`. No table or event stores an address or domain in plain text; audit records drop query strings.

**1. Blocker. The spec's "declared reads" for Mailgun do not match the declaration in code**
- Scope: spec line 30-31; __init__.py:259.
- Discrepancy: the spec lists three Mailgun paths; the code declares `suppressions -> /v3/`, which allows GET to
  every `/v3/...` path (probed: `/v3/domains/<d>/credentials` ALLOW). A reader inherits a false belief about what
  the key may read.
- Fix: narrow the declaration, or state the real prefix in the spec. Same for SendGrid (`/v3/suppression/`).

**2. Major. docs/email.md:169 says "Events before the resume no longer count"**
- Scope: docs/email.md:169; health.py:116.
- Discrepancy: the code clears existing rows, not earlier times; an older entry synced after the resume counts.

**3. Major. docs/delivery.md:23 says "A commit that failed a gate is never released"**
- Scope: docs/delivery.md:21-23; release.yml:6-10, 22.
- Discrepancy: release waits for `ci` only. `security` (secret scan) and `codeql` run alongside and do not block.

**4. Minor. Spec line 19 says `email_sending` "uses `connections` only"**
- Scope: health.py:24-26.
- Discrepancy: health.py also imports `core.client` (`CallFailed`, `Client`), as `__init__.py` already does.

**5. Minor. Undocumented constants and behaviour**
- Scope: health.py:34-36, 55, 169-175; connect.py:173-177.
- Discrepancy: not in the spec: `DELIVERED = ("sent", "drafted")` as the rate denominator; `PAGE, MAX_PAGES =
  500, 20`; the manual event id `kind:hash:<second>`; `_when` returning None (event stamped "now"); the CLI
  acting on the first enabled email provider and printing the pause after every protection command;
  `suppress_hash` and `domain_hash` as new public helpers.

**6. Minor. Tests miss three boundaries the spec relies on**
- Scope: tests/email_sending/test_mail_health.py:219-283.
- Discrepancy: no test at exactly 50 sends; no test of a pre-resume event synced after a resume; no test that
  the guard refuses a non-list Mailgun GET (it would fail today); no test of the UTC day rollover for
  `domain_daily_limit`.

**7. Nit. Release tag with `+`**
- Scope: release.yml:37; docs/delivery.md:23, 45.
- Discrepancy: `+` is legal in git tags and GitHub releases, but SemVer ignores build metadata in ordering, so
  every release of 0.1.0 has equal precedence; the spec does not mention the version is never bumped.
