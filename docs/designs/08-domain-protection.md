# Sending-domain protection and release on merge

Reviews: [reviews/08-domain-protection/](reviews/08-domain-protection/summary.md).

## Problem

Once live email is on, one bad list can put a business's sending domain in spam for everyone, customers included.
On main (Dec 1, 2026): bounces and spam complaints were never read back, so a hard-bounced address stayed
sendable; 50 messages a day could all go to one company; a whole domain couldn't be blocked; nothing stopped
sending when bounce or complaint rates climbed; and no rates were measured. Separately, nothing ran on merge, and
there was no pull request template or code owners file.

## Primary metric

Hard-bounce and spam-complaint rates over the last 7 days, kept under 2% and 0.1%: sending pauses itself before
either is crossed by more than one event.

## Goals

1. No message to a suppressed address, a blocked domain or subdomain, or while sending is paused.
2. Bounces, complaints and opt-outs suppress the address, read from the provider where it keeps a list.
3. Bounce, complaint, opt-out and reply rates reported for 7 and 30 days.
4. Every commit ci passed on main is published as a release with a checksum.

## Non-goals

Reading Gmail or Outlook mailboxes (needs read scopes the connectors don't request); provider webhooks (need the
hosted app's receive address); follow-up steps; send-time spacing and warm-up ramps.

## Design

### Before each message (`email_sending/__init__.py`, `_checks`, every mode)

| Check | Rule |
| --- | --- |
| Domain block | The recipient's domain or any parent with two or more labels is on `email_domain_blocks` |
| Pause | `email_pauses` has a row for the tenant (the whole business, every provider) |
| Fresh lists | Live mode through SendGrid or Mailgun needs an `email synced` event in the last 24 hours |
| `daily_limit` | Default 50 per sender per UTC day (unchanged) |
| `domain_daily_limit` | Default 3 per company in a rolling 24 hours. A company is `quality.dedupe.base_domain`; webmail has none and is exempt |

Drafts and sends count toward limits; previews don't. Both limits must be whole numbers from 1 to 10,000.

### Events and the pause (`email_sending/health.py`)

`record()` takes `bounce_hard`, `bounce_soft`, `complaint`, `unsubscribe` or `reply`. The event id is the
provider's entry (provider, kind, hash, time) or, entered by a person, kind + hash + UTC day, so each is taken
once. Hard bounce, complaint and opt-out suppress at once; 3 soft bounces in 30 days suppress.

The pause rule, over the last 7 days, counting distinct addresses GTM Stack sent or drafted to:
`count >= 2 and count / max(sends, 50) > limit`, with limits 2% (hard bounces) and 0.1% (complaints). It leaves
out events dated before the last resume, events cleared by it, and list entries with no usable time (stored with
`cleared = 1`). `resume()` is a person's step: it deletes the pause and clears every event so far.

### Reading the provider's lists (`sync`, read-only)

| Provider | Lists (guard operation: path) | Kind | Time field | Paging |
| --- | --- | --- | --- | --- |
| SendGrid | `bounces`, `complaints` (`/v3/suppression/spam_reports`), `unsubscribes`, each under `/v3/suppression/` | hard bounce, complaint, opt-out | `created` (Unix seconds) | `offset`, 500 a page |
| Mailgun | `/v3/{domain}/bounces`, `/complaints`, `/unsubscribes` | the same | `created_at` (RFC 2822) | `paging.next`, which must stay on the same path |

Each list is read up to 1,000 pages (500,000 entries); a longer one turns live sending off. The guard allows each
operation its own path only; `Provider.policy` fills `{domain}` from the connection's validated settings. A
finished read logs `email synced`.

### Commands (`make integrations ARGS="..."`)

| Command | Does |
| --- | --- |
| `email-sync` | Reads the enabled provider's lists |
| `email-event KIND EMAIL` | Records one event |
| `email-health` | Sends and each kind with its rate, 7 and 30 days, to two decimals |
| `block-domain DOMAIN` | Blocks a domain and its subdomains |
| `resume` | Ends a pause |

### Storage (`008_email_protection.sql`)

`email_sends.to_domain_sha256` (the company hash; NULL for webmail), `email_events`, `email_domain_blocks`,
`email_pauses` (one row per tenant), and indexes for the per-company count and the event counts. 007 is the CRM
sync branch's; the runner applies files by name, so 007 may run after 008, and neither depends on the other.
Hashes are pseudonymous: a hash of a known address or domain can be matched.

### Release on merge (`.github/workflows/release.yml`)

On `workflow_run` of `ci` (success, a push, this repository, main), confirm the tested commit is on main, fetch its
source archive and version through the API (nothing from the commit is checked out or run), write `SHA256SUMS`,
and publish a GitHub Release with `gh` (already on the runner). The tag is
`v<pyproject version>+<commit date, UTC>.<short commit>`, so a re-run finds the release and stops. The version is
not bumped automatically, so tags sort by date, not by SemVer. The job alone gets `contents: write`.

### Review process

`.github/pull_request_template.md` (Objective, What shipped, Results, Verified, Known limits, Safety) and
`.github/CODEOWNERS` (every path). Enforcement is the branch rule on main, set by the owner.

## Files

| File | Change |
| --- | --- |
| `src/gtm_stack/email_sending/__init__.py` | the checks above, `company_hash`, `suppress_hash`, exact read paths |
| `src/gtm_stack/email_sending/health.py` | new: events, pause, resume, blocks, sync |
| `src/gtm_stack/connections/__init__.py` | `Provider.policy` fills `{setting}` paths |
| `src/gtm_stack/cli/connect.py` | the five commands |
| `src/gtm_stack/data/migrations/008_email_protection.sql` | new |
| `.github/workflows/release.yml`, `pull_request_template.md`, `CODEOWNERS` | new |
| `docs/email.md`, `docs/delivery.md` | operating guide; what runs on PR, merge, schedule |
| `tests/email_sending/test_mail_health.py`, `tests/repo/test_delivery.py` | new; `test_mail.py`, `test_warehouse.py` updated |

## Known limits

- Two concurrent runs can both pass a limit once (as `daily_limit` already can).
- SendGrid blocks, invalid emails and group unsubscribes aren't read; Mailgun bounces all count as hard.
- Each sync re-reads lists from the start; paging by date comes when a daily read takes more than a few minutes.
- Events are matched to sends by address, and count in the week they arrived.
- Rolling back to an older tag drops the pause and block checks.
- A cancelled ci run on main (a newer merge replaced it) means that commit gets no release.

## Tests

100% line and branch coverage. Negative tests for each refusal: bad limits, bad domains, bad events, a stale list,
a provider with no list, a key without read access, the guard refusing other paths, a next page that leaves the
list, odd provider replies, the page cap, resume with no pause, and a pre-resume event synced later.
