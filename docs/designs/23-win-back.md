# Win-back: the contact, the owner and the email for each slipping customer

Status: built. Run on made-up invoices and CRMs only. The guide is [docs/win-back.md](../win-back.md).

## Problem

The slipping list names a customer and a dollar amount. A rep then has to find the company in the CRM, work out who buys
there, check who owns the account and whether they asked to be left alone, and write something. Most lists die at that step.

**Internal customer:** the rep or owner who works the list, and the customer who gets the email.

## Primary metric

**Nobody is contacted who shouldn't be: not the wrong company, and not somebody who said no.** Finding a contact for every
customer comes second, so anything unsure is a question and has no email.

## How it works

1. **Who slipped** comes from `make slipping`, unchanged (`cli/slipping.look`).
2. **Which company** (`revenue/win_back.py`, `Crm.find`). By name, with the grouping of duplicate records that the missed
   revenue list uses. One company, or it is a question.
3. **Which person** (`Crm.choose`). Job title, then last contact. The rules for a no are the missed revenue list's own
   (`revenue._Finder`), so the two can't drift apart.
4. **As they are now** (`cli/win_back.settle`). The warehouse holds hashes, never names or addresses, so the chosen people
   are read from the CRM or the files. If one said no since, left or was deleted, the choice is made again.
5. **Send** through `make outbound-send`'s own function: the same preview, typed yes, limits, log and audit.

## Decisions

- **By name only.** Invoices rarely hold a website, and an accounting email is often a shared inbox. So a one-word name
  needs its ending to match too, and two companies with one name always go to a person.
- **Two customers at one CRM company are a question.** One may be ordering for both, and then nobody was lost.
- **A person's yes is tied to the last order.** When they order again and slip again, it is asked again.
- **No amounts in the email.** The invoices may be missing something, and a customer who reads a wrong total stops reading.
- **No database change.** Sends are logged where every email is, under an id made from the address and the last order.
- **Reads owners one by one on HubSpot**, and only for names on the list, so the key needs one more scope only when names
  are wanted.

## Not built

A button on the page, sending from each owner's mailbox, follow-ups, and a run each month on its own.
