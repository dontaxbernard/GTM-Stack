# LinkedIn and calls done by hand, and results per version

GTM Stack doesn't open LinkedIn or make calls. It tells you who to contact today and what to say, you do it, and you
record what happened. That record starts the wait for the first email, ends the emails when someone answers, and feeds
the counts for each version of an A/B test. It works with leads from a CSV file
([email.md](email.md#each-leads-own-emails-and-ab-tests)).

## Set it up

Add these to `emails.toml`, naming the columns of your file:

```toml
[test]
name = "opener"
column = "Test Version"

[linkedin]
column = "LinkedIn Note"
profile = "LinkedIn Profile"
message = "LinkedIn Message"
second_message = "LinkedIn Message 2"
products = ["Your Product"]

[after]
days = 3

[phone]
column = "Call Notes"
number = "Phone"
```

- With `[linkedin]`, `[after]` takes only `days`. They count from the day you record the note as sent, so you no longer
  type that date in the file.
- `message` and `second_message` are optional: what to send after someone accepts, and what to send if they don't answer
  it. `products` lists the names of what you sell, so a text that opens with one is noticed.
- `[phone]` is optional, and calls stay off until `GTM_CALLS_MODE=live` is set where GTM Stack runs. Set it only once you
  know the calling rules that apply to you.
- The test name has letters, digits, `-` and `_`, no spaces, and up to 55 characters.

## LinkedIn opens with value

This is the standard play, and it can't be turned off:

1. **The connection note doesn't sell.**
2. **The first message after they accept gives something useful and asks a question.** A finding, a case study, something
   other companies tell you, then whether it's true for them. No product, no meeting.
3. **Then two days of nothing on LinkedIn.** After that the list shows the second message, if your file has one.
4. **Whoever replies is yours.** They get no more written messages. The list names them until you record what came of it.

A note or first message that asks for a call or meeting, names a product, offers a service or talks price is **held**: it
isn't listed, and the plan says which words it was held for. So is a first message with no question. Rewrite it. If it is
fine as it is ("I liked your demo day"), type those words in a `LinkedIn Copy Checked` column on that row and import again.
The second message isn't held for that.

All three texts, and call notes, are also held when they [sound like AI](email.md#emails-that-sound-like-ai-are-held).

To see what is held when you import, add `IMPORT_ARGS="--copy emails.toml"`.

**Still read each text before you send it.** The check knows many ways to pitch, not all of them. On 20 invented pitches
it had never seen it held 9. It held none of 20 good messages,
and none of 100 real notes and first messages written for a campaign.

## Each day

Import and plan, then see today's list at a terminal:

```
make csv-import FILES=leads.csv
make outbound-run CRM=csv ARGS="--tenant acme --copy emails.toml"
make by-hand TENANT=acme ARGS="list --copy emails.toml"
```

It shows each person's LinkedIn page, the note, and the email address to use in the log. At most 20 notes in 24 hours
(`--limit` changes it), because LinkedIn restricts accounts that send too many. At most 50 calls are
listed at once, best leads first (`--calls` changes it). After you send a note, record it:

```
make by-hand TENANT=acme ARGS="log sent person@example.com"
```

Several addresses can go in one command, and `--on 2026-12-31` records an earlier day. Then record what comes back:

| What happened | LinkedIn | Phone (`--channel phone`) | Email (`--channel email`) |
| --- | --- | --- | --- |
| You sent the note | `sent` | | recorded for you |
| They accepted the request | `accepted` | | |
| You sent them the message, or the second one | `messaged`, `messaged-again` | | |
| Nobody picked up | | `no-answer` | |
| They replied, or you talked | `replied` | `replied` | `replied` |
| They are interested, or not | `interested`, `not-interested` | the same | the same |
| They booked a meeting | `meeting` | `meeting` | `meeting` |
| They asked you to stop | `stop` | `stop` | `stop` |

- **Any answer, on any channel, ends that person's emails.** They also leave your lists.
- An answer that doesn't fit a version, such as a LinkedIn reply when no note was recorded as sent, still ends the emails.
  It is left out of the counts, and the log says so.
- **A stop is for good.** It goes on the do-not-email list, is taken for any address, and can't be undone. It also holds
  for the phone number and LinkedIn page beside that address in your files: anyone with either one, under any address and
  in any later file, is left off every list and gets no email. The numbers and pages are kept as hashes.
- **After they accept**, the list shows the message to send. Read the conversation first, send it, then record
  `messaged`, and `messaged-again` after the second one. A message recorded with `--on` counts from the end of that day.
  The `--limit` counts notes, not these messages.
- A meeting counts as interested, and both count as a reply. A LinkedIn reply counts as accepted. A meeting belongs to
  one channel.
- Days are those of the computer GTM Stack runs on.
- A mistake: `make by-hand TENANT=acme ARGS="undo replied person@example.com"`.
- Someone who doesn't pick up is listed again the next day, for three calls in all.

**The next batch.** Import it as a file with its own name. When people from the last import are part way through (a
follow-up email, a first email after a note, a message after accepting), GTM Stack reads the last import's files again
too, so they stay on your lists, and it says who they are. If it can't, because that file changed or moved or holds some
of the same people, the import stops and names them. Put their rows back, or add `IMPORT_ARGS=--end-follow-ups` to
contact them no further.

Before emails go to anyone who got a LinkedIn note, read your LinkedIn messages, record the answers, then run this. It
is needed every 24 hours:

```
make by-hand TENANT=acme ARGS=checked
```

## Who is left out, and why

The list names each row it leaves out, up to 20 for one reason, and then says how many more. It leaves out anyone who opted out, asked to stop or already answered, anyone
with the phone number or LinkedIn page of someone who opted out or asked to stop, anyone at a
customer or a blocked domain, and anyone whose test version changed after the first contact. It also leaves out a row
with an empty note, with a LinkedIn address that isn't a person's page or is on another person's row, with a note that
names another company on the list, or with emails that couldn't be sent later.

**Columns that slid.** Sorting or pasting part of a sheet can give everyone their neighbour's note or page. With a Contact
Name (or Full Name, or First Name and Last Name) column, the list holds each greeting and LinkedIn address against the
contact's name:

- One that has another listed person's name leaves the row out. Three such rows (one in 50 when more than 150 rows
  greet someone by name, or have a page), and nothing on that channel is listed until you fix the file. Emails that
  greet another listed person are left out of the plan the same way.
- One that fits nobody may be a nickname or a number, so the row is listed with a line starting `check:`.
- A contact with no name in the file can't be checked, and the list says how many there are.

## Results per version

```
make by-hand TENANT=acme ARGS=results
```

One block per test and channel, such as `opener:email`, with counts of people for A and B. It doesn't say which one won.

A count that nobody has looked for is left out, never shown as 0. "Looked" means marked checked after the last message
on that channel went out, and in the last 7 days. For email, record what came in and then mark each one
checked; for SendGrid and Mailgun, `email-sync` takes the place of `bounces-checked`:

```
make integrations ARGS="--tenant acme replies-checked"
make integrations ARGS="--tenant acme bounces-checked"
make integrations ARGS="--tenant acme opt-outs-checked"
```

For LinkedIn, it is `ARGS=checked` above. Interested replies are counted once every reply is marked interested or
not-interested. Delivered emails and spam complaints are never shown: no provider reports the first to GTM Stack, and
Gmail doesn't report the second.

## Let the GTM Engine read the counts

Write a launcher outside the Engine's and the company's folders:

```
make metrics-launcher TENANT=acme TO=$HOME/gtm-stack-metrics
```

Give its path to `gtm connect`. It starts a local, read-only program (MCP over standard input and output) for that one
business, with one tool, `campaign_metrics`. The tool takes a `campaign_ref`, such as `opener:email`, and returns the
counts above for A and B: no names, addresses or messages. It ignores the key the Engine passes. The Engine imports a
campaign only when every count is there, so mark everything checked first.

## Known limits

- GTM Stack knows only what you record. A note you sent and didn't record is listed again.
- If you change someone's version after seeing their note but before recording it as sent, the new version is kept. The
  list warns you when that happens.
- A phone number that slid to another row isn't noticed: nothing in it says whose it is.
- The LinkedIn check reads words. It can't tell whether a message is useful, and a pitch in new words gets past it.
- One person with two addresses is noticed when both rows are in the same import with one LinkedIn page, or once one of
  them asked to stop. Until then, a later file with a new address starts them again from the beginning.
- Two people who share a phone number count as one when either asks to stop: the other is left out too. A column named as
  the company's, office's or main number isn't used for this, unless `[phone]` names it.
- A number is compared by its last 10 digits. One with 9 digits after its country code (France, Spain) matches only when
  both rows write the country code or neither does.
- Phone numbers and LinkedIn pages are learned when you plan, list or send. A stop for an address GTM Stack never saw in a
  file holds for that address, and for its number and page once a file has them.
- An email left as a draft isn't counted: nobody knows it was sent. After a change of email provider, only contacts and
  the current provider's checks are known, so the other email counts are left out.
- Erasing a person removes them from the counts too.
