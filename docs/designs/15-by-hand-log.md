# LinkedIn and calls by hand, and totals per version

Status: draft 2, after review. Builds on [14 Each lead's own emails](14-per-lead-copy.md).

## Problem

A campaign runs over LinkedIn, email and the phone, but GTM Stack sees only email. It can't tell that someone answered on
LinkedIn, so it would email them anyway, and it can't say how each test version did.

**Internal customer:** the person who runs outbound for the business.

## Primary metric

**No email, note or call to someone who answered or asked to stop on any channel, and no count shown as 0 that nobody
looked for.**

## Goals

1. `make by-hand list` shows today's LinkedIn notes and calls from the latest plan, at a terminal only. It never opens
   LinkedIn or dials. Calls need `GTM_CALLS_MODE=live`.
2. `log` records an event per person and channel (`outreach_log`, migration 013: address hashes, no text). An answer from
   anyone listed or emailed is taken, even when it can't be counted for a version. An address nobody contacted, or a day
   before the first contact, is refused. A stop is always taken.
3. The block is in the one check every email passes, and again just before it is sent.
4. `sent` keeps the person's test version for good and starts the `[after]` wait.
5. People who got a note are emailed only while LinkedIn was marked checked in the last 24 hours.
6. `results` and the `campaign_metrics` tool count people per version by first contact on that channel. An unchecked
   count is left out for both versions. Nothing compares versions.
7. The tool runs locally over standard input and output, for one business fixed at launch, on a read-only database, in
   plain Python with no new library.
8. Erasing a person deletes their log; offboarding deletes the business's.

## Formats agreed with the GTM Engine

`campaign_ref` is `<test>:<channel>` (email, linkedin, phone), up to 64 characters with no spaces. LinkedIn adds
`connection_requests_sent` and `connection_requests_accepted`; phone has `calls`, `connects` and `meetings`, and no
replies. `delivered` is left out: the Engine works it out from bounces.

## Known limits

In [by-hand.md](../by-hand.md#known-limits).

## Tests

`tests/cli/test_by_hand.py`: 12 kinds of planted bad rows among 10 good ones, 11 planted wrong entries, and every answer
on every channel.
