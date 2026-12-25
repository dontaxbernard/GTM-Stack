"""How a long cleanup waits: for a CRM that is nearly out of calls for the day, and for one that is away."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from gtm_stack.core.client import CallFailed, Request, Response
from gtm_stack.crm_writeback import pace
from gtm_stack.crm_writeback.pace import Meter, Pace


def meter(**headers: str) -> Meter:
    """A CRM that has just answered one call with these headers."""

    class Crm:
        def send(self, request: Request, timeout: float) -> Response:
            return Response(200, {k.replace("_", "-"): v for k, v in headers.items()}, b"{}")

    m = Meter(Crm())
    assert m.send(Request("GET", "https://x.test/", {}, None), 1.0).status == 200
    return m


@pytest.mark.parametrize(("headers", "left"), [
    ({"Sforce_Limit_Info": "api-usage=90/100"}, 0.1),
    ({"Sforce_Limit_Info": "per-app-api-usage=17/250(appName=x); api-usage=25/100; api-bursts=1/750"}, 0.75),
    ({"Sforce_Limit_Info": "api-usage=120/100"}, 0.0),  # some orgs may go over for a while
    ({"X_HubSpot_RateLimit_Daily": "1000", "X_HubSpot_RateLimit_Daily_Remaining": "50"}, 0.05),
    ({}, 1.0), ({"Sforce_Limit_Info": "per-app-api-usage=99/100"}, 1.0), ({"Sforce_Limit_Info": "api-usage=1/0"}, 1.0),
    ({"X_HubSpot_RateLimit_Daily_Remaining": "0"}, 1.0),  # out of how many it doesn't say
    ({"X_HubSpot_RateLimit_Daily": "1000", "X_HubSpot_RateLimit_Daily_Remaining": "-1"}, 1.0),
    ({"X_HubSpot_RateLimit_Daily": "1000", "X_HubSpot_RateLimit_Daily_Remaining": "²"}, 1.0),
])  # fmt: skip
def test_what_is_left_of_the_day_is_read_from_the_answer(headers: dict[str, str], left: float) -> None:
    assert meter(**headers).left == pytest.approx(left)


def slow(m: Meter | None, look: Callable[[], object] = lambda: None) -> tuple[Pace, list[float], list[str]]:
    slept, said = list[float](), list[str]()
    return Pace(m, look, slept.append, said.append), slept, said


def test_it_waits_while_your_other_tools_need_what_is_left() -> None:
    m = meter(Sforce_Limit_Info="api-usage=95/100")
    looks = [0.05, 0.05, 0.5]
    p, slept, said = slow(m, lambda: setattr(m, "left", looks.pop(0)))
    p.ready()
    assert slept == [pace.LOOK_AGAIN] * 3 and looks == []
    assert said[0].startswith("The CRM has 5% of its calls for a day left") and said[1:] == [""]
    p.ready()
    assert len(slept) == 3  # there is room now


def test_it_goes_on_when_the_crm_no_longer_says_or_never_has_room() -> None:
    p, slept, _ = slow(meter(Sforce_Limit_Info="api-usage=95/100"))
    p.ready()
    assert slept == [pace.LOOK_AGAIN]  # a look that says nothing: the CRM turns a call away by itself when it is full
    m = meter(Sforce_Limit_Info="api-usage=95/100")
    p, slept, said = slow(m, lambda: setattr(m, "left", 0.05))
    p.ready()
    assert sum(slept) == pace.GIVE_UP and len([x for x in said if x]) == 26  # told once an hour, and then it tries


def failed(status: int, body: bytes = b"") -> CallFailed:
    return CallFailed("crm", "read", status, "no", body)


def failing(*errors: CallFailed) -> Callable[[], str]:
    left = list(errors)

    def ask() -> str:
        if left:
            raise left.pop(0)
        return "read"

    return ask


AWAY = failed(503)
FULL = failed(403, b'[{"errorCode": "REQUEST_LIMIT_EXCEEDED"}]')


def test_a_read_is_asked_again_until_the_crm_answers() -> None:
    p, slept, said = slow(meter())
    assert p.read(failing(AWAY, FULL, failed(429), failed(0))) == "read"
    assert slept == [60, 300, pace.LOOK_AGAIN, pace.LOOK_AGAIN]
    assert "does not answer" in said[0] and "takes no more calls for now" in said[2] and said[-1] == ""


@pytest.mark.parametrize("err", [failed(401), failed(403, b"{}"), failed(400)])
def test_a_plain_no_is_not_asked_again(err: CallFailed) -> None:
    p, slept, _ = slow(meter())
    with pytest.raises(CallFailed) as got:
        p.read(failing(err))
    assert got.value is err and slept == []


def test_it_gives_up_after_a_day_and_never_waits_for_someone_who_wants_the_answer_now() -> None:
    p, slept, _ = slow(meter())
    with pytest.raises(CallFailed):
        p.read(failing(*[AWAY] * 1000))
    assert pace.GIVE_UP <= sum(slept) < pace.GIVE_UP + pace.LOOK_AGAIN
    p, slept, _ = slow(None)
    p.ready()
    with pytest.raises(CallFailed):
        p.read(failing(AWAY))
    assert slept == []
