"""The page's results screen: what the cleanups did and what they found, since GTM Stack began and month by month.

    /results         the numbers (`cli/totals.py` has what counts for each)
    /results/look    find the deals nobody is working, in the last copy of the CRM (`missed_revenue`)
    /results/list    the call list that made

A number nobody measured says so, and is never 0. Money is the CRM's own deal amounts. It prints on its own, without the
buttons.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime

from gtm_stack import revenue
from gtm_stack.cli import page_view as view
from gtm_stack.cli.page_work import NAMES
from gtm_stack.cli.totals import Totals
from gtm_stack.crm_writeback import cleanup
from gtm_stack.outbound.monthly import Deal, money, to_check

DID = (("merged", "Duplicates merged"), ("blank", "Blanks filled in"), ("corrected", "Values corrected"))
FOUND = ((revenue.LOST, "Lost deals worth another try"), (revenue.QUIET, "Open deals gone quiet"),
         (revenue.NEW_LEAD, "Leads nobody followed up with"))  # fmt: skip


def day(at: datetime) -> str:
    at = at.astimezone()
    return f"{at:%B} {at.day}, {at.year}"


def _tile(label: str, said: str, more: str = "", kind: str = "") -> str:
    return (f'<div class="tile{" " * bool(kind)}{kind}">{label}<b>{said}</b><span>{view.text(more) if more else ""}'
            "</span></div>")  # fmt: skip


def _s(n: int, what: str) -> str:
    return f"{n:,} {what}{'s' * (n != 1)}"


def _found(t: Totals, kind: str) -> tuple[int, list[Deal]]:
    if t.crm == "csv" and t.newest:
        # Only its sums: a list from files keeps no deal to follow.
        sums = [Deal("", "", amount, "", currency) for currency, amount in t.newest.value[kind].items()]
        return t.newest.ready[kind], sums or [Deal("", "", None, "")]
    deals = [d for _, d in t.found.get(kind, ())]
    return len(deals), deals


def _sum(deals: Sequence[Deal]) -> str:
    """What is known of their worth, for where there is no room to name how many have no amount."""
    known = [d for d in deals if d.amount]
    return money(known) if known else ""


def _headline(t: Totals) -> str:
    merged = sum(f.what == "merged" for f in t.fixes.all)
    lost, deals = _found(t, revenue.LOST)
    said = [f"{_s(merged, 'duplicate')} merged."] * bool(merged)
    worth = f": {_sum(deals)}" if _sum(deals) else ""
    said += [f"{_s(lost, 'lost deal')} worth another try{worth}."] * bool(lost)
    return f'<p class="sum">{view.text(" ".join(said))}</p>' if said else ""


def _cleaned(t: Totals) -> str:
    where = "the clean copies of your files" if t.crm == "csv" else NAMES[t.crm]
    out = f"<h3>What was cleaned in {where}</h3>"
    if t.fixes.none:
        return f'{out}<div class="tiles">{_tile("Duplicates merged", "No cleanup yet", kind="none")}</div>'
    did = Counter(f.what for f in t.fixes.all)
    kinds = Counter(f.object for f in t.fixes.all if f.what == "merged")
    of = ", ".join(f"{n:,} {cleanup.RECORD[k] if n == 1 else cleanup.PLURAL[k]}" for k in cleanup.PLURAL
                   if (n := kinds[k]))  # fmt: skip
    tiles = "".join(_tile(label, _did(t, did, what), of if what == "merged" else "") for what, label in DID)
    unsure = to_check(did["unsure"])
    notes = [f"{unsure}, so not counted here."] * bool(unsure) + [f"Not measured: {t.fixes.why}."] * bool(t.fixes.why)
    return f'{out}<div class="tiles">{tiles}</div>{"".join(view.message(n, bad=False) for n in notes)}'


def _did(t: Totals, did: Mapping[str, int], what: str) -> str:
    """How many, or that nobody can tell: without the write-back settings a fix looks like a routine change."""
    if t.fixes.none:
        return "No cleanup"
    return "Not measured" if t.fixes.why and what != "merged" else f"{did[what]:,}"


def _worth(t: Totals) -> str:
    out = "<h3>What it found</h3>"
    if not t.looked:
        return f'{out}<div class="tiles">{_tile("Deals nobody is working", "Not looked for yet", kind="none")}</div>'
    tiles = ""
    for kind, label in FOUND:
        n, deals = _found(t, kind)
        sums = money(deals) if n and kind != revenue.NEW_LEAD else ""
        tiles += _tile(label, f"{n:,}", sums, "found")
    if t.won is not None and t.read is not None:
        more = f"{money(t.won)}. " if t.won else ""
        tiles += _tile("Of those deals, won since", f"{len(t.won):,}",
                       f"{more}{NAMES[t.crm]} as read on {day(t.read)}", "won")  # fmt: skip
    return f'{out}<div class="tiles">{tiles}</div>'


def _list(t: Totals) -> str:
    """The call list as it is now, with what to know before calling."""
    if t.newest is None:
        return ""
    n = sum(t.newest.ready.values())
    first = f" {t.newest.check_first:,} more to check first." if t.newest.check_first else ""
    out = (f'<p>The newest list, from {day(t.newest.made)}, has {n:,} to call.{first} '
           f'<a href="/results/list?crm={t.crm}">Download the call list</a></p>')  # fmt: skip
    if not t.newest.no_calls_read:
        out += view.message("No “do not call” field was read for everyone, so check each record before you call.",
                            bad=True)  # fmt: skip
    return out


def _months(t: Totals) -> str:
    if not t.months:
        return ""
    follow = t.crm != "csv"
    head = ["Month", *(label for _, label in DID), *(label for _, label in FOUND if follow)]
    rows = ""
    for m in t.months:
        did = Counter(f.what for f in t.fixes.all if m.has(f.day))
        cells = [f"{m.first:%B %Y}", *(_did(t, did, what) for what, _ in DID)]
        for kind, _ in FOUND:
            deals = [d for at, d in t.found.get(kind, ()) if m.has(at)]
            sums = f" ({_sum(deals)})" if _sum(deals) else ""
            cells += [f"{len(deals):,}{sums}" if t.looked else "Not looked"] * follow
        rows += "<tr>" + "".join(f"<td>{view.text(c)}</td>" for c in cells) + "</tr>"
    heads = "".join(f"<th>{h}</th>" for h in head)
    return f'<h3 class="months">Month by month</h3><div class="wide"><table><tr>{heads}</tr>{rows}</table></div>'


HOW = ("Each deal is counted once, in the month it was first found, at the amount typed into your CRM then. A deal "
       "that went quiet and was later lost is under both, so don't add the two. This can't prove a deal was won "
       "because of the list.")  # fmt: skip
FILES = "Deals in files can't be followed from one month to the next, so what was found is the newest list only."
MAY = "The amounts are money that may be won, not money won. A call nobody wrote down looks like silence."


def screen(every: Sequence[Totals], here: Collection[str]) -> str:
    """`here`: the CRMs with a copy on this computer, where deals can be looked for."""
    if not every:
        return '<div class="step"><h2>Results</h2><p>Nothing yet. Bring in your customers first.</p></div>'
    return "".join(_one(t, look=t.crm in here) for t in every)


def _one(t: Totals, *, look: bool) -> str:
    name = NAMES[t.crm]
    button = view.button("/results/look", "Look again" if t.looked else "Look for deals nobody is working", crm=t.crm)
    how = FILES if t.crm == "csv" else HOW
    return (f'<div class="step"><h2>Results: {name}</h2>{_headline(t)}{_cleaned(t)}{_worth(t)}{_list(t)}'
            f'{button if look else ""}{_months(t)}<p class="soft">{MAY} {how}</p></div>')  # fmt: skip
