# CSV to CRM: load a file into HubSpot or Salesforce with one button

Status: design, not built. Builds on [09 CRM write-back](09-crm-writeback.md) and [16 CRM cleanup](16-crm-cleanup.md).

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
   dates and amounts. The file is never changed.
2. **Match.** Every record of each kind is read from the CRM now, not from last night's copy. Each row gets one answer:

   | Answer | When | What happens |
   |---|---|---|
   | add | nothing in the CRM looks like it | a new record |
   | fill | one record is clearly the same | its empty fields are filled |
   | check | it may be the same, or matches more than one | nothing, until a person picks |
   | skip | no name to go by, or the same row twice | nothing, with the reason |

   "Clearly the same" is a pair the cleanup would call safe: the same website for a company, the same name and address
   for a person, the same name, company, amount, close date and stage for a deal. Rows are matched to each other the same way first.
3. **Show.** Counts, then the rows: what is added, and each changed field as before and after. A value the CRM already
   has is never replaced unless the approver ticks that field; the difference is listed.
4. **Save first.** `before.csv` holds every field of each record that will change, `after.csv` what it will hold, and
   `to-add.csv` the new records. All are read back from the disk before anyone is asked.
5. **Are you sure.** The approver types the exact change, such as `ADD 1200 AND CHANGE 85`.
6. **Send.** Companies, then people, then deals, so each is linked to its company. Each batch is written to the
   journal before it is sent. Just before a batch, the CRM is searched again for its rows: one that somebody added
   since is not added twice. A batch that is never answered is not sent again: it is settled by looking for its rows.
7. **Check.** Every new and changed record is read back and compared. `result.csv` gives each row its record id or the
   reason it was not loaded.

## Rules that never bend

- **"Leave me alone" wins.** A row that says so never clears the mark in the CRM, and one that is added carries it. If the
  CRM has no field for it, the row is not added.
- **No deleting.** Undo puts changed fields back. It never deletes a record that was added: it writes `added.csv`, so the
  business can.
- **Contact details** are written only on a record this run adds, or into an empty field when the approver ticks it.
  Write-back's rule that they are never written stands everywhere else.
- **Off until turned on**, with its own switch: a business that allows cleanups has not allowed adding.

## What is sent

| CRM | Call | A call holds |
|---|---|---|
| HubSpot | `POST /crm/objects/2026-09/<kind>/batch/create`, a trace id on each row | 100 |
| Salesforce | `POST /services/data/v61.0/composite/sobjects`, `allOrNone: false` | 200, up to 10 runs of one kind |

- HubSpot answers 207 when some rows fail and names each by its trace id. Its developer forum reports a 409 for a whole
  batch when one address is taken, so a 409 is settled by reading and that batch is sent in halves.
- Salesforce answers 200 with a result per row, in order. A duplicate rule may refuse a row: that is a `check`, never
  forced through.
- New writes: 3 for HubSpot, 1 for Salesforce. Each is listed in `writes.toml` and needs the owner's yes in the pull
  request, as does writing contact details.

## To settle on the test accounts

- Whether HubSpot refuses the whole batch for one taken address, and whether anything in it landed.
- How soon a new record shows up in a search: step 6 depends on it.
- What a Salesforce duplicate rule answers on a create.

## Tests

- 40,000-lead lists from the shared big-list test, against a simulated CRM of the same size and mess.
- Planted rows: known duplicates, look-alikes, opt-outs, taken addresses, cut-off and repeated answers, a person editing
  during the run. Every one is counted as caught or missed.
- Promises checked by code the button doesn't use: no second copy, no value lost, no mark cleared, every row accounted for.
