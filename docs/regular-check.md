# The regular check: GTM Stack looks by itself

On the day you choose, GTM Stack reads your CRM, finds the duplicates and the missing or messy details, and has the list
ready to answer. If you want, it emails a summary to your own people. It never changes your CRM: merging and correcting still
start with a person and wait for your manager, every time.

## Turn it on

1. On [the page](page.md), read your customers in once, then choose *Regular check*.
2. Choose the day (the 1st, the 15th, or a day of the week) and the hour. To email a summary, type up to 5 addresses at
   your own company and tick the yes. The page says so when no mailbox is set to send.
3. *Set it up* leaves a file on your Desktop, *Turn on the regular check*. Double-click it. It asks for the CRM key, and
   for the mailbox's key when there is a summary to email. What you paste doesn't show.

It asks the CRM what the key may do before it saves it. A key that can change anything is refused.

With no CRM, choose *a file* instead. There is no key: put your newest export in the folder the page names, and take the
old one out.

From a terminal, the same thing:

```
make regular-check TENANT=acme CRM=hubspot ARGS="--every month --day 1 --hour 9 --email ana@acme.example"
bash scripts/regular_check.sh on acme hubspot "$PWD/out" "$PWD/out/warehouse.db"
```

## The key it needs

| CRM | Key |
| --- | --- |
| HubSpot | A private app of its own with only `crm.objects.companies.read`, `crm.objects.contacts.read` and `crm.objects.deals.read`. Where cleaning is turned on, add `crm.schemas.companies.read`, `crm.schemas.contacts.read` and `crm.schemas.deals.read`, so missing and messy details can be listed. Private apps are under **Development > Legacy apps** |
| Salesforce | The *GTM Stack (read-only)* app from [the runbook](runbook.md#1-make-a-read-only-token), whose user can't add, change or delete accounts, contacts, opportunities or leads |

HubSpot documents how to ask what a key may do for private apps only. A service key it says nothing about is refused.

**Don't use the key you clean with.** It can change your CRM, so it is refused.

## What a saved key means

The key is on this computer, because nobody is there to paste it: in the Mac's Keychain, or on Linux in a file only your
user can read (`~/.config/gtm-stack/`). A program running as you could read it.

- **The CRM key** could then be used to read your companies, contacts and deals. It can't change them: that is checked with
  the CRM before the key is saved and again before every check. If it can write one day, nothing is read, the key is
  deleted from this computer and your people are told. For Salesforce, only accounts, contacts, opportunities and leads are
  checked.
- **The mailbox key** can send email from that mailbox. It is only there when you asked for a summary by email.

If the computer is lost, cancel both keys, in the CRM and at the mail provider ([incidents](incidents.md)).

## When it runs

A timer (launchd on a Mac, cron on Linux) looks every hour whether a check is due. Most hours nothing is.

| What happens | What it does |
| --- | --- |
| The computer was off or asleep that day | The check is made within an hour of it being on again. One check, however many it missed |
| The CRM doesn't answer, or a file is missing | Tried again at the next hour, three times, then once a day. After the third, your people get an email that says so |
| Someone is answering the last list, the manager has been asked, or a cleanup is running or not finished | It waits, 7 days at most, so nobody's answers are swept away |
| So much changed at once that something may be wrong | It says a person should look. *Start again from today* on the page makes today the new starting point |
| The email doesn't go out | A summary the mail provider turned down is tried again for a day. One that may have arrived is not sent twice |
| The timer stops | The page says so. **A computer that is off can't email anyone**, so look at the page when you expected a summary and none came |

Your earlier answers to questions that haven't changed are kept, as when you read the CRM in yourself.

## The summary

Numbers only: new and fixed problems, what waits for an answer, and the date of the next check. No customer names. It goes
to people at the sender's own company domain and to nobody else; from a mailbox at a public mail provider, only to the
mailbox itself. The kill switch, a pause and the do-not-email list stop it like any other email. It isn't counted as
outreach.

## Turn it off

*Turn it off* on the page. Within an hour, while the computer is on, the timer removes itself and the saved keys. To do it
now: `bash scripts/regular_check.sh off acme hubspot "$PWD/out" "$PWD/out/warehouse.db"`. If the timer had stopped, the page
leaves a file to double-click that does the same.

Then cancel the key in the CRM too: a backup of the computer may still hold a copy. In HubSpot, delete the private app. In
Salesforce, turn off or delete the app.

## Known limits

- Tested on made-up CRMs of 40,000 leads, on Linux and with stand-ins for a Mac's own programs. **It has not run on a real Mac
  or against a live CRM yet.** Before a business relies on it, see it run by itself on their computer after a restart
  and with the screen locked, see their CRM turn down a write with the saved key, and see a key that can write refused.
- If the Keychain waits for someone to unlock it, the check gives up on it after a minute, says the key is missing and tries
  again at the next hour.
- One schedule for each CRM. The computer has to be on and someone signed in (on a Mac) for it to run.
- The log, `out/regular-check/log.txt`, grows by a few lines a check. It holds no names or keys.
