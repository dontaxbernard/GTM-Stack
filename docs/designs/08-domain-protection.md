# 08. Sending-domain protection and release on merge

## Objective

Keep a business's sending domain out of spam once live email is on, and measure what sending does. Ship every
change that passed the gates as a versioned release.

## Gaps on main (Dec 1, 2026)

- Bounces and spam complaints were never read back. A hard-bounced address stayed sendable.
- No limit per recipient company: 50 messages a day could all go to one domain.
- No way to block a whole domain (customers, partners, competitors).
- Nothing stopped sending when bounce or complaint rates climbed.
- No bounce, complaint, opt-out or reply rates.
- Nothing ran on merge. No pull request template or code owners.

## Design

`email_sending` (connector layer; uses `connections` only, as today).

1. **Before each message** (`_checks`, all modes): the domain-block list, a pause on the sender, and
   `domain_daily_limit` (default 3) sends per recipient domain per UTC day. Drafts and sends count, previews don't,
   the same rule as `daily_limit`. Both limits are validated as whole numbers from 1 to 10,000.
2. **Events** (`email_sending/health.py`): `record()` takes `bounce_hard`, `bounce_soft`, `complaint`,
   `unsubscribe` or `reply`, once each (primary key on tenant, provider, event id). Hard bounce, complaint and
   opt-out suppress at once; 3 soft bounces in 30 days suppress.
3. **Pause**: after each event, the last 7 days are checked. Over 50 sends: hard bounces > 2% or complaints
   > 0.1%. Under 50 sends: 5 hard bounces or 2 complaints. The pause is a row in `email_pauses` and an
   integration event; `resume()` is a person's step, and marks earlier events as cleared so they don't re-pause.
4. **Sync** (read-only): SendGrid `/v3/suppression/{bounces,spam_reports,unsubscribes}` and Mailgun
   `/v3/{domain}/{bounces,complaints,unsubscribes}` through the guarded client as declared reads. Entries keep
   their own timestamps, so an old list doesn't trip the pause. Gmail and Outlook have no list: a person records
   events with `email-event`.
5. **Report**: `email-health` prints sends and each event kind with its rate, for 7 and 30 days.
6. **Storage**: migration `008_email_protection.sql` (007 is reserved by the CRM sync branch). Recipients and
   domains are hashes only.

Release on merge: `release.yml` runs on `workflow_run` of `ci` (success, push, main), checks out the tested SHA,
and publishes `git archive` plus `SHA256SUMS` as a GitHub Release with `gh` (already on the runner). No new tools.

## Not in scope

Reading Gmail or Outlook mailboxes for bounces and replies (needs read scopes the connectors don't request);
provider webhooks (need the hosted app's receive address); sending follow-up steps; send-time spacing.

## Tests

100% line and branch coverage, with negative tests for each refusal: bad limits, bad domains, bad events,
duplicates, a provider with no list, a key without read access, odd provider replies, the page cap, and resume
with no pause.
