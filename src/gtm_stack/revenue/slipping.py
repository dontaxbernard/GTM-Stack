"""Slipping customers: who used to buy and has stopped, or buys clearly less, in dollars, from the invoices alone.

    stopped   no order for longer than ever before in the last two years, and well past their usual gap
    less      still ordering, but billed at least 30% less than in the same days a year earlier, and less than in any
              such stretch that ended nine months or more ago, up to three years back

Each customer is measured against their own pattern, never against other customers. What keeps the list honest:

- **Dollars are the invoices' own.** For one who stopped: what they were billed in the 12 months up to their last order,
  less any credit since. An invoice credited in full is no order.
  For one who buys less: the difference between the two stretches. Nothing is carried forward or estimated.
- **"Today" is the last day in the files**, so days that were not exported never look like silence.
- **A season is not a slip.** The longest gap and the lowest stretch already hold last year's quiet months, where the
  files go back that far.
- **A doubt is said.** A row that may be wrong says what to check first, comes last and is in no total.
- **Every customer is accounted for**: on the list, buying as usual, or counted in `Found.left_out` with why.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import accumulate, pairwise
from statistics import fmean, median, pstdev

from gtm_stack.quality import dedupe, plausible
from gtm_stack.revenue.invoices import Book, Invoice

STOPPED, LESS = "stopped", "less"
KINDS = (STOPPED, LESS)
YEAR, LOOK_BACK = 365, 730  # days
CREDITED = 90  # days after an invoice in which a credit is taken to be for it
SETTLED, OLDEST_STRETCH = 270, 1095  # which earlier stretches show what is usual: ended this long ago, or began
ORDERS_AT_ONCE = 6  # a stretch holds about this many usual orders, so that one invoice more or less is no news
SHORTEST, LONGEST = 90, 182  # the days one stretch may have
MORE = 30  # percent: how much more a second record is billed when the orders of the first moved to it
MANY_GAPS = 12
BIG = 20  # an invoice this many times the customer's middle one may be a slip of the keys
SAME_ID = 3  # a number on more names than this is no customer's own
NO_ID = re.compile(r"[0\W_]+|tbd|n/?a|none|null|unknown|x+", re.IGNORECASE)
# shortcut: common English names for "nobody in particular"; add a list per business when one uses other words.
NOBODY = re.compile(r"(?:(?:cash|counter|walk ?ins?|retail|misc(?:ellaneous)?|various|general|one ?time|guest|online"
                    r"|web|pos|anonymous|unknown|no) )+(?:sales?|customers?|clients?|accounts?|orders?|buyers?|name)"
                    r"|walk ?ins?|cash|guest|misc(?:ellaneous)?|various|anonymous|unknown")  # fmt: skip

FEW = "too few orders to know what is usual"
NEW = "not enough history yet to say whether they buy less"
USUAL = "buying as usual"
GONE = "stopped too long ago"
CREDITS = "credits cancel what they were billed"
NOT_ONE = "a test, or a name for many buyers (Cash Sale)"


@dataclass(frozen=True)
class Rules:
    quiet: int = 30  # days without an order before anyone counts as stopped
    drop: int = 30  # percent
    oldest: int = 540  # days: who stopped longer ago is a new sale, not one to save

    def __post_init__(self) -> None:
        if not (1 <= self.quiet < self.oldest <= 36_500 and 1 <= self.drop <= 99):
            raise ValueError("the days must be at least 1 and below the oldest, and the drop from 1 to 99 percent")


@dataclass(frozen=True)
class Slipping:
    kind: str
    customer: str
    cents: int  # stopped: billed in their last 12 months; less: how much less
    currency: str
    why: str
    last: date
    days: int  # since the last order
    usual: int  # days between orders
    about: str  # what the amount is
    year: int  # cents billed in the 12 months up to their last order
    check: tuple[str, ...] = ()


@dataclass
class Found:
    start: date  # the first day in the files, and the last: what the list calls today
    end: date
    rows: list[Slipping] = field(default_factory=list)  # ready ones first, then by kind, the most money first
    left_out: Counter[str] = field(default_factory=Counter)
    customers: int = 0
    judged: int = 0  # those with enough orders to have a pattern

    def ready(self, kind: str) -> list[Slipping]:
        return [r for r in self.rows if r.kind == kind and not r.check]

    def value(self, kind: str) -> dict[str, int]:
        """Cents by currency ("" when the files name none), the largest first."""
        out: Counter[str] = Counter()
        for r in self.ready(kind):
            out[r.currency] += r.cents
        return dict(out.most_common())


@dataclass
class _Customer:
    names: Counter[str] = field(default_factory=Counter)
    invoices: list[Invoice] = field(default_factory=list)
    check: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return max(self.names.items(), key=lambda kv: (kv[1], kv[0]))[0]


def money(cents: int, currency: str = "") -> str:
    """Whole units: `$1,200`, or `1,200 EUR` where the files name a currency."""
    n = f"{(abs(cents) + 50) // 100:,}"
    sign = "-" if cents < 0 else ""
    return f"{sign}{n} {currency}" if currency else f"{sign}${n}"


def customers(book: Book) -> list[_Customer]:
    """One entry for each customer: their names in any spelling, with or without a legal form, and every name under one
    customer number, are one."""
    forms: dict[str, set[str]] = defaultdict(set)
    split = {n: dedupe.split_name(n) for n in {i.customer for i in book.invoices} | book.unclear}
    for name, form in split.values():
        forms[name] |= {form} - {""}

    def key(name: str) -> str:
        plain, form = split[name]
        # A name of nothing but signs has no words to compare. "Acme Inc" and "Acme Ltd" may be two companies.
        return (plain or name) + (f"|{form}" if len(forms[plain]) > 1 else "")

    up: dict[str, str] = {k: k for k in map(key, split)}

    def find(k: str) -> str:
        while up[k] != k:
            up[k] = k = up[up[k]]
        return k

    by_id: dict[str, set[str]] = defaultdict(set)
    for i in book.invoices:
        if i.id and not NO_ID.fullmatch(i.id):
            by_id[i.id].add(key(i.customer))
    for same in by_id.values():
        if len(same) <= SAME_ID:
            first, *rest = sorted(same)
            for k in rest:
                up[find(k)] = find(first)
    out: dict[str, _Customer] = defaultdict(_Customer)
    for i in book.invoices:
        c = out[find(key(i.customer))]
        c.names[i.customer] += 1
        c.invoices.append(i)
    for name in sorted(book.unclear):
        if (k := find(key(name))) in out and not out[k].check:
            out[k].check.append("a row of theirs couldn't be counted or is there twice, so the amount may be wrong")
    for k, c in out.items():
        plain = k.split("|")[0]
        if k.endswith("|") and len(forms[plain]) > 1:
            c.check.append("two customers have this name with different endings (Inc, LLC), and this may be either")
    return list(out.values())


class _Sums:
    """What a customer was billed between any two days."""

    def __init__(self, by_day: Mapping[int, int]) -> None:
        self.days = sorted(by_day)
        self.by_day = by_day
        self.upto = [0, *accumulate(by_day[d] for d in self.days)]

    def total(self, end: int, length: int) -> int:
        """In the `length` days that end with `end`."""
        return self.upto[bisect_right(self.days, end)] - self.upto[bisect_right(self.days, end - length)]

    def biggest(self, end: int, length: int) -> int:
        a, b = bisect_right(self.days, end - length), bisect_right(self.days, end)
        return max((self.by_day[d] for d in self.days[a:b]), default=0)


def _bills(invoices: Iterable[Invoice]) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """The day and cents of each invoice, less the credits for it, with the credits that fit none; and every credit by
    the day it counts on. A file doesn't say which invoice a credit is for: one of the same day, or else the latest of
    just that amount, or else the latest it fits in."""
    out: list[tuple[int, int]] = []
    credits: list[tuple[int, int]] = []
    for day, value in sorted(((i.day.toordinal(), i.cents) for i in invoices), key=lambda x: (x[0], -x[1])):
        if value > 0:
            out.append((day, value))
            continue
        near = [n for n in range(bisect_left(out, day - CREDITED, key=lambda x: x[0]), len(out)) if out[n][1] >= -value]
        exact = [n for n in near if out[n][0] == day or out[n][1] == -value]
        at = next(iter(exact[-1:] or near[-1:]), None)
        if at is None:
            out.append((day, value))
            credits.append((day, value))
        else:
            credits.append((out[at][0], value))
            out[at] = out[at][0], out[at][1] + value
    return out, credits


def _stretch(usual: float) -> int:
    return min(LONGEST, max(SHORTEST, round(ORDERS_AT_ONCE * usual)))


def _less(sums: _Sums, credits: _Sums, first: int, end: int, usual: float,
          rules: Rules) -> tuple[int, str, str] | str | None:  # fmt: skip
    """How much less they are billed, in what words, and any doubt about it; None when it is not less, or why nobody can
    say."""
    n = _stretch(usual)
    # Stretches of the same length that lie wholly in the time they were a customer. The ones just before now are left
    # out, because a slide may have begun in them.
    ends = [e for e in range(end - n, end - OLDEST_STRETCH + n - 1, -n)
            if e - n >= first - 1 and e <= end - SETTLED]  # fmt: skip
    if len(ends) < 2:
        return NEW
    now, before = sums.total(end, n), [sums.total(e, n) for e in ends]
    if end - YEAR - n >= first - 1:
        base, big = sums.total(end - YEAR, n), sums.biggest(end - YEAR, n)
        against = f"in the same {n} days a year earlier"
    else:
        base, big = round(fmean(before)), sums.biggest(ends[0], ends[0] - ends[-1] + n)
        against = f"in {n} days on average before"
    # A single large order that did not come back is not a customer who buys less.
    if base <= 0 or now * 100 > base * (100 - rules.drop) or now >= min(before) or now >= base - big:
        return None
    one = median(v for v in sums.by_day.values() if v > 0)
    clear = len(before) >= 3 and now < fmean(before) - max(2 * pstdev(before), 1.5 * one)
    # The stretches left out above: lower than now, and the worst is over.
    between = [sums.total(e, n) for e in range(end - n, end - SETTLED, -n) if e - n >= first - 1]
    doubt = ("it may be one of their usual ups and downs, or there is too little history to tell" if not clear else
             "they buy more again than a few months ago" if (between and min(between) * 4 < now * 3)
             or sums.total(end, n // 3) * 300 > base * (100 - rules.drop) else
             "without the credits in these days they would not be on the list"
             if (now - credits.total(end, n)) * 100 > base * (100 - rules.drop) else "")  # fmt: skip
    return base - now, against, doubt


def _judge(c: _Customer, end: int, rules: Rules) -> Slipping | str:
    coins = Counter[str]()
    for i in c.invoices:
        coins[i.currency] += abs(i.cents)
    currency = max(sorted(coins), key=lambda k: coins[k])
    by_day: dict[int, int] = defaultdict(int)
    taken: dict[int, int] = defaultdict(int)
    bills, credits = _bills(i for i in c.invoices if i.currency == currency)
    for into, some in ((by_day, bills), (taken, credits)):
        for day, value in some:
            into[day] += value
    orders = sorted(d for d, v in by_day.items() if v > 0)
    if len(orders) < 3:
        return FEW
    last, sums = orders[-1], _Sums(by_day)
    recent = [b - a for a, b in pairwise(orders) if b > last - LOOK_BACK]
    usual, silent, year = median(recent), end - last, sums.total(last, YEAR)
    year += sums.total(end, silent)  # after the last order there are only credits
    limit = max(rules.quiet, max(recent) * 1.1, min(2 * usual, usual + 60))
    check = list(c.check)
    written: Counter[int] = Counter()
    for i in c.invoices:
        written[i.day.toordinal()] += i.cents * (i.currency == currency)
    if (day := max(d for d, v in written.items() if v > 0)) > last:
        check.append(f"a credit seems to take back their order of {date.fromordinal(day)}; if it was for another one, "
                     "they ordered then")  # fmt: skip
    if len(coins) > 1:
        check.append(f"they are billed in more than one currency, and this counts {currency or 'only the main one'}")
    sizes = [(d, v) for d, v in bills if v > 0]
    top = max(v for day, v in sizes if day > last - YEAR)
    if top > BIG * median(v for _, v in sizes) and top * 2 > year:
        check.append(f"one invoice of {money(top, currency)} is most of this: is it right?")
    rhythm = f"they usually order every {round(usual)} day{'s' * (round(usual) != 1)}"
    if silent > limit:
        if silent > rules.oldest:
            return GONE
        if year <= 0:
            return CREDITS
        if len(orders) == 3:
            check.append("they ordered only 3 times, so there is little to go by")
        elif len(recent) < MANY_GAPS and pstdev(recent) > fmean(recent) / 2:
            check.append("they never ordered at regular times, so this may be normal")
        why = f"no order for {silent} days; {rhythm}, and the longest gap before was {max(recent)}"
        kind, cents, about = STOPPED, year, "billed in the 12 months up to their last order, less credits since"
    else:
        found = _less(sums, _Sums(taken), orders[0], end, usual, rules)
        if not isinstance(found, tuple):
            return found or USUAL
        cents, against, doubt = found
        n = _stretch(usual)
        now = sums.total(end, n)
        why = (f"billed {money(now, currency)} in the last {n} days, against {money(now + cents, currency)} {against}; "
               f"{rhythm}")  # fmt: skip
        about = f"less in the last {n} days than {against}"
        if doubt:
            check.append(doubt)
        kind = LESS
    return Slipping(kind, c.name, cents, currency, why, date.fromordinal(last), silent, round(usual), about, year,
                    tuple(check))  # fmt: skip


def _alike(rows: Iterable[tuple[Slipping, _Customer]], everyone: Iterable[_Customer], end: date) -> dict[str, str]:
    """For each customer on the list, another with nearly the same name who began to order about when they slipped, or
    has ordered clearly more since: a new spelling, a new account, or a second record that their orders go to now."""
    filed: dict[str, list[tuple[date, str, str, _Customer]]] = defaultdict(list)
    for c in everyone:
        plain = _plain(c.name)
        first = min(i.day for i in c.invoices)
        for k in _filed(plain):
            filed[k].append((first, plain, c.name, c))
    out = {}
    for r, c in rows:
        since = r.last - timedelta(days=60 if r.kind == STOPPED else 2 * LONGEST)
        mine = _plain(c.name)
        for k in sorted(_sought(mine)):
            twin = next((x for x in filed[k] if x[2] != r.customer and (k[:5] != "half " or dedupe.typo(mine, x[1]))
                         and (x[0] >= since or _took_over(r, x[3], end))), None)  # fmt: skip
            if twin:
                did = f"began to order on {twin[0]}" if twin[0] >= since else "has ordered more since this one slipped"
                out[r.customer] = f"“{twin[2]}” may be the same customer, and {did}"
                break
    return out


def _took_over(r: Slipping, twin: _Customer, end: date) -> bool:
    """Whether this one was billed clearly more since the other slipped than was usual in the two years before."""
    days = r.days if r.kind == STOPPED else LONGEST
    ago = [((end - i.day).days, i.cents) for i in twin.invoices]
    before = min(LOOK_BACK, max(d for d, _ in ago) + 1 - days)
    now = sum(cents for d, cents in ago if d < days)
    usual = sum(cents for d, cents in ago if days <= d < days + before)
    return now > 0 and now * before * 100 >= usual * days * (100 + MORE)


def _plain(name: str) -> str:
    """The name as it is compared: with no legal form, and no "The" ahead of it."""
    return re.sub(r"\Athe (?=.)", "", dedupe.split_name(name)[0])


def _filed(plain: str) -> set[str]:
    """Under what a name is looked up: all the ways it begins, itself, its words in any order, and its halves."""
    words = plain.split(" ")
    return {f"begins {' '.join(words[:n])}" for n in range(1, len(words))} | {f"is {plain}"} | _halves(plain)


def _sought(plain: str) -> set[str]:
    """Where to look for a name that may be this one: it with more words, its first words, or nearly the same."""
    words = plain.split(" ")
    first = {f"is {' '.join(words[:n])}" for n in range(1, len(words) + 1)} | {f"begins {plain}"}
    return {k for k in first if len(k.split(" ", 1)[1]) >= 4} | _halves(plain)  # "ABC" begins too many names


def _halves(plain: str) -> set[str]:
    """Two names a slip of the keys apart have one half in common, though not always of the same length."""
    # shortcut: a name with a slip in each half is not found; compare every pair when that shows up in real files.
    word = plain.replace(" ", "")
    sizes = {max(2, (len(word) - n) // 2) for n in range(3)}
    return {f"half {part}" for n in sizes for part in (word[:n], f"-{word[-n:]}")} | {
        f"words {' '.join(sorted(plain.split(' ')))}"}


def find(book: Book, rules: Rules | None = None) -> Found:
    rules = rules or Rules()
    days = [i.day for i in book.invoices]
    out = Found(min(days), max(days))
    everyone = []
    for c in customers(book):
        words = " ".join(re.sub(r"[\W_]+", " ", c.name.casefold()).split())
        if NOBODY.fullmatch(words) or plausible.test_record(c.name):
            out.left_out[NOT_ONE] += 1
        else:
            everyone.append(c)
    out.customers = len(everyone) + out.left_out[NOT_ONE]
    listed: list[tuple[Slipping, _Customer]] = []
    for c in everyone:
        got = _judge(c, out.end.toordinal(), rules)
        out.judged += got != FEW
        if isinstance(got, str):
            out.left_out[got] += 1
        else:
            listed.append((got, c))
    twins = _alike(listed, everyone, out.end)
    out.rows = [Slipping(**{**vars(r), "check": (*r.check, twins[r.customer])}) if r.customer in twins else r
                for r, _ in listed]  # fmt: skip
    common = Counter(r.currency for r in out.rows)
    # Amounts in two currencies can't be compared, so each has its own run, the most used first.
    main = {c: n for n, (c, _) in enumerate(sorted(common.items(), key=lambda kv: (-kv[1], kv[0])))}
    # A year's billing and a drop over some months are not one ranking either.
    out.rows.sort(key=lambda r: (bool(r.check), KINDS.index(r.kind), main[r.currency], -r.cents, r.customer))
    return out


def missing_stretch(book: Book) -> tuple[date, date] | None:
    """The longest stretch with no invoice for anyone, when the business otherwise bills nearly every day: most likely
    a month that was not exported."""
    days = sorted({i.day for i in book.invoices})
    gaps = [(b - a, a, b) for a, b in pairwise(days)]
    if len(gaps) < 20 or median(g.days for g, _, _ in gaps) > 4:
        return None
    long, a, b = max(gaps)
    return (a, b) if long.days >= 28 else None
