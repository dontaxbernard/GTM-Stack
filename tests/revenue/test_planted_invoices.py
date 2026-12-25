"""Known mistakes planted in a made-up invoice file, 5 of each kind, one kind at a time. Caught means the list is the same
as without the mistake, or the customer it touches is marked to check first, or the file is refused. The README quotes
both counts."""

from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path

from gtm_stack import crm
from gtm_stack.revenue import invoices, slipping

END = date(2026, 12, 20)
HEAD = "Customer,Invoice No,Date,Amount,Type,Status"
WORDS = ("Birch", "Cobalt", "Dune", "Kestrel", "Quartz")
N = 5
Row = tuple[str, str, int, str, str, str]  # customer, number, days ago, amount, type, status


def bought(name: str, gap: int, stop: int = 0, amount: str = "100") -> list[Row]:
    return [(name, f"{name[:3]}{d}", d, amount, "Invoice", "Paid") for d in range(1080, stop - 1, -gap)]


# For each word: one who buys as usual, one who stopped 150 days ago, one who buys less since 100 days ago.
STEADY, STOPPED, LESS = ([f"{w} {t}" for w in WORDS] for t in ("Farms", "Motors", "Roofing"))
RIGHT = [r for s, x, y in zip(STEADY, STOPPED, LESS, strict=True)
         for r in [*bought(s, 10), *bought(x, 30, 150),
                   *((n, i, d, "40" if d <= 90 else a, t, k) for n, i, d, a, t, k in bought(y, 10))]]  # fmt: skip


def line(r: Row, when: str = "") -> str:
    name, number, ago, amount, kind, status = r
    return f'"{name}",{number},{when or END - timedelta(days=ago)},"{amount}",{kind},{status}'


def judged(folder: Path, lines: list[str], extra: str = "") -> dict[str, tuple[str, int, bool]] | None:
    (folder / "a.csv").write_text("\n".join([HEAD, *lines]) + "\n", encoding="utf-8")
    paths = [folder / "a.csv"]
    if extra:
        (folder / "b.csv").write_text(f"{HEAD}\n{extra}\n", encoding="utf-8")
        paths.append(folder / "b.csv")
    try:
        found = slipping.find(invoices.read(paths, today=END))
    except crm.ImportFailed:
        return None
    return {r.customer: (r.kind, r.cents, bool(r.check)) for r in found.rows}


def added(*rows: tuple[int, str, str, str], when: str = "") -> Callable[[int], list[str]]:
    """Rows for the nth customer who stopped: days ago, amount, type, status."""
    return lambda n: [line((STOPPED[n], f"x{n}{i}", d, a, t, s), when) for i, (d, a, t, s) in enumerate(rows)]


def renamed(change: Callable[[str], str], since: int = 400) -> Callable[[int], list[str]]:
    """The nth customer who buys as usual gets another name on the newer invoices."""
    return lambda n: [line((change(name) if ago < since else name, number, ago, amount, kind, status))
                      for name, number, ago, amount, kind, status in bought(STEADY[n], 10)]  # fmt: skip


BUILT: dict[str, Callable[[int], list[str]]] = {
    "a payment": added((10, "100", "Payment", "Paid")),
    "an estimate": added((10, "100", "Estimate", "Open")),
    "a vendor's bill": added((10, "100", "Bill", "Paid")),
    "a voided invoice": added((10, "100", "Invoice", "Voided")),
    "a charge that failed": added((10, "100", "Invoice", "Failed")),
    "an invoice credited in full": added((10, "100", "Invoice", "Paid"), (7, "-100", "Invoice", "Paid")),
    "a draft": added((10, "100", "Invoice", "Draft")),
    "an invoice for nothing": added((10, "0.00", "Invoice", "Paid")),
    "a word for a date": added((10, "100", "Invoice", "Paid"), when="soon"),
    "a day that doesn't exist": added((10, "100", "Invoice", "Paid"), when="2026-02-30"),
    "a date years ahead": added((10, "100", "Invoice", "Paid"), when="2062-12-10"),
    "the date a spreadsheet writes for none": added((10, "100", "Invoice", "Paid"), when="1899-12-30"),
    "a word for an amount": added((10, "tbd", "Invoice", "Paid")),
    "a type nobody knows": added((10, "100", "Barter", "Paid")),
    "a row with no customer": lambda n: [line(("", f"x{n}", 10, "100", "Invoice", "Paid"))],
    "a row of totals": lambda n: [f"Total for {STOPPED[n]},,,3200.00,,"],
    "the same invoice twice in the file": lambda n: [line(bought(STOPPED[n], 30, 150)[-1])],
    "a slip of the keys in the last amount": added((149, "90000", "Invoice", "Paid")),
    "capitals": renamed(str.upper),
    "a legal ending": renamed(lambda s: f"{s}, Inc."),
    "spaces": renamed(lambda s: s.replace(" ", "   ") + " "),
    "a job of theirs": renamed(lambda s: f"{s}:Site 2"),
    "a new name one letter off": renamed(lambda s: s[:-2] + s[-1], 100),
    "a longer new name": renamed(lambda s: f"{s} of Reno", 100),
    "sales to nobody in particular": lambda n: [
        line(r) for r in bought(("Cash Sale", "Walk-in Customer", "Misc", "Counter Sales", "Guest")[n], 10, 200)],
    "a test customer": lambda n: [line(r) for r in bought(f"Test Customer {n}", 10, 200)],
}  # fmt: skip
# Written after the rules were finished, and scored once: 15 of 50. Then names with their words in another order were
# added to the rules. A payment typed as an invoice, or a whole new name, can't be told from the file.
FRESH: dict[str, Callable[[int], list[str]]] = {
    "a letter O for a zero": added((10, "1O0", "Invoice", "Paid")),
    "a payment typed as an invoice": added((10, "100", "Invoice", "Paid")),
    "the same invoice under a new number": added((150, "100", "Invoice", "Paid")),
    "an amount with no decimal point": added((149, "10000", "Invoice", "Paid")),
    "a whole new name": renamed(lambda s: f"Zephyr{s[:2]} Holdings", 100),
    "initials for a name": renamed(lambda s: "".join(w[0] for w in s.split()) + " Co", 100),
    "words in another order": renamed(lambda s: " ".join(reversed(s.split())), 100),
    "a year typed ten years back": added((10, "100", "Invoice", "Paid"), when="2016-12-10"),
    "a status of written off": added((10, "100", "Invoice", "Written off")),
    "our own company as a customer": lambda n: [line(r) for r in bought(f"Acme Internal {WORDS[n]}", 10, 200)],
}  # fmt: skip


def score(folder: Path, kinds: dict[str, Callable[[int], list[str]]]) -> dict[str, int]:
    right = [line(r) for r in RIGHT]
    want = judged(folder, right)
    assert want is not None and set(want) == {*STOPPED, *LESS} and not any(c for *_, c in want.values())
    out = {}
    for kind, plant in kinds.items():
        out[kind] = 0
        for n in range(N):
            rows = plant(n)
            kept = [x for x in right if not (len(rows) > 50 and x.startswith(f'"{STEADY[n]}"'))]
            got = judged(folder, kept + rows)
            same = got is None or all(got.get(k) == v or (k in got and got[k][2]) for k, v in want.items())
            out[kind] += same and (got is None or all(k in want or c for k, (*_, c) in got.items()))
    return out


def test_every_mistake_the_rules_were_built_for_is_caught(tmp_path: Path) -> None:
    got = score(tmp_path, BUILT)
    assert {k: n for k, n in got.items() if n < N} == {}
    assert sum(got.values()) == 130


def test_the_fresh_mistakes_score_what_the_readme_says(tmp_path: Path) -> None:
    got = score(tmp_path, FRESH)
    assert sum(got.values()) == 20, got
