# Catch new CRM problems before they pile up

After a cleanup, a CRM starts to fill with duplicates and empty fields again. `make crm-watch` compares the CRM with the
last check and lists only what is new since. It reads the copy on this machine and changes nothing in the CRM: fixes go
through the merge list and a person's yes, as before.

```
make crm-sync CRM=hubspot && make crm-watch CRM=hubspot
```

`CRM=salesforce` works the same. For CSV files, run it after each import of the same list, exported again:

```
make csv-import FILES="companies.csv contacts.csv deals.csv" && make crm-watch CRM=csv
```

For a business with its own folder, add `ARGS="--out out/<business>"`.

## Run it on a schedule

Put it after the sync in the schedule from [the runbook](runbook.md#2b-keep-it-in-sync-on-a-schedule), in place of
`make crm-sync CRM=hubspot`. How often it runs doesn't matter: a problem stays on the list for 7 days from the day it
was first seen, and running it twice hides nothing. For a monthly look, use `ARGS="--days 30"`.

Each run leaves `out/health/crm-watch-<crm>-latest.json`. Have the scheduler alert when `ok` is false or the file is
older than the schedule: a check that stopped running looks just like a clean CRM.

## What you get

The first check is the starting point. It counts what is already wrong and calls none of it new.

Each later one prints how many problems are new, fixed, gone with their record, and open, and writes
`out/crm/<crm>/new_problems.csv`: one line per record, newest first, then the companies with the most deals.

| Found | Examples |
| --- | --- |
| Companies that look like one | The same name and website, or one of them, as in the merge list |
| Missing details | No owner, website, industry, country, size or name. "It was filled in before" means someone or something cleared it |
| Values that look wrong | A practice company, a contact at no company, one address on two contacts, a deal entered twice, a won deal with no amount |

Everything open, old and new, stays in `proposed_merges.csv` and `records_to_fix.csv`, which the sync or import writes.

## When it refuses

It would rather say nothing than something wrong. It then exits 1, records nothing, and the next good run carries on.

| Message | Fix |
| --- | --- |
| `the last read of the CRM failed or stopped part-way`, `the last import didn't finish` | Run the sync or import again |
| `the CRM was last read N hours ago` | The sync stopped. Past 48 hours, "nothing new" would mean nothing. `--max-age-hours` changes the limit |
| `N of M companies lost their owner` (or another field), `are not in the CRM copy any more`, `became duplicates` | Over a tenth changed at once, and more than 5. Usually the token lost a field, the mapping changed, or the file is another list. Fix that. If it is real, run it once with `ARGS=--accept-change` |
| `this copy of the CRM is older than the one last checked` | A backup was restored. Sync first |
| `last_check.json is damaged` | `ARGS=--start-over` makes today the starting point. What was new until then is no longer listed as new |

## What it can't do

- It sees the CRM only when it is read. A problem made and fixed between two reads never shows.
- It finds the duplicates the merge list's rules find, and no others. It compares names across different websites for one
  company per website, the oldest, so a match on another can first show when the oldest is merged or deleted. The merge
  list compares the one with the most contacts and deals, so now and then only one of the two lists has a match.
- In a CSV file with no record ids, a company is known by its website and name. Change either and it counts as one record
  gone and another added. Export with ids.
- Two checks need the import itself and are only in `records_to_fix.csv`: a contact's address on another company's
  website, and a deal marked both won and lost.
- An update to the checks, or to the field mapping, can turn up older problems as new. The run says so.
- "Fixed" means the problem is gone, not who fixed it.
