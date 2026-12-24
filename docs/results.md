# The owner's monthly results page

One page for the person who owns the business: what was fixed in the CRM, what our outreach brought in, which messages
won their test, and the meetings booked. It counts only what the records tie to our work.

```
make results TENANT=acme CRM=hubspot MONTH=2026-12 ARGS="--engine ../acme-engine --name 'Acme Tile'"
```

It writes `out/results/2026-12.html`. Open it in a browser and print it, or save it as a PDF, to send it. Nothing is sent
for you, and the CRM isn't touched. Leave out `MONTH` for the last whole month. This month works too, marked as not over.
`--engine` is the business's GTM Engine folder; add `--engine-id` if the Engine knows the business by another id.
`--made-up` puts a banner on practice pages. Add `--out out/<business>` for a business with its own folder.

Before you run it, in this order:

1. Read every inbox and LinkedIn message, record the answers, then mark them checked ([email.md](email.md),
   [by-hand.md](by-hand.md)). Do it after the month ends.
2. Record meetings with `make by-hand`. A meeting nobody recorded isn't counted.
3. Run `make crm-sync`, so the deals are current.

## What each number means

| Number | What is counted | Where it comes from |
| --- | --- | --- |
| CRM records fixed | Records with a value filled or corrected and not put back, and duplicates merged and checked. Lead scores don't count | The write-back journal |
| Meetings with people we contacted | People we had contacted who booked a meeting that month, each person once | The outreach log |
| New deals from our outreach | Deals opened 1 to 90 days after someone at that company, already contacted by us, said they were interested | The outreach log and the CRM copy |
| Of our deals, won this month | Those same deals, marked won in the CRM, in the month they closed | The CRM copy |
| Quiet or lost deals revived | Deals on the missed-revenue list, where someone at that company said they were interested that month, 1 to 90 days after the deal was listed, and the deal has moved since it was listed | The missed-revenue list, the outreach log and the CRM copy |
| Winning messages found | Tests the GTM Engine finished that month with a winner at medium or high confidence | The Engine's own files, each one checked against its seal and its saved counts |

Money is each deal's own amount in the CRM. A deal with no amount is named, never guessed.

**Three ways a number can read.** `4` is a count with nothing known to be missing. `At least 4` means something may be missing,
and the line under it says what. `Not measured` means nobody has checked. A 0 is shown only when it was measured.

## What is never counted as ours

- A deal opened the same day as the yes, or before it: nothing says which came first.
- A deal at a company that was already a customer or already had a deal open.
- A deal after the person took the yes back or asked us to stop.
- A deal tied to someone the CRM lists at two companies.
- A person we have no record of contacting first.

The page names these under "Seen, but not counted as ours", with the reason.

## Limits

- It shows the order things happened in. It can't prove our message was the reason: a deal may have come another way in
  the same weeks.
- The CRM copy has no date for a deal's change of stage. A revived deal has moved since it was listed, but maybe before
  the person's yes.
- A person's second yes, or second meeting, on the same channel isn't logged. When that could hide a revived deal, the
  number reads "At least" or "Not measured".
- A page is worked out from today's records each time it is made. Making an old month again can change it, if a deal
  was lost, merged or deleted since. Keep the copy you sent.
- Amounts have no currency in the CRM copy, so all are shown with a dollar sign.
- Merged duplicates are counted once the monthly cleanup is installed, and revived deals once the missed-revenue list is
  and has run. Until then neither is claimed.
- Days are those of the computer GTM Stack runs on.

The page names companies, so it stays in `out/`, which is never committed. Offboarding deletes it.

## How it was tested

`tests/outbound/stress_monthly.py` makes random months and checks each page against a second, plainer reading of the rules
above. The same number always makes the same month, so a failure can be run again:

```
python tests/outbound/stress_monthly.py 1000000
```
