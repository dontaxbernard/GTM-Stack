# Spec 12: CSV files as a CRM

**Objective.** A business can hand over CSV files of its companies, contacts and deals, from any tool, and get what a CRM
import gives: the scorecard, proposed merges and records to fix.

## Design

- `crm/csv_files.py` turns files into the same `crm.Import` the HubSpot and Salesforce connectors return, so hashing,
  loading, scoring and the review lists are shared. `crm_import --crm csv --files ...` runs it (`make csv-import`).
- `fieldmap.DEFAULTS["csv"]` lists the headers each tool uses per field, compared without case, spaces or punctuation.
  `[csv]` in the mapping file changes them, as for a CRM.
- A file holds companies, people, deals or a mix, decided by its header. Only a file with nothing but company columns
  gives one account per row; from other files, rows naming one company share an account.
- Linking order: company id, website, name, email domain. Two names on one domain stay two companies.
  An id no companies file has is matched the other ways first, since lists carry other tools' ids. Two equal candidates mean no link, unless they are
  copies of one company (same name and domain). A name alone never joins
  people whose work domains differ, except to a company its own file lists.

## Refused instead of guessed

No known column, a broken quote, an Excel or zip file, ids Excel rounded, unclear day/month order, two files with one name,
a mapped column no file has. The previous import stays in place.

## Not in this version

`outbound-run` and `inbound-run` on CSV data; adding to an earlier import; duplicate people beyond one address; opt-out
columns, which matter once CSV contacts can be emailed.
