# The missed revenue list

Money already in the CRM that nobody is working: open deals that went quiet, lost deals worth another try, and leads
nobody followed up with. `make missed-revenue` puts them in one call list, the biggest deals first.

```
make missed-revenue TENANT=acme CRM=hubspot
```

`CRM` is `hubspot`, `salesforce` or `csv`. It reads the copy the last `make crm-import`, `make crm-sync` or
`make csv-import` made, so run one of those first. A copy more than 7 days old is refused, because people have worked
deals since. It calls no service, changes nothing in the CRM and contacts nobody. For a business with its own folder, add
`ARGS="--out out/acme"`.

## Who goes on the list

| Kind | On the list when | Left out when |
| --- | --- | --- |
| Deal gone quiet | Open, with nothing logged for 30 days | Something is scheduled, or it has been untouched for 18 months |
| Lost, worth another try | Lost 3 to 18 months ago. The last deal lost at each company, not counting duplicates and tests | The reason rules it out ("not a fit", "out of business"), any deal there was lost because they asked to be left alone, they have an open deal, they bought since, or someone is talking to them |
| Lead nobody followed up with | Came in 2 days to 18 months ago with nothing logged. One person for each company | Their status says somebody tried, they became a deal or a customer, or their company has an open deal or one that ended since |

Test records are left out, and so is any lead whom GTM Stack itself emailed, wrote to or called. A company listed twice
counts as one when the copies are safe to merge.

**People who asked to be left alone.** A no counts when it is in the CRM's own "do not call" and email opt-out fields, in
the reason a deal was lost, or told to GTM Stack, on any record of that person. A lead who said no is left out, or listed
only with the way that is still open (Reach By). A deal is left out when everyone at the company said no to everything, and
goes under Check First when anyone there asked not to be called.

To change the days: `ARGS="--quiet-days 45 --lost-after-days 60 --lead-days 1 --oldest-days 365"`.

## What you get

In `out/crm/<crm>/`:

- `missed_revenue.csv`: the call list. Each row has the company, the value, what happened, how many days ago, how a lead
  can be reached, the owner and the record. It doesn't have the names, addresses or phone numbers of the people to call:
  open the record for those. Why a deal was lost is given as a kind ("price or budget"), because people type names into
  that field. The owner is as your CRM gives it: a number in HubSpot, a name or a code from a file.
- `missed_revenue.json`: the counts and totals, and how many records were left out for each reason.

**Check First.** Rows with something in this column come last and are in no total. Each says what to settle before
calling, such as "someone at this company was contacted on 2026-11-20, outside this deal". These rows are common:

- Nothing was ever logged on the deal, so someone may have talked to them and not written it down.
- The deal isn't linked to a company, so nobody can say who asked not to be called or whether they bought since.
- Another open deal there has the same amount, or another company record looks like the same company.
- A lead whose company had a deal before: a former or current customer.
- Salesforce says a task is overdue, but not whether another one is still ahead.

**A link to each record.** For HubSpot, set `HUBSPOT_PORTAL_ID` to the number at the top right of your HubSpot account
before you run it. For Salesforce the link uses `SALESFORCE_INSTANCE_URL`, which you already set to import. For CSV files
the record is the id in your file, or the file and row.

## What the value means

- It is the deal's own amount in the CRM. A deal with none is listed with an empty value, and a lead has no value. Nothing
  is estimated.
- It is money that may be won, not money won or found. Quiet and lost deals have separate totals, and currencies are never
  added together.
- Salesforce amounts are read as one currency. If your org uses several, map it (`currency = ["CurrencyIsoCode"]` under
  `[salesforce.fields]`, [runbook](runbook.md) section 3b).

## What it needs from your CRM

- **Activity dates.** HubSpot and Salesforce fill them when emails, calls and meetings are logged. If nobody logs them,
  nothing here can be called ready: a deal with no activity date goes under Check First. The printed summary says how
  many deals and people have one.
- **A "do not call" field.** HubSpot has no standard one: map yours (`do_not_call = ["your_property"]` under
  `[hubspot.fields]`, [runbook](runbook.md) section 3b). Salesforce needs Read on DoNotCall for contacts and leads. When
  none was read, the command prints a warning, and you check each record before you call.
- **CSV files.** Add Last Activity Date (or Last Contacted) to the deals and contacts files, and Create Date, Lead
  Status, Do Not Call and Unsubscribed to the contacts file. Do Not Contact and DNC are read
  too. Someone with no create date is left out and counted by the import, because nobody can say how long they have
  waited.
- **Salesforce.** Leads need Read on the Lead object ([runbook](runbook.md) section 1). Salesforce has no standard field
  for why a deal was lost: map yours as `loss_reason`, or deals lost for good stay on the list.

## The first time each record was listed

The first time a deal or lead is listed as ready, its stage, value and date are kept in the business's own database
(table `revenue_listed`) and never overwritten, so a deal that comes back later can be told from one that was never quiet.
Being on the list doesn't mean the list won the deal.

## What it can't do

- It knows only what was logged. A call nobody wrote down looks like silence.
- Reasons and statuses are read as common English words. One it doesn't know stays on the list as
  "the reason is in the record": read it before you call.
- An email opt-out alone doesn't stop a call: the row says to call instead of email.
- For CSV files, 7 days is counted from the import, not from the day the file was exported. Export just before you import.
- In Salesforce, logging a call may not mark the deal as changed, so an hourly sync can miss it until the daily full one.
  Run a full sync (`make crm-sync CRM=salesforce SYNC_ARGS="--mode full"`) before a day of calls.
- A sync refuses to drop over 10% of the leads at once. The merges
  of our own cleanup don't count. After a big clean-up by hand, run it once with `--allow-large-delete`.
- HubSpot marketing emails don't count as activity, so a deal or lead that got only those is listed.
- Deal names aren't read, because they often hold a person's name. Use the link to see which deal it is, or for a CSV file its id or
  row.
- A deal in a CSV file with no id of its own is known by its file and row. Keep the same file names and row order, or it
  counts as listed for the first time again.
- It hasn't run on a live CRM yet, only on made-up records in each system's format.
