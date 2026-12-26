# Each lead's own emails, and its test version

Status: draft 2, after review. Builds on [13 Email leads from CSV files](13-csv-outreach.md).

## Problem

`--copy` fills one shared text. A campaign written person by person has a different subject and body for each lead, two
emails instead of three, a first email that waits for a LinkedIn note sent by hand, and an A/B test whose groups must
not change once someone has been contacted.

**Internal customer:** the person who runs outbound for the business.

## Primary metric

**No lead gets another lead's email, or changes version after its first contact.** Every promise of specs 10, 11 and 13
is unchanged: read in full, approved by count, once.

## Goals

1. The `--copy` file may name CSV columns (`subject_column`, `body_column`) in place of a text: 2 to 5 emails, day 0
   first, day 28 last at most (a sequence ends after 30). The text goes out as written; nothing is filled in.
2. Bodies from columns go up to 1,000 characters. Shared texts keep 3 emails and 700. Every other copy check is the same
   for both, at plan time and again at send time.
3. `[after]` holds a lead back until some days after a date in a column. An empty date, or one that reads two ways
   (03/04/2026), holds it back too.
4. `[test]` names a test and the column with each lead's version, A or B. A lead with neither is left out. A person
   assigns versions; GTM Stack never does, and never picks a winner.
5. A version is kept (`email_test_versions`, migration 012, by address hash) at the first contact: the plan that first
   sees an `[after]` date that has come, or else just before the first email. Until then the file may change it. After
   that a lead with another version or test name is left out, at plan time and at send time.
6. The sequence stores the test and version, so follow-ups keep them whatever the file says later.
7. One person on several rows must agree on every one of these columns, or is left out. A blank cell doesn't disagree,
   so the emails and the versions may come from two files, but all the emails must be on one row.
8. A lead whose emails name another company on the list, in whole words, is left out: a sign of a shifted column or a
   pasted neighbor. A formula error (`#N/A`) counts as an empty cell.
9. Each lead's address must be on the domain of the website on its own row, which catches an address column that moved
   down a row. The file needs a Website column. A person confirms a real exception by typing the address's domain in a
   `Confirmed Email Domain` column: a plain yes would also confirm whatever address lands on that row. The plan names
   each confirmed one. A row left out for this keeps no version.
10. A plan made from columns is sent only while the last import holds the same files.
11. Every lead left out is named by its file and row, with the reason.
12. Erasing a person deletes their kept version; offboarding deletes the business's.

## Known limits

- Without the log of [spec 15](15-by-hand-log.md), GTM Stack knows of a note only from the date someone types in the file, so a version changed
  after the note but before that date is first planned isn't seen.
- The first email must name the company exactly as the company column writes it ("Birch Labs, Inc." isn't "Birch Labs").
- An email that names no company on the list can't be told from the right one; the person reading it before the yes can.
- Two addresses at one domain that trade places aren't caught, nor a website and an address that move together.
- Two addresses of one person are two people: names are never read.
- Taking `[test]` out of the file plans the leads with no version.

## Tests

`tests/cli/test_per_lead_copy.py`: 23 kinds of planted bad rows among 10 good ones, a
shifted address column, and the version rules end to end.
