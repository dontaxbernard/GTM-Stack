# EGM review of spec 08: findings

Four fresh reviewers (design critic, structural, implementation readiness, codebase details) read
docs/designs/08-domain-protection.md and the code at ae2a8db. Reports: critic_design.md, critic_structural.md,
readiness_impl.md, readiness_codebase.md. No code was changed.

Checked and fine: every new SQL statement is scoped by `tenant`; no address or domain is stored in plain text
(hashes in all tables, event ids and pause reasons; audit drops query strings); migration 008's `ALTER TABLE ...
ADD COLUMN ... TEXT` is valid on SQLite and Postgres; release.yml keeps the token read-only at the top, grants
`contents: write` to the job only, passes the SHA through `env` and does not persist credentials.

| Severity | File:line | Issue | Suggested fix |
| --- | --- | --- | --- |
| blocker | src/gtm_stack/email_sending/__init__.py:259; spec 08:30-31 | Mailgun read `suppressions -> /v3/` allows GET to any `/v3/...` path (probed: `/v3/domains/<d>/credentials`, `/v3/<d>/events` ALLOW), and `_mailgun` follows the server's `paging.next` path (health.py:166). The spec claims three list paths. | Declare one read target per list (`/v3/{domain}/bounces|complaints|unsubscribes`) or check the path in `_mailgun`; add a guard-refusal test. |
| major | src/gtm_stack/email_sending/__init__.py:254 | SendGrid prefix `/v3/suppression/` is wider than the three lists (e.g. `invalid_emails`, groups). | Declare the three paths; state the real prefix in the spec. |
| major | src/gtm_stack/email_sending/health.py:111-117; spec 08:29; docs/email.md:169 | Resume flags existing rows; an event dated before the resume but synced after it is uncleared and re-pauses (probed). | Store `resumed_at`; count only events with `at > resumed_at`. |
| major | src/gtm_stack/email_sending/health.py:94-97; spec 08:27-28 | With default `daily_limit` 50 (max 350 sends/7 days) one complaint pauses whenever sends >= 50, but under 50 it takes 2; 49 sends + 4 bounces passes, 50 sends + 2 bounces pauses. Exactly 50 is undefined in the spec ("over"/"under"). | Add a count floor to the rate rule (e.g. complaints >= 2 and > 0.1%), define the 50 boundary, state the effective rule. |
| major | src/gtm_stack/email_sending/__init__.py:296-299; health.py:91-108 | Pause is per provider; switching provider on the same sending domain skips it. | Key the pause on tenant or `from` domain, or refuse enabling a provider while another is paused. |
| major | src/gtm_stack/email_sending/health.py:55; spec 08:25 | Manual event id is `kind:hash:<now to the second>`, so the same bounce recorded twice counts twice, despite "once each". | Use kind + hash + UTC day for manual ids, or document it. |
| major | docs/delivery.md:23; .github/workflows/release.yml:6-10,22 | "A commit that failed a gate is never released", but release waits only for `ci`, not `security` or `codeql`. | Reword, or gate release on all three. |
| major | docs/designs/08-domain-protection.md (whole) | Missing Primary metric, Goals, Known limits; Problem/Non-goals renamed; no Files list with Create/Modify. | Add the sections and a Files table (incl. connect.py, CODEOWNERS, PR template, docs). |
| major | docs/designs/08-domain-protection.md:17-39 | Domain protection and release on merge share one Design section; release has no heading; CODEOWNERS/PR template not designed anywhere. | Split into H3 sections or two specs. |
| major | docs/designs/08-domain-protection.md:28 | Line starts with `> 0.1%`, which renders as a block quote inside the list item. | Reflow, or write "more than 0.1%". |
| minor | src/gtm_stack/email_sending/health.py:169-175, 54 | An entry with no/unparsable `created` is stamped "now", so an old list can trip the pause; first sync counts outside sends' bounces against GTM Stack sends only. | Do not count untimed entries toward the pause; no pause on first sync. |
| minor | src/gtm_stack/email_sending/__init__.py:303-312; docs/email.md:171 | Per-company limit resets at 00:00 UTC (16:00 Pacific): 6 sends to one company within minutes; subdomains count as separate companies; free-mail domains as one. | Rolling 24 h, or document the UTC reset and the exact-domain rule. |
| minor | src/gtm_stack/email_sending/__init__.py:54-56; spec 08:35-36 | Domain hashes are unsalted SHA-256 of low-entropy values, reversible with a domain list. | Call them pseudonymous; consider a per-tenant HMAC later. |
| minor | .github/workflows/release.yml:22 | No check that `workflow_run.head_repository` is this repository (event == push mitigates). | Add `head_repository.full_name == github.repository`. |
| minor | .github/workflows/release.yml:37, 45-48 | Idempotency checks only the last 100 releases by 7-char SHA; a `gh release list` failure inside `if` reads as "not released"; tag date is the run date, so a re-run another day makes a new tag. | Look up an existing tag pointing at `$SHA` (`gh api .../git/matching-refs` or `git ls-remote --tags`); fail on lookup error; use the commit date. |
| minor | .github/workflows/release.yml:37; spec 08:38-39 | Tag format, version source, idempotency rule and "a cancelled ci run is never released" (ci cancels in progress on main) exist only in YAML. `+` is valid but SemVer ignores build metadata, so all 0.1.0 releases tie. | State these in the spec; note the version is not bumped. |
| minor | src/gtm_stack/data/migrations/008_email_protection.sql:4, 8-19 | No index for the per-message count on `email_sends (tenant, to_domain_sha256, at)` or for `email_events (tenant, to_sha256, kind, at)`; old rows have NULL domain; 007 applies later out of order; rollback drops the checks silently. | Add the indexes or justify; document the four points. |
| minor | spec 08:30-33; health.py:35-36 | Sync contract (page size 500, 20-page cap, offset vs `paging.next`, both bounce lists map to `bounce_hard`, soft bounces manual only) is not in the spec. | Add a provider/list/path/kind/timestamp/paging table and a Known limits entry. |
| minor | spec 08:21-33 | `email-sync`, `block-domain`, `resume` commands and `cleared`, `DELIVERED` (sent + drafted as denominator) are not defined. | Add a command table and define the denominator. |
| minor | spec 08:19; health.py:24-26 | "uses `connections` only" but health.py imports `core.client`. | Reword. |
| minor | tests/email_sending/test_mail_health.py:219-283 | No tests at exactly 50 sends, for a pre-resume event synced after resume, for a refused non-list Mailgun GET, or for the UTC day rollover. | Add them. |
| minor | spec 08:1, 46-50 | Title form differs from the series; Tests names no files; no link to this review. | Align title, name test files, link `reviews/08-domain-protection/`. |

## Resolution (same PR)

Fixed: exact read paths per list (Mailgun `{domain}` filled from settings) and the next page held to its list;
pause for the whole business; resume clears by date and by flag; manual events once per address, kind and day;
pause rule `count >= 2 and count / max(sends, 50) > limit`, counting only addresses GTM Stack emailed; untimed
entries never count; rolling 24-hour per-company limit by registrable domain, webmail exempt; blocks cover
subdomains; indexes; release tag from the commit date, `gh release view` check, same-repository guard; docs say
release waits on `ci` only; spec rewritten with metric, goals, tables, files and limits. Deferred items are in the
spec's Known limits.
