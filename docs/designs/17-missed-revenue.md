# Missed revenue list

Status: built. Builds on [06 CRM connectors](06-crm-connectors.md) and [12 CSV import](12-csv-import.md). How to use it:
[missed-revenue.md](../missed-revenue.md).

## Problem

A business's CRM holds deals that went quiet, lost deals whose reason may have passed, and leads nobody called. Nobody has
the time to look for them, and a CRM's own views don't put the three together or say why each one is there.

## Primary metric

**No row marked ready that a person would be wrong to call, and no value that isn't the CRM's own.**

## Decisions

1. **One set of rules over the warehouse** (`gtm_stack.revenue`), so HubSpot, Salesforce and CSV files get the same list.
   The connectors read activity dates, owners, currency and people who may be leads (migration 016, table `leads`: hashes
   only, no names).
2. **Silence needs proof.** An activity date that is there but can't be read is kept as `unreadable`, never as empty. When
   no deal in the copy has one at all, each row says so. A doubt puts a row under Check First and out of the totals.
3. **A company is one company**: approved merges and safe duplicates count together. A company that only may be the same
   is a reason to check.
4. **A person is one person**: two records with one address are judged by both. A phone number stands for a person only
   when there is no address, because a whole office can share one.
5. **A no holds.** Anything but a no in a do-not-call or opted-out field counts, and so does a stop by address, phone
   number or LinkedIn page.
6. **Leads are optional in Salesforce.** An integration user set up before this may not read them. The import then goes on
   and says so. Any other error still stops it.
7. **Every record is counted**, on the list or under a reason it was left out.
8. **The first listing is kept** (`revenue_listed`, in the business's own database, which an import doesn't replace), so
   results can be compared with how a deal stood before anyone called.

## Tests

- 48 kinds of wrong row, 5 of each, in `tests/revenue/test_revenue.py`.
- `tests/revenue/stress.py`: random CRMs written in each system's own format, read by the real connector and compared with
  a list worked out separately. 960 run in CI, with 12 planted bugs it has to notice.

## Not built

Writing to the CRM, sending, scoring a winner, call tasks and a web page. The easy page will show this list.
