"""Checks on a list of leads before any of it is emailed: stale contacts, and too many people at one company.

    stale       a contact's address last verified more than 90 days ago is a warning; more than 180 days ago, or
                never, refuses the whole list, unless a person overrides it (allow_stale). Old addresses bounce, and
                bounces hurt the sending domain. Ages are whole days, so day 90 and day 180 are still inside.
    crowded     one company's share of the list: over 10% is a warning; over 20% and the lowest-scored leads at
                that company are dropped until it is back at 20%. Shares are taken over at least 20 leads, so a
                short list can still hold 2 people at a company without a warning, and 4 without a drop. Webmail
                addresses belong to no company and are not counted.

Warnings and refusals name contacts and accounts by id, never by address.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from gtm_stack.quality.dedupe import base_domain

WARN_DAYS, REFUSE_DAYS = 90, 180
WARN_PCT, LIMIT_PCT, FLOOR = 10, 20, 20
SHOWN = 10  # ids named in a refusal; the count is always whole


class StaleList(ValueError):
    """The list has a contact verified too long ago, or never. Names contact ids only."""


@dataclass(frozen=True)
class Staleness:
    warned: tuple[str, ...]  # verified more than warn_days ago
    stale: tuple[str, ...]  # more than refuse_days ago, or never: let through only with allow_stale


def age_days(value: Any, now: datetime) -> int | None:
    """Whole days since an ISO 8601 time with a time zone; None when there is none or it can't be read."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return None if at.tzinfo is None else (now - at).days


def check_staleness(contacts: Sequence[Mapping[str, Any]], *, now: datetime, warn_days: int = WARN_DAYS,
                    refuse_days: int = REFUSE_DAYS, allow_stale: bool = False) -> Staleness:  # fmt: skip
    """Raise StaleList when any contact is past `refuse_days` (or has no readable `last_verified_at`) and
    `allow_stale` is off; otherwise the contacts past `warn_days`, and those let through by the override."""
    warned, stale = [], []
    for c in contacts:
        age = age_days(c.get("last_verified_at"), now)
        if age is None or age > refuse_days:
            stale.append(str(c["contact_id"]))
        elif age > warn_days:
            warned.append(str(c["contact_id"]))
    if stale and not allow_stale:
        more = f" and {len(stale) - SHOWN} more" if len(stale) > SHOWN else ""
        raise StaleList(f"{len(stale)} contact(s) not verified in {refuse_days} days ({', '.join(stale[:SHOWN])}"
                        f"{more}): verify them, or override with allow_stale")  # fmt: skip
    return Staleness(tuple(warned), tuple(stale))


@dataclass(frozen=True)
class Crowding:
    base: int  # the list size the shares are taken over: at least FLOOR
    cap: int  # the most leads one company may hold
    warned: tuple[str, ...]  # companies (registrable domains) over warn_pct
    over: tuple[str, ...]  # companies over limit_pct


def check_domain_concentration(domains: Sequence[str | None], *, warn_pct: int = WARN_PCT,
                               limit_pct: int = LIMIT_PCT, floor: int = FLOOR) -> Crowding:  # fmt: skip
    """Each company's share of a list of recipient domains (one per lead)."""
    base = max(len(domains), floor)
    counts = Counter(b for d in domains if d and (b := base_domain(d.strip().lower())) is not None)
    warned = tuple(sorted(k for k, n in counts.items() if n * 100 > warn_pct * base))
    over = tuple(sorted(k for k, n in counts.items() if n * 100 > limit_pct * base))
    return Crowding(base, limit_pct * base // 100, warned, over)
