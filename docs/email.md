# Bring your own email sending

GTM Stack sends the first email of each outbound lead through your own email account, after a person reads the batch
and types yes ([Send to prospects](#step-3-send-to-prospects)), and its follow-ups the same way. This guide connects the
account, so that mail comes from your business: Gmail (Google Workspace), Outlook (Microsoft 365), SendGrid or Mailgun. It is for
the person who runs GTM Stack for your business, usually sales or revenue operations, with a terminal on the machine
where GTM Stack runs.

**Nothing reaches a prospect until you choose to.** A new connection only previews.

| Mode | What happens | Providers |
| --- | --- | --- |
| `preview` (default) | Each message is checked and logged. Nothing leaves GTM Stack. | all |
| `draft` | The message lands in the sending mailbox's Drafts. A person reads it and presses Send in Gmail or Outlook. | Gmail, Outlook |
| `live` | GTM Stack sends the message itself, after a person approves it. | all |

**Approvals.** In draft and live mode every message waits for a person's yes before it leaves GTM Stack, and the
person sees every word the recipient will, and the logo's address. That yes is typed at the terminal, for
`outbound-send` (one yes for the batch on screen) and for `email-test`. Start with draft mode: the person then also
presses Send in Gmail or Outlook.

## Before you start

- GTM Stack set up on the machine where it runs (`make setup` once; see the [README](../README.md)).
- Your business id in GTM Stack, used as `--tenant`. The examples use `acme`.
- One sending address, such as `sdr@acme.example`. For Gmail and Outlook it is the mailbox you sign in as.
- Your business's postal address, and an address that receives opt-out requests (such as `optout@acme.example`).
  Both go into every draft and sent message, as US law (CAN-SPAM) requires. A web page that unsubscribes in one
  click (`unsubscribe_url`) is better still: Gmail expects one from anyone sending in bulk.
- Your sending domain set up with SPF, DKIM and DMARC records, or mail is likely to land in spam. Google
  Workspace, Microsoft 365, SendGrid and Mailgun each have a guide for this in their admin consoles.
- Secret values saved where GTM Stack runs, never typed on the command line. On your own machine, add lines such
  as `export GTM_ACME_MAIL_CLIENT_ID=...` to your shell profile (`~/.zshrc` on a Mac) and open a new terminal; for a
  scheduled run, add them to the scheduler's secret store. See
  [integrations.md](integrations.md#connect-a-provider).

## Step 1: get the credentials

**Gmail.** Follow [calendar.md](calendar.md#google-calendar) steps 1 to 6, with two changes: enable the **Gmail
API** instead of the Calendar API, and enter the scope `https://www.googleapis.com/auth/gmail.compose` (drafts and
sending, plus reading the mailbox's own address; it can't read mail). Sign in as the sending mailbox and keep the
client ID, client secret and refresh token. This needs Google Workspace: with a personal Gmail account the app
stays in Testing, and its sign-in expires after 7 days.

**Outlook.** Follow [calendar.md](calendar.md#outlook-microsoft-365) steps 1 to 4 with the delegated permissions
`Mail.Send`, `Mail.ReadWrite` (for drafts), `User.Read` and `offline_access`. Sign in as the sending mailbox. The
**Directory (tenant) ID** is on the app's Overview page. Microsoft sign-ins last 90 days: after that, each message
is recorded as failed (nothing is sent) and `test` says "sign in again". Repeat the sign-in, and the messages can
be sent again.

**SendGrid.** Settings > API Keys > Create API Key, with **Restricted Access** and only **Mail Send** and
**Suppressions: Read Access** turned on.
Verify your sending domain under Settings > Sender Authentication first.

**Mailgun.** Add and verify your sending domain (such as `mg.acme.example`). Then create an API key under API
Security (an account key: a domain sending key can't read the domain's status, which the test checks). Note
whether your account is in the US or EU region.

## Step 2: connect, test, turn on

Gmail, in draft mode:

```
make integrations ARGS="--tenant acme connect gmail \
  --secret client_id=env:GTM_ACME_MAIL_CLIENT_ID --secret client_secret=env:GTM_ACME_MAIL_CLIENT_SECRET \
  --secret refresh_token=env:GTM_ACME_MAIL_REFRESH_TOKEN \
  --setting from=sdr@acme.example --setting from_name=Ana --setting mode=draft \
  --setting unsubscribe=optout@acme.example --setting 'postal_address=1 Main St, Springfield, IL 62701'"
make integrations ARGS="--tenant acme test gmail"
make integrations ARGS="--tenant acme enable gmail"
make integrations ARGS="--tenant acme email-test"
```

`email-test` shows a test message addressed to the sending mailbox itself and asks you to type `yes`. In draft
mode it lands in that mailbox's Drafts; in live mode it is sent, to that mailbox only. Either way nothing goes to
anyone else. Run it in draft mode first.

Nothing is drafted or sent unless this is set where GTM Stack runs:

- `GTM_SENDING_MODE=live`. Unset or `mock` (the incident runbook's kill switch), every provider acts as if it were
  in preview mode.

The first live send, to the sending mailbox only (Gmail here; Outlook is the same with `outlook_mail`):

```
export GTM_SENDING_MODE=live
make integrations ARGS="--tenant acme connect gmail \
  --secret client_id=env:GTM_ACME_MAIL_CLIENT_ID --secret client_secret=env:GTM_ACME_MAIL_CLIENT_SECRET \
  --secret refresh_token=env:GTM_ACME_MAIL_REFRESH_TOKEN \
  --setting from=sdr@acme.example --setting from_name=Ana --setting mode=live \
  --setting unsubscribe=optout@acme.example --setting 'postal_address=1 Main St, Springfield, IL 62701'"
make integrations ARGS="--tenant acme test gmail"
make integrations ARGS="--tenant acme enable gmail"
make integrations ARGS="--tenant acme opt-outs-checked"
make integrations ARGS="--tenant acme email-test"
make integrations ARGS="--tenant acme sends"
```

Live Gmail and Outlook need `opt-outs-checked` within the last 24 hours. The last command should list one row: mode
live, status sent.

Outlook: the same, with `connect outlook_mail` and `--setting directory_id=<Directory (tenant) ID>`.

SendGrid, sending live:

```
make integrations ARGS="--tenant acme connect sendgrid --secret api_key=env:GTM_ACME_SENDGRID_KEY \
  --setting from=sdr@acme.example --setting from_name=Ana --setting mode=live \
  --setting unsubscribe=optout@acme.example --setting 'postal_address=1 Main St, Springfield, IL 62701' \
  --setting unsubscribe_url=https://acme.example/unsubscribe"
```

Mailgun: the same, with `connect mailgun`, `--secret api_key=env:GTM_ACME_MAILGUN_KEY`,
`--setting domain=mg.acme.example`, and `--setting region=eu` for the EU region. Then `test` and
`enable` as above, `email-sync` (daily: live sending needs it), and `email-test`.

| Setting | What it is | Default |
| --- | --- | --- |
| `from` | the sending address | required |
| `from_name` | the name recipients see | none |
| `mode` | `preview`, `draft` or `live` | `preview` |
| `unsubscribe` | where opt-out requests go | required for draft and live |
| `unsubscribe_url` | a web page that unsubscribes in one click (https) | none |
| `postal_address` | your business's mailing address, on one line | required for draft and live |
| `signature_role` | the line under your name in the signature, such as `Founder, Acme` | none |
| `signature_website` | your web address in the signature, without `https://` | none |
| `signature_logo` | the https address of your logo, a square png, jpg or gif | none |
| `daily_limit` | most messages per day from this sender | 50 |
| `domain_daily_limit` | most messages per day to one recipient domain (one company) | 3 |
| `domain`, `region` | Mailgun only | `region` = `us` |
| `directory_id` | Outlook only | required |

The test is read-only and free. It checks the account can send as `from`: for Gmail and Outlook, that the
signed-in mailbox is `from`; for SendGrid, that the key has Mail Send; for Mailgun, that the domain is verified and
`from` is on it. It never sends an email or makes a draft.

**To add your signature,** run `connect` again with any of the three `signature_` settings and `from_name`, which it
starts with. `connect` replaces every setting, so repeat all the ones you use (limits too): any you leave out is lost.

```
make integrations ARGS="--tenant acme connect gmail \
  --secret client_id=env:GTM_ACME_MAIL_CLIENT_ID --secret client_secret=env:GTM_ACME_MAIL_CLIENT_SECRET \
  --secret refresh_token=env:GTM_ACME_MAIL_REFRESH_TOKEN \
  --setting from=sdr@acme.example --setting 'from_name=Ana Diaz' --setting mode=draft \
  --setting unsubscribe=optout@acme.example --setting 'postal_address=1 Main St, Springfield, IL 62701' \
  --setting 'signature_role=Founder, Acme' --setting signature_website=acme.example \
  --setting signature_logo=https://acme.example/logo.png"
```

Then `test`, `enable` and `email-test`, and look at the draft before you send anything. Each email ends with your name,
role, `from` address and website, with the logo on the left, above your postal address and opt-out line. It goes out
laid out (HTML) with a plain text copy; without these settings it stays plain text. Before you approve, you read the
words and the logo's address, not the layout.

- The logo is loaded from your website when someone opens the email, so keep the file there. GTM Stack can't check that
  it loads, and some mail apps hide pictures until the reader allows them. Use a square one: it is shown 72 by 72.
- Everyone gets the same logo address, and SendGrid's and Mailgun's open and click tracking stay off.
- Write web addresses in your emails with `https://` so they can be clicked in every mail app.
- If your emails already end with your full name and title, take those lines out.

**To change mode,** run `connect` again with the same secrets and the new `--setting mode=...`, then `test` and
`enable` again. Repeat every other setting too, your signature included. The change turns email off until then, so
going live is always a deliberate step.

A business sends from one email provider at a time: turn one off before turning another on.

## Step 3: send to prospects

Sync the CRM and plan the day's leads first, with the same business id
(`make outbound-run CRM=hubspot ARGS="--tenant acme"`; [runbook](runbook.md), sections 2b and 3b). Planning needs an
enrichment provider turned on. Then, at a terminal, send to one account first:

```
make outbound-send TENANT=acme CRM=hubspot ARGS="--only hubspot:123"
```

Then to every lead in the plan:

```
make outbound-send TENANT=acme CRM=hubspot
```

Or to every lead but one:

```
make outbound-send TENANT=acme CRM=hubspot ARGS="--skip hubspot:456"
```

It shows each email in full: who it goes to, the subject, the body and the footer. Typing `yes 3` sends those 3 and
nothing else; any other answer sends nothing. In draft mode they land in the sender's Drafts. In preview mode, or
without `GTM_SENDING_MODE=live`, it shows them and doesn't ask. From a scheduler it prints counts and ids, and sends
nothing.

The plan and the sync must both be under 24 hours old. A lead is left out, with the reason, when:

- its contact or account is gone from the CRM, or the account, or another record with
  its website, now has an open or won deal;
- the contact opted out of email in the CRM, on that record or any other with their address (HubSpot's
  "Unsubscribed from all email", Salesforce's "Email Opt Out"). Their other records are as fresh as the last sync;
- the contact's address changed since the sync, or was emailed in the last 30 days;
- it fails any check below.

Each contact gets a first email once, ever, so running the command again sends only what is left. A draft counts:
going live later doesn't send it again. The best scores go first. The batch stops when the provider refuses the account
(a rejected key, a rate limit) or two messages in a row, when an answer is lost, and when the provider is turned off
meanwhile. `out/outbound/<crm>/sends/<time>.json` keeps the ids, outcomes and who approved,
never an address.

The CRM key needs no new access in HubSpot. In Salesforce, the integration user needs read access to the contact's
Email Opt Out field. Use `ARGS="--mapping <file>"` if your sync maps `email` to another field.

### Follow-ups

A lead has two follow-ups, on day 3 and day 7. Once a day, open the sending mailbox and record who answered (the
first command, once for each reply), mark the replies done, then send the ones that are due:

```
make integrations ARGS="--tenant acme email-event reply person@example.com"
make integrations ARGS="--tenant acme replies-checked"
make outbound-send TENANT=acme CRM=hubspot ARGS=--follow-ups
```

It shows them in full and asks for `yes <number>`, like the first emails, and `--only` and `--skip` work too. It
needs a sync under 24 hours old, not a plan. It won't run unless `replies-checked` ran in the last 24 hours. A follow-up
goes out only when the email before it was sent by GTM Stack (a draft isn't followed up), and stops when the contact
replied, bounced, opted out or changed address, you changed email provider, or the account has an open or won deal. A late follow-up pushes the next one
back, and a sequence ends 30 days after its first email.

### Leads from a CSV file

No CRM needed: email the people in your own lead list, in your own words. Opt-outs, limits, the full preview and the
typed yes are the same.

1. Write your three emails in a file, say `emails.toml`. `{account}` becomes the company's name and `{role}` the
   person's job title. Subjects go up to 70 characters and bodies up to 700. The first email must name the company, and
   links and email addresses aren't allowed.

   ```toml
   [[email]]
   day = 0
   subject = "A question for {account}"
   body = """
   Hi,

   I saw {account} is hiring drivers. A van that breaks down then costs you two people's day.

   We look after the vans at night, so nobody waits for one.

   Birch Bakery, one of our customers, had 9 breakdowns a year and now has 2.

   As {role}, do you look after the vans? I can show you how it works in 15 to 20 minutes."""

   [[email]]
   day = 3
   subject = "Following up"
   body = "Any thoughts on my last note?"

   [[email]]
   day = 7
   subject = "Last note"
   body = "I will leave it here. Reply any time if it comes up."
   ```

2. Give the file a column that says who opted out, such as `Unsubscribed`, with yes or no. Then import, plan and send:

   ```
   make csv-import FILES=leads.csv
   make outbound-run CRM=csv ARGS="--tenant acme --copy emails.toml"
   make outbound-send TENANT=acme CRM=csv
   ```

Three kinds of row are left out of the plan and named: a machine's address (`no-reply@`), a company that looks like a
test record, and an address on another domain than its row's `Website` (if it is right, type the address's domain in a
`Confirmed Email Domain` column).

### What a first email looks like

Five short parts, in this order:

1. **What you saw.** Something true and recent about the person or their company.
2. **The problem** that usually comes with it, in the words of their job.
3. **What you do about it**, and what they get to keep.
4. **A figure from a real case or study**, with its source named in the sentence.
5. **An easy question, and an ask for 15 to 20 minutes.**

GTM Stack's own first emails are written this way. They tell a CEO or owner about revenue and a sales leader about their
reps. They start with "Hi," and no name, because the database never keeps names. For yours, the plan prints a `check:` line that counts the first emails
with no figure, no question or no ask in minutes, and one when most people would get the same sentences word for word. A
check line holds nothing back. Code can see only a figure, a question and an ask in minutes: whether the first three parts
are there, and good, is yours to read.

### Emails that sound like AI are held

Every subject and email in your file, every LinkedIn text and every call note is read for the signs in
[humanizer](https://github.com/blader/humanizer), an open guide to AI-sounding writing. One clear sign ("here's the thing",
"it's not just X, it's Y", "in today's fast-paced world") holds the text. A weak sign, such as one dash or the word "robust",
only counts next to another one.

- A held text isn't sent or listed, and the plan names the words. With one text for everyone, the plan is refused. A person
  whose email is held can still get their LinkedIn note and call.
- The words are read again when you send, follow-ups too, so a text written before this check can't slip out. A
  phrase you kept stays kept for the plans and follow-ups made with it, even if you take it off the list later.
- **Nothing is reworded for you.** Change the text and import again. If you wrote it that way on purpose, keep it by adding
  the words at the top of `emails.toml`: `wording_ok = ["here's the thing"]`. Only that exact phrase is let through. A
  company's own name never counts. For a follow-up that is already running, use
  `make outbound-send ... ARGS="--follow-ups --wording-ok 'the words'"`.
- **Still read them.** The check knows phrases, and most new AI wording gets past: on 20 invented AI texts it had never seen it held 7,
  and it held none of 20 that a person would write. It can't tell that a text is dull.

### Each lead's own emails, and A/B tests

If every person has their own text, put it in the CSV and name the columns in `emails.toml` instead of writing the text
there. Two or three emails, sent exactly as written. Bodies go up to 1,000 characters; everything else is checked as
above, and the first email must name the company as the file's company column writes it.

```toml
[[email]]
day = 0
subject_column = "Email 1 Subject"
body_column = "Email 1 Body"

[[email]]
day = 11
subject_column = "Email 2 Subject"
body_column = "Email 2 Body"

[after]                          # optional: wait 3 days after the LinkedIn note
column = "LinkedIn Note Sent"
days = 3

[test]                           # optional: an A/B test
name = "opener"
column = "Test Version"
```

- **The right address.** The file needs a `Website` column. A row whose address is on another domain than its website is
  left out, because its address may be someone else's. If the address is right, add a column named
  `Confirmed Email Domain` and type the address's domain in it, such as `birch-group.example`. A plain yes isn't enough.
- **Waiting.** `[after]` holds each lead back until that many days after the date you typed in the column. Write dates
  like 2026-12-31. When you add dates, import and plan again: a plan is sent
  only while the imported files are the same.
- **Versions.** With `[test]`, every lead needs A or B in the column; you decide who gets which. Once a lead has been
  contacted (its `[after]` date has come, or its first email goes out) its version is kept and can't change.
- **LinkedIn and calls.** To get a daily list of notes and calls to do by hand, record the answers and see the results per
  version, see [by-hand.md](by-hand.md). The wait then counts from the note you recorded, not from a typed date.
- **Left out.** The plan names the first 20 rows it leaves out for each reason and counts the rest. An email that names
  another company on your list is one reason. Someone listed twice with different emails, versions or dates is left out
  until the rows agree.

### Good to know

- **Opt-outs.** Any answer but a plain no (or an empty cell) counts as opted out, on any row and in any file with that
  address, and a company marked so in a companies file covers its people. If a file has no such column, sending is
  refused. Add `ARGS=--no-opt-out-column` only if nobody in it ever asked you to stop.
- **Old addresses.** A list with no verified dates is refused, because old addresses bounce. Verify it first and map the
  date (`verified_at`), or add `--allow-stale` to the plan step.
- **Customers.** Import your deals file with the list, so people at companies you already sell to are left out.
- **The files must stay as imported**, for up to 24 hours. Changed one? Import and plan again. For follow-ups
  (`ARGS=--follow-ups`), import again that day. A file with only new people is fine under its own name: the earlier files
  are read again while someone in them has a follow-up to come, and the import stops and names them if that can't be done
  ([by-hand.md](by-hand.md#each-day), "The next batch").
- Everyone in the files is planned, but one company gets 3 emails a day at most, so a bigger one takes several days.

## What every message is checked for

Before any message, in any mode:

- valid addresses, and no line breaks in the subject or names (they could add hidden recipients);
- the recipient isn't on your do-not-email list, and its domain isn't blocked;
- the sender isn't paused for its bounce or complaint rate (below);
- the sender's `daily_limit` isn't spent, and neither is `domain_daily_limit` for the recipient's company (drafts
  count; previews don't);
- the message hasn't gone out before. Each message has an id (the lead and the sequence step), and an id goes out
  at most once, even if two runs overlap.

If the provider clearly turns a message down (a rejected key, an expired sign-in) or the approver says no, the
message can go out later. If the reply is lost (a timeout or a server error), the message may have gone out, so
GTM Stack never resends it. `sends` marks it `unknown` and you can check the sending mailbox's Sent folder.

Every draft and sent message ends with your postal address and an opt-out line, and carries a
`List-Unsubscribe` header (one-click, when you set `unsubscribe_url`). Outlook messages carry the footer only,
because Microsoft doesn't allow that header to be set. SendGrid's open and click tracking are turned off.

### Opt-outs within two days

Gmail and Yahoo require an opt-out to be honored within two days. SendGrid and Mailgun keep their own opt-out
lists: `email-sync` reads them, and live sending won't start unless they were read in the last 24 hours. Gmail and
Outlook opt-outs reach your opt-out mailbox (`unsubscribe`), which GTM Stack doesn't read. Once a day, before
sending, record each opt-out in that mailbox (the first command, once for each), then mark the mailbox done:

```
make integrations ARGS="--tenant acme email-event unsubscribe person@example.com"
make integrations ARGS="--tenant acme opt-outs-checked"
```

Live Gmail or Outlook sending won't start unless `opt-outs-checked` ran in the last 24 hours. One-click
unsubscribe needs a page on your own website (`unsubscribe_url`). Gmail requires one-click from 5,000 messages a
day; below that, the mailto opt-out is enough.

## Protecting your sending domain

A domain that sends to bad addresses or draws spam complaints lands in spam for everyone, including your
customers. GTM Stack guards it in four ways.

**Check the domain's DNS before the first live send.** Mail that fails SPF, DKIM or DMARC lands in spam or is
refused. On the computer that runs GTM Stack:

```
make dns-check DOMAIN=example.com SENDER=gmail
```

`SENDER` can also be `outlook`, `sendgrid` or `mailgun`.

It reads the domain's public MX, SPF, DKIM and DMARC records with `dig`, saves them to `out/dns/`, and prints each
check with its fix. It exits 1 until the domain is ready: one SPF record that includes the sending platform and ends in
`~all` or `-all`, a DKIM key at the platform's selector, and one DMARC record. DMARC at `p=none` passes with a warning:
move it to `p=quarantine` after two weeks of clean reports.

**Bounces, complaints and opt-outs go on the do-not-email list.** A hard bounce, a spam complaint or an opt-out
suppresses the address at once; three soft bounces (a full mailbox, a server down) in 30 days do too.

- SendGrid and Mailgun keep bounce, spam-complaint and unsubscribe lists, and GTM Stack reads them (read-only):

  ```
  make integrations ARGS="--tenant acme email-sync"
  ```

  Add it to the scheduler, before each sending run. **Live sending through SendGrid or Mailgun refuses to start
  unless the lists were read in the last 24 hours.** SendGrid's key also needs **Suppressions: Read Access**
  (Settings > API Keys > edit the key); an existing key needs this added. Each list is read whole, up to
  500,000 entries. A longer one turns live sending off at once, because the people past the end asked to stop too.
- Gmail and Outlook have no such list: bounces arrive as emails in the sending mailbox. Someone checks the sending
  mailbox at least weekly, saves each bounce (and any spam-complaint report a mailbox provider forwards) as an
  .eml file (Gmail: open it, More > Download message; Outlook: drag it to a folder), and records them all:

  ```
  make integrations ARGS="--tenant acme email-file ~/bounces/*.eml"
  ```

  Each failed recipient is read from the bounce's status code. **Hard** (suppressed at once): 5.0.x, 5.1.x (no
  such mailbox or domain), 5.2.1 (mailbox disabled), 5.4.4 (no route to the domain). **Soft**: every 4.x.x, and
  every other 5.x.x, such as 5.2.2 (mailbox full) or 5.7.x (blocked by policy). A delay notice is not a bounce. A
  complaint report (ARF) counts as a complaint unless it is "not-spam" or "auth-failure". Many providers remove
  the recipient from complaint reports; GTM Stack then says so and records nothing. The same file recorded twice
  counts once. A bounce that isn't a standard report can still be entered by hand:

  ```
  make integrations ARGS="--tenant acme email-event bounce_hard person@example.com"
  ```

- **Opt-outs reach your own `unsubscribe` inbox or page, with every provider.** The provider's list only holds
  people who unsubscribed through the provider itself. Someone checks your opt-out inbox or page once a day,
  before sending, and records each request:

  ```
  make integrations ARGS="--tenant acme email-event unsubscribe person@example.com"
  ```

The kinds are `bounce_hard`, `bounce_soft`, `complaint`, `unsubscribe` and `reply`. The same address and kind is
recorded once a day, however many times it is entered. `suppress EMAIL` still adds an address by hand.

### Suppression list

Each entry has a reason (`hard_bounce`, `soft_bounce`, `complaint`, `unsubscribe` or `manual`), a scope
(`global`, `list:<id>` or `campaign:<id>`), an optional expiry, its source (the provider, or `manual`) and a small
detail blob (such as the bounce code). **Opt-outs, complaints and hard bounces are always global and never
expire**, because an opt-out covers every email you send. Soft bounces and manual entries can be scoped or dated:

```
make integrations ARGS="--tenant acme suppress person@example.com --reason manual --scope campaign:q1 --expires 2027-03-31T00:00:00Z"
```

Addresses are matched lowercased and without a `+tag`, so an opt-out from `jane+news@` also covers `jane@`.

Move the list between systems, or keep a copy, as JSON lines (one entry per line, hashes only, never an address):

```
make integrations ARGS="--tenant acme suppress-export out/suppressions.jsonl"
make integrations ARGS="--tenant acme suppress-import other-tool.jsonl"
```

An import may give plain `email` and `domain` in place of `email_sha256` and `domain_sha256`; they are hashed on
arrival. Every line is checked first, and one bad line refuses the whole file, naming its line number. An import
never weakens an entry: a permanent reason replaces a soft one, never the other way, and the later expiry wins.
Exporting, importing into an empty list and exporting again gives a byte-identical file.

US law requires opt-outs to be honoured within 10 business days. Nothing is sent to an address on the list again.

**Sending pauses itself.** Over the last 7 days, sending pauses when at least 2 addresses hard-bounced and they
are more than 2% of messages sent, or at least 2 addresses complained and they are more than 0.1%. Under 50 sends,
the rate is taken over 50, so 2 hard bounces or 2 complaints on a small list pause it. Only addresses GTM Stack
emailed count, each once. The pause covers the whole business: turning on another provider doesn't get around
it, because the domain is the same. Every message is skipped with the reason. Gmail asks bulk senders to stay
under 0.1% complaints and never reach 0.3%, so this stops well before the domain is hurt.

Complaints only count when a mailbox provider reports them back, and many don't, so the real complaint rate is
higher than the one shown. Treat any complaint as a warning.

Find the cause (an old list, a bad enrichment source, copy that reads as spam), then:

```
make integrations ARGS="--tenant acme resume"
```

Events dated before the resume no longer count toward the next pause.

**No flood into one company.** At most `domain_daily_limit` messages (default 3) go to one company in any 24
hours. A company is its registrable domain, so `eu.acme.example` and `acme.example` count together. Webmail addresses
(such as gmail.com) belong to no company and have no per-company limit; `daily_limit` still applies.

**Blocked domains.** Customers, partners and competitors should never get cold email. A block covers the domain
and every subdomain:

```
make integrations ARGS="--tenant acme block-domain customer.com"
```

**Measure it.** `email-health` shows the last 7 and 30 days: messages sent (drafts count as sent, since a person
sends them), and for each of hard bounces, soft bounces, complaints, opt-outs and replies, the number of addresses
GTM Stack emailed that had one, with its rate. Replies count once recorded with `email-event reply`.

## What GTM Stack keeps

`make integrations ARGS="--tenant acme sends"` lists the last 50 messages handled (`sends --all` for every one):
id, provider, mode, outcome and the provider's message id. Recipients and the do-not-email list are stored as hashes of the address, never the
address itself, which is read from your CRM for the one call that sends. A hash can still identify a person, so
treat the warehouse as holding personal data. In the EU and UK, cold email also needs a lawful basis and a
privacy notice; that is your business's call, and GTM Stack doesn't make it for you.

## Turn off or offboard

- `disable PROVIDER` stops all email right away.
- `disconnect PROVIDER` also deletes the secret references and logs the step. The send log and do-not-email
  list stay: they are your record of what was sent and who opted out. Then revoke access at the provider. In
  Google, use the mailbox's Third-party access page. In Microsoft, delete the client secret. In SendGrid and
  Mailgun, delete the key.

## Known limits

- A follow-up arrives as its own email, not inside the first one's thread.
- A reply stops a sequence only once a person records it. If you change the sending mailbox, keep reading the old one.
- A batch goes out one message after another, with no wait between them. Keep `daily_limit` low on a new domain.
- An opt-out recorded in the CRM after the emails are shown isn't seen; an approval left open for an hour is refused.
- Replies, opt-outs that reach your own inbox or page, and Gmail and Outlook bounces are recorded by a person
  (see above; bounces and complaint reports from saved .eml files); GTM Stack doesn't read the mailbox.
- A complaint report with the recipient removed can't be matched to an address, so it is not recorded or counted.
- Recipients and domains are stored as hashes. A hash of a known address or domain can be matched, so treat them
  as personal data.
- The CRM isn't told a message went out yet; `sends` is the record.
- Two sending runs at the same moment can each pass `daily_limit` and the per-company limit once before either
  is recorded. Run one sender at a time.
- SendGrid's blocks, invalid-address and group-unsubscribe lists aren't read; Mailgun's bounce list is read as
  hard bounces, so soft bounces come only from `email-event`.
- Outlook sends without a `List-Unsubscribe` header.
- Requests follow each provider's published API and are tested against those shapes. Only Gmail
  has sent through a live account so far (two test emails): run `email-test` in draft mode first.
