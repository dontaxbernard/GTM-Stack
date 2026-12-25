# Manager approval: no merge without the sales manager's yes

Status: built. Run against made-up CRMs only. Builds on [16 CRM cleanup](16-crm-cleanup.md).

## Problem

A rep answers the list of duplicates, and a merge can't be undone. The business wants the rep's sales manager to look at
each merge before it is made, without a terminal, and wants to know later who approved what and when.

**Internal customer:** the sales manager, named as `approver` in the write-back settings.

## Primary metric

**No merge is sent that the manager did not approve, as they saw it.** Every one has a line in the trail with their name.

## How it works

1. **Ask.** Once a cleanup is planned, the rep types their name and gets one HTML file. It shows each merge side by side,
   what is not kept, any doubt, and the details that change too. The rep emails it from their own mailbox.
2. **Answer.** The manager opens the file. No account, no install, no internet. They approve or skip each merge, or send it
   all back with a reason, and sign with a passcode. The page gives them a code to send back.
3. **Hear.** The rep pastes the reply. It counts only when it is whole, signed, about the newest request, and about the
   plan as it is now. Merges the manager skipped leave the plan, with any that was only to go along with one of them, and
   the after file is written again without them.
4. **Require.** `desk.confirmation` and `desk.apply` both refuse a run with no such yes. The page
   and the command go through the same two.

A yes is tied to a seal: the CRM, the run, its corrections, and the SHA-256 of its before file, which names every merge. So
one yes covers a trial and the rest, and never another plan. A plan is good for 7 days, up from 24 hours, to give a manager
time: every record is still read again just before its merge, and left alone if someone changed it.

`review.py` knows nothing of merges: anything that needs a manager's yes gives it a kind, a seal and a list of changes.

## What the signature proves

The browser works a key out of the passcode (PBKDF2-SHA-256, 600,000 rounds, a salt for each manager) and signs the answer
with it (HMAC-SHA-256). The answer names the request and the SHA-256 of everything the page showed.

- **It stops** an answer that was cut off, edited, copied from another request, or given with another passcode, and a rep
  who presses on without asking.
- **It doesn't stop** someone who answers the very first request before the manager does. Each later page tells the
  manager the day their passcode was set, or cleared.
- **It doesn't stop** someone who can write to the database on the rep's computer. The key to check with is there.

A signature nobody on the rep's side could make needs a key kept elsewhere: a service with sign-ins, which would hold
customers' records.

## The page

- One script, which the browser runs by its hash and no other. The page can load nothing and send nothing.
- What a CRM holds is only ever set as text. Characters that hide or reorder text are spelled out.
- Records that are duplicates of each other share one highlight and one group number, and a group's merges are shown
  together. There are 6 colors, so they come back: two groups next to each other never have the same one, whatever filter is
  on, and the number tells groups apart without the color. None is the yellow, green or red that means check first, approved
  or skipped. The number is counted over the whole plan, so a skip or a trial doesn't change it. The rep's own list of
  duplicates has the colors too, but no numbers: it also holds pairs the rep says no to.
- Yes and no so far are kept in the manager's browser, so a closed page or a mistyped passcode costs no work.
- 15,000 merges make a page of 5.5 MB, which opens and signs in under a second.

## The trail

`approvals.csv`, and *Who approved what* on the page: who asked, which manager approved or skipped each change and when, who
started it, and what came of it. It is read from the journal. Requests sent back or asked again are listed too, and each time
a passcode was set or cleared. A cleanup from before this says nobody was asked.

## Decisions

| Choice | Instead of | Why |
|---|---|---|
| A file by email | a page on our site | no server that holds customers' records, no sign-ins, nothing new to run |
| The rep sends it | GTM Stack sends it | no email leaves without a person's yes, and no mailbox to connect |
| Set the passcode with the first answer | a passcode the rep hands over | the rep never knows it |
| A skip is asked again next month | a skip is a no | the manager may only want to wait |
| One yes for all the corrections | one for each | they can be undone; a merge can't |

## Known limits

- Cleaning CSV files has no manager step: it makes copies and changes none of the business's files. Loading a file into a
  CRM merges nothing, and keeps its own rule: the approver's name.
- One manager per connection. When the setting names someone else, they set a passcode of their own.
- The emailed page holds customers' names and details, like the before file it is made from.
- Tried in Chromium only, not yet in Safari or Firefox, and never by a real manager.
