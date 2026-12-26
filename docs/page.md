# The page: review, approve and clean with buttons

GTM Stack as a page in the browser, for a team that doesn't use a terminal. It runs on the business's own computer and
answers only that computer. Each button does what its command does, with the same checks.

## Set it up once

The [customer package](delivery.md#the-customer-package) installs GTM Stack and puts "GTM Stack" on the Desktop: double-click
it. With GTM Stack installed by hand instead ([how](runbook.md#get-python-git-and-make-on-a-mac)), write that file yourself:

```
make page-launcher TENANT=acme TO=$HOME/Desktop/GTM-Stack.command
```

Double-click it and the page opens. A small window opens too: leave it open while you work. From a terminal,
`make page TENANT=acme` does the same. For a business with its own folder, field mapping or both, add
`PAGE_ARGS="--out out/acme --db out/acme/warehouse.db --mapping crm-mapping.toml"` to either command.

Cleaning needs CRM write-back connected, tested and turned on first, with the approver's name in its settings. Until then
the page reads, shows and saves answers, and changes nothing.

## Use it

1. **Bring in your customers.** Pick HubSpot, Salesforce or a file. For a CRM, paste its key; for files, choose one or more
   CSV exports.
2. **What we found.** How many records, possible duplicates, and records with something missing.
3. **Check the duplicates.** The two companies, people or deals side by side, and what is left after merging. Say *Same company*,
   *Different* or *Not sure*, or keep the other one instead. Each answer is saved as you click.
4. **Fill in details.** Empty or oddly spelled values, with a box for the right one. For a CRM, this step appears where
   cleaning is turned on.
5. **Clean.** *Get it ready* saves a copy of every record that would change. Then your manager approves it (below). Then
   you read every change and type your full name, read what is permanent, and type the words on the screen. Only then
   does the CRM change.
   With more than 10 merges we suggest a small trial first: type the shorter words, 10 merges are made, you look at them
   in your CRM, and then you go on with the rest from this page. You can skip that and do them all at once. A long
   cleanup waits by itself when your CRM has few calls left for the day, and the page says so.
   For files, *Make clean copies* makes a clean copy of each one. After the same two screens you download them, with a
   list of every cell that changed and every row left out. Your own files are never changed.

**Your manager says yes first.** The manager is the `approver` in the write-back settings.

1. Type your full name and press *Make the request*. Download the page it makes.
2. *Write the email* opens a message to them in your own mail program. Attach the page and send it. GTM Stack sends nothing.
3. They save the page and open it on a computer. It works with no internet and nothing installed. They approve or skip each
   merge, with buttons for all that look safe and all that are left. Their answers stay in that browser if they close it.
4. They sign with a passcode, which their first answer sets, and send you back the code it gives them. They can also send it
   all back, with the reason.
5. Paste their reply. What they skipped is left out, and asked about again next month.

Is your manager at your computer? *Open the page here* shows them the same page, and there is nothing to email.
One yes lasts 7 days, and covers a trial and the rest of the same cleanup. Get it ready again, and they are asked again.
*Who approved what* lists every change with who asked, who approved it, when, and what came of it, and downloads as a file.

**See the results.** *See the results* on the first page shows what was cleaned and what it found, since the start and
month by month:

- Duplicates merged, blanks filled in and values corrected. They come from the same records as the owner's monthly page
  ([results.md](results.md)), so the two agree. A change nobody has checked in the CRM yet is named, not counted. A
  duplicate has no dollar value, so none is shown.
- Lost deals worth another try, open deals gone quiet and leads nobody followed up with. Press *Look for deals nobody is
  working* to find them. It looks in the copy of your CRM on this computer, changes nothing and contacts nobody. The call
  list downloads from the same screen ([missed-revenue.md](missed-revenue.md)).
- How many of those deals your CRM says were won since they were listed. It can't prove the list is why.

Money is the amount typed into the CRM. Something nobody measured says so, and is never shown as 0. To send the screen to
someone, print it or save it as a PDF: the buttons are left out.

**Find slipping customers.** This needs no CRM. Choose the invoice file QuickBooks or another accounting system exports, Excel or
CSV, and the page shows how many customers stopped ordering or order less, with what they were billed. Open the whole list or
download it. It only reads. When a date could mean two days, or nobody was billed for a month, it asks and reads the same file
again ([slipping.md](slipping.md)).

**Put a file in your CRM.** Where loading is turned on, the first page offers this too. Choose the files, answer the rows
that may be someone your CRM has, read what is added and what changes, and confirm on the same two screens. The last page
gives you a list of every row with its record id, or why it was left out ([how](runbook.md#3g-load-a-file-into-the-crm)).

If a cleanup or a load is cut off, the page says so and offers *Check what happened* before anything else. If the CRM never
answered, wait ten minutes first. The next month, read your customers in again: answers to pairs that haven't changed
are kept.

Press *Close* when done. The page also closes after an hour with nobody using it, but never in the middle of a cleanup.

## Keys

A pasted key is held in memory and never written to disk. A key that only reads is used for that one read. Where
cleaning is turned on, the key is held until the page closes. You paste it again next time.

## Who can open it

The page listens on this computer only (`127.0.0.1`), not the network. Its address works once, for the browser it
opened in. Another web site can't press its buttons or read it. It loads nothing from the internet, and runs no
JavaScript, except on the manager's page: the browser runs that page's one script and no other. Anyone who can use your computer account while the page is open can use the page: lock the screen when you
step away.

## Known limits

- The manager's passcode stops a mistake and a shortcut, not a thief. The first answer sets it, so whoever answers first is
  taken for the manager: each later page tells them the day it was set. The key to check it is on this computer, so someone
  who can change its database could sign too. The name typed to start a cleanup records who did, and proves nothing.
- The page you email holds the names and details of the records in it. Send it to your manager only.
- The manager's page needs a computer with Chrome, Edge, Safari or Firefox. It has been tried in Chromium only.
- Cleaning files and loading a file into the CRM don't ask the manager: the first changes none of your files, and the second
  merges nothing and waits for the approver's name.
- It can't merge two deals in Salesforce, because Salesforce has no way to.
- A yes to two people or deals stands only while the reason for it does. If their companies stay apart, or an amount or
  address changed since, they are not merged, and the last screen or the result says why.
- In a file, two rows for one person or deal that each say something of their own both stay. The page links the list of them.
- The results screen counts each deal from the day the list first named it, so what you found before GTM Stack isn't there.
  For files it shows the newest list only: a deal in a file has no lasting id to follow.
- It has not been run against a live CRM yet, only made-up ones.
- One person at a time on one computer. The answers are files on that computer.
- Mac and Linux only. The file to double-click has been tried on Linux, not yet on a Mac.
- Files chosen on the page are copied to `out/page-files/`, so today's outreach can read them again. `make data` erase
  and offboard delete those copies. An invoice file is deleted as soon as its list is made, or when the page closes.
- The page takes up to 200 MB of files at a time, or 500 MB of invoices.
