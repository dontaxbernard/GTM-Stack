# Check leads before paying to look them up

A paid lookup answers whatever it is asked. If someone has left, or the company was matched by its name alone, you pay for
another person's details. `make lead-check` reads your list and the proof collected for it, and writes the leads worth
paying for, with a price. It buys nothing, opens no page and calls no service.

```
make lead-check LEADS=leads.csv ARGS="--proof proof.csv --price email=0.02 --price phone=0.05"
```

`--price` names what you want (email, phone or both) and the highest price of one. Add `--out out/<business>` for a
business with its own folder.

## The two files

**Leads**, one row per person: `Account`, `Website`, `Contact Name`, `Contact Title`, and if you have them `Contact LinkedIn
URL`, `Work Email` and `Phone`. What a row already has isn't bought again. A company with two domains lists both in the
website cell: `acme.example; acme-mail.example`.

**Proof**, one row for each page or search you looked at for free. A lead can have several.

| Column | What to put in it |
| --- | --- |
| Account, Contact Name | The same as in the lead file |
| Source | The site or tool: `Company team page`, `LinkedIn profile`, `Clay people search` |
| Source URL | The page you opened. For a search with no page of its own, leave it empty |
| Checked On | The day you looked, like `2026-12-23` |
| Name Seen | The person's name as the source shows it |
| Company Seen | The company's name as the source shows it |
| Company Website Seen | The company's website as the source shows it. Empty if it shows only the name |
| Title Seen | Their job title as the source shows it. Empty if it shows them at the company but not the job, which holds the lead as `check` |
| Still There | `yes`, `no`, or `not found` if you searched and they weren't there |
| Started On | Optional: when this job began, like `2026-08` |

Write what the source shows, not what the lead file says. Copying the lead's own values across makes the check worthless.

## What passes

A lead goes on the buy list when all of these hold:

- Its proof is one page on the company's own website, or the person's own LinkedIn profile, or two different other
  sources. One database alone isn't enough, because it can be months out of date.
- Each source was looked at in the last 30 days, and shows the same name, the same company and the same job, still
  there today. At least one ties the company to its website; the others may show its name alone. A title may be written fuller or shorter (`VP Sales`, `Vice President of Sales, West`).
- They weren't looked for on the company's own website and missing, unless their LinkedIn profile shows the job.
- The row has a full name, a job title and the company's own website. The LinkedIn address, when there is one, is the
  person's.
- It isn't a test record, listed twice, or someone who asked you not to contact them.

Any source that disagrees holds the lead until a person sorts it out: fix the lead, or delete the proof row if it was about
someone else.

## What you get

In `out/lead-check/`:

- `buy-list.csv`: who to look up, what for, the most each can cost and the proof. Someone who started the job in the last
  180 days has a note: paid databases often still hold the last employer, so refuse an address on another domain.
- `not-buying.csv`: everyone else and why. `check` means fix the row or its proof and run it again, `stop` means don't
  pay for them, and `have it` means nothing is left to look up.

Read the buy list and say yes to it before anyone runs a lookup. Every run replaces both files, and a run that is refused
leaves neither, so an old list is never bought from by mistake.

## What it can't do

- It trusts the proof file. Made-up or careless proof passes.
- Two people databases may both copy LinkedIn, so two that agree are weaker proof than one page on the company's own site.
- It can't stop a lookup bought straight from the provider. It only works if you run it first.
- Remarks added to a title, such as "open to work", are mostly not understood. Read the title when you write it down.
