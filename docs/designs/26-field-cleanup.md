# Field cleanup: phones, job titles, company names and empty fields

Status: built. Run against made-up CRMs only. Builds on [16 CRM cleanup](16-crm-cleanup.md) and
[21 Manager approval](21-manager-approval.md).

## Problem

`fixes.csv` told a person a field was empty or spelled several ways, and left them to type the answer. On a CRM of 40,000
leads that is thousands of rows, and phones, job titles and company names were not looked at for mess at all. We work the
answer out where the business's own records give it, ask where they only hint at it, and leave the rest alone.

**Internal customer:** the rep who answers the list, and the sales manager who approves it.

## Primary metric

**No value is written that a person did not approve as they saw it, and no guess is ever shown as a fact.**

## How it works

1. **List.** Beside each messy field, `change_to` holds the value the CRM's own records back up, and `why` says which. A
   value we only think is right goes in the last column, `guess`, and `change_to` stays empty.
2. **Answer.** On the page each kind of field has one button for everything that is ready (*Use all 312*), with each value
   listed. A guess is never in that button: it is a question of its own, *Is it Reno?* In the file, a guess is written only when
   someone types it into `change_to`.
3. **The manager** sees every correction with its value now, its value after and why, and approves or skips each. They can
   answer a whole kind of field at once. One we guessed, or that someone typed, says so.
4. **Write.** Only what they approved is written, through write-back: the old and new values are in the before and after
   files first, a field someone changed since the list is left alone, and each one can be undone.

## What it proposes

| Field | Ready to approve | Asked as a guess | Left alone |
|---|---|---|---|
| Job title | short forms written out (`Sr. Sales Mgr`), capitals put right, the way most of your records write that title | a word we don't know | `CMO`, `AVP` and others that stand for two things; `do not contact` |
| Phone | the same digits in the style most of your numbers use | ten digits with no country, when your style shows one | another country's, two numbers in one field, one with a country code your style would drop |
| Company name | the way its own people's records write it | `ALDER RIDGE FOODS`: `Alder Ridge Foods` | one short word in capitals, such as IBM |
| Empty company name, on a person | the company they are linked to | when that company's own name is in capitals | |
| Empty website | two or more of its people have an address there, and no other company does | one person does | a free mailbox such as Gmail |
| Empty city, state or country | | its people, or their company, are there | when they disagree |

A phone number that can't be whole (fewer than ten digits, or one digit over and over) is pointed out for a person to fix.
An empty phone is not listed: nothing in the CRM says what it should be.

## Phone numbers need a switch of their own

Write-back never writes contact details. The one exception is this cleanup, for the phone fields a business lists in the
setting `phones`, such as `contacts:phone,mobilephone`. It is off until set. Nothing but a cleanup can write them, and no digit
is ever changed or dropped.

`max_fixes` is how many fields one cleanup may correct: `all`, or a number. Without it `max_records` holds, which is 100.

## Tested

`make stress-lists` plants messes in a made-up 40,000-lead CRM and checks every field afterwards, in HubSpot and Salesforce,
then undoes the cleanup and checks again. The right answers come from what was planted. It found three mistakes in this code before it was proposed: a company name
typed with care was changed to capitals because more people had typed it that way, a number at a company's office abroad was
rewritten as an American one, and a detail on a person's second record was missed.

## Decisions

| Choice | Instead of | Why |
|---|---|---|
| Only the CRM's own records | a paid lookup | no cost, and nobody has to trust a source they don't know |
| Word lists in the code | an AI model | the same answer each time, with a reason a person can check |
| A guess in its own column | the guess in `change_to`, marked | a `yes` typed down a whole column can't write one |
| The usual way in this CRM | one house style of ours | their dialer and their reports already expect it |
| The manager answers for each | one yes for all | a wrong value is easier to stop than to find later |

## Known limits

- Never run on a live CRM. The manager's page was tried in Chromium only.
- First and last names, street addresses, state abbreviations and industries are not tidied beyond the spelling most records use.
- Job titles are read in English. Phone numbers are restyled for the US and Canada only.
- In Salesforce a contact has no company name of its own, so an account in capitals is mostly a guess there.
- A CSV file gets the job title, company name and website ideas, and no phone changes.
