"""Missed revenue: the deals and leads already in a CRM that nobody is working, as one ranked call list.

    quiet      an open deal with nothing logged on it for 30 days, and nothing scheduled
    lost       a deal lost 3 to 18 months ago, for a reason that can change, at a company with no live deal since
    new_lead   someone who came in at least 2 days ago and nobody ever followed up with

It reads the copy of the CRM the import made (`crm`), so HubSpot, Salesforce and CSV files all get the same list. It
changes nothing, calls nothing and contacts nobody.

What keeps the list honest:

- **Money is the CRM's own.** A deal's value is its amount, or empty. A lead has none, and none is guessed. Totals are
  per currency, and open deals are never added to lost ones.
- **"Nobody" needs proof.** When no deal (or no person) in the whole copy has an activity date, the dates weren't
  exported or logged, so silence proves nothing. Such a row, and any other with a reason to doubt it, says what to check
  first and is left out of the totals.
- **Nobody who asked to be left alone**, and nobody GTM Stack itself has already contacted, is put forward as new.
- **Every record is accounted for**: on the list, or counted in `Found.left_out` with why.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from gtm_stack.quality import dedupe, plausible

Row = Mapping[str, Any]
QUIET, LOST, NEW_LEAD = "quiet", "lost", "new_lead"
KINDS = (QUIET, LOST, NEW_LEAD)
UNREADABLE = "unreadable"  # `crm.UNREADABLE`: an activity date is there and can't be read
STAMP = "%Y-%m-%dT%H:%M:%SZ"
# Reasons and lead statuses, as words, after which a call is wasted or unwelcome.
# shortcut: common English wording only. One it doesn't know stays on the list with the reason shown, for a person to
# judge; add a list per business to the mapping file when one asks.
DEAD = re.compile(
    r"\b(?:un ?qualified|dis ?qualified|(?:bad|poor|wrong) (?:fit|data|number|contact|person|info\w*)|junk|spam|bogus"
    r"|duplicate\w*|dupe|test (?:deal|record|lead)|(?:out of|no longer in) business|went under|bankrupt\w*|insolven\w+"
    r"|(?:closed|shut|shutting) (?:down|their doors)|ceased (?:trading|operati\w+)|(?:do not|don t|dont|stop)"
    r" (?:contact|call|email|mail)(?:ing)?|unsubscribed?|opted out|asked (?:us |me )?(?:to stop|not to be"
    r"|to be removed)|remove me|deceased|job ?seeker)\b")  # fmt: skip
# The same, unless it was only said for now ("no need this year").
DEAD_UNLESS_LATER = re.compile(r"\b(?:not (?:a |an )?(?:good )?(?:fit|qualified|interested|relevant)"
                               r"|no (?:need|interest))\b")  # fmt: skip
LATER = re.compile(r"\b(?:yet|now|currently|until|(?:at|in) (?:this|the) (?:time|moment|\w*year|quarter)"
                   r"|this (?:year|quarter|month|time))\b")  # fmt: skip
# As a lead's status these rule a person out; as a reason a deal was lost they don't ("Competitor").
NO_LEAD = re.compile(r"\b(?:competitor|student|vendor|recruiter|partner|not a lead|no longer (?:there|with\b.*))\b")
# Lead statuses that say somebody did follow up, or that the lead became something else.
WORKED = re.compile(r"\b(?:contacted|attempted|attempting|connected|working|in progress|open deal|nurtur\w+|converted"
                    r"|bad timing|engaged|meeting|replied|responded|customer|closed|called|emailed|messaged|reached"
                    r"|followed up|spoke\w*|talked|voice ?mail|left (?:a )?message|no (?:answer|response|reply)"
                    r"|(?:demo|call) (?:booked|scheduled|held|done)|proposal|won|lost)\b")  # fmt: skip
NOT_YET = re.compile(r"\b(?:not yet|not|never|to be|needs? to be)(?: been)? (?:contacted|attempted|worked|connected"
                     r"|called|emailed|messaged|reached|followed up|engaged|spoken to|talked to)\b")  # fmt: skip
AGAIN = "another record of a person or company on the list"


@dataclass(frozen=True)
class Rules:
    """In whole days."""

    quiet: int = 30  # an open deal with nothing logged this long has gone quiet
    lost_after: int = 90  # calling sooner after a no is pestering
    lead_after: int = 2
    oldest: int = 540  # 18 months: older than this is a cleanup job, not a call

    def __post_init__(self) -> None:
        if not all(1 <= n < self.oldest <= 36_500 for n in (self.quiet, self.lost_after, self.lead_after)):
            raise ValueError("each number of days must be at least 1 and below the oldest")


@dataclass(frozen=True)
class Listed:
    kind: str
    record_id: str
    account_id: str
    company: str
    amount: int | None
    currency: str
    stage: str | None
    outcome: str | None
    owner_id: str | None
    since: str  # the last contact, the day it was lost, or the day the lead came in; "" when there is no date
    days: int | None
    why: str
    reach: tuple[str, ...] = ()  # a lead: "phone", "email"
    person_sha256: str | None = None
    check: tuple[str, ...] = ()  # what a person has to settle before calling; empty when it is ready


@dataclass
class Found:
    rows: list[Listed] = field(default_factory=list)  # ready ones first, each part in the order to call
    left_out: Counter[tuple[str, str]] = field(default_factory=Counter)  # (kind, why) -> records

    def ready(self, kind: str) -> list[Listed]:
        return [r for r in self.rows if r.kind == kind and not r.check]

    def value(self, kind: str) -> dict[str, int]:
        """What the ready deals of one kind are worth, by currency ("" when the CRM names none)."""
        out: Counter[str] = Counter()
        for r in self.ready(kind):
            if r.amount:
                out[r.currency] += r.amount
        return dict(out.most_common())


def words(value: object) -> str:
    return " ".join(re.sub(r"[\W_]+", " ", str(value or "").casefold()).split())


def dead_end(reason: object) -> bool:
    text = words(reason)
    return bool(DEAD.search(text) or (DEAD_UNLESS_LATER.search(text) and not LATER.search(text)))


def worked(status: object) -> bool:
    return bool(WORKED.search(NOT_YET.sub(" ", words(status))))


class _Companies:
    """Every account record by the company it stands for: approved merges and safe duplicates count as one."""

    def __init__(self, accounts: Sequence[Row]) -> None:
        self.rows = {str(a["account_id"]): a for a in accounts}
        self.up: dict[str, str] = {k: k for k in self.rows}
        for key, row in self.rows.items():
            if (into := row.get("merged_into")) in self.rows:
                self._join(key, str(into))
        found = dedupe.find_duplicates(accounts).matches
        for m in found:
            if m.action == "safe":
                self._join(m.duplicate_id, m.survivor_id)
        self.maybe: dict[str, set[str]] = defaultdict(set)  # companies that may be one, which only a person can say
        for m in found:
            a, b = self.find(m.duplicate_id), self.find(m.survivor_id)
            if a != b:
                self.maybe[a].add(b)
                self.maybe[b].add(a)
        self.named: dict[str, set[str]] = defaultdict(set)
        for key, row in self.rows.items():
            if name := dedupe.split_name(row.get("name") or "")[0]:
                self.named[name].add(self.find(key))

    def find(self, key: str) -> str:
        """The company a record stands for, or "" for one that was not read."""
        if key not in self.up:
            return ""
        while self.up[key] != key:
            self.up[key] = self.up[self.up[key]]
            key = self.up[key]
        return key

    def _join(self, a: str, b: str) -> None:
        self.up[self.find(a)] = self.find(b)

    def name(self, account_id: str) -> str:
        """The record's own name, else its company's."""
        for key in (account_id, self.find(account_id)):
            row = self.rows.get(key) or {}
            if label := str(row.get("name") or row.get("domain") or ""):
                return label
        return ""


@dataclass
class _Company:
    deals: int = 0
    open: int = 0
    won: str | None = None  # the last day one was won; "" when the day of any isn't known
    touched: str = ""  # the last time anybody there was talked to
    people: dict[str, bool] = field(default_factory=dict)  # each person, and whether they asked to be left alone


class _Finder:
    def __init__(self, accounts: Sequence[Row], contacts: Sequence[Row], deals: Sequence[Row], leads: Sequence[Row],
                 *, now: datetime, rules: Rules, contacted: Mapping[str, str],
                 stopped: Collection[str]) -> None:  # fmt: skip
        self.now, self.rules, self.contacted, self.stopped = now, rules, contacted, stopped
        self.today = now.astimezone(UTC).strftime(STAMP)
        self.accounts, self.deals, self.leads = accounts, deals, leads
        self.companies = _Companies(accounts)
        self.known: dict[str, _Company] = defaultdict(_Company)
        self.out = Found()
        for a in accounts:
            self._touch(self.companies.find(str(a["account_id"])), a.get("last_activity_at"))
        for d in deals:
            if key := self.companies.find(str(d["account_id"])):
                c = self.known[key]
                c.deals += 1
                c.open += not d.get("outcome")
                if d.get("outcome") == "won":
                    day = d.get("closed_at") or ""
                    c.won = day if c.won is None else max(c.won, day) if c.won and day else ""
                self._touch(key, d.get("last_activity_at"))
        for p in (*contacts, *leads):
            if key := self.companies.find(str(p["account_id"])):
                person, people = p.get("email_hash") or str(p["lead_id"]), self.known[key].people
                people[person] = people.get(person, False) or self.is_stopped(p)
                self._touch(key, contacted.get(person))
                self._touch(key, p.get("last_activity_at"))
        # Every company a person is on a record of: a Salesforce lead names none, and one person can be at two.
        self.homes: dict[str, set[str]] = defaultdict(set)
        for p in (*contacts, *leads):
            if (key := self.companies.find(str(p["account_id"]))) and (person := p.get("email_hash")):
                self.homes[person].add(key)
        self.deals_logged = any(d.get("last_activity_at") for d in deals)
        self.leads_logged = any(p.get("last_activity_at") for p in leads)

    def _touch(self, company: str, at: str | None) -> None:
        if company and at and at != UNREADABLE:
            self.known[company].touched = max(self.known[company].touched, at)

    def ago(self, days: int) -> str:
        return (self.now.astimezone(UTC) - timedelta(days=days)).strftime(STAMP)

    def days(self, at: str) -> int:
        return (self.now - datetime.strptime(at, STAMP).replace(tzinfo=UTC)).days

    def leave(self, kind: str, why: str, n: int = 1) -> None:
        self.out.left_out[kind, why] += n

    @staticmethod
    def activity(d: Row) -> tuple[str, str, list[str]]:
        """A deal's last and next activity ("" when there is none to go by), and which of them can't be read."""
        last, ahead = d.get("last_activity_at") or "", d.get("next_activity_at") or ""
        unread = [f"its {name} activity date can't be read" for name, at in (("last", last), ("next", ahead))
                  if at == UNREADABLE]  # fmt: skip
        return "" if last == UNREADABLE else last, "" if ahead == UNREADABLE else ahead, unread

    def talked(self, at: str) -> str:
        if at > self.today:
            return f"something is scheduled with this company on {at[:10]}"
        return f"someone at this company was contacted on {at[:10]}"

    def is_test(self, account_id: str) -> bool:
        a = self.companies.rows.get(account_id) or {}
        return plausible.test_record(a.get("name"), a.get("domain"))

    def all_stopped(self, company: str) -> bool:
        people = self.known[company].people.values() if company else ()
        return bool(people) and all(people)

    def is_stopped(self, person: Row) -> bool:
        ids = f"{person.get('phone_ids') or ''},{person.get('page_ids') or ''}".split(",")
        return person.get("email_hash") in self.stopped or any(i in self.stopped for i in ids)

    def twins(self, companies: Collection[str], extra: Collection[str] = ()) -> list[str]:
        """A company that may be one of these and has an open or a won deal."""
        maybe = {m for c in companies for m in self.companies.maybe.get(c, ())}
        others = sorted({*maybe, *extra} - set(companies))
        live = next((o for o in others if self.known[o].open or self.known[o].won is not None), None)
        return [f"it may be the same company as {live}, which has an open or a won deal"] if live else []

    def add_deal(self, kind: str, d: Row, since: str, why: str, check: list[str]) -> None:
        amount = d.get("amount")
        account = str(d["account_id"])
        self.out.rows.append(Listed(
            kind, str(d["opp_id"]), account, self.companies.name(account), amount if (amount or 0) > 0 else None,
            d.get("currency") or "", d.get("stage"), d.get("outcome"),
            d.get("owner_id") or (self.companies.rows.get(account) or {}).get("owner_id"), since,
            self.days(since) if since else None, why, check=tuple(check)))  # fmt: skip

    def quiet(self, odd: Mapping[str, list[str]]) -> None:
        cut, oldest = self.ago(self.rules.quiet), self.ago(self.rules.oldest)
        for d in self.deals:
            if d.get("outcome"):
                continue
            made, due = (d.get(k) or "" for k in ("created_at", "expected_close_at"))
            last, ahead, unread = self.activity(d)
            company = self.companies.find(str(d["account_id"]))
            touch = max(last, made)
            if self.is_test(str(d["account_id"])):
                self.leave(QUIET, "a test record")
            elif max(last, ahead) > self.today or d.get("has_open_task"):
                self.leave(QUIET, "something is scheduled")
            elif touch > cut:
                self.leave(QUIET, "new, or talked to lately")
            elif touch and touch < oldest:
                self.leave(QUIET, "untouched too long: close it or clean it up")
            elif self.all_stopped(company):
                self.leave(QUIET, "everyone there asked not to be contacted")
            else:
                check = list(odd.get(str(d["opp_id"]), ()))
                late = bool(due) and due <= cut
                check += unread
                if not touch and not late:
                    check.append("it has no dates, so it may be new")
                elif not last and not unread and not self.deals_logged and not late:
                    check.append("no deal here has an activity date, so someone may have talked to them")
                c = self.known[company] if company else _Company()
                if c.touched > cut:
                    check.append(self.talked(c.touched) + ", outside this deal")
                if c.won is not None and (not c.won or c.won > made):
                    check.append("this company has won a deal since: is this one still open?")
                why = (f"nothing logged since {last[:10]}" if last else
                       "nothing logged on it" + (f" since it was created on {made[:10]}" if made else ""))  # fmt: skip
                if due and due <= self.today:
                    why += f"; it was expected to close on {due[:10]}"
                self.add_deal(QUIET, d, touch, why, check)

    def lost(self, odd: Mapping[str, list[str]]) -> None:
        cut, oldest, lately = (self.ago(n) for n in (self.rules.lost_after, self.rules.oldest, self.rules.quiet))
        by_company: dict[str, list[Row]] = defaultdict(list)
        for d in self.deals:
            if d.get("outcome") == "lost":
                # One with no company stands alone.
                by_company[self.companies.find(str(d["account_id"])) or f"deal {d['opp_id']}"].append(d)
        for key, lost in by_company.items():
            # Several lost deals at one company are often one purchase asked about again: the last is what they said.
            lost.sort(key=lambda d: (d.get("closed_at") or "", str(d["opp_id"])))
            d, closed = lost[-1], lost[-1].get("closed_at") or ""
            c = self.known[key] if key in self.known else _Company()
            company = key if key in self.known else ""
            if len(lost) > 1:
                self.leave(LOST, "an earlier lost deal at a company with a later one", len(lost) - 1)
            last, ahead, unread = self.activity(d)
            if self.is_test(str(d["account_id"])):
                self.leave(LOST, "a test record")
            elif dead_end(d.get("loss_reason")):
                self.leave(LOST, "lost for a reason a call won't change")
            elif c.open:
                self.leave(LOST, "the company has an open deal")
            elif c.won is not None and (not c.won or not closed or c.won >= closed):
                self.leave(LOST, "the company bought since")
            elif closed > cut:
                self.leave(LOST, "lost too recently")
            elif closed and closed < oldest:
                self.leave(LOST, "lost too long ago")
            elif max(last, ahead) > lately or d.get("has_open_task"):
                self.leave(LOST, "someone is already talking to them")
            elif self.all_stopped(company):
                self.leave(LOST, "everyone there asked not to be contacted")
            else:
                check = [*odd.get(str(d["opp_id"]), ()), *self.twins([company])]
                check += unread
                if not closed:
                    check.append("it has no close date, so it may be too recent or too old")
                if c.touched > lately:
                    check.append(self.talked(c.touched) + ", outside this deal")
                reason = " ".join(str(d.get("loss_reason") or "").split())
                why = f"lost on {closed[:10]}" if closed else "lost"
                why += f": {reason[:120]}" if reason else ", no reason given"
                why += "; already a customer" if c.won is not None else ""
                why += f"; {len(lost) - 1} earlier lost deal(s) there" if len(lost) > 1 else ""
                self.add_deal(LOST, d, closed, why, check)

    def settled(self, p: Row) -> str:
        """Why this record says its person needs no call, or "". It holds for every other record of the same person."""
        reach = (p["phone_ids"] and not p["do_not_call"]) or (p.get("email_hash") and not p["email_opt_out"])
        return ("already moved on: converted, a deal or a customer" if p["moved_on"] else
                "followed up with" if p.get("last_activity_at") or p.get("email_hash") in self.contacted else
                "something is scheduled" if (p.get("next_activity_at") or "") > self.today else
                "a status that says it was worked" if worked(p.get("status")) else
                "a status that rules it out" if dead_end(p.get("status")) or NO_LEAD.search(words(p.get("status"))) else
                "asked not to be contacted" if not reach or self.is_stopped(p) else "")  # fmt: skip

    def new_leads(self) -> None:
        cut, oldest = self.ago(self.rules.lead_after), self.ago(self.rules.oldest)
        said = {i: why for p in self.leads if (why := self.settled(p))
                for i in (p.get("email_hash"), *p["phone_ids"].split(",")) if i}  # fmt: skip
        seen: set[str] = set()
        waiting: dict[str, list[tuple[Row, list[str], str]]] = defaultdict(list)
        for p in sorted(self.leads, key=lambda p: (p["created_at"], str(p["lead_id"])), reverse=True):  # newest first
            person, account = p.get("email_hash"), str(p["account_id"])
            own = self.companies.find(account)
            at = [own] * bool(own) + sorted(self.homes.get(person or "", set()) - {own})
            label = p.get("company") or self.companies.name(account)
            # A number may be a whole office's, so it stands for the person only when there is no address.
            ids = [person] if person else p["phone_ids"].split(",")
            why = (
                self.settled(p) or next((said[i] for i in ids if i in said), "") or
                ("the company already has a deal" if any(self.known[c].deals for c in at) else
                 "a test record" if plausible.test_record(label) or self.is_test(account) else
                 "came in too recently" if p["created_at"] > cut else
                 "came in too long ago" if p["created_at"] < oldest else
                 AGAIN if seen & set(ids) else ""))  # fmt: skip
            if why:
                self.leave(NEW_LEAD, why)
                continue
            seen.update(ids)
            name = dedupe.split_name(label)[0] if label else ""
            waiting[at[0] if at else f"name {name}" if name else f"lead {p['lead_id']}"].append((p, at, label))
        for people in waiting.values():
            p, at, label = people[0]
            reach = tuple(way for way, ok in (("phone", p["phone_ids"] and not p["do_not_call"]),
                                              ("email", p.get("email_hash") and not p["email_opt_out"]))
                          if ok)  # fmt: skip
            if len(people) > 1:
                self.leave(NEW_LEAD, AGAIN, len(people) - 1)
            alike = self.companies.named.get(dedupe.split_name(label)[0], set()) if label else set()
            check = self.twins(at, alike)
            if not self.leads_logged:
                check.append("nobody here has an activity date, so someone may have talked to them")
            touched = max((self.known[c].touched for c in at), default="")
            if touched >= p["created_at"]:
                check.append(self.talked(touched))
            why = f"came in on {p['created_at'][:10]}, and nothing has been logged since"
            why += f"; {len(people) - 1} more there like this" if len(people) > 1 else ""
            self.out.rows.append(Listed(NEW_LEAD, str(p["lead_id"]), str(p["account_id"]), label, None, "",
                                        p.get("status"), None, p.get("owner_id"), p["created_at"],
                                        self.days(p["created_at"]), why, reach, p.get("email_hash"),
                                        tuple(check)))  # fmt: skip


def find(tables: Mapping[str, Sequence[Row]], *, now: datetime, rules: Rules | None = None,
         contacted: Mapping[str, str] | None = None, stopped: Collection[str] = ()) -> Found:  # fmt: skip
    """The list from a CRM's `accounts`, `contacts`, `opportunities` and `leads`. `contacted`: when GTM Stack itself
    last contacted a person, by address hash. `stopped`: the hashes of addresses and phone numbers of people who asked
    not to be contacted."""
    accounts, contacts, deals, leads = (
        [r for r in tables[t] if r.get("deleted_in_crm_at") is None]
        for t in ("accounts", "contacts", "opportunities", "leads"))  # fmt: skip
    f = _Finder(accounts, contacts, deals, leads, now=now, rules=rules or Rules(), contacted=contacted or {},
                stopped=stopped)  # fmt: skip
    # A deal with no company can still be called: opening it shows who it is with.
    odd = {k: [w for w in why if w != plausible.NOT_LINKED] for k, why in plausible.deals(deals, accounts, now).items()}
    f.quiet(odd)
    f.lost(odd)
    f.new_leads()
    common = Counter(r.currency for r in f.out.rows if r.amount)
    main = {c: i for i, (c, _) in enumerate(sorted(common.items(), key=lambda kv: (-kv[1], kv[0])))}
    # Highest value first. Amounts in two currencies can't be compared, so each currency has its own run, the most used
    # first. Rows with no value come last, the most recent first.
    f.out.rows.sort(key=lambda r: r.record_id)
    f.out.rows.sort(key=lambda r: r.since, reverse=True)
    f.out.rows.sort(key=lambda r: (bool(r.check), not r.amount, main.get(r.currency, 0) if r.amount else 0,
                                   -(r.amount or 0), KINDS.index(r.kind)))  # fmt: skip
    return f.out
