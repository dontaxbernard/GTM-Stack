# Follow-ups: day 3 and day 7, approved like the first email

Status: draft 2, after review ([what changed](reviews/11-follow-ups/summary.md)). Builds on [10 Outbound send](10-outbound-send.md).

## Problem

A sequence has three emails, and only the first is sent. A follow-up to someone who already answered does more harm than
none, and GTM Stack can't read the mailbox.

**Internal customer:** the person who runs outbound for the business.

## Primary metric

**No follow-up after an answer:** none goes to a contact with a recorded reply, opt-out or deal, and none goes out unless
a person marked the replies recorded in the last 24 hours.

## Goals

1. `make outbound-send ... ARGS=--follow-ups` sends the follow-ups due now through everything spec 10 has: checks against
   the sync and the CRM's opt-out, limits, full display, typed yes, stop rule, record.
2. A first email that was **sent** starts a sequence: one `email_sequences` row (migration 011) with the planned lead and
   the address's hash. A draft starts none.
3. A step is due its planned gap after the step before it was sent, so two never bunch up after a late day.
4. A sequence stops on a reply or soft bounce (checked again before each send), an unknown or drafted step, a changed
   address or provider, or 30 days.
5. `replies-checked` marks the replies recorded, like `opt-outs-checked`.
6. Message ids are `<account>.<contact>.<day>`, so each step goes out once.
7. Erasing a person deletes their sequence; offboarding deletes the business's.
8. The day 3 subject no longer starts with "Re:", which would claim a conversation that isn't there.

## Known limits

- No threading: that needs the first email's Message-ID, which Gmail only gives with permission to read the mailbox.
- A reply counts once a person records it.
- First emails sent before this change have no sequence.

## Tests

`tests/cli/test_outbound_send.py`, `tests/data/test_lifecycle.py`.
