# Monthly CRM cleanup: fix the fields, merge the duplicates, lose nothing

Status: built for companies, contacts, leads and deals in HubSpot, Salesforce and CSV files, run only on made-up records
so far: 22 merges and one correction on a live HubSpot test account, 32 merges and one correction on a live Salesforce
test org, the rest in simulators. Not on a customer's CRM yet. Builds on [07 CRM sync](07-crm-sync.md) and [09 CRM write-back](09-crm-writeback.md).

## Problem

A small sales team's CRM fills with the same company, person and deal twice, empty fields, and one country spelled three ways. The
business wants it cleaned every month, and wants to be sure nothing it had is gone. A merge can't be undone, by
the business or by us.

**Internal customer:** the person at the business who answers for its CRM (the *approver*).

## Primary metric

**Nothing is lost without being saved first and shown first.** Every value and link a merge replaces is in a file on
disk before the merge is sent, and the approver was told it would go.

## How it works

1. **List.** Two files from the last sync: `merges.csv` (records that look like one) and `fixes.csv` (empty fields,
   and values that are messy or spelled several ways, with the right one where the CRM's own records give it:
   [26](26-field-cleanup.md)). Only a typed `yes` changes anything. `no` is remembered next month; empty and
   `not sure` are asked again. A row whose ids no longer sit beside their own names (one column sorted alone) is refused.
2. **Plan.** Reads the CRM, sends nothing. It saves `before.json` and `before.csv` (every field of each record, and the
   id and label of each record linked to it), works out `after.csv` (each value the change leaves, beside the one it
   replaces), and reads the before file back from the disk.
3. **The manager says yes** to each merge and each correction, or skips it, on a page of their own ([21](21-manager-approval.md)). What they
   skip leaves the run, and `after.csv` is written again without it.
4. **Are you sure.** Whoever starts it types their full name, reads what becomes permanent, each merge with
   how many values it drops and any doubt, where the old values are saved, and what the files don't hold. Then they type
   the exact change, such as `MERGE 2 AND CHANGE 40`. A before or after file that is missing or changed by one byte
   refuses the run. A plan is good for 7 days, because every
   record is read again just before it changes. It stops working sooner if a pair in it is answered no or not sure, or its two sides are swapped, after it was made.
5. **Apply.** If the connection can now see or edit something it couldn't when the files were saved, nothing is sent: a
   new field is in no file. Corrections come first, through write-back: a value someone changed since the list is left
   alone. Then one merge at a time: read both records again; skip the pair if anything a person can change did, except
   for a new note, call or email, or if the CRM's own reasons not to merge (below) now apply; save both to
   `before-merge.jsonl`, on the disk; send once, never twice; read the merged record back until it holds what both held.
   The first merge that fails, isn't answered or comes back short stops the run.
6. **Check.** `--check` settles what a stopped run left unknown, by reading. A merge that was never answered is called
   failed only after 10 minutes. `result.csv` says what happened to each approved change, and `after-live.csv` holds the
   changed records as the CRM has them now.

## Merges that are never made, whatever the person says

- One of the two is gone, or was renamed since the list.
- They are parent and child, or have different parents. This holds for a whole group, and after a merge gives a company
  a new id.
- The one merged away syncs with Salesforce: a merge would stop its sync.
- A typed `no` and the yeses would still make the two one company, through a third. A `no` from an earlier month counts too.
- One company merged into two others, or yeses that go round in a circle.

A company kept three or four times gives a chain of yeses: D into C, C into B, and B into A. One cleanup makes
them one: the plan sends B, C and D into A in turn, and saves what A holds after each. When one of them can't be merged, the ones behind it stay too.

## Long runs

One cleanup makes every merge with a yes, on one yes, however many. What keeps that safe is not a number:

- **A trial is suggested, never required.** With more than 10 merges the last question also shows `TRY 10`: some of each
  kind of record, picked so that none depends on a merge that still waits. The rest then need their own yes. A run may go
  on for 7 days after its plan (`GO_ON_DAYS`), and only while its files, the settings and the account are the same and no
  answer became a no.
- **Every pair is read again just before its merge**, so a record someone changed on day two of a long run is left alone.
- **It stops when something is off:** a merge that can't be read back whole, an answer that can't be settled, or 3
  refusals in a row. One refusal alone is named in `result.csv`, and the run goes on.
- **It waits for a CRM that is full or away**, between two merges and with nothing half sent. It leaves 10% of the calls
  of a day to the business's other tools, tries again for up to 26 hours, then stops and can go on later. A lost answer
  to a merge is settled by reading both records, never by sending it again.
- **`merged.jsonl`** gets each merged record as it was read back, one line per merge. A group of three or four goes on
  from there, also after a crash.

## Contacts, leads and deals

| | Contacts | Leads | Deals |
|---|---|---|---|
| HubSpot | yes | they are contacts | yes |
| Salesforce | yes | yes | no: Salesforce has no way to merge two opportunities |
| CSV files | yes | they are people | yes |

The same lists, files, questions and checks as for companies, in the same run. What is different:

- **Order.** Companies first, then contacts, then leads or deals, so two people at a company listed twice are at one company
  when their turn comes. `max_merges` counts all kinds together, and `merge_records` can name fewer kinds.
- **Who looks like one person.** The same email address, the same name and phone number, or the same full name at one
  company. An address that more than three different names share says nothing about two of them with other names. Only the
  same name and the same address, with no different status, is suggested as safe; every other pair says what may make them
  two people. A record is offered for one merge at a time, the clearest one, and a `no` to a weak match hides no clear one.
- **What looks like one deal.** The same name at the same company. Two finished deals must also agree on the amount, the
  currency and the close date, because a customer who buys again is not a duplicate, and an open one is not last year's
  finished one (more than 90 days apart). Safe means both have an amount and a close date, and those and the stage agree.
  Two that are won are never suggested as safe: merging them counts the money once.
- **A yes stands only while its reason does.** The reason the list gave is worked out again from the records as they are,
  when the plan is made and just before each merge. If an amount, an address, a stage or a company has changed since, the
  pair is not merged and has to be asked again. So is a pair at two companies that were on the list as one, when the
  companies got a `no`, were blocked or were skipped.
  What an earlier merge of the same run filled in is no such change: a record that has already taken one in is judged as
  it was when the yes was given, and any edit by a person since then still stops the pair.
- **"Leave me alone" is never lost.** The one who said so is the one that stays. If the one merged away says it in any field
  and the other doesn't, the pair is refused, unless the CRM itself carries it over. It counts in any words, as anything
  but a no in a field such as "Do not contact" (a date, `Yes`, `unknown`), as anything but a yes in one such as "Email
  opt-in", and as a campaign status such as Unsubscribed. The rule is at least as strict as the one emails are sent by.
- **The last question shows what goes.** Each merge names the company, the amount, stage and date of a deal, and the values
  that are left out beside the ones that stay (six on the line, all in `after.csv`).
- **Never merged in HubSpot:** two deals that both have products listed (line items), which would count twice, and a contact
  or deal that syncs with Salesforce, as the one that goes.
- **Never merged in Salesforce:** a lead already converted, a contact who signs in to a portal, two contacts at different
  companies, two who report to one another, and two with a data privacy record (`Individual`) each.
- Names, addresses and phone numbers are read from the CRM when the list is made. They are kept only in the cleanup's folder.

## HubSpot's own rules

HubSpot keeps the kept company's value and fills its empty fields from the other. For a few fields it decides by itself:
the life cycle stage furthest along, the older create date, the domains of both, the older original source. Fields it works out (counts, scores)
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
- Some links to a contact have no name to ask for them by. Who reports to them, their portal sign-ins and their orders
  are asked for by field. Any other link with no name, and Salesforce's own records (approvals, topics), isn't read. The
  last question names each kind a business uses. Feeds, insights and the like are counted there and named in `before.json`.
- Salesforce marks a merged lead as read (`IsUnreadByOwner`), and so does its owner by opening it. Neither counts as a
  lost value or as a change since the plan. Any other field that comes out different stops the run.
- An update or a merge carries no `Idempotency-Key`: a live org refuses an update that has one. An update sets fixed
  values, so sending it twice changes nothing more, and a merge is sent once.
- Some lists, such as pending orders, are answered for one record and refused for two (seen on a live org). They are read
  one record at a time. A list refused for a single record during the plan stops it, so no file is ever short of one.
- The call needs the access token in its body. `core/client.py` puts it in, once, so nothing else holds, hashes or logs it.
- A refusal of one merge names its code. A refusal of the whole call comes as an HTTP 500, which is treated as "unknown"
  and settled by reading.

The lists say in plain words when they can't cover everything: leads the sync's user may not read, or contacts and leads
whose opt-out is hidden (`crm_reads.not_read`, `not_looked_at.txt`). The note stays until a full sync has read them.

Five more kinds of pair are never merged there: one of the two is a person account, or people sign in to a portal through
the one merged away; another system finds the one merged away by an external id; the connection's user may not edit a
field that holds a value only the other account has (it would be lost), or can only see it as asterisks; Salesforce hides
DoNotCall or HasOptedOutOfEmail from that user, as it does from everyone in a new org, so nobody could tell that a merge
loses a "leave me alone" (contacts and leads); the merge would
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
  keep their own record id and are named in the last question. A row taken out is kept whole in `taken-out/`. A
  company's merge never takes out a person's or a deal's row.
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

- **A person or a deal listed twice in one file** is asked about only when one row can hold everything both say. Both rows
  stay, and `look-alikes.csv` says why, when they are at different companies, have two addresses or phone numbers, hold
  two orders or two notes, have a different outcome, name each other, or when an id somewhere in the files may be meant
  for the second row and nobody can be sure. After a yes the same is checked again on the rows as the company merges and
  corrections left them. The first row gets its empty cells filled, a list such as `Associated Deal IDs` holds both rows'
  ids, and a "do not contact" on either stays.
- **Every id that named the second row names the first**, in all the files: a deal's `Contact ID`, a list of ids however it
  separates them, and a list of its own such as who unsubscribed. A row of another file is taken to be about the same
  person or deal only when it has the same name or address, or has neither and every id in its column is one of these
  files' own. Otherwise both rows stay, and the reason names the row. They also stay when another file has rows about both
  that one row couldn't hold, when both deals have lines in another file, and when the same two ids got a `no` there.
- **Nobody who said no is lost.** Before the clean copies are offered, everyone the originals say may not be emailed is
  looked up in the copies. If one is missing, no copy is made.

## Where it lives

`crm_writeback/cleanup.py` (plan, files, merge, check), `worklist.py` (the two lists), `desk.py` (the steps, shared by the
command line and a page), `twins.py` (which people
and deals look like one), `csv_clean.py`, `csv_twins.py` and `csv_desk.py` (the clean copies of files, and their steps),
`hubspot.py` and `salesforce.py` (the calls). Its writes are `merge_companies`, `merge_contacts` and `merge_deals` for
HubSpot and `merge_companies`, `merge_contacts` and `merge_leads` for Salesforce; they and the reads HubSpot takes only as
POST (`hubspot-write.links_*`) are in `writes.toml`. Merging is off until `max_merges` is set: `all`, or the most one run may
make. `pace.py` is how a long run waits.
Migration 015 adds `crm_cleanups` and `crm_merges`, one row per pair with its state, and 018 the kind of record.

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

`people_stress.py` runs contacts, leads and deals the same way (`--crm salesforce` for that one), and `csv_people_stress.py`
does people and deals in files.

```
python -m tests.crm_writeback.people_stress --runs 40000 --workers 4 [--crm salesforce] [--start 1000000]
python -m tests.crm_writeback.csv_people_stress --runs 40000 [--seed 1000000]
```

`tests/scale/merges.py` is the whole job at the size of a real customer: an old CRM of 40,000 leads, with the same record
kept two, three, four and more times, is cleaned in one run
after a trial of 10, while people edit, the calls of the day run out, and calls fail or crash.
Then every record there ever was is looked up again: whole here or in a saved file, still linked to all it was linked to,
never joined with a different one, and every "leave me alone" kept (`make stress-merges`; `test_merges.py` plants mistakes).

## Not covered

- Links of a kind HubSpot doesn't tell us of. They move with the merge, but no file lists them; the last question says so.
- A deal's products when the key can't read line items. The last question names that kind; give the key the access first.
- Salesforce fields and records the connection's user may not see. Nothing tells us they exist, so the last question asks
  that an admin gives the user sight of every account field and record first.
- The merged-away Salesforce account's own field history and Chatter posts. The last question says so.
- What only a live org can settle: which kinds of link Salesforce really moves (one we read that doesn't move stops
  the run with "needs a look"), and whether each kind of access token works for the SOAP call (a refused one merges
  nothing, and `--check` says so). Test there a pair with over 2,000 links, archived tasks and two currencies too.
- Duplicate deals in Salesforce, which has no way to merge them, and a lead that is also a contact.
- One person under two spellings of a name ("Bob" and "Robert") with no email address in common.
- A person or deal in two different files: a row is only ever joined to a row of its own file.
- A `no` to two companies in a file is asked again when one of them was known by a record id that also sits on rows with
  another company's name, and next month's rows give that id to the other one.
- A `no` to two people or deals in a file with no record ids is asked again once a detail that tells them apart changes.
- In a file, a company named only in free text, such as a note. Ids and names are followed only in the columns the import
  reads, and in a parent company's column.
- Rows with an Email column are read as people, so a list of companies with one is not checked for duplicates (runbook 2c).
- The text of notes and emails. They move to the merged company; the files hold their ids.
- An edit made in the instant between the last look and the merge. It stays in
  the CRM if it was on the kept company, except in Salesforce when it was typed into a field that was empty: the merge
  writes the other company's value there. The last question asks that nobody edits these companies meanwhile.
- Links this key can't read. The approver is told which kinds; a loss there can't be seen.
- Proof of who typed the name that starts it. The computer's user name is recorded beside it. What the manager's passcode
  proves is in [21](21-manager-approval.md).
