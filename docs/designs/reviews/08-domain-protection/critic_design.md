# EGM critic design review: spec 08 draft 1

Design Critic, REVIEW: docs/designs/08-domain-protection.md and its implementation (commit ae2a8db).

I read the spec, the diff and the guard, and ran a probe against the real policy and an in-memory warehouse.
The findings below are the problems, most severe first.

**1. Major. The Mailgun read prefix `/v3/` lets the "suppressions" read GET almost any Mailgun API path**
- Scope: spec line 30-31; email_sending/__init__.py:259; core/__init__.py:92-97 (`_on_target`).
- Finding: GG7 matches by path prefix, so `suppressions -> /v3/` allows `GET /v3/domains/<d>/credentials`,
  `/v3/<d>/events` and `/v3/<d>/messages` (all probed: ALLOW). `_mailgun` also follows `paging.next` from the
  reply (health.py:166), so the path is partly chosen by the remote side. The SendGrid prefix `/v3/suppression/`
  is wider than the three lists too (`/v3/suppression/invalid_emails` is allowed), but stays inside suppressions.
- Recommendation: declare one read per list, or accept a narrower check: a target per list
  (`/v3/{domain}/bounces` etc., built from the validated `domain` setting via `base_for`/settings). Add a test
  that the guard refuses `GET /v3/domains/x/credentials` under `suppressions`.

**2. Major. At default limits any single complaint pauses the sender, and the rule is not monotonic**
- Scope: spec lines 27-28; health.py:94-97.
- Finding: with `daily_limit` 50 a sender can make at most 350 sends in 7 days, so "complaints > 0.1%" means one
  complaint pauses whenever sends >= 50 (probe: 350 sends, 1 complaint -> paused). Under 50 sends it takes 2.
  Sending more makes a pause easier: 49 sends and 4 hard bounces (8%) do not pause; the 50th send with 2 bounces
  (4%) does. The spec presents 0.1% as "well before the domain is hurt" without stating this effect.
- Recommendation: state the effective rule ("one complaint in 7 days pauses at normal volume") or use a count
  floor on both sides (for example: pause when complaints >= 2 AND rate > 0.1%, hard bounces >= 5 OR rate > 2%).

**3. Major. Resume clears rows, not time: a late-synced event from before the resume re-pauses**
- Scope: spec line 29 ("marks earlier events as cleared"); docs/email.md:169; health.py:111-117.
- Finding: `resume` sets `cleared = 1` on rows that exist at that moment. A provider-list entry dated before the
  resume, read by the next `email-sync`, is inserted with `cleared = 0` and counts (probe: resume, then one
  complaint dated 3 days earlier -> paused again). Sends from before the resume also stay in the denominator.
- Recommendation: store `resumed_at` on a pause-history row and count only events with `at > resumed_at`.

**4. Major. The pause is per provider, but reputation is per sending domain**
- Scope: spec line 21 and 28; __init__.py:296-299; health.py:91-108.
- Finding: turning SendGrid off and Gmail on for the same domain skips a SendGrid pause entirely; the new
  provider starts with no events. `email-event` records against whichever provider is on now (connect.py:176).
- Recommendation: key the pause on tenant (or on the `from` domain), or refuse to enable a provider while another
  is paused.

**5. Minor. Entries with no timestamp count as "now"**
- Scope: spec line 32; health.py:169-175 and record line 54.
- Finding: `_when("")` returns None and `record` stamps the event with the current time, so an old list without
  `created` can trip the pause, contrary to "an old list doesn't trip the pause". The first sync of an account
  that sent outside GTM Stack also counts provider-list entries against GTM Stack sends only.
- Recommendation: skip pause counting for entries without a timestamp; on the first sync, record but do not pause.

**6. Minor. The per-company limit uses the UTC day and the exact domain**
- Scope: spec line 22; __init__.py:303-312; docs/email.md:171.
- Finding: the day resets at 00:00 UTC (16:00 Pacific), so 3 sends at 15:59 and 3 at 16:01 reach one company
  within minutes. `sub.acme.com` and `acme.com` are separate "companies"; free-mail domains are one company.
- Recommendation: use a rolling 24 hours, or state the UTC reset in docs/email.md; document the subdomain rule.

**7. Minor. "Hashes only" is weak for domains**
- Scope: spec line 35-36; __init__.py:54-56.
- Finding: domain hashes are unsalted SHA-256 of a low-entropy value and can be reversed with a domain list.
- Recommendation: say "pseudonymous" in the spec, or use a per-tenant keyed hash (HMAC) in a later migration.

**8. Minor. Release workflow hardening**
- Scope: release.yml:22 and 45-48; docs/delivery.md:23.
- Finding: permissions are right (read at top, `contents: write` on the job, `persist-credentials: false`, SHA
  through `env`). But: the job does not check `workflow_run.head_repository` is this repository; the
  "already released" check reads only the last 100 releases and a 7-character SHA, and a `gh release list`
  failure (no pipefail inside `if`) reads as "not released"; the tag date is the release day, so a re-run on
  another day makes a second tag. delivery.md says a commit that failed any gate is never released, but release
  waits only for `ci`, not `security` or `codeql`.
- Recommendation: add `head_repository.full_name == github.repository`; look up the tag by commit
  (`git ls-remote --tags` / `gh api .../git/matching-refs`); fix the delivery.md sentence or gate on all three.
