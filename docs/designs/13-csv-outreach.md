# Email leads from CSV files, with the same yes

Status: draft 2, after review ([what changed](reviews/13-csv-outreach/summary.md)). Builds on [10 Outbound send](10-outbound-send.md), [11 Follow-ups](11-follow-ups.md) and
[12 CSV import](12-csv-import.md).

## Problem

A business drops in a CSV of leads and can't email them: outbound reads only a synced CRM, wants a buying signal per
company, and gets each address and opt-out from the CRM at send time. A file has no signal, no live opt-out, and row ids
the next file uses for other people.

**Internal customer:** the person who runs outbound for the business.

## Primary metric

**No email to anyone the files say not to email**, and every other promise of spec 10 unchanged: read in full, approved
by count, once.

## Goals

1. `make outbound-run CRM=csv ARGS="--copy emails.toml"` plans every contact in the last import with the business's own
   three emails. No signal, enrichment or score: choosing the list was the choice. Customers and open deals in the files
   (a deal counts for every company on its website) and stale contacts are handled as for a CRM. A company with many people
   is spread over days by its daily limit. Without `--copy`, signal date columns work as in a CRM.
2. `make outbound-send CRM=csv`, and `--follow-ups`, run spec 10 and 11 as they are. Only the address and the opt-out come
   from somewhere else: the files, read again.
3. The files must be the ones imported (SHA-256, kept in `import.json` with the mapping's digest), within 24 hours.
4. An opt-out in any file counts: for every address anywhere on its row, or everyone at the company on a companies
   file's row. Any answer but a plain no in an opt-out column is a yes. An address on a row that couldn't be read is left out.
5. A person who is only in files with no opt-out column refuses the run, until someone says with
   `--no-opt-out-column` that nobody in them ever asked not to be emailed.
6. A person's id is their address's hash and a company's is its website and name, so once-ever and follow-ups hold when
   the next file reuses a row number. An address gets one first email ever, whatever its company is called by then.
   Printed lines give the import's id too: the file and row, or the record's own id.
7. Addresses stay in the files: never stored, and shown only at the terminal.

## Non-goals

A person's name in the copy (the import never reads names), links in the copy, different copy per row (added in
[14](14-per-lead-copy.md)), several lists at
once with different copy.

## Known limits

- The files are only as fresh as their export. An opt-out recorded in another tool since then isn't seen.
- If a company's name or website changes between files, its running follow-ups stop.
- Follow-ups need the same people imported again within 24 hours.

## Tests

`tests/cli/test_csv_outreach.py`, end to end from the files to a fake Gmail.
