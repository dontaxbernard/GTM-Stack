# Outbound send: a person approves the day's first emails, and exactly those go out

Status: draft 2, after review ([what changed](reviews/10-outbound-send/summary.md)). Builds on [02 Signal outbound](02-signal-outbound.md), [07 CRM sync](07-crm-sync.md) and
[08 Domain protection](08-domain-protection.md).

## Problem

`outbound-run` writes each lead's emails into a plan, and `email_sending` can send one message behind limits, opt-outs
and a pause. Nothing joins them, so a rep copies the emails out by hand. An email can't be unsent, so the join has to
make sure a person saw every message, nobody who opted out gets one, and nobody gets one twice.

**Internal customer:** the person who runs outbound for the business.

## Primary metric

**No surprise emails:** every email that leaves was on screen in full, with its recipient, when a person typed the size
of the batch, and each goes out at most once.

## Goals

1. `make outbound-send TENANT= CRM= [ARGS="--only ACCOUNT_ID --skip ACCOUNT_ID"]` reads the latest plan, best score
   first. Plan and sync at most 24 hours old, and the plan made for this business: opt-outs, limits and past sends are
   kept per business.
2. Each lead is checked against the latest sync: contact still on the account, account not merged, deleted, or in an
   open or won deal, copy checks pass.
3. The address and the CRM's own email opt-out are read from the CRM at that moment, read-only. The address must match
   the hash the sync stored. An unreadable opt-out refuses the run.
4. Every `email_sending` check runs before the person is asked, counting the emails already chosen against the daily and
   per-company limits, and again for each message as it goes.
5. One address gets one email in 30 days (outbound's touch cooldown), whatever contact record it comes from.
6. **Approval.** Shown in full at a terminal, then `yes <count>`. No terminal, preview mode or the kill switch: nothing is
   asked. The guard's approver allows one send per email shown, for that operation only (GG6). An answer after an hour is
   refused.
7. The message id is `<account>.<contact>.0`; claimed before the call: once, ever.
8. The batch stops on a lost answer, or on a refusal that isn't about the one message (anything but HTTP 400 or 422, or a
   second in a row), and
   when the provider is turned off or reconnected while it runs.
9. One run at a time, by a file lock, because the limits are read and then spent.
10. A record of the plan, ids, outcomes, approver and guard decisions, written even after a crash; an email whose call
    was cut off is on it as unknown. Addresses appear only on the
    terminal.

## Non-goals

Follow-ups (next change), sending on a schedule without a person, editing copy, reading replies, writing the send to the
CRM.

## Design

`cli/outbound_send.py` holds the flow. `crm.hubspot.recipients` and `crm.salesforce.recipients` read addresses through
`read_only_client`. HubSpot: one `GET /crm/v3/objects/contacts/<id>` each, properties `email` (as mapped) and
`hs_email_optout`. Salesforce: one SOQL query per 100 ids, `Email` and `HasOptedOutOfEmail`. `Mailer.check` runs the send
checks without claiming anything. No new write, POST read, table or setting. Showing and sending happen in one process,
so what was approved is held in memory and nothing about it needs storing.

## What follow-ups will need

The record names the plan, whose copy is in `runs/<time>/`. Then: the 30-day rule exempt within one sequence, a stop on
any reply (and proof replies were checked), only after `sent` (a draft may never have gone), and real threading.

## Known limits

- A contact is never sent a second first email, even for a new signal months later, or after a draft is deleted.

- An opt-out recorded in the CRM between the screen and the send is missed (an hour at most).
- No wait between messages.
- The typed yes proves a terminal, not a person, as in spec 09.
- Reply shapes are from each vendor's documentation until the first live run.

## Tests

`tests/cli/test_outbound_send.py` and `tests/crm/test_crm_connectors.py`, on fake HubSpot, Salesforce and Gmail.
