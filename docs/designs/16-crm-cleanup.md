# Monthly CRM cleanup: fix the fields, merge the duplicates, lose nothing

Status: built for HubSpot companies, Salesforce accounts and CSV files, run only on made-up records so far. Builds on
[07 CRM sync](07-crm-sync.md) and [09 CRM write-back](09-crm-writeback.md).

## Problem

A small sales team's CRM fills with the same company twice, empty fields, and one country spelled three ways. The
business wants it cleaned every month, and wants to be sure nothing it had is gone. A merge can't be undone, by
the business or by us.

**Internal customer:** the person at the business who answers for its CRM (the *approver*).

## Primary metric

**Nothing is lost without being saved first and shown first.** Every value and link a merge replaces is in a file on
disk before the merge is sent, and the approver was told it would go.

## How it works

1. **List.** Two files from the last sync: `merges.csv` (companies that look like one) and `fixes.csv` (empty fields,
   and one value spelled several ways). Only a typed `yes` changes anything. `no` is remembered next month; empty and
   `not sure` are asked again. A row whose ids no longer sit beside their own names (one column sorted alone) is refused.
2. **Plan.** Reads the CRM, sends nothing. It saves `before.json` and `before.csv` (every field of each company, and the
   id and label of each record linked to it), works out `after.csv` (each value the change leaves, beside the one it
   replaces), and reads the before file back from the disk.
3. **Are you sure.** The approver named in the connection types their name, reads what becomes permanent, each merge with
   how many values it drops and any doubt, where the old values are saved, and what the files don't hold. Then they type
   the exact change, such as `MERGE 2 AND CHANGE 40`. A before or after file that is missing or changed by one byte
   refuses the run. A plan is good for 24 hours.
4. **Apply.** If the connection can now see or edit something it couldn't when the files were saved, nothing is sent: a
   new field is in no file. Corrections come first, through write-back: a value someone changed since the list is left
   alone. Then one merge at a time: read both companies again; skip the pair if anything a person can change did, except
   for a new note, call or email, or if the CRM's own reasons not to merge (below) now apply; save both to
   `before-merge.jsonl`, on the disk; send once, never twice; read the merged company back until it holds what both held.
   The first merge that fails, isn't answered or comes back short stops the run.
5. **Check.** `--check` settles what a stopped run left unknown, by reading. A merge that was never answered is called
   failed only after 10 minutes. `result.csv` says what happened to each approved change, and `after-live.csv` holds the
   changed records as the CRM has them now.

## Merges that are never made, whatever the person says

- One of the two is gone, or was renamed since the list.
- They are parent and child, or have different parents. This holds for a whole group, and after a merge gives a company
  a new id.
- The one merged away syncs with Salesforce: a merge would stop its sync.
- A typed `no` and the yeses would still make the two one company, through a third.
- One company merged into two, or kept in one merge and merged away in another.

## HubSpot's own rules

HubSpot keeps the kept company's value and fills its empty fields from the other. For a few fields it decides by itself:
the life cycle stage furthest along, the domains of both, the older original source. Fields it works out (counts, scores)
are worked out again. `after.csv` says so on each of those rows instead of promising a value. A contact whose main company
was the one merged away loses that mark, so the marks are saved too. A merge gives the company a new record id until March
2027; the journal keeps both, and later lists and answers follow it. Source:
[HubSpot, merge records](https://knowledge.hubspot.com/records/merge-records).

## Salesforce's own rules

Salesforce merges only through its SOAP API or its own Apex code, so that one call is XML. Differences from HubSpot:

- It leaves the kept account's empty fields empty. The other account's values for them go in the same call, so both
  happen or neither does. Two kinds are not carried over, and `after.csv` lists them as replaced: part of an address
  when the two addresses disagree, so no address is made of two, and an amount in another currency.
- An automatic number, such as a customer number, can't be carried over. The one that goes is listed as replaced too.
- The kept account keeps its id. Salesforce deletes the other, and what was linked to it moves. The last question says so.
- Old tasks and events are archived, and an ordinary query leaves them out, so those are read with `queryAll`.
- Links with no name to ask for them by, and Salesforce's own records (approvals, topics, followers), aren't read. The
  approver is told of each kind by name.
- The call needs the access token in its body. `core/client.py` puts it in, once, so nothing else holds, hashes or logs it.
- A refusal of one merge names its code. A refusal of the whole call comes as an HTTP 500, which is treated as "unknown"
  and settled by reading.

Four more kinds of pair are never merged there: one of the two is a person account, or people sign in to a portal through
the one merged away; another system finds the one merged away by an external id; the connection's user may not edit a
field that holds a value only the other account has (it would be lost), or can only see it as asterisks; the merge would
break a Salesforce rule we can see coming (a contact related to both, or a loop of parents, even one that
an earlier merge of the same run would cause). Source:
[Salesforce, merge()](https://developer.salesforce.com/docs/platform/api/guide/sforce-api-calls-merge.html).

## CSV files

A business that brings files gets a clean copy of each. Its own files are only read, so nothing is permanent until it puts
a clean file in the place of its own; the last question says so, and that `before/` then holds the only old copy.

- **Same steps, same lists.** The questions come from the last `csv-import`, and an answer counts only for the exact files
  that were imported (SHA-256) and the names the list showed. A plan is refused once the files, the import or an answer
  changed after it was made.
- **A clean copy is the file, but for the listed changes.** Same rows, order, columns and separator; title rows, blank rows
  and footers stay. It is written in the encoding it was read in, so letters read wrong are written back right. A file that
  is not UTF-8 is read as Windows text, a guess, so no value with such letters goes into it or out of it.
- **A merge** gives every row about the company merged away the kept company's name and website, and rows that named it by
  record id, in a list of several, or as a parent, now name the one that stays.
- **A row is taken out** only into another row of the same file, and only when nothing it says would be lost sight of. In a
  file with a record id on every row, both rows stay unless they differ only in columns a CRM keeps about a company
  (`csv_clean.DETAIL`: phone, revenue, owner, life cycle stage and the like). A header not on that list keeps both, so an
  order, a person or a note is never dropped. In any other list only the name, website, address, industry, size and owner
  may differ. A "do not contact" or "do not call" in any words, with no column of its own, keeps both too.
  Under a header about consent, `unknown` or `none` counts as a no, as it does when emails are sent. Rows that stay
  keep their own record id and are named in the last question. A row taken out is kept whole in `taken-out/`. A person's
  or a deal's row never leaves.
- **Rows that both stay are told.** Two rows of one file with the same name and website that say different things elsewhere
  are in `look-alikes.csv`, with the columns. Two that say nothing different are asked about, even when another file lists
  the company as well.
- **Filling empty cells** goes by column header, within one file. Cells that belong together (an address, a person and their
  phone, a status and its date, an amount and its currency, a signal and its source) are filled only when the rows agree
  on the rest. A "do not contact" goes to every row of the company that has the column; rows that can't say it are named
  in the last question.
- **A correction** changes the cells that say what the list showed. A company's country or owner is never written over a
  person's own, a merge replaces a website or company name on a person's row only where it was the merged company's, and a "do not contact" is never corrected away.
- **Checked before anyone is asked.** The copies are read back from the disk. Every cell of the original must be in the
  copy, on the list of changes with exactly that value, or in a row taken out, or no plan is stored. They are also
  imported again, in memory: a merge that would not hold, a company that would now be mixed up with another, and a row
  that fit no company and now would, are named in the last question. `look-at.csv` has all of them. The page shows every
  cell that changes.
- **Never merged:** a parent and its child, a company the files no longer show as the list did, a company whose record id is
  on rows with different names, one whose name would stay with a semicolon in it, and one that a row nobody could read may name.
- A row's number is its id where the file gives none, and next month that number is someone else. So a `no` is kept in
  `said-no.json` by both companies' ids (where the file gives them), names and websites, and filled in only when exactly
  one pair fits.

## Where it lives

`crm_writeback/cleanup.py` (plan, files, merge, check), `worklist.py` (the two lists), `desk.py` (the steps, shared by the
command line and a page), `csv_clean.py` and `csv_desk.py` (the clean copies of files, and their steps), `hubspot.py` and `salesforce.py` (the calls). It adds two writes,
`hubspot-write.merge_companies` and `salesforce-write.merge_companies`, and nine reads HubSpot takes only as POST,
`hubspot-write.links_*`, all in `writes.toml`. Merging is off until `max_merges` is set (at most 100 a run). Migration 015 adds `crm_cleanups` and `crm_merges`, one row per pair with its state.

## Tests

`tests/crm_writeback/test_cleanup.py` covers each rule and refusal. `tests/crm_writeback/stress.py` runs whole cleanups on
random made-up accounts that keep their own record of what really happened, while one thing goes wrong: failed and garbled
answers, a crash at any call, people editing, lost data, slow reads, tampered files, careless answers. After each run it
checks every promise above. The same seed gives the same run.

```
python -m tests.crm_writeback.stress --runs 40000 --workers 4 [--crm salesforce] [--only faults] [--start 1000000]
```

`tests/crm_writeback/test_csv_clean.py` and `csv_stress.py` do the same for files: random files with the mess real exports
have, random answers, and a check of the bytes that shares no code with the cleaner.

```
python -m tests.crm_writeback.csv_stress --runs 40000 [--seed 1000000] [--whole]
```

## Not covered

- Salesforce fields and records the connection's user may not see. Nothing tells us they exist, so the last question asks
  that an admin gives the user sight of every account field and record first.
- The merged-away Salesforce account's own field history and Chatter posts. The last question says so.
- What only a live test org can settle: which kinds of link Salesforce really moves (one we read that doesn't move stops
  the run with "needs a look"), and whether each kind of access token works for the SOAP call (a refused one merges
  nothing, and `--check` says so). Test there a pair with over 2,000 links, archived tasks and two currencies too.
- Duplicate contacts and deals.
- In a file, a company named only in free text, such as a note. Ids and names are followed only in the columns the import
  reads, and in a parent company's column.
- Rows with an Email column are read as people, so a list of companies with one is not checked for duplicates (runbook 2c).
- The text of notes and emails. They move to the merged company; the files hold their ids.
- An edit made in the instant between the last look and the merge. It stays in
  the CRM if it was on the kept company, except in Salesforce when it was typed into a field that was empty: the merge
  writes the other company's value there. The last question asks that nobody edits these companies meanwhile.
- Links this key can't read. The approver is told which kinds; a loss there can't be seen.
- Proof of who typed the approver's name. The computer's user name is recorded beside it.
