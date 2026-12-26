"""Missed revenue: the deals and leads already in a CRM that nobody is working, as one ranked call list.

    quiet      an open deal with nothing logged on it for 30 days, and nothing scheduled
    lost       a deal lost 3 to 18 months ago, for a reason that can change, at a company with no live deal since
    new_lead   someone who came in at least 2 days ago and nobody ever followed up with

It reads the copy of the CRM the import made (`crm`), so HubSpot, Salesforce and CSV files all get the same list. It
changes nothing, calls nothing and contacts nobody.

What keeps the list honest:

- **Money is the CRM's own.** A deal's value is its amount, or empty. A lead has none, and none is guessed. Totals are
  per currency, and open deals are never added to lost ones.
- **"Nobody" needs proof.** A deal with no activity date may have been worked by someone who wrote nothing down. It, and
  any other row with a reason to doubt it, says what to check first and is left out of the totals.
- **A no holds**: on any record of a person, in the CRM's own fields, in the reason a deal was lost, or told to GTM
  Stack. Nobody GTM Stack itself has already contacted is put forward as new.
- **No words a person typed about someone.** Why a deal was lost is given as a kind of reason, never copied.
- **Every record is accounted for**: on the list, or counted in `Found.left_out` with why.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from gtm_stack.core import days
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
    r"|(?:out of|no longer in) business|went under|bankrupt\w*|insolven\w+"
    r"|(?:closed|shut|shutting) (?:down|their doors)|ceased (?:trading|operati\w+)|deceased"
    r"|job ?seeker)\b")  # fmt: skip
# They asked to be left alone, which no later record takes back.
REFUSAL = re.compile(
    r"\b(?:(?:do not|don t|dont|stop|never|no more|quit) (?:contact|call|phon|email|mail|messag|reach)(?:e|s|ing)?"
    r"|dnc"
    r"|unsubscribed?|opted out|(?:asked|asks|wants?|wanted|begged|told) (?:us |me )?(?:to stop"
    r"|not to (?:be|call|contact|email)|to be (?:removed|left alone))|not (?:want )?to be (?:called|contacted|emailed)"
    r"|(?:remove|take|leave) (?:me|us|them|him|her) (?:from|off|alone)|remove me)\b")  # fmt: skip
# This says what the record is, not what the customer said, so it says nothing about their other deals.
NO_RECORD = re.compile(r"\b(?:duplicate\w*|dupe|test (?:deal|record|lead))\b")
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
# Somebody waiting for a call, in words that would otherwise say they had one or are no lead.
ASKING = re.compile(r"\b(?:(?:customer|partner|vendor|client) referral|referred by .*|(?:meeting|demo|call|callback)"
                    r" requested|requested an? .*|(?:reached out to|contacted|called|emailed|messaged)"
                    r" us)\b")  # fmt: skip
# What a lost deal's reason is about. The words themselves stay in the CRM: people type names and numbers there.
REASONS = tuple((re.compile(rf"\b(?:{found})\b"), kind) for found, kind in (
    (r"pric\w+|budget\w*|costs?|expensive|afford\w*|funding|money", "price or budget"),
    (r"compet\w+|(?:another|other|different) (?:vendor|provider|supplier|tool)|someone else|went with|chose",
     "went with someone else"),
    (r"timing|(?:right|good|bad) time|on hold|postponed|delay\w*|priority|not now|not yet|next (?:year|quarter)|until",
     "timing"),
    (r"no (?:decision|response|reply|answer)|went dark|ghosted|unresponsive|never (?:called|replied|answered)"
     r"|stopped (?:answering|replying|responding)", "no decision or no answer"),
    (r"features?|missing|integrations?|functionality", "something the product lacked"),
    (r"champion|contact left|left the (?:company|firm)", "their contact left"),
))  # fmt: skip
OTHER_REASON = "the reason is in the record"
NOT_WANTED = "asked not to be contacted"
NO_MAIL = "; someone there opted out of email, so call"
SILENT = "nothing was ever logged on it, so someone may have talked to them: ask first"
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
    # "deals" and "leads": how many have any activity date, of how many: what silence is worth here.
    logged: dict[str, tuple[int, int]] = field(default_factory=dict)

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


def refusal(reason: object) -> bool:
    return bool(REFUSAL.search(words(reason)))


def no_record(reason: object) -> bool:
    text = words(reason)
    return bool(NO_RECORD.search(text)) and not refusal(text)


def dead_end(reason: object) -> bool:
    text = words(reason)
    return bool(DEAD.search(text) or refusal(text) or no_record(text)
                or (DEAD_UNLESS_LATER.search(text) and not LATER.search(text)))  # fmt: skip


def waiting(status: object) -> str:
    """A lead status without the words that say they are still waiting."""
    return NOT_YET.sub(" ", ASKING.sub(" ", words(status)))


def worked(status: object) -> bool:
    return bool(WORKED.search(waiting(status)))


def reason_kind(reason: object) -> str:
    text = words(reason)
    return next((kind for found, kind in REASONS if found.search(text)), OTHER_REASON) if text else "no reason given"


def plain(label: Any, record: str = "") -> str | None:
    """A stage or status as the CRM has it, unless someone typed an address or a phone number there. HubSpot itself
    numbers the stages a business adds, and nobody types those, so on a HubSpot deal (`record`) a bare number stays:
    it is how the results page later sees that the deal moved."""
    text = None if label is None else str(label)
    # shortcut: a text property mapped as HubSpot's stage could hold a typed number; revisit if a business maps one.
    if not text or (record.startswith("hubspot:") and text.isdecimal()):
        return text
    return "see the record" if "@" in text or len(re.sub(r"\D", "", text)) >= 7 else text


def later(day: str | None, other: str) -> str:
    """The later of two days, where "" is one nobody wrote down and None is no day yet."""
    return other if day is None else max(day, other) if day and other else ""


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
    open: int = 0
    won: str | None = None  # the last day one was won; "" when the day of any isn't known
    ended: str | None = None  # the last day any deal was won or lost, the same way
    refused: bool = False  # a deal was lost because they asked not to be contacted
    touched: str = ""  # the last time anybody there was talked to
    people: dict[str, bool] = field(default_factory=dict)  # each person, and whether they asked to be left alone
    no_calls: bool = False  # someone there did, or asked not to be called
    no_mail: bool = False  # someone there opted out of email

    @property
    def dealt(self) -> bool:
        return bool(self.open) or self.ended is not None


class _Finder:
    def __init__(self, accounts: Sequence[Row], contacts: Sequence[Row], deals: Sequence[Row], leads: Sequence[Row],
                 *, now: datetime, rules: Rules, contacted: Mapping[str, str],
                 stopped: Collection[str], deleted: Sequence[Row] = ()) -> None:  # fmt: skip
        self.now, self.rules, self.contacted, self.stopped = now, rules, contacted, stopped
        self.today = now.astimezone(UTC).strftime(STAMP)
        self.accounts, self.deals, self.leads = accounts, deals, [p for p in leads if p.get("is_lead", 1)]
        self.everyone = (*contacts, *leads)
        self.companies = _Companies(accounts)
        self.known: dict[str, _Company] = defaultdict(_Company)
        self.out = Found()
        for a in accounts:
            self._touch(self.companies.find(str(a["account_id"])), a.get("last_activity_at"))
        for d in deals:
            if key := self.companies.find(str(d["account_id"])):
                c, day = self.known[key], d.get("closed_at") or ""
                c.open += not d.get("outcome")
                if d.get("outcome"):
                    c.ended = later(c.ended, day)
                if d.get("outcome") == "won":
                    c.won = later(c.won, day)
                c.refused = c.refused or refusal(d.get("loss_reason"))
                self._touch(key, d.get("last_activity_at"))
                self._touch(key, self.ahead(d))
        # What each person said, from every record of theirs (`marks`), those since deleted too: deleting the record
        # somebody said no on is not a yes.
        said = (*self.everyone, *deleted)
        self.off: set[str] = {i for p in said if self.asked(p) for i in self.marks(p)}
        self.no_calls: set[str] = set()
        self.no_mail: set[str] = set()
        for p in said:
            mine = {i for i in (p.get("email_hash"), *self.numbers(p)) if i}
            if p.get("do_not_call"):
                self.no_calls |= mine
            if p.get("email_opt_out") and p.get("email_hash"):
                self.no_mail.add(p["email_hash"])
        for p in self.everyone:
            if key := self.companies.find(str(p["account_id"])):
                person, c = p.get("email_hash") or str(p["lead_id"]), self.known[key]
                c.people[person] = c.people.get(person, False) or self.left_alone(p)
                c.no_calls = c.no_calls or c.people[person] or self.no_call(p)
                c.no_mail = c.no_mail or person in self.no_mail
                self._touch(key, contacted.get(person))
                self._touch(key, p.get("last_activity_at"))
                self._touch(key, self.ahead(p))
        # Every company a person is on a record of: a Salesforce lead names none, and one person can be at two.
        self.homes: dict[str, set[str]] = defaultdict(set)
        for p in self.everyone:
            if (key := self.companies.find(str(p["account_id"]))) and (person := p.get("email_hash")):
                self.homes[person].add(key)
        for name, records in (("deals", deals), ("leads", self.leads)):
            self.out.logged[name] = (sum(bool(r.get("last_activity_at")) for r in records), len(records))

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
            return f"something is scheduled with this company on {days.shown(at)}"
        return f"someone at this company was contacted on {days.shown(at)}"

    def is_test(self, account_id: str) -> bool:
        a = self.companies.rows.get(account_id) or {}
        return plausible.test_record(a.get("name"), a.get("domain"))

    def all_stopped(self, company: str) -> bool:
        people = self.known[company].people.values() if company else ()
        return bool(people) and all(people)

    def ahead(self, row: Row) -> str | None:
        """When something is scheduled, if that is still to come."""
        at = row.get("next_activity_at") or ""
        return at if at > self.today else None

    @staticmethod
    def numbers(person: Row) -> list[str]:
        return [i for i in (person.get("phone_ids") or "").split(",") if i]

    def marks(self, person: Row) -> list[str]:
        """What another record of the same person would be found by (`known_by`). A number may be a whole office's, so
        it makes two records one person only when one of them has no address."""
        email, numbers = person.get("email_hash"), self.numbers(person)
        return [email, *numbers] if email else [*numbers, *(f"only {n}" for n in numbers)]

    def known_by(self, person: Row) -> list[str]:
        email, numbers = person.get("email_hash"), self.numbers(person)
        return [email, *(f"only {n}" for n in numbers)] if email else numbers

    def asked(self, person: Row) -> bool:
        """Whether they told GTM Stack not to contact them, by what this one record says."""
        ids = (person.get("email_hash"), *self.numbers(person), *(person.get("page_ids") or "").split(","))
        return any(i in self.stopped for i in ids if i)

    def is_stopped(self, person: Row) -> bool:
        """The same, by every record of theirs."""
        return self.asked(person) or any(i in self.off for i in self.known_by(person))

    def no_call(self, person: Row) -> bool:
        """Whether they, or anyone who answers one of their numbers, asked not to be called."""
        return any(i in self.no_calls for i in (person.get("email_hash"), *self.numbers(person)) if i)

    def reach(self, person: Row) -> tuple[str, ...]:
        email = person.get("email_hash")
        return (*["phone"] * (bool(self.numbers(person)) and not self.no_call(person)),
                *["email"] * (bool(email) and email not in self.no_mail))  # fmt: skip

    def left_alone(self, person: Row) -> bool:
        return self.is_stopped(person) or (self.no_call(person) and "email" not in self.reach(person))

    def twins(self, companies: Collection[str], extra: Collection[str] = ()) -> list[str]:
        """A company that may be one of these and has a deal, open or not: the same money could be here twice."""
        maybe = {m for c in companies for m in self.companies.maybe.get(c, ())}
        others = sorted({*maybe, *extra} - set(companies))
        live = next((o for o in others if self.known[o].dealt), None)
        return [f"it may be the same company as {live}, which has a deal"] if live else []

    @staticmethod
    def busy(d: Row) -> bool:
        return bool(d.get("has_open_task")) and not d.get("has_overdue_task")

    def doubts(self, d: Row, company: str, last: str, unread: list[str], since: str) -> list[str]:
        """What to settle before calling about any deal, open or lost."""
        c = self.known[company] if company else _Company()
        check = [*unread, *([SILENT] if not last and not unread else []), *self.twins([company])]
        if d.get("has_overdue_task"):
            check.append("it has an overdue task, and something else may be scheduled")
        if c.touched > since:
            check.append(self.talked(c.touched) + ", outside this deal")
        if c.no_calls:
            check.append("someone at this company asked not to be called: see who this deal is with")
        return check

    def add_deal(self, kind: str, d: Row, since: str, why: str, check: list[str]) -> None:
        amount = d.get("amount")
        account = str(d["account_id"])
        self.out.rows.append(Listed(
            kind, str(d["opp_id"]), account, self.companies.name(account), amount if (amount or 0) > 0 else None,
            d.get("currency") or "", plain(d.get("stage"), str(d["opp_id"])), d.get("outcome"),
            d.get("owner_id") or (self.companies.rows.get(account) or {}).get("owner_id"), since,
            self.days(since) if since else None, why, check=tuple(check)))  # fmt: skip

    def quiet(self, odd: Mapping[str, list[str]]) -> None:
        cut, oldest = self.ago(self.rules.quiet), self.ago(self.rules.oldest)
        worth: set[tuple[str, int, str]] = set()
        for d in sorted((d for d in self.deals if not d.get("outcome")),
                        key=lambda d: (d.get("created_at") or "", str(d["opp_id"]))):  # fmt: skip
            made, due = (d.get(k) or "" for k in ("created_at", "expected_close_at"))
            last, ahead, unread = self.activity(d)
            company = self.companies.find(str(d["account_id"]))
            touch = max(last, made)
            same = (company, d.get("amount") or 0, d.get("currency") or "")
            copy = bool(company) and same[1] > 0 and same in worth
            worth.add(same)
            if self.is_test(str(d["account_id"])):
                self.leave(QUIET, "a test record")
            elif max(last, ahead) > self.today or self.busy(d):
                self.leave(QUIET, "something is scheduled")
            elif touch > cut:
                self.leave(QUIET, "new, or talked to lately")
            elif touch and touch < oldest:
                self.leave(QUIET, "untouched too long: close it or clean it up")
            elif self.all_stopped(company):
                self.leave(QUIET, "everyone there asked not to be contacted")
            else:
                check = [*odd.get(str(d["opp_id"]), ()), *self.doubts(d, company, last, unread, cut)]
                c = self.known[company] if company else _Company()
                if copy:
                    check.append("another open deal there has the same amount, so it may be one deal entered twice")
                if c.refused:
                    check.append("an earlier deal there was lost because they asked not to be contacted")
                if c.won is not None and (not c.won or c.won > made):
                    check.append("this company has won a deal since: is this one still open?")
                why = (f"nothing logged since {days.shown(last)}" if last else
                       "nothing logged on it" +
                       (f" since it was created on {days.shown(made)}" if made else ""))  # fmt: skip
                if due and due <= self.today:
                    why += f"; it was expected to close on {days.shown(due)}"
                why += NO_MAIL if c.no_mail else ""
                self.add_deal(QUIET, d, touch, why, check)

    def lost(self, odd: Mapping[str, list[str]]) -> None:
        cut, oldest, lately = (self.ago(n) for n in (self.rules.lost_after, self.rules.oldest, self.rules.quiet))
        by_company: dict[str, list[Row]] = defaultdict(list)
        for d in self.deals:
            if d.get("outcome") == "lost":
                # One with no company stands alone.
                by_company[self.companies.find(str(d["account_id"])) or f"deal {d['opp_id']}"].append(d)
        for key, lost in by_company.items():
            real = [d for d in lost if not no_record(d.get("loss_reason"))]
            if len(real) < len(lost):
                self.leave(LOST, "a duplicate or a test, by the reason it was lost", len(lost) - len(real))
            if not real:
                continue
            # Several lost deals at one company are often one purchase asked about again: the last is what they said,
            # and a blank reason takes nothing back. Of two on one day the larger is shown.
            lost = sorted(real, key=lambda d: (d.get("closed_at") or "", d.get("amount") or 0, str(d["opp_id"])))
            reason = next((r for d in reversed(lost) if words(r := d.get("loss_reason"))), None)
            d, closed = lost[-1], lost[-1].get("closed_at") or ""
            c = self.known[key] if key in self.known else _Company()
            company = key if key in self.known else ""
            if len(lost) > 1:
                self.leave(LOST, "an earlier lost deal at a company with a later one", len(lost) - 1)
            last, ahead, unread = self.activity(d)
            if self.is_test(str(d["account_id"])):
                self.leave(LOST, "a test record")
            elif c.refused or dead_end(reason):
                self.leave(LOST, "lost for a reason a call won't change")
            elif c.open:
                self.leave(LOST, "the company has an open deal")
            elif c.won is not None and (not c.won or not closed or c.won >= closed):
                self.leave(LOST, "the company bought since")
            elif closed > cut:
                self.leave(LOST, "lost too recently")
            elif closed and closed < oldest:
                self.leave(LOST, "lost too long ago")
            elif max(last, ahead) > lately or self.busy(d):
                self.leave(LOST, "someone is already talking to them")
            elif self.all_stopped(company):
                self.leave(LOST, "everyone there asked not to be contacted")
            else:
                check = [*odd.get(str(d["opp_id"]), ()), *self.doubts(d, company, last, unread, lately)]
                if not closed:
                    check.append("it has no close date, so it may be too recent or too old")
                why = (f"lost on {days.shown(closed)}" if closed else "lost") + f": {reason_kind(d.get('loss_reason'))}"
                why += "; already a customer" if c.won is not None else ""
                why += f"; {len(lost) - 1} earlier lost deal(s) there" if len(lost) > 1 else ""
                why += NO_MAIL if c.no_mail else ""
                self.add_deal(LOST, d, closed, why, check)

    def settled(self, p: Row) -> str:
        """Why this record says its person needs no call, or "". It holds for every other record of the same person."""
        status = waiting(p.get("status"))
        return ("already moved on: converted, a deal or a customer" if p.get("moved_on") else
                "followed up with" if p.get("last_activity_at") or p.get("email_hash") in self.contacted else
                "something is scheduled" if (p.get("next_activity_at") or "") > self.today else
                "a status that says it was worked" if worked(p.get("status")) else
                "a status that rules it out" if dead_end(p.get("status")) or NO_LEAD.search(status) else
                NOT_WANTED if self.left_alone(p) else "")  # fmt: skip

    def new_leads(self) -> None:
        cut, oldest = self.ago(self.rules.lead_after), self.ago(self.rules.oldest)
        said = {i: why for p in self.everyone if (why := self.settled(p))
                for i in self.marks(p)}  # fmt: skip
        seen: set[str] = set()
        waiting: dict[str, list[tuple[Row, list[str], str]]] = defaultdict(list)
        for p in sorted(self.leads, key=lambda p: (p["created_at"], str(p["lead_id"])), reverse=True):  # newest first
            person, account = p.get("email_hash"), str(p["account_id"])
            own = self.companies.find(account)
            at = [own] * bool(own) + sorted(self.homes.get(person or "", set()) - {own})
            label = p.get("company") or self.companies.name(account)
            ids = self.known_by(p)
            why = (
                self.settled(p) or next((said[i] for i in ids if i in said), "") or
                (NOT_WANTED if not self.reach(p) or any(self.known[c].refused for c in at) else
                 "the company has an open deal" if any(self.known[c].open for c in at) else
                 "the company had a deal since" if any(not e or e >= p["created_at"] for c in at
                                                       if (e := self.known[c].ended) is not None) else
                 "a test record" if plausible.test_record(label) or self.is_test(account) else
                 "came in too recently" if p["created_at"] > cut else
                 "came in too long ago" if p["created_at"] < oldest else
                 AGAIN if seen & set(ids) else ""))  # fmt: skip
            if why:
                self.leave(NEW_LEAD, why)
                continue
            seen.update(self.marks(p))
            name = dedupe.split_name(label)[0] if label else ""
            waiting[at[0] if at else f"name {name}" if name else f"lead {p['lead_id']}"].append((p, at, label))
        for people in waiting.values():
            p, at, label = people[0]
            if len(people) > 1:
                self.leave(NEW_LEAD, AGAIN, len(people) - 1)
            alike = self.companies.named.get(dedupe.split_name(label)[0], set()) if label else set()
            check = self.twins(at, alike)
            if before := max((self.known[c].ended or "" for c in at), default=""):
                check.append(f"their company had a deal, which ended on {days.shown(before)}: someone may know them")
            if not self.out.logged["leads"][0]:
                check.append("nobody here has an activity date, so someone may have talked to them")
            touched = max((self.known[c].touched for c in at), default="")
            if touched >= p["created_at"]:
                check.append(self.talked(touched))
            why = f"came in on {days.shown(p['created_at'])}, and nothing has been logged since"
            why += f"; {len(people) - 1} more there like this" if len(people) > 1 else ""
            self.out.rows.append(Listed(NEW_LEAD, str(p["lead_id"]), str(p["account_id"]), label, None, "",
                                        plain(p.get("status")), None, p.get("owner_id"), p["created_at"],
                                        self.days(p["created_at"]), why, self.reach(p), p.get("email_hash"),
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
                stopped=stopped,
                deleted=[r for r in tables["leads"] if r.get("deleted_in_crm_at") is not None])  # fmt: skip
    odd = plausible.deals(deals, accounts, now)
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
