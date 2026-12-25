# The buy gate

Stops anyone paying for a lead's email or phone before the research is done. It runs on Donta's Mac, inside Claude Code,
where every Treg purchase starts. It is our own tool, not part of what customers buy.

A purchase needs all of this, in order. One miss blocks the whole batch.

1. **Every company passes every research check** (below), each with a page looked at in the last 7 days.
2. **The council's final verdict is "buy"**, with no open holds, on exactly this research. If the research changes, it rules again.
3. **Donta presses Allow** on a prompt that names the companies, the people and the most it can cost. One yes, one run.

Then the gate makes the lookups itself: emails first, phones only if every email at that company came back valid, never
over the approved amount, and never the same person's detail twice.

## The checks

| Check | What passes |
| --- | --- |
| Owner | A family, a founder, its employees or a hands-on owner. The gate opens the page and finds the quoted words |
| Sales and staff | $10M-$50M and 20-200 people, each from 2 different sites inside the range. One site outside it needs 3 inside. Two outside fail |
| Sales team | 4 to 20 people |
| Software team | Looked for in two places, none found (developers, RevOps, BizOps, go-to-market) |
| Reorders | The company's own page shows it sells things businesses buy again |
| State | CA, OR, WA, AZ, CO, NV, TX |
| People | 2, each with a LinkedIn address, one the owner, president or CEO |
| Still works there | The company's own site plus one more source, or a Clay search plus two other sites, all with the same name, title and company. Any that disagrees fails |
| Signals | 2 different ones from the last 12 months, 5 points or more, one worth 3, each with a date, a page that opens and holds the quoted words, and why it matters to that person |

Signal points: 3 = bought a company, switched systems, sales job open 60+ days, two salespeople left. 2 = new owner or
leader, service trouble. 1 = long-time salesperson left, price increase. **The signal threshold is provisional until the
council rules on it.** Every number is a plain setting at the top of `gate.py`.

## The batch folder

- `companies.csv`: Account, Website
- `evidence.csv`: Website, Check, Contact Name, Value, Quote, Source URL, Checked On, Happened On, Why It Matters. One row per
  page. Check is `owner`, `sales` (millions, `20-40`), `staff`, `sales team`, `software team` (`none found`), `reorders`
  (`yes`), `state` or `signal` (one row per person it matters to, with Contact Name).
- `leads.csv`: Account, Website, Contact Name, Contact Title, Contact LinkedIn URL, Work Email, Phone. Details already filled
  in aren't bought.
- `proof.csv`: the same columns as `make lead-check` in GTM Stack.
- `council/` with `responses-named.md`, `reviews.md`, `verdict.md`, and `council.json`:
  `{"digest": "<printed by check>", "finished": true, "chairman": true, "advisors": 5, "reviews": 5,
  "companies": {"acme.example": {"ruling": "buy", "holds": []}}}`

`python3 gate.py check <folder>` says what fails. It is free, and works anywhere the web pages can be opened.

## What it blocks

The `treg call` and `treg topup` commands however they are written, scripts that contain them, direct requests to the
seller, its connected tools, Clay's paid lookups, and edits to the gate. If the gate itself breaks, buying stays blocked.
A stand-in for the `treg` command is a second lock for anything the first misses. If an update of treg replaces it, the
gate refuses to buy until it is put back.

## What it can't stop

- A purchase made by hand on a website, in a plain Terminal by its full hidden path, or on another computer.
- Made-up research. It opens the owner and signal pages itself; for the rest it trusts what was written down, and the
  council is the check on that.
- Code that hides the seller's name on purpose. It guards against mistakes and haste, not a determined attacker.
- A detail that comes back empty. A miss can still cost about a cent.

Clay's cloud connection isn't covered: this runs only in Claude Code on the Mac.
