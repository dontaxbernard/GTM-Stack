"""A slice of the results page's stress test on every pull request. The long run is in docs/results.md."""

import pytest

from gtm_stack.outbound import monthly
from tests.outbound import stress_monthly as stress


@pytest.mark.parametrize("start", range(0, 6000, 1000))  # each thousand runs in another time zone
def test_every_page_matches_the_second_reading(start: int) -> None:
    runs, months, reached, failed = stress.part((start, start + 150))
    assert (runs, len(months), failed) == (150, 150, [])
    assert all(reached[f"{k} counted"] for k in ("new", "won", "fixed", "meetings"))


def test_the_stress_run_notices_wrong_credit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monthly, "_already", lambda *_: False)
    _, _, _, failed = stress.part((0, 300))
    assert failed and "should be" in failed[0][1][0]
