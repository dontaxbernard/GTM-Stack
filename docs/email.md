# Bring your own email sending

GTM Stack writes the first email of each outbound sequence. This guide connects your own email account so those
emails go out from your business: Gmail (Google Workspace), Outlook (Microsoft 365), SendGrid or Mailgun. It is for
the person who runs GTM Stack for your business, usually sales or revenue operations, with a terminal on the machine
where GTM Stack runs.

**Nothing reaches a prospect until you choose to.** A new connection only previews.

| Mode | What happens | Providers |
| --- | --- | --- |
| `preview` (default) | Each message is checked and logged. Nothing leaves GTM Stack. | all |
| `draft` | The message lands in the sending mailbox's Drafts. A person reads it and presses Send in Gmail or Outlook. | Gmail, Outlook |
| `live` | GTM Stack sends the message itself, after a person approves it. | all |

**Approvals.** In draft and live mode every message waits for a person's yes before it leaves GTM Stack, and the
person sees the message exactly as the recipient will. Today that yes comes from the code that runs the outbound
step (your scheduled run passes an approver), and from the terminal for `email-test`. The hosted app will add an
approval screen. Until then, start with draft mode: the person pressing Send in Gmail or Outlook is the approval.

## Before you start

- GTM Stack set up on the machine where it runs (`make setup` once; see the [README](../README.md)).
- Your business id in GTM Stack, used as `--tenant`. The examples use `acme`.
- One sending address, such as `sdr@acme.com`. For Gmail and Outlook it is the mailbox you sign in as.
- Your business's postal address, and an address that receives opt-out requests (such as `optout@acme.com`).
  Both go into every draft and sent message, as US law (CAN-SPAM) requires. A web page that unsubscribes in one
  click (`unsubscribe_url`) is better still: Gmail and Yahoo expect one from anyone sending in bulk.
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

**SendGrid.** Settings > API Keys > Create API Key, with **Restricted Access** and only **Mail Send** turned on.
Verify your sending domain under Settings > Sender Authentication first.

**Mailgun.** Add and verify your sending domain (such as `mg.acme.com`). Then create an API key under API
Security (an account key: a domain sending key can't read the domain's status, which the test checks). Note
whether your account is in the US or EU region.

## Step 2: connect, test, turn on

Gmail, in draft mode:

```
make integrations ARGS="--tenant acme connect gmail \
  --secret client_id=env:GTM_ACME_MAIL_CLIENT_ID --secret client_secret=env:GTM_ACME_MAIL_CLIENT_SECRET \
  --secret refresh_token=env:GTM_ACME_MAIL_REFRESH_TOKEN \
  --setting from=sdr@acme.com --setting from_name=Ana --setting mode=draft \
  --setting unsubscribe=optout@acme.com --setting 'postal_address=1 Main St, Springfield, IL 62701'"
make integrations ARGS="--tenant acme test gmail"
make integrations ARGS="--tenant acme enable gmail"
make integrations ARGS="--tenant acme email-test"
```

`email-test` shows a test message addressed to the sending mailbox itself, asks you to type `yes`, and puts it in
that mailbox's Drafts. It is the safest first real call: nothing goes to anyone else.

Outlook: the same, with `connect outlook_mail` and `--setting directory_id=<Directory (tenant) ID>`.

SendGrid, sending live:

```
make integrations ARGS="--tenant acme connect sendgrid --secret api_key=env:GTM_ACME_SENDGRID_KEY \
  --setting from=sdr@acme.com --setting from_name=Ana --setting mode=live \
  --setting unsubscribe=optout@acme.com --setting 'postal_address=1 Main St, Springfield, IL 62701' \
  --setting unsubscribe_url=https://acme.com/unsubscribe"
```

Mailgun: the same, with `connect mailgun`, `--secret api_key=env:GTM_ACME_MAILGUN_KEY`,
`--setting domain=mg.acme.com`, and `--setting region=eu` for the EU region. Then `test` and `enable` as above.

| Setting | What it is | Default |
| --- | --- | --- |
| `from` | the sending address | required |
| `from_name` | the name recipients see | none |
| `mode` | `preview`, `draft` or `live` | `preview` |
| `unsubscribe` | where opt-out requests go | required for draft and live |
| `unsubscribe_url` | a web page that unsubscribes in one click (https) | none |
| `postal_address` | your business's mailing address, on one line | required for draft and live |
| `daily_limit` | most messages per day from this sender | 50 |
| `domain_daily_limit` | most messages per day to one recipient domain (one company) | 3 |
| `domain`, `region` | Mailgun only | `region` = `us` |
| `directory_id` | Outlook only | required |

The test is read-only and free. It checks the account can send as `from`: for Gmail and Outlook, that the
signed-in mailbox is `from`; for SendGrid, that the key has Mail Send; for Mailgun, that the domain is verified and
`from` is on it. It never sends an email or makes a draft.

**To change mode,** run `connect` again with the same secrets and the new `--setting mode=...`, then `test` and
`enable` again. The change turns email off until then, so going live is always a deliberate step.

A business sends from one email provider at a time: turn one off before turning another on.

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

## Protecting your sending domain

A domain that sends to bad addresses or draws spam complaints lands in spam for everyone, including your
customers. GTM Stack guards it in four ways.

**Bounces, complaints and opt-outs go on the do-not-email list.** A hard bounce, a spam complaint or an opt-out
suppresses the address at once; three soft bounces (a full mailbox, a server down) in 30 days do too.

- SendGrid and Mailgun keep these lists themselves, and GTM Stack reads them (read-only):

  ```
  make integrations ARGS="--tenant acme email-sync"
  ```

  Run it at least daily, before each sending run: add it to the same scheduler. SendGrid's key then also needs
  **Suppressions: Read Access** (Settings > API Keys > edit the key). Each list is read up to 10,000 entries per run.
- Gmail and Outlook have no such list: bounces arrive as emails in the sending mailbox. Someone checks the
  `unsubscribe` inbox and the sending mailbox at least weekly and records each one:

  ```
  make integrations ARGS="--tenant acme email-event bounce_hard person@example.com"
  make integrations ARGS="--tenant acme email-event unsubscribe person@example.com"
  ```

  The kinds are `bounce_hard`, `bounce_soft`, `complaint`, `unsubscribe` and `reply`. `suppress EMAIL` still adds
  an address by hand.

US law requires opt-outs to be honoured within 10 business days. Nothing is sent to an address on the list again.

**The sender pauses itself.** When hard bounces pass 2% of the last 7 days' sends, or spam complaints pass 0.1%
(under 50 sends: 5 hard bounces or 2 complaints), the sender is paused and every message is skipped with the
reason. Gmail and Yahoo ask bulk senders to stay under 0.1% complaints and never reach 0.3%, so this stops well
before the domain is hurt. Find the cause (an old list, a bad enrichment source, copy that reads as spam), then:

```
make integrations ARGS="--tenant acme resume"
```

Events before the resume no longer count toward the next pause.

**No flood into one company.** At most `domain_daily_limit` messages (default 3) go to one recipient domain a day,
so a sequence never hits a whole team at once or trips that company's spam filter.

**Blocked domains.** Customers, partners and competitors should never get cold email:

```
make integrations ARGS="--tenant acme block-domain customer.com"
```

**Measure it.** `email-health` shows the last 7 and 30 days: messages sent, and hard bounces, soft bounces,
complaints, opt-outs and replies, each as a count and a rate. Replies count once recorded with `email-event reply`.

## What GTM Stack keeps

`make integrations ARGS="--tenant acme sends"` lists every message handled: its id, provider, mode, outcome and
the provider's message id. Recipients and the do-not-email list are stored as hashes of the address, never the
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

- Only the first sequence step is sent. Follow-ups need the scheduler, which comes with scheduled runs.
- Replies, and Gmail and Outlook bounces, are recorded by a person (see above); GTM Stack doesn't read the mailbox.
- The CRM isn't told a message went out yet; `sends` is the record.
- Outlook sends without a `List-Unsubscribe` header.
- Requests follow each provider's published API and are tested against those shapes. Nothing has been sent
  through a live account yet: run `email-test` in draft mode first.
