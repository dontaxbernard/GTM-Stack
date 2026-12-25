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
2. **Silence needs proof.** An activity date that is there but can't be read is kept as `unreadable`, never as empty. A
   deal with none is one to check first, whatever the other deals have. A doubt puts a row under Check First and out of the totals.
3. **A company is one company**: approved merges and safe duplicates count together. A company that only may be the same
   is a reason to check, and so is a second open deal of the same amount: the same money must not count twice. A lost deal
   closed as a duplicate or a test says what the record is, not what the customer said, so it hides nothing.
4. **A person is one person**: two records with one address are judged by both. A phone number makes two records one
   person only when one of them has no address, because a whole office can share one.
5. **A no holds.** Anything but a no in a do-not-call or opted-out field counts, and so does a stop by address, phone
   number or LinkedIn page, or a deal lost because they asked. It counts for deals as well as leads, on every record of the
   person. When everyone at a company said no, its deals are left out; when someone did, they are checked first. When no
   do-not-call field was read, the command warns.
6. **Leads are optional in Salesforce.** An integration user set up before this may not read them. The import then goes on
   and says so. The same holds for the activity and do-not-call fields on the other objects: each is asked for by itself
   once a query is refused, so only the ones that are hidden are left out. A lead whose do-not-call or email opt-out is
   hidden is read for the cleanup but never listed here. Any other error still stops
   it, and so does a sync that didn't finish.
7. **Free text stays in the CRM.** The file has a kind of reason, never the words.
8. **Every record is counted**, on the list or under a reason it was left out.
9. **The first listing is kept** (`revenue_listed`, in the business's own database, which an import doesn't replace), so
   results can be compared with how a deal stood before anyone called.

## Tests

- 73 kinds of wrong row, 5 of each, in `tests/revenue/test_revenue.py`.
- `tests/revenue/stress.py`: random CRMs written in each system's own format, read by the real connector and compared with
  a list worked out separately. 960 run in CI, with 21 planted bugs it has to notice.

## Not built

Writing to the CRM, sending, scoring a winner, call tasks and a web page. The easy page will show this list.
