# The buy gate

Stops anyone paying for a lead's phone before the research is done. It runs on Donta's Mac, inside Claude Code, where every
Treg purchase starts. It is our own tool, not part of what customers buy.

## Emails: no research, any tier

Donta's rule, December 25, 2026: "I shouldn't have to go through a gate just to get emails."

- `gate.py free <list.csv>` uses the seller's 30 free lookups a day, then its 30 free checks a day on the addresses it
  found. It asks nothing. Run it again to finish what is left.
- `gate.py emails <list.csv>` pays for the ones still missing. The Allow prompt shows the names and the most it can cost
  ($0.06 each).

The list needs the columns Website, Contact Name and Contact LinkedIn URL (the link may be blank). Results go to
`<list>-found.csv`, one line per person. An address is marked valid only when the seller checked it and it is on the
company's domain. `Check Verdict` keeps the seller's own word; an address that accepts everything counts as "don't send". It stops at a charge over the limit, an answer it can't
read, or three refusals in a row, and never pays for someone twice.

## Phones: research first

One exception: Donta can ask for the phones on one list without the research. Its fingerprint goes in `PHONE_LISTS`, and
`gate.py phones <list.csv>` then shows the names and the most it can cost ($0.20 each) before it buys. Change the list and
it is closed again. Results go to `<list>-phones.csv`.

A purchase through `check` and `run` needs all of this, in order. One miss blocks the whole batch.

1. **Every company passes every check** below, on pages looked at in the last 7 days.
2. **The council's final verdict is "buy"**, with no open holds, on exactly this research. If the research changes, it
   rules again.
3. **Donta presses Allow** on a prompt that names the companies, the people and the most it can cost. One yes, one run.

Then the gate makes the lookups itself: emails first, phones only if every email at that company came back valid, never
over the approved amount, and never the same person's detail twice.

If a run stops partway, run `check` on the same batch again: it offers only what is left, for the smaller amount, and Donta is
asked again. A lookup the seller refused without charging can be tried again. One whose cost isn't known can't, until the
Treg balance shows it wasn't charged (`UNCHARGED` in `gate.py`). Answers the gate couldn't use are saved in `unread.jsonl`
beside it, on this Mac only.

**Buying is locked for now.** `LOCKED` at the top of `gate.py` refuses every purchase until Donta has seen the test results.
`ONCE`, below it, names the batches Donta opened anyway, by the digest `check` prints. Change one word of that research and
its digest changes, so it is closed again. In those batches only, a new sales leader or another sign may rest on a page the
gate couldn't confirm, if Clay's records agree. The Allow prompt says so.

**It pays only for people who can move a deal forward:** an owner, founder, president or CEO, or the head of sales (a VP or
director of sales, or a chief sales, revenue or commercial officer). It goes by title, not by who really signs. A regional
or assistant title doesn't count. Anyone else in `leads.csv` is research, never bought.

## The checks

They are the Tier 1 rule Donta picked on December 25, 2026: the right kind of company, nothing too advanced, a CRM seen,
and two buying signs with at least one strong. The first sales call confirms how the CRM is used.

A miss is a FAIL (rules the company out) or a HOLD (a fact is missing). Both block a purchase. A hold older than 30 days
becomes a fail. After 20 companies with none passing, the gate says to stop.

| Check | What passes |
| --- | --- |
| Owner | A page names a founder, family, private people or employees as owners, and a deal search from the last 7 days shows no outside stake. Any stake held by an investment firm, venture firm or other company fails |
| Sales, $5M-$50M | The company's own figure or named press decides alone. Otherwise two different figures inside and none outside, or three inside and one outside |
| Staff, 20-200 | Two sources inside, none above 250 |
| Sales team | 5 to 30 people, counted by name |
| Reorders | Its own site shows big deals, or things businesses buy again and again |
| CRM | A page outside Clay names one the sales team can keep deals in: HubSpot, Salesforce, Pipedrive, Zoho, Freshsales, Close, Copper, Keap, Monday, Insightly or Nutshell. Or its own job ad says its reps keep a CRM. HubSpot listed only for a website or marketing isn't a CRM |
| Too advanced | It doesn't use Clay, and shows no enterprise security certification (SOC 2, ISO 27001, ISO 42001) |
| In-house builders | Job titles, staff list and careers page all checked, none found. One developer holds it; two, or anyone in revenue, sales or business operations, fails. People who only program what is installed for clients are fine |
| Head office | Anywhere in the United States |
| People | Two, each with their own LinkedIn link (never opened), one the owner, president or CEO |
| Still works there | The same name, title and company in two different sources from the last 7 days |
| Buying signs | Two different ones from the last 12 months, at least one strong, with why each matters to that person |

The buying signs. Everything else, such as a long-open sales job, hiring a sales leader, a new product or flat sales, counts
for nothing.

- Strong: bought a company; a new owner, or a new sales leader from outside (one sign, not two); two or more salespeople
  left; switched its order, accounting or customer system
- Supporting, can only be the second sign: a new branch

The gate opens each sign's page and looks for the quoted words. Only a salesperson leaving may rest on Clay's staff records,
and then the other strong sign needs a page of its own. The same words can't prove two signs. Every number is a plain
setting at the top of `gate.py`.

## The batch folder

- `companies.csv`: Account, Website
- `evidence.csv`: Website, Check, Contact Name, Value, Quote, Source, Source URL, Checked On, Happened On, Cause,
  Why It Matters. One row per page.
- `leads.csv`: Account, Website, Contact Name, Contact Title, Contact LinkedIn URL, Work Email, Phone. Details already
  filled in aren't bought.
- `proof.csv`: Account, Contact Name, Source, Source URL, Checked On, Name Seen, Company Website Seen, Title Seen,
  Still There. One row per person per source, `yes` or `no` in the last column. A Clay people search has Source
  `Clay people search` and no Source URL; it counts as one source.
- `council/` with `responses-named.md`, `reviews.md`, `verdict.md`, and beside that folder `council.json`:
  `{"digest": "<printed by check>", "finished": true, "chairman": true, "advisors": 5, "reviews": 5,
  "companies": {"acme.example": {"ruling": "buy", "holds": []}}}`

What `evidence.csv` takes in Check and Value. Dates are written `2026-12-25`.

| Check | Value | Also needed |
| --- | --- | --- |
| `owner` | `family owned`, `founder owned`, `private owners`, `employee owned`, or `investment firm`, `venture firm`, `another company` | Quote |
| `deal search` | `none found`, or who holds the stake, in the same words | The search page |
| `sales` | $ millions: `40.3` or `25-75` | Source: `company`, `press`, `ZoomInfo`, `LeadIQ`, `Clay`, `Prospeo`, `Growjo` or `ContactOut`. Happened On (the figure's date) for `company` and `press` |
| `staff` | People: `60` or `50-100` | Source, as above |
| `sales team` | The number counted by name | |
| `reorders` | `yes`, `big deals` or `one-time` | Quote, from its own site |
| `crm` | The CRM's name, `CRM in its own words` or `none` | The page. For its own words, a Quote |
| `clay`, `certifications` | `none found`, or what was found | One row each |
| `job titles`, `staff list`, `careers page` | `none found`, `client programmers only`, `one developer`, or what was found | One row each |
| `head office` | The state, as two letters | |
| `signal` | `bought a company`, `new owner`, `new sales leader from outside`, `sales rep left`, `switched system` or `new branch` | Contact Name, Quote, Happened On, Cause, Why It Matters. One row per person it matters to. For `sales rep left`, one row per rep, with the rep's name as the Cause |

A Quote is at least 3 words in a row, copied exactly from the page: the gate opens the page and looks for them, and says
whether the page wouldn't open or the words weren't there. A Clay row may leave Source URL empty.

`python3 gate.py check <folder>` says what fails. It is free, and works anywhere the web pages can be opened.

## What it blocks

The `treg call` and `treg topup` commands however they are written, scripts that contain them, direct requests to the
seller, its connected tools, Clay's paid lookups, and edits to the gate. If the gate itself breaks, buying stays blocked.
A stand-in for the `treg` command is a second lock for anything the first misses. If an update of treg replaces it, the
gate refuses to buy until it is put back.

Work that can't buy carries on: looking at files, and Python scripts that name the seller but only read and write lists.
A script that names the seller and can start a program or go online is blocked, and so is one that imports it.

## What it can't stop

- A purchase made by hand on a website, in a plain Terminal by its full hidden path, or on another computer.
- Made-up research. It opens the owner, reorder and signal pages itself; for the rest, dates included, it trusts what was
  written down, and the council is the check on that.
- Code that hides the seller's name on purpose. It guards against mistakes and haste, not a determined attacker.
- A detail that comes back empty. A miss can still cost about a cent.
- Clay's cloud connection: this runs only in Claude Code on the Mac.
