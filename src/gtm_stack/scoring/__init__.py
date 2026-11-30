"""Scoring shared by outbound and inbound: the fit and timing points a company earns from its firmographics."""

from __future__ import annotations


def fit_timing(headcount: int | None, funding_stage: str | None) -> int:
    """Fit (headcount 50 to 1,000) and timing (Series A or B) points; inbound adds them to its intent points and
    outbound to its signal strength."""
    # shortcut: weights and threshold chosen by hand; fit them to won/lost history once real outcomes exist.
    fit = 25 if headcount is not None and 50 <= headcount <= 1000 else 0
    return fit + (15 if funding_stage in ("series_a", "series_b") else 0)
