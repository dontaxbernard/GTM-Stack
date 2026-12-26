# Winning back customers who stopped ordering

`make slipping` says who stopped ordering or orders less. `make win-back` adds what a person needs to act on it: whom to
contact at each one, who owns the account, whether they asked to be left alone, and an email that is ready to send.

```
make win-back TENANT=acme CRM=hubspot FILES=invoices.csv NAME="Acme Supply"
```

`CRM` is `hubspot`, `salesforce` or `csv`. `FILES` is the invoice export, as in [docs/slipping.md](slipping.md), and every
option of `make slipping` works here too. `NAME` is your business's name as customers know it, because it goes into the
emails. Import or sync the CRM first (`make import-crm` or `make crm-sync`): the copy may be 7 days old, or 24 hours when
you send.

## What you get

In `out/win-back/`, replaced by every run: `win_back.html`, one page to read or print, and `win_back.csv` with everyone.
Each customer on the slipping list is in one of four groups:

| Group | What it means |
| --- | --- |
| Email ready | One sure match in the CRM, someone there who may be emailed, and an email written for them |
| Call them | The same, but the CRM only has a number that may be called |
| Check first | Something is unsure, and the row says what. There is no email until it is settled |
| Do not contact | They asked to be left alone. They are listed so that nobody calls them by mistake |

**Which company.** The customer's name on the invoices has to be the name of one company in the CRM. Capital letters and
`Inc` don't count. Two companies with the name, a name that is only close, or one word that fits with a different ending is
"check first", with the companies it may be.

**Which person.** Whoever buys (purchasing, procurement, buyer), then whoever runs the company, then whoever runs
operations. Among equals, the one somebody talked to last. The reason is written beside the name. When nothing tells several
people apart, nobody is picked and the row says so. People whose record says they left are passed over.

**Who is left alone.** A no counts wherever it was given: on any record of that person, on one deleted since, in a status or
a lost deal's reason, on your do-not-email list, or on the company's own row in a file. The chosen people are read from the
CRM again on each run, so an opt-out since the last sync counts too. HubSpot has no standard "do not call" field. Until you
[map yours](runbook.md), no HubSpot number is shown.

**Also checked first:** an open deal, or anybody there contacted in the last 14 days or with something scheduled, because a
colleague may already be talking to them.

## Settle "check first"

Save a copy of `win_back.csv` outside `out/win-back/` and fill in either column:

- `Right Record`: the company's id in the CRM, from `It May Be` or from the CRM itself.
- `OK To Contact`: `yes` when you looked and it is fine.

Then run it again with `ARGS="--answers checked.csv"`. A yes lasts until that customer orders again. It never overrides
somebody who asked to be left alone, and it doesn't say whom to contact when nobody could be picked: give that person their
job title in the CRM.

## The emails

One short email for those who stopped and one for those who order less. They say how often the customer used to order and the
month of the last order, ask what went wrong, and offer a price. They hold no amounts. To use your own words:

```toml
[stopped]
subject = "Your orders from {us}"
body = "Hi{first},\n\n{customer} used to order from us {rhythm}. What changed?"

[less]
subject = "Your orders from {us}"
body = "Hi{first},\n\n{customer} has ordered less lately. Did we get something wrong?"
```

and `ARGS="--copy win-back.toml"`. `{first}` is a space and the first name, or nothing when the CRM has none that reads like
one. `{month}` is the month of the last order. Text that reads as if a machine wrote it is refused, with the phrase; keep a
phrase you mean with `wording_ok = ["the phrase"]` at the top of the file.

## Send them

Nothing goes out by itself. Copy an email into your own mailbox, or connect one ([docs/email.md](email.md)) and add
`ARGS="--send"`. It shows each email in full and sends only after you type `yes` and the number of emails. `--only "Birch
Labs"` and `--skip "Birch Labs"` choose customers, by the name on the invoices.

The daily limits, do-not-email list and domain checks of `make outbound-send` all apply. A customer gets one email each time
they slip, and none within 90 days of another email from here to the same address.

## What it doesn't do

- Emails go out from the one connected mailbox, not from each account owner's.
- It writes one email with no follow-ups, and there is no button on the page yet.
- It reads English job titles.
- It can't know that a contact left when nobody wrote it down, or that a customer closed. Ask the owner.
- HubSpot shows owners' names only when the key has `crm.objects.owners.read`; without it the list has their ids and says so.
- For Salesforce contacts it doesn't know when each person was last talked to, only when their company was.
- It ran on made-up invoices and CRMs only: no real accounting export or live CRM yet.

The files hold names, numbers and addresses. `make data ARGS="erase ..."` and `offboard` delete them ([runbook](runbook.md)).
