# The buy gate

Stops anyone paying for a lead's email or phone before the research is done. It runs on Donta's Mac, inside Claude Code,
where every Treg purchase starts. It is our own tool, not part of what customers buy.

A purchase needs all of this, in order. One miss blocks the whole batch.

1. **Every company passes every check** below, on pages looked at in the last 7 days.
2. **The council's final verdict is "buy"**, with no open holds, on exactly this research. If the research changes, it
   rules again.
3. **Donta presses Allow** on a prompt that names the companies, the people and the most it can cost. One yes, one run.

Then the gate makes the lookups itself: emails first, phones only if every email at that company came back valid, never
over the approved amount, and never the same person's detail twice.

**Buying is locked for now.** `LOCKED` at the top of `gate.py` refuses every purchase until Donta has seen the test results.

## The checks

A miss is a FAIL (rules the company out) or a HOLD (a fact is missing). Both block a purchase. A hold older than 30 days
becomes a fail. After 20 companies with none passing, the gate says to stop.

| Check | What passes |
| --- | --- |
| Owner | A page names a founder, family, private people or employees as owners, and a deal search from the last 7 days shows no outside stake. Any stake held by an investment firm, venture firm or other company fails |
| Sales, $10M-$50M | The company's own figure or named press decides alone. Otherwise two different figures inside and none outside, or three inside and one outside |
| Staff, 20-200 | Two sources inside, none above 250 |
| Sales team | 4 to 20 people, counted by name |
| Reorders | Its own site shows things businesses buy again and again |
| In-house builders | Job titles, staff list and careers page all checked, none found. One developer holds it; two, or anyone in revenue, sales or business operations, fails |
| Head office | CA, OR, WA, AZ, CO, NV, TX |
| People | Two, each with their own LinkedIn link (never opened), one the owner, president or CEO |
| Still works there | The same name, title and company in two different sources from the last 7 days |
| Signals | 5 points or more from two kinds, one worth 3, each with a date in the last 12 months, a page that opens and holds the quoted words, and why it matters to that person |

Signals, by kind (only the best of each kind counts, and events with one cause or one page count once):

- Expansion: bought a company 3; new site, new product line or sister company 2
- Systems: switched system 3
- Sales gap: job open 60 days in 2 territories 3; job open 60 days 2; sales job or hire 1; long-time rep left 1
- Leadership: new leader 2
- Customer risk: service complaints 2; price increase 1

An event known only from Clay, with no date or not on this list, is worth 0. Every number is a plain setting at the top of
`gate.py`.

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
| `reorders` | `yes` or `one-time` | Quote, from its own site |
| `job titles`, `staff list`, `careers page` | `none found`, `one developer`, or what was found | One row each |
| `head office` | The state, as two letters | |
| `signal` | An event from the list above, in the same words | Contact Name, Quote, Happened On, Cause, Why It Matters. One row per person it matters to |

A Quote is at least 3 words in a row, copied exactly from the page: the gate opens the page and looks for them. A Clay row
may leave Source URL empty. For an open job, Happened On is the day it was posted.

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
