# The regular check

Status: built. Builds on [16 CRM cleanup](16-crm-cleanup.md), [17 crm-watch](17-crm-watch.md),
[21 Manager approval](21-manager-approval.md) and [26 field cleanup](26-field-cleanup.md). For the person who uses it:
[regular-check.md](../regular-check.md).

## Problem

A cleaned CRM gets dirty again, and the monthly look only happens if someone remembers to open the page. The owner decided
(26 December 2026): running a check is automatic; changing a customer's CRM is not. And: save a key for it that can only
read.

## Primary metric

**Every check due is made or its absence is said, and none changes the CRM.** A silent stop looks like a clean CRM.

## How it works

1. **The timer is dumb, the program decides.** launchd or cron starts `scripts/regular_check.sh run` every hour. `--due`
   works out from the schedule and the last good check whether one is owed. So sleep, a restart, a missed month and a
   clock change all come down to "is it owed now", and a month asleep gives one check.
2. **A check is the page's own steps:** read, `crm_watch`, new lists. No second copy of the logic. It has no approver, so
   the guard refuses any write (GG6).
3. **The key is proved, not trusted** (`crm/key_check.py`). Before saving and before every run the CRM is asked what the key
   may do. Can write: refused, and a saved copy is deleted. No clear answer: not saved, or the run is skipped with the key
   kept, because an outage is no reason to make someone paste it again.
4. **Keys never pass through the page or a command line.** The script asks for them in its own window and hands them to
   `security -i` on its standard input, or to a file with mode 600.
5. **State is one small file, written whole.** It is saved before the email goes, so a crash while sending can't repeat the
   check. Damaged state makes a check early, never skips one. A damaged schedule is said, not guessed.
6. **It gives way to people.** With a cleanup running, a request at the manager, merges left to do or fresh answers, it
   waits up to 7 days. While it works, the page takes no answers.
7. **The email has a standing yes** for the addresses and sender shown when it was set up; another sender needs a new one.
   `email_sending/notice.py` checks the domain at every send, not only at set-up.

## Turned down

| Instead | Why not |
| --- | --- |
| A program that stays open | One more thing to crash, update and explain; the system's timer survives a restart |
| launchd's own calendar | It runs a missed time after sleep, but not after a shutdown, and cron does neither |
| Trusting that the customer made a read-only key | The page told people with cleaning on to use the key that writes |
| Storing the cleaning key and relying on our guard | Whoever copies the key isn't running our guard |
| Merging by itself when a merge "looks safe" | A merge can't be undone in HubSpot. The owner said no |

## Not built

- A second look from outside for a computer that never comes back on: nothing there can tell anyone. It needs a hosted
  service, which GTM Stack doesn't have.
- `shortcut:` in Salesforce only the four kinds of record it reads are asked about (`key_check.py`).

## Tests

`tests/cli/test_regular_check.py` (when it is due, retries, waiting, damage, the email), `tests/crm/test_key_check.py` (keys
that can write, say nothing, are missing or malformed), `tests/email_sending/test_notice.py` (strangers),
`tests/cli/test_page_regular.py` (the screen), `tests/repo/test_regular_check_script.py` (the script on a made-up Mac and Linux
computer, run from what was really written into launchd and cron, and killed half-way), and the part `regular` of
`make stress-lists` (two checks a month apart of a 40,000-lead HubSpot, Salesforce and set of files).
