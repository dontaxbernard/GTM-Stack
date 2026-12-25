# Undo a merge: bring the merged-away record back, and say plainly what doesn't return

Status: design only, nothing built. Builds on [16 CRM cleanup](16-crm-cleanup.md), after the change that lets one cleanup
merge everything approved and the one that adds a manager's approval, both of which it uses.

## Problem

A cleanup merges two records that turn out to be two people. The saved files hold everything the second one said, but
today somebody has to rebuild it by hand, link by link. The business wants to press Undo.

**Internal customer:** the person at the business who answers for its CRM, and the manager who approves merges.

## Primary metric

**Two records again, nothing lost, nothing promised that didn't happen.** After an undo, every saved value and link of
the second record is on it, or is on a list the person read before saying yes.

## What the CRMs allow

| | Salesforce | HubSpot |
|---|---|---|
| Can the CRM separate them | It can take the second record out of the Recycle Bin (`undelete()`). What was linked to it stays with the other one, and moving that back is ours to do | No. "It's not possible to unmerge records" |
| So an undo is | The same record, then its links moved back | A new record filled from the saved copy, then its links moved |
| Record id | The old one (to confirm on the test org) | A new one. HubSpot's old id keeps leading to the merged record |
| Time limit | About 15 days, less when the bin is full. After that, a new record as in HubSpot | None: it works from the saved file |

Sources: [Salesforce undelete()](https://developer.salesforce.com/docs/platform/api/guide/sforce-api-calls-undelete.html),
[HubSpot merge records](https://knowledge.hubspot.com/records/merge-records),
[HubSpot associations](https://developers.hubspot.com/docs/api-reference/latest/crm/associations/associate-records/guide).
The 15 days come from [a vendor's guide](https://gearset.com/blog/how-to-restore-deleted-salesforce-records-from-the-recycle-bin/),
so the page never counts days: it asks Salesforce whether the record is still there.

## What comes back

| | Salesforce | HubSpot |
|---|---|---|
| Fields a person can edit | yes | yes |
| Owner | yes | yes, if still an active user |
| Links to companies, people, deals, tickets and the like | yes, where the CRM lets the link be moved | yes, with their labels |
| Notes, calls, emails, meetings, tasks | yes, those it had before the merge | yes, those it had before the merge |
| "Don't contact me" | yes, and it stays on the other record too | yes, or the undo is refused (below) |
| The kept record's own values | put back where the merge filled or replaced them and nobody changed them since | the same |
| Create date, first source, scores, time in stage | yes, they were never lost | no: HubSpot sets them for a new record |
| Lists and workflows | not touched by us | no |
| History of changes | what Salesforce kept with the record | stays with the merged record |
| Campaigns both were in | the second entry is added again with its saved status | not applicable |
| What was added after the merge | stays on the kept record, and is listed | the same |

The page shows this for the one merge being undone, with its own counts: "12 of 14 links go back. These 2 don't: ...".

## How it works

1. **Pick.** The Undo page lists past merges, newest first, each with both names and whether it can still be undone. A
   merge that another merge was built on is undone after that one; the page offers both together, in that order.
2. **Plan.** Only reads. It takes the pair as saved just before the merge (`before-merge.jsonl`), the merged record as it
   was read back (`merged.jsonl`) and both as they are now, and sorts every value and link into: goes back, stays with
   why, can't come back. It saves `undo-before.json` and `undo-after.csv`, and reads them back from the disk.
3. **Approve.** The manager's approval is the shared one (`crm_writeback/review.py`, kind `undo`). There is no second kind.
   `undo.py` asks it for a valid yes to every change just before the first write, and refuses without one. Then the
   approver types the exact change, such as `UNDO 1 MERGE`.
4. **Send**, one merge at a time, each step written to the journal first:
   1. bring the second record back, and read it back whole;
   2. link it to what was its own, and read that back;
   3. only then take those links off the kept record (HubSpot; in Salesforce moving a link is one step);
   4. put the kept record's own values back.
5. **Check.** Both records are read again and compared with the plan. `undo-result.csv` says what happened to each line.
   Anything short of the plan reads "needs a look", never "done".

A run that stops part way is finished by running it again: each step first looks whether it is already done, so a second
try never makes a second record. While it is unfinished, the values are on both records rather than on neither.

## Rules that never bend

- **"Leave me alone" is never cleared.** A mark on either record, from before or after the merge, ends up on both. If the
  second record had one in a field we may not write, the undo is refused before anything is sent, with what to do.
- **Nothing is deleted.** No undo deletes a record, a note or a campaign entry. A value is taken off the kept record only
  when the merge put it there, nobody has changed it since, and it has just been read back on the other record.
- **Someone's later work wins.** A field or link changed after the merge is left alone and listed.
- **Asked once.** An undone pair counts as a `no`, so next month's list doesn't offer it again.
- **Same account, same lock** as the cleanup, and it works while merging is turned off, as undoing a correction does.
- **Every result says what is real.** The words "undone" and "same as before" are used only when the check found it so.

## A HubSpot person's email address

A merge keeps the second address on the merged person, and HubSpot won't have one address on two people. So the new
person is made without it, gets everything else, then the address is taken off the merged person and written on the new
one at once. If the run stops between the two, the address is in the saved file and the next run finishes the job.
Only HubSpot's first contacts API can take a second address off a person
([its page](https://developers.hubspot.com/docs/api-reference/legacy/crm/objects/contacts/v1/delete-contacts-v1-secondary-email-vid-email-email)).
HubSpot [stops supporting its old APIs after September 2027](https://developers.hubspot.com/changelog/legacy-apis-and-legacy-apps-whats-going-unsupported-and-when),
so this call is a marked shortcut to look at again before then. If it is
refused, the page says which address to move by hand and the rest of the undo stands.

## New writes

Each needs the owner's yes in the pull request, and is listed in `writes.toml`. None runs on a live CRM without a yes to
that run.

| CRM | Write | Why |
|---|---|---|
| Salesforce | `undelete` | Takes the record out of the Recycle Bin |
| Salesforce | `relink` | Points a contact, deal, note and so on back at its record |
| Salesforce | `add_campaign_entry` | Adds the campaign entry Salesforce dropped |
| HubSpot | `link` | Links the new record to what was its own |
| HubSpot | `unlink` | Takes those links, and only those, off the merged record. The records stay |
| HubSpot | `drop_second_email` | Frees the person's address, as above |

Making the new record and putting values back use writes that exist: `create_*`, `create` and `update_*`. Write-back never
writes contact details; as for undoing a load, that rule is lifted here only for the values the saved copy holds.

## Where it lives

`crm_writeback/undo.py` (plan, send, check), new calls in `hubspot.py` and `salesforce.py`, `cli/crm_undo.py`
(`make crm-undo`), and `cli/page_undo.py` (routes under `/undo`). One migration, numbered when its turn comes, adds
`crm_undos`. `crm_merges` keeps its rows. What reads them has to know of an undo: which id a record has now
(`cleanup.now_ids`), last month's answers (`last_declined`), and the monthly results, which must not count an undone merge.

A CSV cleanup needs none of this: the business's own files were never changed.

## Tests

- Each rule above with its refusal, and each step cut off, unanswered, refused and repeated.
- Random accounts as in `people_stress.py`: merge, let people edit, undo, then compare every record with the world before.
- `make stress-merges` at 40,000 leads gets a second half: undo every merge, then look up every record there ever was.
- Planted mistakes, counted: a mark cleared, a link left behind, a second copy made, a loss not told.

## What only a live test settles

On the test accounts with made-up records, each run on the owner's yes:

1. Salesforce: does the record come back with its old id, and which kinds of link can be moved?
2. HubSpot: does an unsubscribed address stay unsubscribed when it moves to the new person? Until that is seen, the undo
   of a person who unsubscribed in HubSpot is refused.
3. HubSpot: does a new company with the same website, or a person with the freed address, get joined to the old one by
   itself?
