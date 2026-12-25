# CSV to CRM: load a file into HubSpot or Salesforce with one button

Status: built, off until a business turns it on. Not run on a live CRM yet. Builds on
[09 CRM write-back](09-crm-writeback.md) and [16 CRM cleanup](16-crm-cleanup.md).

## Problem

A sales team has lists in CSV files and a CRM that knows some of those people already. The CRM's own importer makes a
second copy of whoever it doesn't recognize, or writes over what a rep typed. The business wants to press one button,
see what will be added and what will change, and say yes.

**Internal customer:** the person at the business who answers for its CRM (the *approver*).

## Primary metric

**No second copy and no lost value.** No row adds a record the CRM already has, and nothing the CRM holds is replaced
without the approver seeing the old value beside the new one.

## How it works

1. **Read.** The file is read by the reader the CSV import uses (`crm.csv_files`), so both understand the same headers,
   dates and amounts. The file is never changed. A record id in it is not used to match: it may come from another CRM.
2. **Match.** Every record of each kind is read from the CRM now, not from last night's copy. Each row gets one answer:

   | Answer | When | What happens |
   |---|---|---|
   | add | nothing in the CRM looks like it | a new record |
   | fill | one record is clearly the same | its empty fields are filled |
   | same | an earlier row says it, or the CRM has it twice | nothing of its own |
   | check | it may be the same, or its company is not settled | nothing, until a person says same or new |
   | skip | no name, no way to find it again, or it must be left alone | nothing, with the reason |

   "Clearly the same" is a pair the cleanup would call safe: the same website and name for a company, the same name and
   address for a person, the same name, company, amount, close date and stage for a deal. Rows are matched to each other
   the same way.
3. **Show.** Counts, then the rows: what is added, and each changed field as before and after. A value the CRM already
   has is never replaced unless the approver ticks that column; the difference is listed. A name is replaced or filled
   whole, so half of one person's name never lands on another's.
4. **Save first.** `before.csv` holds every field of each record that will change, `after.csv` what it will hold, and
   `to-add.csv` the new records. All are read back from the disk before anyone is asked.
5. **Are you sure.** The approver types their name, then the exact change, such as `ADD 1200 AND CHANGE 85`.
6. **Send.** Companies, then people, then deals, so each is linked to its company. Each batch is written to the
   journal before it is sent. During the run the CRM is read again, and a row that somebody added since is not added
   twice. A batch that is never answered is not sent again: the run stops, and is settled by looking for its rows.
7. **Check.** Every new record and changed field is read back and compared. `result.csv` gives each row its record id
   or the reason it was not loaded. A new record whose answer was lost is looked for among the ids the CRM did not hold
   before the run, even when a workflow changed it on arrival.

## Rules that never bend

- **"Leave me alone" wins.** A row that says so never clears the mark in the CRM, and one that is added carries it. If
  the CRM has no field for it, the row is not added. So does anyone who unsubscribed from our email. Someone who asked
  to be erased is never added.
- **A file loaded twice adds nothing twice.** The journal keeps a digest of what each loaded row said, so the row is
  known again after its answer was "new", and after a rep changed the record.
- **An answer counts for the records that were shown, and for the words the row said.** When another one like it turns
  up, or the row says something else, as next month's file does, the row is asked about again.
- **No deleting.** Undo puts changed fields back. It never deletes a record that was added: `added.csv` lists them, so
  the business can.
- **Contact details** are written only on a record this run adds, or into an empty field when the approver ticks it.
  Write-back's rule that they are never written stands everywhere else.
- **Off until turned on**, with its own switch (`max_adds`): a business that allows cleanups has not allowed adding.

## What is sent

| CRM | Call | A call holds |
|---|---|---|
| HubSpot | `POST /crm/objects/2026-09/<kind>/batch/create`, a trace id on each row | 100 |
| Salesforce | `POST /services/data/v61.0/composite/sobjects`, `allOrNone: false` | 200 |

- HubSpot answers 207 when some rows fail and names each by its trace id. Its documentation doesn't promise the trace id
  on the records it made, so without one they are told apart by name, website and address.
- A call that is refused whole added nothing, so it is sent again in halves until the bad row stands alone.
- Salesforce answers 200 with a result per row, in order. A row its duplicate rule refuses is reported, never forced.
- New writes: 3 for HubSpot, 1 for Salesforce, each listed in `writes.toml`.

## Decisions

| Choice | Instead of | Why |
|---|---|---|
| Read the whole CRM again during a run | a search for each batch | no search index that lags behind, and no new kind of call. Every 20 batches, or less often on a large CRM (`shortcut:` in `load_run.py`) |
| People go to the fullest copy of a company the CRM has twice | asking | the cleanup merges the copies, and links move with a merge. No copy is filled |
| An amount in another currency is not loaded when the CRM has no field for it | loading the number | 1,000 pesos are not 1,000 dollars. `--currency` says what the CRM counts in |
| Owners in the file are not loaded | matching reps by name | routing decides who owns a lead |

## Known limits

- It has run only against simulated CRMs. To settle on the test accounts: what HubSpot answers when one address in a
  batch is taken, how a Salesforce duplicate rule answers a create, and how long 1,000 records take.
- Someone added by a rep between two readings of the CRM can be added a second time. The next cleanup finds the pair.
- A won or lost deal that was corrected in the file is asked about when the two close within a week. Further apart they
  count as two sales, because a customer who orders every month is not a duplicate.
- Planning another file drops the unfinished answers about the first one. Rows already loaded are still known.
- A lost record that a workflow renamed, with no email, website, amount or date to know it by, reads as never landed.
- On messy lists about one row in eighteen waits for a person. Until it is answered it is not loaded.
- Salesforce leads are never changed or added. Someone who is a lead is reported as already there.
- The CRM's own workflows run on new records. The last question says so.

## Tests

- **40,000-lead lists**, into both CRMs, half of each list there already (`tests/scale/run.py`, part `load`).
- **Random runs** (`tests/crm_writeback/load_stress.py`): a small CRM, a messy file, random answers, and trouble such as
  lost, refused or cut-off calls, a rep typing meanwhile, or the program dying. What the CRM holds at the end is checked
  by code the load doesn't use. A slice runs on every pull request.
- **Planted mistakes**: the checks are broken on purpose, one at a time, and the tests must notice.
