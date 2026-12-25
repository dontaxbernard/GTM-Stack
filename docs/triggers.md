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

| Trigger | Points | Before you count on it |
| --- | --- | --- |
| `bought a company` | 3 | Is the company they bought still run separately? |
| `system switch`: a new order, accounting or online ordering system | 3 | Is it a new system, or only a new look on the website? |
| Empty sales territory, worked out from `sales job open` and `rep left` | 3 | Is the job replacing someone, or added for growth? |
| `new leader`: a new owner, president or sales leader | 2 | Is the person new, or only the title? |
| `service trouble` | 2 | Is it a pattern, or one angry review? |
| `rep left`, when one rep of five years or more is gone | 1 | Has a colleague already taken over? |
| `price increase` | 1 | Did every rival raise prices too? |

- Each trigger counts once for a company, however many pages show it, and only for 12 months.
- It needs its date and a page that shows it. Without one of them it is listed under Check first and earns nothing.
- A territory counts as empty when a sales job is still open after 60 days, or when two reps left within six months. While it
  counts, one rep leaving isn't counted again. A job post with no date counts from the first day you wrote it down.
- A job page last looked at over 45 days ago has to be looked at again before it counts.

| Group | Who is in it |
| --- | --- |
| Contact first | 5 points or more, or two different triggers worth 2 or more each |
| Contact next | 3 or 4 points |
| Check first | On hold, or would reach 3 points if a missing date or page were found |
| Wait | Everyone else |
| Already contacted | Contacted, with nothing new recorded since |

The points are our judgment, from research on other companies. They prove nothing about one company: only its own invoices
show who stopped ordering.

## The file you give it

One row for each change you saw. Spaces and capitals in the column names don't matter.

| Column | What to put in it |
| --- | --- |
| Account, Website | The company and its own website. The website is how it is known, so keep it the same |
| Trigger | `bought a company`, `system switch`, `new leader`, `service trouble`, `rep left`, `price increase`, `sales job open`, or `none` when you looked and found nothing |
| Happened On | The day or month it happened: `2026-11-14` or `2026-11`. Empty if the page doesn't say |
| Seen On | The day you looked, like `2026-12-25` |
| Source URL | The page that shows it. Empty if there is none |
| What We Saw | One sentence in your own words |
| Who | For `rep left`: which rep, by job or territory, such as `outside sales, Tucson` |
| Years There | For `rep left`: whole years, if you know |
| Ruled Out | Why it doesn't count after all, such as `the job is for growth`. Leave it empty when it does |

Who, Years There and Ruled Out may be missing. Don't write people's names: nothing here needs them.

One bad row refuses the whole file, and says which rows to fix. To correct a row, change it and add the file again: the
same company, trigger, page and rep is one row in the database, and the later look wins. To keep a job post counting, look
at the page again and add the row with the new Seen On.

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
