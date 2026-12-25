# Who to contact first

**Internal, not part of what customers buy.** We use it to choose which companies we contact ourselves. The customer
package (`packaging/build.sh`) leaves out this guide and the command.

Companies are more likely to be losing customers right after something changes there. `make triggers` keeps the changes you
see in the business's own database, adds up points for each company, and writes one page with the ones to contact first at
the top.

```
make triggers TENANT=acme ARGS="--add seen.csv"
```

It opens no page, contacts nobody, sends nothing and buys nothing. For a business with its own folder, add
`--out out/acme` inside `ARGS`.

## What counts, and how much

| Sort | Change | Points | Before you count on it |
| --- | --- | --- | --- |
| Expansion | Bought or merged with another company | 3 | Is the company they bought still run separately? |
| Expansion | Opened a new site, product line or sister company | 2 | Is it open yet, or only announced? |
| Systems | Switched its order, accounting or customer system | 3 | Is it a new system, or only a new look on the website? |
| Sales gap | Sales jobs open 60 days or more in two or more territories | 3 | Is it the same job in each place, and not one for growth? |
| Sales gap | Sales job open 60 days or more | 2 | Is the job replacing someone, or added for growth? |
| Sales gap | Sales job open | 1 | Is the job replacing someone, or added for growth? |
| Sales gap | New salesperson | 1 | Did they replace someone? |
| Sales gap | A rep of five years or more left | 1 | Has a colleague already taken over? |
| Leadership | New owner, president or sales leader | 2 | Is the person new, or only the title? |
| Customer risk | Three or more service complaints | 2 | Are they about one bad week? |
| Customer risk | Raised prices | 1 | Did every rival raise prices too? |

- Only the highest change in each sort counts, however many there are.
- Changes with one cause count once. A sale of the company that brings a new owner and a new system is one cause: write the
  same words under Cause in both rows.
- It must have happened less than 12 months ago. It needs its date, and a page that shows it which someone opened in the
  last 7 days. Without all of these it earns nothing, and the list says what to find.
- A job counts as open for as long as it was when someone last looked. Service trouble takes 3 different complaints, and a
  rep who left has to have been there 5 years.

| Group | Who is in it |
| --- | --- |
| Contact first | At least 5 points from 2 sorts of change, one of them worth 3 |
| Check first | On hold, or 3 points or more once what is missing is found, but not at the bar yet |
| Wait | Everyone else |
| Already contacted | Contacted, with nothing new recorded since |

The numbers are settings at the top of `src/gtm_stack/outbound/triggers.py`. This list covers the change only: whether the
company fits, and whether to pay for its contact details, are decided elsewhere.

The points are our judgment, from research on other companies. They prove nothing about one company: only its own invoices
show who stopped ordering.

## The file you give it

One row for each change you saw. Spaces and capitals in the column names don't matter.

| Column | What to put in it |
| --- | --- |
| Account, Website | The company and its own website. The website is how it is known, so keep it the same |
| Trigger | `bought a company`, `new site or line`, `system switch`, `sales job open`, `sales hire`, `rep left`, `new leader`, `service trouble`, `price increase`, or `none` when you looked and found nothing |
| Happened On | The day or month it happened: `2026-11-14` or `2026-11`. Empty if the page doesn't say |
| Seen On | The day you looked, like `2026-12-25` |
| Source URL | The page that shows it. Empty if there is none |
| What We Saw | One sentence in your own words |
| Who | For `rep left`: which rep, by job or territory, such as `outside sales, Tucson`. For `sales job open`: its territory. For `service trouble`: which complaint, such as `late order in May` |
| Years There | For `rep left`: whole years, if you know |
| Ruled Out | Why it doesn't count after all, such as `the job is for growth`. Leave it empty when it does |
| Cause | What it came from, when another row has the same cause, such as `sale of the company` |

Who, Years There, Ruled Out and Cause may be missing, except Who for `rep left` and `service trouble`. Don't write people's names: nothing here needs them.

One bad row refuses the whole file, and says which rows to fix. To correct a row, change it and add the file again: the
same company, trigger, page and Who is one row in the database, and the later look wins. To keep a change
counting, open its page again and add the row with the new Seen On.

## What to do after

```
make triggers TENANT=acme ARGS="--contacted firm.example"
make triggers TENANT=acme ARGS="--contacted firm.example --on 2026-12-20"
make triggers TENANT=acme ARGS="--hold firm.example --why 'confirm their size'"
make triggers TENANT=acme ARGS="--leave-alone firm.example"
make triggers TENANT=acme ARGS="--put-back firm.example"
```

A contacted company leaves the top until something new that counts is recorded after you wrote that down. One on hold keeps its
points and is listed under Check first with the reason. One left alone isn't listed
again, whatever happens there, until you put it back.

## What you get

In `out/triggers/`: `contact-first.html` to read, and `contact-first.csv` with every company. They name companies, so they
stay on your computer, and the command prints only counts.

`make data ARGS="erase ..."` deletes both files, and any change whose page is that person's own LinkedIn page, when the CRM
copy or an earlier send told GTM Stack which page is theirs. `offboard` deletes everything.

## What it can't do

- It doesn't look for changes by itself. A person, or an assistant they ask, reads the pages.
- It can't tell whether a page says what the row says. Open it before you call.
- It doesn't know who was emailed, called or written to by the other commands, so say so with `--contacted`, and it doesn't
  check do-not-contact lists: the sending commands do.
- No customer's results stand behind the points yet.
