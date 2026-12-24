# New CRM problems since the last check

Status: draft 2. Builds on [07 CRM sync](07-crm-sync.md) and [01 Duplicate detection](01-duplicate-detection.md).

## Problem

A cleaned CRM gets dirty again a record at a time. The merge list and the list of records to fix show everything that is
wrong, so the three that went wrong this week are lost among hundreds already known.

**Internal customer:** whoever keeps the business's CRM.

## Primary metric

**Every new problem listed once, and no old one called new.** A false alarm costs as much as a miss: after a few, nobody
reads the list.

## How it works

1. It reads the warehouse a sync or import left. It makes no call and has no write.
2. `last_check.json` keeps the open problems with the day each was first seen, the groups of duplicates, and `history`:
   new, fixed and gone per day and kind (duplicates, missing, wrong). Per company it keeps a hash of the website and how
   many contacts, deals and deals with an amount it has. No names or addresses. A SHA-256 over it catches a cut or an edit.
3. New means first seen in the last N days, not since the last run, so a second run or a crash hides nothing. The list is
   written before the file that remembers.
4. Duplicates are groups, not pairs, because the record to keep changes when a contact moves. A group of n counts n - 1.
   When groups join, the smaller joins the larger; when the first record leaves, the longest there takes its place.
5. open before + new - fixed - gone = open now, on every run. The stress test holds it to that.
6. It refuses a failed, part-way, old or restored read, and a loss over a tenth and 5 records at once, or of all. It
   looks at what was there and is gone (companies, their fields, contacts, deals, links, amounts), never at how many
   problems there are: 40 deals getting old at once is news. Contacts and deals of a deleted company are left out, and a
   company merged into another of its group is a cleanup, not a loss.
7. Rows with no id go by website and name (contacts: address hash). Ones that hold the same are counted, not told apart.
8. HubSpot gives a merged company a new id, so a company that comes back under another id is matched by its website and
   keeps its history. Without this the cleanup would set off its own false alarms.
9. Erasing a person drops their entries; offboarding deletes the folder.

## Not built

- Fixes. They go through the merge list and the CRM cleanup, with a person's yes.
- Alerts by email or chat: the health record is what a scheduler reads.

## Tests

`tests/quality/test_new_problems.py`: 14 planted problems, each named once and then closed.
`tests/quality/test_watch_stress.py`: random CRMs against a second bookkeeper, and odd records against rules that must
always hold. It also makes CRMs change in ordinary ways and then lose part of a file or column, and the loss must be
refused exactly when it is past the limits. `tests/cli/test_crm_watch.py`: files, refusals, crash, erasure.

| Stress run, on made-up CRMs | Cases | Checks | Wrong |
| --- | --- | --- | --- |
| One change at a time, against the second bookkeeper | 500,000 | 1,748,547 | 0 |
| Odd and nearly matching records | 250,000 | 2,250,000 | 0 |
| Ordinary changes, then a loss | 250,000 | 500,000 | 0 |
| Whole commands: CSV files, import, check | 878 | 2,634 | 0 |

A case is one CRM taken through 2 to 10 checks. The loss row is a second run: the first had 2 of 250,000 wrong, where
contacts had just moved to a company that then went. The check was right to refuse; the test expected otherwise.

What broke on the way, and is fixed: 31% of the odd cases gave a false alarm when a contact moved between duplicates;
20,000 records on one website took minutes; rows that hold the same swapped places.
