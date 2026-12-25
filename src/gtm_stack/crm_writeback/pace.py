"""How a long cleanup waits. A CRM takes only so many calls a day, and the business's other tools need some of them; it
also goes away now and then. A cleanup of thousands of records waits for both and carries on by itself. It only ever
waits between steps, with nothing half sent, and only reads are asked for again."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypeVar

from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Request, Response, Transport

T = TypeVar("T")
KEEP = 0.1  # of the CRM's calls for a day, the share left to the business's other tools
LOOK_AGAIN = 15 * 60.0
WAITS = (60.0, 5 * 60.0)  # after the first two refusals; then every `LOOK_AGAIN`
GIVE_UP = 26 * 3600.0  # both CRMs count a day's calls, so by then there is room again, or something else is wrong
# https://developer.salesforce.com/docs/platform/api-rest/guide/headers-api-usage.html
USED = re.compile(r"(?<![\w-])api-usage=(\d{1,12})/(\d{1,12})")
# https://developers.hubspot.com/docs/developer-tooling/platform/usage-guidelines
DAILY, REMAINING = "x-hubspot-ratelimit-daily", "x-hubspot-ratelimit-daily-remaining"
NO_CALLS = "REQUEST_LIMIT_EXCEEDED"  # Salesforce says so with a 403


class Meter:
    """A transport that notes what share of the day's calls the CRM says is left. One that says nothing has plenty."""

    def __init__(self, inner: Transport) -> None:
        self.inner, self.left = inner, 1.0

    def send(self, request: Request, timeout: float) -> Response:
        resp = self.inner.send(request, timeout)
        told = {k.lower(): v for k, v in resp.headers.items()}
        left, of = told.get(REMAINING, ""), told.get(DAILY, "")
        if m := USED.search(told.get("sforce-limit-info", "")):
            left, of = str(max(0, int(m[2]) - int(m[1]))), m[2]
        if left.isdecimal() and of.isdecimal() and int(of):
            self.left = int(left) / int(of)
        return resp


def full(err: CallFailed) -> bool:
    """Whether the CRM turned a call away before looking at it, because it takes no more for now."""
    return err.status == 429 or (err.status == 403 and wb.error_code(err) == NO_CALLS)


def passing(err: CallFailed) -> bool:
    """Whether the CRM may well answer later: it is full, or it gave no answer."""
    return full(err) or err.status in (0, 408) or err.status >= 500


@dataclass
class Pace:
    """`look` is a cheap read that shows how many calls are left. `tell` hears why it waits, and "" once it
    goes on. Without a `meter` it never
    waits: for a person who wants the answer now, even if that is that there is none."""

    meter: Meter | None = None
    look: Callable[[], object] = lambda: None
    sleep: Callable[[float], None] = time.sleep
    tell: Callable[[str], None] = field(default=lambda said: None)

    def ready(self) -> None:
        """Return once the CRM has calls to spare."""
        waited = 0.0
        while self.meter and self.meter.left < KEEP and waited < GIVE_UP:
            if waited % 3600 == 0:
                self.tell(f"The CRM has {self.meter.left:.0%} of its calls for a day left, and your other tools need "
                          "those. Waiting, and carrying on by itself when there is room. Leave this open")
            self.sleep(LOOK_AGAIN)
            waited += LOOK_AGAIN
            self.meter.left = 1.0  # should the answer not say, the CRM itself will
            self.read(self.look)
        if waited:
            self.tell("")

    def read(self, ask: Callable[[], T]) -> T:
        """What `ask` reads, asked again while the CRM is away. Never give it a write."""
        waited, tries = 0.0, 0
        while True:
            try:
                return ask()
            except CallFailed as err:
                if not self.meter or not passing(err) or waited >= GIVE_UP:
                    raise
                waited += self.wait(err, tries)
                tries += 1

    def wait(self, err: CallFailed, tries: int) -> float:
        """Wait after a call that got no answer or was turned away, longer each time. Returns how long."""
        seconds = WAITS[tries] if tries < len(WAITS) else LOOK_AGAIN
        self.tell(f"The CRM {'takes no more calls for now' if full(err) else 'does not answer'} "
                  f"({wb.error_code(err)}). Trying again in {seconds / 60:.0f} minute(s)")
        self.sleep(seconds)
        self.tell("")
        return seconds
