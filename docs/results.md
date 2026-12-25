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
   [by-hand.md](by-hand.md)). Do it after the month ends. For a sending service you used before and have since replaced,
   say which: `make integrations ARGS="--tenant acme replies-checked --provider gmail"`.
2. Record meetings with `make by-hand`. A meeting nobody recorded isn't counted. For an answer you record late, add
   `--on 2026-12-05` with the day it was given: the page goes by that day.
3. Run `make crm-sync`, so the deals are current. For a business that works from files, run `make csv-import` with this
   month's files instead, and `CRM=csv` above.

To see every month at once, with what the cleanups and the missed-revenue list came to in total, open the page with
buttons and press *See the results* ([page.md](page.md)).

## What each number means

| Number | What is counted | Where it comes from |
| --- | --- | --- |
| CRM records fixed | Records with a value filled or corrected and not put back, and duplicates merged and checked. Lead scores and owner changes don't count | The write-back journal |
| Meetings with people we contacted | People we had contacted who booked a meeting that month, each person once | The outreach log |
| New deals after our outreach | Deals opened 1 to 90 days after someone at that company, already contacted by us, said yes: they were interested, or booked a meeting | The outreach log and the CRM copy |
| Of our deals, won this month | Those same deals, marked won in the CRM, in the month they closed | The CRM copy |
| Quiet or lost deals revived | Deals on the missed-revenue list, where someone at that company said yes that month, 1 to 90 days after the deal was listed, and the deal has moved since it was listed | The missed-revenue list, the outreach log and the CRM copy |
| Winning messages found | Tests the GTM Engine finished that month with a winner at medium or high confidence that kept its safety limits | The Engine's own files, each one checked against its seal and its saved counts |

Money is each deal's own amount in the CRM. A deal with no amount is named, never guessed, and two currencies are never
added together.

**Three ways a number can read.** `4` is a count with nothing known to be missing. `At least 4` means something may be missing,
and the line under it says what. `Not measured` means nobody has checked. A 0 is shown only when it was measured.

## What is never counted as ours

- A deal opened the same day as the yes, or before it: nothing says which came first.
- A deal at a company that was already a customer or already had a deal open, on the day of the yes or just before this
  deal. So the first order after a yes is ours, and repeat orders aren't.
- A deal after the person took the yes back, unsubscribed, or asked us to stop. A yes they give later counts again.
- A deal tied to someone the CRM lists at two companies.
- A person we have no record of contacting first. An email left as a draft is no record: GTM Stack can't tell whether it
  was sent. If someone said yes after only a draft, the numbers read "At least" or "Not measured" and say so.

The page names these under "Seen, but not counted as ours", with the reason.

## Limits

- It shows the order things happened in. It can't prove our message was the reason: a deal may have come another way in
  the same weeks.
- The CRM copy has no date for a deal's change of stage. A revived deal has moved since it was listed, but maybe before
  the person's yes.
- Every answer is kept with its day from this version on. Before it, only a person's first yes on each channel was kept,
  and a no erased it, so a month from before may read low.
- `make by-hand ... undo` takes back every day that answer was recorded for. Record the right ones again with `--on`.
- A page is worked out from today's records each time it is made. Making an old month again can change it, if a deal
  was lost, merged or deleted since. Keep the copy you sent.
- An amount is shown with a dollar sign when the CRM copy holds no currency for it.
- Merged duplicates come from `make crm-cleanup`, and revived deals need `make missed-revenue` to have listed them first.
  Until those have run, neither is claimed.
- It is made to print on one sheet. A very full month, with long names in every list, can run a few lines onto a second.
- The missed-revenue list hides a stage that looks like a phone number or address. Whether such a deal moved can't be told, so
  it isn't counted unless it was won, and the number says so.
- Days are those of the computer GTM Stack runs on.

The page names companies, so it stays in `out/`, which is never committed. Offboarding deletes it.

## How it was tested

`tests/outbound/stress_monthly.py` makes random months and checks each page against a second, plainer reading of the rules
above. The same number always makes the same month, so a failure can be run again:

```
python tests/outbound/stress_monthly.py 1000000
```
