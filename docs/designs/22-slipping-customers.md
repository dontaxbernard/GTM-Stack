# Slipping customers: who stopped or orders less, from the invoices

Status: built. Run on made-up invoices only. The guide is [docs/slipping.md](../slipping.md).

## Problem

A supplier with repeat orders loses customers without a word: nobody cancels, the orders just thin out. The CRM doesn't show
it, because reorders often never touch the CRM. The invoices do, and every business has them.

**Internal customer:** the owner, and the rep they hand the list to.

## Primary metric

**Every name on the list, and every dollar beside it, can be checked against the invoices.** A list that names good
customers is thrown away after one look, so a doubt keeps a row out of the totals.

## How it works

1. **Read** (`revenue/invoices.py`). Finds the header under a report's title, tells sales from payments and estimates, adds up
   an invoice's lines, and counts an invoice in two exports once. A file that can't be trusted is refused.
2. **Who is who.** One customer is every spelling of a name, with or without `Inc`, and every name under one customer number,
   unless more than three names share it.
3. **Judge** (`revenue/slipping.py`). Each customer against their own past. The code has the rules and their numbers.
4. **Show** (`cli/slipping.py`). A CSV and one page that loads nothing.

"Today" is the last day in the files, so days nobody exported don't look like silence.

## Decisions

- **Their own past, not other customers.** Someone who orders twice a year is not slipping in month four.
- **The longest gap of two years, and the lowest earlier stretch.** Both already hold last year's quiet season.
- **The numbers came from simulation**: customers who order evenly, unevenly and at random, with the thresholds moved until
  steady ones stayed off. They are not fitted to real invoices, because there are none yet.
- **Equal rows on one invoice.** Two hours of the same labor and a row pasted twice look the same. A column of things sold,
  or an invoice with two amounts, says the rows are lines, so they are added. With neither, the second is left out and the
  customer is marked "check first".
- **No database.** The files are read, the list is written, nothing is kept. So there is nothing to migrate or to leak.
- **Nothing estimated.** No "revenue at risk next year": the amounts are what was billed.

## Not built

A button on the page, the account's owner and "do not call" from the CRM, and a run each month on its own. Each needs the
invoice's customer matched to the CRM's company.
