"""The day a time falls on where GTM Stack runs. Times are kept in UTC, and 5 PM in California is already the next day
there, so every date a person reads goes through here."""

from __future__ import annotations

from datetime import date, datetime


def local_day(at: datetime) -> str:
    """The date where GTM Stack runs: a call at 5 PM in California belongs to that day, not to UTC's next one."""
    return at.astimezone().strftime("%Y-%m-%d")


def stamped(at: str) -> str:
    """The local day of a time GTM Stack wrote down itself."""
    return local_day(datetime.fromisoformat(at))


def crm_day(at: str | None) -> date | None:
    """The day a CRM gives. Exactly midnight UTC is a date with no time, so it is not moved to the day before. A year
    like 0001 or 9999 is a placeholder somebody's tool filled in, so it is no date."""
    try:
        when = datetime.fromisoformat(at or "")
    except ValueError:
        return None
    if not 1970 <= when.year <= 2100:
        return None
    return when.date() if when.strftime("%H%M%S") == "000000" else date.fromisoformat(local_day(when))


def shown(at: str) -> str:
    """The day a CRM gives, to print. What can't be used as a date is printed as it came."""
    return str(crm_day(at) or at[:10])
