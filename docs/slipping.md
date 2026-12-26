# Customers who are slipping

`make slipping` reads the invoices your accounting system exports and answers one question: who used to buy from you and has
stopped, or buys clearly less, and how many dollars is that? It sends nothing, changes nothing, and calls no service.

On [the page](page.md) it is a button: *Find slipping customers*, choose the file, and read the list there. The page
deletes its copy of your file once the list is made. From a terminal:

```
make slipping TENANT=acme FILES=invoices.csv
```

`FILES` is one Excel (`.xlsx`) or CSV file, or a folder that holds several. For a business with its own folder, add `ARGS="--out out/acme"`.

## The file

Export every invoice of the **last three years**, up to today, as Excel or CSV. Two years is the least that works well: with less, a
customer who buys only in summer looks like one who stopped. Files that overlap are fine when they have invoice numbers.

- **QuickBooks Online**: Reports, then Sales by Customer Detail, for the last three years. Export to Excel or CSV, and use the
  file as it is, with no need to open it.
- **QuickBooks Desktop**: the same report, then Excel, then Create New Worksheet, and save it.
- **Xero**: the invoices list, then Export.
- **Anything else**: a list with the customer, the invoice date and the amount on each row. An invoice number helps. The
  menus above can differ by plan and version.

Payments, estimates, bills, drafts, and voided, failed or canceled sales are left out. Credits and refunds are taken off, and
an invoice credited in full within 90 days counts as no order. The file doesn't say which invoice a credit is for, so when
that decides whether someone ordered lately, the row says to check first. If a column has a name this
doesn't know, say which it is: `ARGS='--column customer="Bill To" --column amount="Net Sale"'`.

## What you get

In `out/slipping/`, replaced by every run:

- `slipping_customers.html`: one page to read, print or show, with the totals and the 25 largest of each kind.
- `slipping_customers.csv`: everyone on the list with why, the most money first within each kind. The two kinds are ranked
  apart, because one amount is a year's billing and the other a drop over three to six months.

| What happened | What puts a customer there | What the amount is |
| --- | --- | --- |
| Stopped ordering | No order for over 30 days, well past their usual gap (twice it, or 60 days past it if that is sooner), and over a tenth longer than any gap in the two years before | What they were billed in the 12 months up to their last order, less credits since |
| Ordering less | Billed at least 30% less in their last 90 to 182 days than in the same days a year earlier, and less than in each stretch of that length before that, counted back to back over three years. The last nine months are left out, since a slide may have begun in them | The difference between the two |

The amounts are added up from your invoices. Nothing is estimated, and none of it is money sure to come back.

**Check first** comes last, and its rows are in no total: a customer with nearly the same name may be the same one, when
they are new or began to order more just as this one slipped; one
huge invoice may be a slip of the keys, they may be buying more again already, a credit may have
taken back their last order, or there is too little history to be sure.
The row says which.

Everyone else is counted at the end of the page with why: buying as usual, too few orders, too new, stopped over 18 months
ago, credits that cancel their billing, or a name for many buyers such as Cash Sale. So are the rows that were not counted.

Read a name against what you know before anyone calls. The list does not know who asked not to be called, who owns the
account, or that a customer closed.

## When it refuses

It would rather stop than show a wrong list, and a run refused for its files leaves no earlier list behind. It stops when:

- the last invoice is over 45 days old, because customers may have ordered since;
- nobody was billed for a month in a business that bills nearly every day, because a file may be missing. If you were
  closed, add `ARGS=--allow-gap`;
- a date like 03/04/2026 could be March or April. Add `ARGS="--dates mdy"` or `dmy`;
- more than 1 row in 20 can't be read (3 are always let through, and counted on the page), or two files with no invoice numbers may hold the same sales;
- the folder holds an old Excel file (`.xls`), a Mac Numbers file or another folder, which would be passed over;
- an Excel file is damaged, has invoices on more than one sheet, or has amounts that are formulas nobody worked out yet: open it
  in Excel, click Enable Editing and save it.

The page also shows a warning at the top when it had to guess, such as when an invoice's rows all have the same amount.

**Rows that are exactly alike on one invoice.** When the file has a column for what was sold (item, part, quantity, price,
hours), or an invoice shows two different amounts, each row is a line and equal lines are added up. So a row pasted in
twice by mistake counts twice there; the page warns when it is over 4 rows in 10. In any other file the second row is left
out, counted on the page, and that customer goes to "check first".

## Changing the rules

`--quiet-days 45`, `--drop 40` (percent) and `--oldest-days 730`. Fewer quiet days find a stopped customer sooner and list
more who are only late.

## How sure it is

Measured on made-up customers only. On December 26, 2026 it read the three files QuickBooks Online exports from its own practice
company (Excel, Excel with grouping, CSV): all 22 customers' totals and the $10,280.05 at the bottom came out the same. That
shows the file is read right, not that the list is: the practice company has under four months of sales. No business's own
books have been read yet, nor any file from QuickBooks Desktop, Xero or another system.

**Many customers and many years.** Twelve years of made-up sales, in the layouts QuickBooks Online and Xero export, with doubled and
misspelled customer records, on a computer with 4 cores and 15 GB of memory:

| Customers | Rows | Excel | CSV |
| --- | --- | --- | --- |
| 10,000 | 2 million | 77 s, 1.4 GB of memory | 62 s, 2.5 GB |
| 20,000 | 4 million | 204 s, 1.8 GB | 155 s, 4.9 GB |
| 30,000 | 6 million | 313 s, 2.4 GB | 242 s, 7.3 GB |
| 40,000 | 8 million | 435 s, 2.9 GB | 355 s, 9.5 GB |

All 22,750 customers planted as stopped or ordering less were found. Of 61,000 steady ones, 4 were listed by mistake. Of 3,130
customers whose orders had moved to a second record, 23 were still called slipping, and the rest were marked to check first or
left off. An ordinary laptop runs short of memory on a CSV past about 4 million rows: use Excel, or three years,
which is all the list needs. The page takes 500 MB, about 20,000 customers over twelve years as CSV.

- A customer who orders at even times and is fine is listed by mistake up to 1 time in 100, or up to 4 when the size of their
  orders varies a lot. One whose orders come at random times, 3 to 6 times in 100.
- One who orders every week, two weeks or month and drops by 60% is nearly always found. One who orders a few times a year,
  or at random, is found late or not at all: there are too few orders to tell a drop from luck.
- A customer who moved to a whole new name is listed as stopped, and nothing in the file shows otherwise. A payment typed as
  an invoice hides one who stopped.

The list holds customers' names. `make data ARGS="erase ..."` and `offboard` delete it ([runbook](runbook.md)).
