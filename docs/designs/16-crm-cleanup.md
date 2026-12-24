# Monthly CRM cleanup: fix the fields, merge the duplicates, lose nothing

Status: built for HubSpot companies, run only on made-up records so far. Builds on [07 CRM sync](07-crm-sync.md) and
[09 CRM write-back](09-crm-writeback.md).

## Problem

A small sales team's CRM fills with the same company twice, empty fields, and one country spelled three ways. The
business wants it cleaned every month, and wants to be sure nothing it had is gone. A HubSpot merge can't be undone, by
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
4. **Apply.** Corrections first, through write-back: a value someone changed since the list is left alone. Then one merge
   at a time: read both companies again; skip the pair if anything but a new note, call or email changed; save both to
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

## Where it lives

`crm_writeback/cleanup.py` (plan, files, merge, check), `worklist.py` (the two lists), `desk.py` (the steps, shared by the
command line and a page) and `hubspot.py` (the calls). It adds one write, `hubspot-write.merge_companies`, and nine reads
HubSpot takes only as POST, `hubspot-write.links_*`, all in `writes.toml`. Merging is off until `max_merges` is set (at most
100 a run). Migration 015 adds `crm_cleanups` and `crm_merges`, one row per pair with its state.

## Tests

`tests/crm_writeback/test_cleanup.py` covers each rule and refusal. `tests/crm_writeback/stress.py` runs whole cleanups on
random made-up accounts that keep their own record of what really happened, while one thing goes wrong: failed and garbled
answers, a crash at any call, people editing, lost data, slow reads, tampered files, careless answers. After each run it
checks every promise above. The same seed gives the same run.

```
python -m tests.crm_writeback.stress --runs 40000 --workers 4 [--only faults] [--start 1000000]
```

## Not covered

- Salesforce companies: Salesforce merges only through its older SOAP interface, which comes next. Until then those pairs
  are listed and merged by hand; Salesforce corrections work.
- Duplicate contacts and deals, and a cleaned file for a business that works from CSV files.
- The text of notes and emails. They move to the merged company; the files hold their ids.
- An edit made in the instant between the last look and the merge. It stays in the CRM if it was on the kept company.
- Links this key can't read. The approver is told which kinds; a loss there can't be seen.
- Proof of who typed the approver's name. The computer's user name is recorded beside it.
