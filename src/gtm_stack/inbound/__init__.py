"""Inbound: route each inbound form or email to the right rep, with a context packet ready before the first call.

Each submission passes the stages below in order, and one that stops is counted under that stage's name, so the
counts add up. Enrichment (a Clay-shaped mock), the calendar and the CRM (mocks) are called through the
`core.client.Client`: guard, retry, idempotency key and monitor. Reads are allowed; the CRM assignment and
the calendar hold are writes that need a person's yes. Every outside call has a worst-case time and is cut to fit
the time left in the latency budget, or skipped for a fallback, instead of making the rep wait.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

from email_validator import EmailNotValidError, validate_email

from gtm_stack import copilot, enrichment, scoring
from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response, TransientError
from gtm_stack.data import sample_data, warehouse
from gtm_stack.quality import checks as dq
from gtm_stack.quality import dedupe, plausible

ENRICH_BASE, CALENDAR_BASE, CRM_BASE = "https://enrich.test", "https://calendar.test", "https://crm.test"
POLICY = guard.Policy(
    reads={"enrichment": frozenset({"company_lookup"}), "calendar": frozenset({"free_slots"})},
    writes={"calendar": frozenset({"hold_slot"}), "crm": frozenset({"assign_lead"})},
    targets={"enrichment.company_lookup": f"{ENRICH_BASE}/v1/companies",
             "calendar.free_slots": f"{CALENDAR_BASE}/v1/calendars",
             "calendar.hold_slot": f"{CALENDAR_BASE}/v1/calendars", "crm.assign_lead": f"{CRM_BASE}/v1/leads"},
)  # fmt: skip
SUBMISSION_SCHEMA: dq.Schema = {"submission_id": str, "channel": str, "received_at": str, "email": str,
                                "message": str, "website": str}  # fmt: skip
CHANNELS = ("form", "email")
SUBMISSION_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")  # an id, never free text (it is stored and sent to the CRM)
SDRS = ("sdr-01", "sdr-02", "sdr-03", "sdr-04")
# Whole words or phrases (a trailing `*` matches any ending). The order of the checks, first match wins:
#   1. general, when the message sells to the business instead of buying from it: work on its website's ranking or
#      links (PITCH), or the sender's own services and prices (SELLING) with nothing asked for (REQUEST);
#   2. general, when the message is plainly something else (OTHER: a partner, vendor, applicant, journalist or
#      opt-out) and names no product ask (ASK: demo, trial, pricing, quote);
#   3. a sales ask (TOPICS demo, then pricing);
#   4. a customer problem (TOPICS support);
#   5. an order in few words (ORDER: "Can we buy 50 seats?") as pricing;
#   6. softer buying words (LEANING: "learn more", "can we talk", "call me") as demo;
#   7. general.
# Sales intent is checked before support: a message with both goes to a rep, because a sales request sent to
# support is lost and a misrouted ticket is not.
# shortcut: English phrases only; measured on held-out messages it was never tuned on (tests/inbound). Replace with
# the business's own model once one passes the held-out sets.
TOPICS = {
    "demo": ("demo", "demos", "trial", "walkthrough", "walk through", "walk * through", "show us", "show me",
             "see it", "see how", "seeing how", "see if", "see whether", "in action", "evaluate", "evaluating",
             "book time", "book a call", "talk to sales", "speak to sales", "speak with sales", "talk to someone",
             "switch from", "switching from", "proof of concept", "poc", "security review", "before we buy",
             "before we decide", "tour", "pilot", "sandbox", "test account", "free version", "try it",
             "try it out", "test drive", "account executive", "sales rep", "how do i get it", "how do i get this",
             "how do we get this", "set up a call", "set up a meeting",
             "schedule a call", "schedule a meeting", "schedule a session", "meeting with your team",
             "comparing", "compare", "replace our", "replacing our", "migrating off", "migrate off", "move off",
             "who should i talk to", "who can i speak", "who can i talk", "roll this out", "rolling this out",
             "roll it out", "rolling it out", "a good fit", "product fits", "fit for us",
             "onboarding look like", "understand capabilities", "understand the capabilities", "in the market for",
             "can someone call me", "video of the product", "recording of the product", "proof of value",
             # Spanish, German, French
             "demostración", "prueba gratuita", "vorführung", "testversion", "testen", "démonstration", "essai"),
    "pricing": ("pricing", "price", "prices", "quote", "cost", "costs", "budget", "discount", "discounts",
                "proposal", "order form", "procurement", "per seat", "per user", "how much", "your plans",
                "which plan", "what plan", "tier", "tiers", "rate card", "rates", "annual contract",
                "month to month", "monthly fee", "fee", "fees", "minimum commitment", "purchase order",
                "to buy", "how is it billed", "billed annually", "billed monthly", "what would it run",
                "can you beat", "match their price", "licensing", "license cost", "w-9", "msa",
                "pay quarterly", "pay annually", "upfront", "setup charge", "annual option",
                "enterprise package", "promo", "promotion",
                "cuánto cuesta", "precio", "precios", "cotización", "was kostet", "preis", "preise", "angebot",
                "tarif", "tarifs", "devis", "combien", "prix"),
    "support": ("log in", "login", "sign in", "password", "bug", "error", "errors", "support ticket", "broken",
                "not working", "stopped working", "keeps failing", "failing", "crash", "crashes", "cancel",
                "refund", "charged twice", "how do i", "reset", "won't load", "not loading", "nothing is loading",
                "isn't syncing", "not syncing", "isn't arriving", "never arrives", "not arriving", "not being sent",
                "outage", "locked out", "timeout", "timed out", "authenticat*", "where do i find", "how can i",
                "help me set up", "remove a user", "add a user", "credit card on file", "update the credit card",
                "update our credit card", "update my credit card", "payment method", "downgrade", "two-factor",
                "2fa", "verification code", "existing account", "our account", "my account", "stopped",
                "duplicate records", "after the update", "after the last", "after i updated", "disappeared",
                "wrong numbers", "an issue with", "a problem with", "is missing", "are missing",
                "assigned to the wrong",
                "no puedo", "no funciona", "iniciar sesión", "funktioniert nicht", "fehler", "anmelden", "passwort",
                "ne fonctionne pas", "mot de passe", "connexion", "problème"),
}
LEANING = ("learn more", "more info", "more information", "interested in", "reach out", "contact me",
           "get in touch", "speak with", "speak to", "talk to", "talk with", "can we talk", "exploring",
           "explore options", "looking at tools", "looking for a solution", "looking for a tool",
           "looking for a platform", "currently using", "are you free", "free monday", "free tuesday",
           "free wednesday", "free thursday", "free friday", "could help our", "call me", "call us", "get started",
           "sign us up", "sign me up", "sign up our", "sign up my", "move forward", "moving forward",
           "who do i contact", "who do we contact", "who should i contact", "who should we contact")
OTHER = ("partner*", "resell*", "referral", "sponsor*", "journalist", "interview", "article", "podcast",
         "investor", "investors", "unsubscribe", "remove me", "mailing list", "opt out", "applied for",
         "job opening", "careers", "you hiring", "you're hiring", "hiring for", "hiring manager", "resume",
         "internship", "student", "your logo", "press")
ASK = ("demo", "demos", "trial", "pricing", "price", "prices", "quote", "how much")
# Both kinds of message below can name a price or a demo, so the words around it decide. A pitch is only held back as
# low interest, like any general message, and still reaches the rep of a company that has one.
PITCH = (*(f"{r} your {it}" for r in ("rank", "ranks", "ranking")
           for it in ("site", "website", "web", "page", "pages", "business", "company", "store", "brand", "keywords")),
         "your ranking", "your rankings", "your seo", "backlink*",
         "link building", "guest post*", "sponsored post*", "dofollow", "first page of google", "top of google",
         "your traffic", "your site traffic", "your website traffic", "web traffic", "redesign your", "followers",
         "your domain authority", "your search results", "crypto", "forex", "casino", "business loan", "business loans",
         "working capital", "merchant cash", "shall i send", "line of credit", "pre-approved", "preapproved",
         "gift card", "inheritance", "lottery", "you have won", "you've won", "renewal fee", "domain expires", "my cv",
         "cv attached", "resume attached", "my resume", "role still open", "position still open", "my next job",
         "my next role")
# The sender's own offer: what they do or charge, a price in money, or a question a seller opens with.
SELLING = re.compile(
    r"\b(?:our (?:own )?(?:\w+ )?(?:services?|agency|rates?|catalog(?:ue)?|portfolio|freelancers?|developers?"
    r"|engineers?|designers?|writers?|agents|experts|packages?)"
    r"|(?:our|my|best|lowest|low|special|great|good|cheap|competitive|affordable|unbeatable) (?:\w+ )?"
    r"(?:pric\w+|quotes?|fees?|costs?|offers?|deals?|discounts?)"
    r"|(?:we|i)(?: \w+)? (?:help|offer|provide|sell|build|design|develop|supply|speciali[sz]e|write|do)"
    r"|we(?: \w+)? (?:manufacture|produce|make|create|deliver|run|manage|handle|ship|print|install|clean|recruit|place"
    r"|connect|rent|lease|fund|translate|repair|cut|reduce|lower|save|guarantee|buy and)"
    r"|(?:we|i) (?:have|own) an? (?:\w+ ){0,3}(?:list|database) of|i represent|our (?:team|people|staff) (?:can|will)"
    r"|how (?:we|ours)(?: \w+)? (?:reduce|cut|save|help|boost|grow|compares?|increase|double)|costing you"
    r"|came across your|our (?!current|old|existing|own)\w+ (?:\w+ )?(?:network|platform|training|programs?"
    r"|solutions?|panel)|ours (?:costs?|is|are|does)"
    r"|(?:free|no cost|no-cost|complimentary) (?:audit|report|review|consultation|assessment|sample)|audit of your"
    r"|(?:shall|may|should) i send|(?:reply|ask) (?:for|about) (?:a|an|the|our)? ?(?:quote|price|pricing|plans?"
    r"|rates?|details)"
    r"|how many do you need|your (?:\w+ )?budget|what do you (?:pay|spend)|(?:will|'ll) beat|we insure|wholesale"
    r"|factory (?:cost|price|direct)|my (?:last|previous) (?:note|email|message)|any interest|has your team"
    r"|have you (?:considered|looked|thought|ever)|without lifting|(?:walk|take) you through"
    r"|\d+ (?:new )?leads (?:every|a|per)"
    r"|(?:boost|grow|increase|double|triple|cut|lower|reduce|improve|fix) your|are you the right person|with our proven"
    r"|(?:handles|looks after|manages|in charge of|responsible for) your"
    r"|(?:we|i) (?:can|could|will|would love to|would like to|'d love to|'d like to) (?:also )?(?:help|offer|provide"
    r"|put|pitch|discuss your|send|show|give|save|increase|boost|grow|improve|double|cut|reduce|get|bring|build|write"
    r"|fix|set up|introduce)"
    r"|(?:we are|we're|i am|i'm) an? (?:\w+ ){0,3}(?:agency|studio|firm|supplier|manufacturer|freelancer|consultant"
    r"|provider|developer|designer|writer|vendor|company)"
    r"|(?:shall|can|may|could|should) (?:i|we) (?:send|show|share|give|offer|introduce|quote) (?:you|over)"
    r"|(?:demo|trial|sample) of (?:our|my)|are you (?:happy|satisfied) with"
    r"|(?:companies|businesses|teams|firms|shops) like yours"
    r"|(?:do|would) you (?:need|want|like) (?:more|better|new|help|a free|cheaper|some)"
    r"|(?:noticed|saw|found|looked at|visited|checked)(?: \w+){0,2} your (?:web)?(?:site|page|blog|store"
    r"|listing|profile)"
    r"|offshore|outsourc\w+|white label|verified (?:leads|emails|contacts)|per (?:hour|lead|appointment)|bulk"
    r"|limited time|today only|this week only|no obligation|act now|\d+% off)\b"
    r"|[$€£]\s?\d[\d,.]*k?(?: ?(?:/|per|an|a) ?\w+)|(?:from|at|for|to|only) [$€£]\s?\d")
# The sender wants the business's product: their own ask or need, or a word only a buyer of it uses.
REQUEST = re.compile(
    r"\b(?:(?:can|could|may|how do|how can) (?:we|i)(?: \w+)? (?:get|see|have|try|buy|book|start|order|purchase"
    r"|schedule)"
    r"|(?:can|could|would) (?:you|someone|somebody)(?: \w+)? (?:quote|show|tell|send|walk|call|share|give|explain"
    r"|help)"
    r"|(?:we|i|we'd|i'd|team|and|our \w+)(?: would| also| still| really)?"
    r" (?:want|wants|need|needs|like)(?: to (?!discuss|talk|show|offer|introduce|improve)\w+)?"
    r" (?:an?|your|the|this|pricing|\d+)"
    r"|(?:we|i|and) (?:want|need)(?: some)? help"
    r"|(?:we|i|and) want to (?:test|try|track|improve|clean|send|keep|stop|automate|see|find|get)(?! (?:\w+ )?your)"
    r"|how much (?:is|does|do|for|are)|what (?:is|are|does|do"
    r"|would) (?:your |the |a )?(?:pric\w+|costs?|plans?)"
    r"|looking (?:to (?:buy|purchase|try|switch|replace)|for (?:pricing|a (?:demo|quote|trial|tool|platform)))"
    r"|your (?:pricing|plans?|product|tool|platform|software|demo|(?:free )?trial)"
    r"|\d+ (?:more )?(?:seats?|users?|licen[sc]es?|reps?)|(?:seats?|licen[sc]es) for)\b")
# Words a possible customer uses about their own sales team, or asks about having the product.
INTEREST = re.compile(
    r"\b(?:next steps?|(?:move|go) (?:ahead|forward)|become a customer|new customers|up and running|get(?:ting)? going"
    r"|(?:a|the|your|send(?: \w+)?|sign(?: \w+)?) contract|(?:invoice|bill|onboard|train) us"
    r"|set ?up (?:for (?:our|my|us)|before|by)"
    r"|(?:do|does|can|will|would|could) (?:you|it|this|that|your \w+)(?: also| really)? (?:work|connect|integrate|sync"
    r"|support|import|export|handle|clean|suit|fit|plug|run|replace|track|remove|read)"
    r"|(?:is|are) there an? (?:\w+ )?(?:version|plan|option|charge|package|app|limit|minimum|contract|api|integration)"
    r"|(?:do|does) (?:you|it) (?:have an? (?:\w+ )?(?:plan|version|app|api|integration|option|discount)"
    r"|come with|include)"
    r"|how (?:fast|soon|quickly|long|easy|hard) (?:can|could|is|does|would|will|until|before)"
    r"|what (?:does|would|do)(?: \w+){1,3} (?:involve|take|include|need|look like)"
    r"|switch(?:ing)? (?:over|to you|to your|tools)|outgr(?:ew|own|owing)|(?:choosing|picking|deciding on|shortlist\w*)"
    r"|(?:our|my) (?:\w+ )?(?:reps?|salespeople|sales ?(?:team|force|people)|crm|pipeline|spreadsheets?|leads|deals"
    r"|boss|manager|director)|\d+ (?:sales ?people|sales ?reps?|sellers|people|staff|employees)|team of \w+"
    r"|(?:track|chase|lose|losing track) of|something like (?:this|that|yours)"
    r"|about the (?:product|tool|platform|software)|follow(?:ing)? up with|(?:call|ring|phone|text) (?:me|us"
    r"|\d)|have (?:someone|somebody)|recommended you"
    r"|(?:uses?|using) you\b|fit us in|interested|(?:signing|sign) up|paperwork|where do (?:i|we) sign"
    r"|go with you|(?:lose|losing|lost) (?:leads|deals)"
    r"|do you offer|(?:can|could) you help|what would you charge|the damage|want to (?:test|track|clean|improve"
    r"|automate) (?!your)|(?:like|love|want) to see what|two person|small teams?)\b")
ORDER = re.compile(
    r"\b(?:(?:can|could|may|how do|how can|where do|where can|want|wants|like|ready|looking|need|hoping)(?: we| i)?"
    r"(?: to)? (?:buy|purchase|order|subscribe|try)|about (?:buying|purchasing)"
    r"|\d+ (?:more )?(?:seats?|users?|licen[sc]es?|reps?)|team of \d+)\b")
NEGATED = re.compile(r"\b(?:not interested in|not looking for|no need for|(?:do not|don't) (?:need|want))"
                     r"(?: (?:an?|the|any))? \w+(?: (?:or|and|nor)(?: (?:an?|the|any))? \w+)*")


def _phrases(words: Sequence[str]) -> re.Pattern[str]:
    parts = (re.escape(w).replace(r"\ \*\ ", r" (?:\w+ ){1,3}").replace(r"\*", r"\w*") for w in words)
    return re.compile(r"\b(?:" + "|".join(parts) + r")(?!\w)")


_TOPIC_RE = {t: _phrases(words) for t, words in TOPICS.items()}
_LEANING_RE, _OTHER_RE, _ASK_RE = _phrases(LEANING), _phrases(OTHER), _phrases(ASK)
_PITCH_RE = _phrases(PITCH)
INTENT = {"demo": 45, "pricing": 35, "general": 15}
QUALIFY_AT = 50
DUPLICATE_WINDOW = timedelta(hours=24)
BUDGET_S = 6.0  # received -> rep and slot final, in simulated seconds of outside calls
MIN_CALL_S = 0.5  # with less time left than this, a call is skipped for its fallback
MIN_LEAD = timedelta(minutes=15)  # the earliest slot offered is 15 minutes after the submission
SLOT_WINDOW = timedelta(days=5)  # spans a weekend
# "failed": something unexpected went wrong on that sign-up; it is queued by id and the rest of the batch goes on.
# One that failed before it was saved (the usual case) is tried again by the next run; nothing was written for it.
COUNTS = ("bad_shape", "redelivered", "spam", "invalid_email", "duplicate", "support", "nurture", "routed", "failed")
# Received times outside these years are not real sign-ups (and near year 1 or 9999 the date maths overflows).
RECEIVED_YEARS = range(2000, 3000)
UNAVAILABLE: Mapping[str, Any] = {}  # enrichment could not answer in time (not the same as "not found")


class SimClock:
    """Simulated seconds: the mocks advance it by their latency, and Client's backoff sleeps on it."""

    def __init__(self) -> None:
        self.t = 0.0

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@dataclass(frozen=True)
class Outages:
    """What the mocks fail on: domains whose lookup times out, and SDRs whose calendar returns 503."""

    timeouts: frozenset[str] = frozenset()
    calendars_down: frozenset[str] = frozenset()


def _json(status: int, data: Any) -> Response:
    return Response(status, {"Content-Type": "application/json"}, json.dumps(data).encode())


class MockEnrichment:
    """A Transport over outbound's Clay-shaped mock: GET /v1/companies?domain= -> columns, or null if not found."""

    LATENCY = 0.35

    def __init__(self, clock: SimClock, outages: Outages) -> None:
        self.clock, self.outages, self.lookup = clock, outages, enrichment.MockEnrichment()

    def send(self, request: Request, timeout: float) -> Response:
        domain = request.url.partition("domain=")[2]
        if domain in self.outages.timeouts:
            self.clock.sleep(timeout)
            raise TransientError("network: timeout")
        self.clock.sleep(self.LATENCY)
        return _json(200, self.lookup.company(guard.Action("enrichment", "company_lookup", "GET", request.url), domain))


class MockCalendar:
    """A Transport: GET /v1/calendars/<rep>/free?from=&to= -> free 30-minute slots in working hours (UTC), and
    POST /v1/calendars/<rep>/holds."""

    LATENCY = 0.15

    def __init__(self, clock: SimClock, outages: Outages) -> None:
        self.clock, self.outages = clock, outages

    def send(self, request: Request, timeout: float) -> Response:
        self.clock.sleep(self.LATENCY)
        path, _, query = request.url.partition("?")
        rep = path.split("/")[-2]
        if rep in self.outages.calendars_down:
            return Response(503, {}, b"")
        if request.method == "POST":
            return Response(201, {}, b"")  # a hold, once a person approved it
        params = parse_qs(query)
        start, end = datetime.fromisoformat(params["from"][0]), datetime.fromisoformat(params["to"][0])
        slot = start.replace(minute=0 if start.minute == 0 else 30, second=0, microsecond=0)
        slot += timedelta(minutes=30) if slot < start else timedelta()
        free = []
        while slot < end:
            busy = hashlib.sha256(f"{rep}{slot.isoformat()}".encode()).digest()[0] % 3 == 0
            if slot.weekday() < 5 and 9 <= slot.hour < 17 and not busy:
                free.append(slot.strftime("%Y-%m-%dT%H:%M:%SZ"))
            slot += timedelta(minutes=30)
        return _json(200, free)


@dataclass(frozen=True)
class Lead:
    submission_id: str
    channel: str
    account_id: str | None
    topic: str
    score: int
    route: str  # "owner" (the account's rep) | "sdr"
    owner_id: str
    slot: str | None
    context_s: float  # received -> packet ready
    route_s: float  # received -> rep and slot final
    # "pending_approval" | "failed" | "assigned" (CRM has it, hold not yet) | "done" | "queued" (saved, writes not
    # sent yet: only if the run stopped right after saving it; `retry_writes` sends them)
    crm_status: str
    fallbacks: tuple[str, ...]  # an outside system failed, or the budget left no time for it
    partial: tuple[str, ...]  # the packet is missing a part (a new account, or the copilot refused)
    packet: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True)
class Result:
    leads: tuple[Lead, ...]
    counts: Mapping[str, int]
    writes: Mapping[str, int]  # written / refused (no person's yes) / failed


def worst_case(client: Client) -> float:
    """The longest one call can take: every attempt times out, and every wait is the longest allowed."""
    return client.attempts * client.timeout + (client.attempts - 1) * client.backoff.max_delay


def within(client: Client, remaining: float | None) -> Client | None:
    """The client with as many tries as fit in the time left; one shorter try if a full one does not fit; None if
    under `MIN_CALL_S` is left. With no budget, the client as it is."""
    if remaining is None:
        return client
    short = copy.copy(client)
    for tries in range(client.attempts, 0, -1):
        short.attempts = tries
        if worst_case(short) <= remaining:
            return short
    if remaining < MIN_CALL_S:
        return None
    short.timeout = remaining
    return short


class MockCRM:
    """A Transport (unlike outbound's MockCRM): POST /v1/leads. Keeps what reached it, so a test can prove a refused
    write never did."""

    def __init__(self) -> None:
        self.received: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.received.append(request)
        return Response(201, {}, b"")


def inbound_clients(
    clock: SimClock, outages: Outages, *, audit: guard.AuditSink, monitor: Monitor, crm: MockCRM,
    approve: Callable[[guard.Action], bool] | None = None, attempts: int = 2, timeout: float = 2.0,
    backoff: guard.Backoff = guard.Backoff(0.25, 2.0, 1.0),  # noqa: B008 (frozen, so sharing the default is safe)
    calendar: Any = None, enrichment: Any = None,
) -> dict[str, Client]:  # fmt: skip
    """One client per system. The defaults are the inbound settings: 2 tries, 2 s timeout, waits of at most 1 s.
    With no `approve`, the CRM assignment and the calendar hold are refused and audited. `calendar` is the
    business's own calendar (`calendar_booking.CalendarTransport`) and `enrichment` its own providers
    (`enrichment.EnrichmentTransport`); without them, the sample ones."""

    def client(system: str, base: str, transport: Any) -> Client:
        return Client(system, base, POLICY, transport=transport, audit=audit, monitor=monitor, approve=approve,
                      attempts=attempts, backoff=backoff, sleep=clock.sleep, timeout=timeout)  # fmt: skip

    return {"enrichment": client("enrichment", ENRICH_BASE, enrichment or MockEnrichment(clock, outages)),
            "calendar": client("calendar", CALENDAR_BASE, calendar or MockCalendar(clock, outages)),
            "crm": client("crm", CRM_BASE, crm)}  # fmt: skip


def topic(message: str) -> str:
    """demo, pricing, support or general. A negated word ("not interested in a demo") does not count."""
    text = NEGATED.sub(" ", " ".join(message.lower().replace("\u2019", "'").split()))
    if _PITCH_RE.search(text) or (SELLING.search(text) and not REQUEST.search(text)):
        return "general"
    if _OTHER_RE.search(text) and not _ASK_RE.search(text):
        return "general"
    sales = next((t for t in ("demo", "pricing") if _TOPIC_RE[t].search(text)), None)
    if sales:
        return sales
    if _TOPIC_RE["support"].search(text):
        return "support"
    if ORDER.search(text):
        return "pricing"
    return "demo" if _LEANING_RE.search(text) or INTEREST.search(text) else "general"


def score(kind: str, company: Mapping[str, Any] | None, employees: int | None) -> int:
    """Inbound intent plus outbound's fit and timing points. Warehouse headcount stands in when enrichment has
    no answer (not found or unavailable), so a known account keeps its fit points."""
    headcount = company.get("headcount") if company else employees
    return INTENT[kind] + scoring.fit_timing(headcount, company.get("funding_stage") if company else None)


def sdr_for(email_hash: str, skip: Sequence[str] = (), sdrs: Sequence[str] = SDRS) -> str | None:
    """The same person always gets the same SDR (no state to lose); `skip` moves on to the next one in order."""
    if not sdrs:
        return None
    start = int(email_hash[:8], 16) % len(sdrs)
    order = [*sdrs[start:], *sdrs[:start]]
    return next((s for s in order if s not in skip), None)


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _when(value: str) -> datetime | None:
    """A received time with a time zone, in RECEIVED_YEARS once in UTC, or None. Stored in one UTC form, so times
    compare as text."""
    try:
        dt = datetime.fromisoformat(value)
        utc = dt.astimezone(UTC) if dt.tzinfo is not None else None
    except (ValueError, OverflowError):  # OverflowError: a zone offset pushes year 1 or 9999 out of range
        return None
    return dt if utc is not None and utc.year in RECEIVED_YEARS else None


def _enrich(client: Client, domain: str) -> Mapping[str, Any] | None:
    try:
        data = client.call("company_lookup", "GET", "/v1/companies", params={"domain": domain}).json()
    except (CallFailed, ValueError):
        return UNAVAILABLE
    return data if data is None or enrichment.valid_company(data) else UNAVAILABLE


def _first_slot(client: Client, rep: str, received: datetime, taken: set[tuple[str, str]]) -> str | None:
    """The first free slot at least 15 minutes out, within five days, not already offered. None if none."""
    start = received + MIN_LEAD
    params = {"from": start.isoformat(), "to": (start + SLOT_WINDOW).isoformat()}
    try:
        free = client.call("free_slots", "GET", f"/v1/calendars/{rep}/free", params=params).json()
    except (CallFailed, ValueError):
        return None
    ok = isinstance(free, list) and all(isinstance(s, str) for s in free)
    return min((s for s in free if (rep, s) not in taken), default=None) if ok else None


def _book(calendar: Client, clock: SimClock, budget: float | None, rep: str, route: str, email_hash: str,
          received: datetime, taken: set[tuple[str, str]],
          sdrs: Sequence[str] = SDRS) -> tuple[str, str | None, list[str]]:  # fmt: skip
    """The rep and slot: the rep's calendar, then (for an SDR lead) the next SDR in order. With no slot, the lead
    stays with its first rep, who books by hand."""
    first, tried, fallbacks = rep, [rep], list[str]()
    while True:
        client = within(calendar, None if budget is None else budget - clock.t)
        if client is None:
            return first, None, [*fallbacks, "calendar skipped: no time left in the budget"]
        if (slot := _first_slot(client, rep, received, taken)) is not None:
            return rep, slot, fallbacks
        nxt = sdr_for(email_hash, tried, sdrs) if route == "sdr" else None
        if nxt is None:
            return first, None, [*fallbacks, "no slot found: the rep books by hand"]
        fallbacks.append(f"no slot from {rep}: moved to {nxt}")
        rep = nxt
        tried.append(nxt)


def _packet(corpus: copilot.Corpus, model: copilot.Model, account_id: str | None, company: Mapping[str, Any] | None,
            kind: str, likely: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:  # fmt: skip
    """Account brief, prior touchpoints and likely objection, from the copilot. A new account gets what
    enrichment knows, and the warehouse-wide most common loss reason, marked partial."""
    head = {"topic": kind, "company": dict(company) if company else None}
    acc = corpus.accounts.get(account_id or "")
    if acc is None:
        return head | {"brief": None, "touchpoints": None, "objection": {"likely": likely.get("*"), "answer": None}}, [
            "new account: no warehouse history"
        ]  # fmt: skip
    reason = likely.get(str(acc["segment_id"]), likely.get("*"))
    asks = {"brief": {"task": "research", "account_id": account_id},
            "touchpoints": {"task": "call_prep", "account_id": account_id},
            "objection": {"task": "objection", "account_id": account_id,
                          "objection": copilot.REASONS.get(reason or "", "")}}  # fmt: skip
    answers = {k: copilot.ask(corpus, model, a) for k, a in asks.items()}
    out = head | answers
    out["objection"] = dict(answers["objection"], likely=reason)
    return out, [f"copilot refused: {k}" for k, a in answers.items() if a["refused"]]


def likely_objections(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, str]:
    """Per segment, the most common loss reason (ties by name); "*" is the warehouse-wide one."""
    segment = {a["account_id"]: a["segment_id"] for a in tables["accounts"]}
    lost = [(segment.get(o["account_id"]), o["loss_reason"]) for o in tables["opportunities"] if o.get("loss_reason")]
    by: dict[str, Counter[str]] = {"*": Counter(r for _, r in lost)}
    for seg, r in lost:
        by.setdefault(str(seg), Counter())[r] += 1
    return {k: min(c, key=lambda r: (-c[r], r)) for k, c in by.items() if c}


def _routed_near(conn: sqlite3.Connection, email_hash: str, received: str) -> str | None:
    """A lead already routed for the same person within 24 hours either side (deliveries can arrive out of order).
    Only a routed lead makes a repeat: one that was nurtured or sent to support is looked at again."""
    at = datetime.fromisoformat(received)
    row = conn.execute("SELECT submission_id FROM inbound_leads WHERE email_hash = ? AND outcome = 'routed' AND "
                       "received_at >= ? AND received_at <= ? ORDER BY received_at, submission_id LIMIT 1",
                       (email_hash, _ts(at - DUPLICATE_WINDOW), _ts(at + DUPLICATE_WINDOW))).fetchone()  # fmt: skip
    return None if row is None else str(row[0])


def _save(conn: sqlite3.Connection, row: Mapping[str, Any], touch: Mapping[str, Any] | None) -> None:
    warehouse.load(conn, "inbound_leads", [row], skip_existing=True)
    if touch is not None:
        warehouse.load(conn, "touches", [touch], skip_existing=True)


def _intake(submissions: Sequence[Any], dlq: guard.DeadLetterQueue, monitor: Monitor,
            now: datetime | None = None) -> list[dict[str, Any]]:  # fmt: skip
    """The well-formed submissions, oldest first, with the received time in one UTC form. The rest go to the DLQ
    (by id only), and so does one received over a day after `now`: its date is wrong, and a wrong zone is never a day
    out. An empty batch fails the seam too: a form feed that delivers nothing is usually broken."""
    valid: list[dict[str, Any]] = []
    for s in submissions:
        ok = isinstance(s, Mapping) and dq.matches_schema(s, SUBMISSION_SCHEMA) and s["channel"] in CHANNELS \
            and SUBMISSION_ID.fullmatch(s["submission_id"]) is not None
        when = _when(s["received_at"]) if ok else None
        ahead = when is not None and now is not None and when > now + timedelta(days=1)
        if when is None or ahead:
            sid = s.get("submission_id") if isinstance(s, Mapping) else None
            sid = sid if isinstance(sid, str) and SUBMISSION_ID.fullmatch(sid) else None  # never queue free text
            why = "received in the future" if ahead else "bad submission shape"
            dlq.put({"kind": "inbound", "submission_id": sid}, why)
        else:
            valid.append(dict(s, received_at=_ts(when)))
    ok = bool(submissions) and len(valid) == len(submissions)
    monitor.seam(dq.run_suite("inbound intake", [dq.CheckResult(
        "submission_valid_rate", ok, len(valid) / max(1, len(submissions)), 1.0,
        f"{len(valid)} of {len(submissions)} submissions well formed")]))  # fmt: skip
    return sorted(valid, key=lambda s: (s["received_at"], s["submission_id"]))


def _write(client: Client, op: str, path: str, body: Mapping[str, Any], writes: dict[str, int],
           dlq: guard.DeadLetterQueue) -> str:  # fmt: skip
    """One guarded write: `written`, `refused` (no person's yes) or `failed` (queued with its body). A write that
    goes through clears its own queued failure, so the DLQ alert ends with it."""
    item = {"kind": op, **body}
    try:
        client.call(op, "POST", path, body=body)
    except guard.GuardRefused:
        outcome = "refused"
    except CallFailed:
        dlq.put(item, f"{op} failed")
        outcome = "failed"
    else:
        outcome = "written"
        for item_id in [k for k, v in dlq.list().items() if v["item"] == item]:
            dlq.replay(item_id, lambda _: None)
    writes[outcome] += 1
    return outcome


def _assign(clients: Mapping[str, Client], row: Mapping[str, Any], writes: dict[str, int],
            dlq: guard.DeadLetterQueue) -> str:  # fmt: skip
    """The CRM assignment (unless the CRM already has it), then the calendar hold only once it does. The bodies
    come from the saved row, so a retry sends the same idempotency key. Returns the lead's new write state."""
    sid, rep, status = row["submission_id"], row["owner_id"], row["crm_status"]
    if status != "assigned":
        body = {"submission_id": sid, "owner_id": rep, "route": row["route"]}
        status = {"written": "assigned", "refused": "pending_approval", "failed": "failed"}[
            _write(clients["crm"], "assign_lead", "/v1/leads", body, writes, dlq)]  # fmt: skip
    if status == "assigned" and row["slot"]:
        body = {"submission_id": sid, "slot": row["slot"]}
        held = _write(clients["calendar"], "hold_slot", f"/v1/calendars/{rep}/holds", body, writes, dlq)
        return "done" if held == "written" else "assigned"
    return "done" if status == "assigned" else status


def retry_writes(conn: sqlite3.Connection, clients: Mapping[str, Client], dlq: guard.DeadLetterQueue, *,
                 now: datetime) -> dict[str, int]:  # fmt: skip
    """Send again every routed lead's unfinished writes (assignment or hold): after a person's yes, or once a
    system is back. Before a hold, the saved slot is checked again: one now past or taken is replaced by the
    rep's next free slot, or dropped (the rep books by hand)."""
    writes = {"written": 0, "refused": 0, "failed": 0}
    rows = [dict(r) for r in conn.execute("SELECT * FROM inbound_leads WHERE outcome = 'routed' AND crm_status != "
                                          "'done' ORDER BY received_at, submission_id")]  # fmt: skip
    taken = {(r["owner_id"], r["slot"]) for r in warehouse.rows(conn, "inbound_leads") if r["slot"]}
    for row in rows:
        if row["slot"]:
            mine = (row["owner_id"], row["slot"])
            start = max(now, datetime.fromisoformat(row["slot"]) - MIN_LEAD)
            row["slot"] = _first_slot(clients["calendar"], row["owner_id"], start, taken - {mine})
            taken = (taken - {mine}) | ({(row["owner_id"], row["slot"])} if row["slot"] else set())
        row["crm_status"] = _assign(clients, row, writes, dlq)
        with conn:
            conn.execute("UPDATE inbound_leads SET crm_status = ?, slot = ? WHERE submission_id = ?",
                         (row["crm_status"], row["slot"], row["submission_id"]))  # fmt: skip
    return writes


def process(
    conn: sqlite3.Connection,
    submissions: Sequence[Any],
    *,
    clients: Mapping[str, Client],
    clock: SimClock,
    corpus: copilot.Corpus,
    model: copilot.Model,
    dlq: guard.DeadLetterQueue,
    monitor: Monitor,
    budget: float | None = BUDGET_S,
    sdrs: Sequence[str] = SDRS,
    tables: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    on_lead: Callable[[Lead], None] | None = None,
    allow_test_domains: bool = False,
    now: datetime | None = None,
    on_held: Callable[[str], None] | None = None,
) -> Result:
    """Handle each submission once, oldest first. Every outcome is saved in `inbound_leads`, so a redelivery is
    recognised and a re-run changes nothing. A known contact's submission is saved as a touch, which keeps
    outbound from cold-emailing someone who just wrote in. `sdrs`: who gets a lead whose account has no owner.
    `tables`: the accounts, contacts and opportunities to match against, when not every row in `conn` counts (a
    synced CRM's rows deleted in the CRM). `on_lead`: called with each routed lead before it is saved as handled,
    so a caller that keeps the packet (on disk) never has a lead marked handled without one. A sign-up that fails
    in any unexpected way (or whose `on_lead` fails) is counted as `failed` and queued by id, and the batch goes
    on; before it is saved nothing has been written for it, so the next run handles it afresh.
    `allow_test_domains`: accept addresses at reserved names such as `.test` (the sample data only); real intake
    counts them as `invalid_email`. `now`: a sign-up dated over a day after it is counted as `bad_shape`.
    `on_held` gets the id of each sign-up held back as low interest, before it is saved as handled, so a person can be
    told."""
    # shortcut: one writer at a time (check, then call, then save, with no claim row); claim each submission
    # first with an insert once a live webhook handler runs more than one worker.
    tables = {**{t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "opportunities")}, **(tables or {}),
              "inbound_leads": warehouse.rows(conn, "inbound_leads")}
    accounts = {a["account_id"]: a for a in tables["accounts"]}
    # An address matches its account by exact domain first, then by base domain (jo@eu.acme.example -> acme.com), both
    # in one spelling (lower case, no trailing dot, xn-- form). Exact duplicates are `dedupe`'s job: the oldest id
    # wins, and a merged account points one hop on.
    # A base domain shared by two live accounts may be two companies (data quality sends that pair to review), so it
    # matches nothing here.
    by_domain: dict[str, str] = {}
    on_base: dict[str, set[str]] = {}
    for a in sorted(tables["accounts"], key=lambda a: a["account_id"]):
        target = str(a.get("merged_into") or a["account_id"])
        by_domain.setdefault(dedupe.ascii_host(str(a["domain"])), target)  # a domain stored before the xn-- form too
        if (base := dedupe.base_domain(a["domain"])) is not None:
            on_base.setdefault(base, set()).add(target)
    by_base = {base: next(iter(ids)) for base, ids in on_base.items() if len(ids) == 1}
    contacts = {c["email_hash"]: c for c in tables["contacts"] if c["account_id"] in accounts}
    won_or_open = {o["account_id"] for o in tables["opportunities"] if o.get("outcome") == "won"
                   or o.get("stage") != "closed"}  # fmt: skip
    taken = {(r["owner_id"], r["slot"]) for r in tables["inbound_leads"] if r["slot"]}
    likely = likely_objections(tables)
    counts = dict.fromkeys(("submissions", *COUNTS), 0)
    counts["submissions"] = len(submissions)
    writes = {"written": 0, "refused": 0, "failed": 0}
    leads: list[Lead] = []
    valid = _intake(submissions, dlq, monitor, now)
    counts["bad_shape"] = len(submissions) - len(valid)
    for s in valid:
        sid, received = s["submission_id"], s["received_at"]
        row: dict[str, Any] = {"submission_id": sid, "channel": s["channel"], "received_at": received,
                               "email_hash": None, "domain": None, "account_id": None, "topic": None, "score": None,
                               "outcome": "", "owner_id": None, "route": None, "slot": None, "crm_status": None,
                               "duplicate_of": None}  # fmt: skip
        if conn.execute("SELECT 1 FROM inbound_leads WHERE submission_id = ?", (sid,)).fetchone():
            counts["redelivered"] += 1
            continue
        try:
            if s["website"]:  # the hidden form field only bots fill in
                counts["spam"] += 1
                _save(conn, row | {"outcome": "spam"}, None)
                continue
            try:
                # Real intake refuses reserved names (.test, .invalid, localhost); the sample data's .test domains
                # need allow_test_domains.
                checked = validate_email(s["email"], check_deliverability=False,
                                         test_environment=allow_test_domains)  # fmt: skip
                address = checked.normalized.lower()
            except EmailNotValidError:
                address = ""
            # Nobody reads a rep's reply at a machine's address, or at one that only fills the box.
            if not address or plausible.machine_address(address) or plausible.placeholder_address(address):
                counts["invalid_email"] += 1
                _save(conn, row | {"outcome": "invalid_email"}, None)
                continue
            # The domain spelled as the CRM's account domains are (xn-- form), so an international name matches.
            email_hash, domain = sample_data.email_hash(address), dedupe.ascii_host(checked.domain)
            kind = topic(s["message"])
            account_id = by_domain.get(domain) or by_base.get(dedupe.base_domain(domain) or "")
            row |= {"email_hash": email_hash, "domain": domain, "account_id": account_id, "topic": kind}
            contact = contacts.get(email_hash)
            touch = None if contact is None else {
                "touch_id": f"inb-{sid}", "account_id": contact["account_id"], "contact_id": contact["contact_id"],
                "channel": f"inbound_{s['channel']}", "campaign_id": None, "arm_id": None, "sequence_step": None,
                "at": received}  # fmt: skip
            if (first := _routed_near(conn, email_hash, received)) is not None:
                counts["duplicate"] += 1
                _save(conn, row | {"outcome": "duplicate", "duplicate_of": first}, touch)
                continue
            if kind == "support":
                counts["support"] += 1
                _save(conn, row | {"outcome": "support"}, touch)
                continue

            clock.t, fallbacks = 0.0, []
            client = within(clients["enrichment"], budget)
            if domain in dedupe.SHARED_DOMAINS:
                company = None  # a webmail address names no company: never look up (or pay for) gmail.com
            else:
                company = _enrich(client, domain) if client is not None else UNAVAILABLE
            if company is UNAVAILABLE:
                fallbacks.append("enrichment unavailable")
                dlq.put({"kind": "enrichment", "submission_id": sid}, "enrichment unavailable")
            acc = accounts.get(account_id or "")
            row["score"] = points = score(kind, company, acc.get("employees") if acc else None)
            existing = acc is not None and (account_id in won_or_open or acc.get("owner_id"))
            unknown = company is None or company is UNAVAILABLE
            # A demo or pricing request is never nurtured just because enrichment had no answer: a rep sees it.
            if not existing and points < QUALIFY_AT and not (unknown and kind != "general"):
                counts["nurture"] += 1
                if on_held is not None:
                    on_held(sid)
                _save(conn, row | {"outcome": "nurture"}, touch)
                continue

            owner = acc.get("owner_id") if acc else None
            route = "owner" if owner else "sdr"
            packet, partial = _packet(corpus, model, account_id, None if company is UNAVAILABLE else company, kind,
                                      likely)  # fmt: skip
            context_s = clock.t
            rep, slot, booked = _book(clients["calendar"], clock, budget, str(owner or sdr_for(email_hash, (), sdrs)),
                                      route, email_hash, datetime.fromisoformat(received), taken, sdrs)  # fmt: skip
            route_s = clock.t
            if slot is not None:
                taken.add((rep, slot))
            # Packet, then the saved row, then the writes: a failure before the writes leaves nothing sent, and
            # once the row is saved the writes are finished by `retry_writes` (same body, same idempotency key), so
            # a sign-up is never routed or written twice.
            row |= {"outcome": "routed", "owner_id": rep, "route": route, "slot": slot, "crm_status": "queued"}
            facts = (sid, s["channel"], account_id, kind, points, route, rep, slot, round(context_s, 2),
                     round(route_s, 2))  # fmt: skip
            if on_lead is not None:
                on_lead(Lead(*facts, "queued", tuple(fallbacks + booked), tuple(partial), packet))
            _save(conn, row, touch)
            counts["routed"] += 1
            row["crm_status"] = _assign(clients, row, writes, dlq)
            with conn:
                conn.execute("UPDATE inbound_leads SET crm_status = ? WHERE submission_id = ?",
                             (row["crm_status"], sid))  # fmt: skip
            leads.append(Lead(*facts, row["crm_status"], tuple(fallbacks + booked), tuple(partial), packet))
        except Exception as err:  # one sign-up's failure never stops the batch
            counts["failed"] += 1
            dlq.put({"kind": "inbound", "submission_id": sid}, f"unexpected {type(err).__name__}")
    return Result(tuple(leads), counts, writes)


def percentile(values: Sequence[float], p: float) -> float:
    """Nearest rank: the smallest value with at least p of the values at or below it."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def report(result: Result, monitor: Monitor, dlq_depth: int) -> dict[str, Any]:
    ctx = [lead.context_s for lead in result.leads]
    route = [lead.route_s for lead in result.leads]
    return {"counts": dict(result.counts), "writes": dict(result.writes), "applied": False,
            "latency_s": {"context_p50": percentile(ctx, 0.5), "context_p95": percentile(ctx, 0.95),
                          "context_max": max(ctx, default=0.0), "route_p50": percentile(route, 0.5),
                          "route_p95": percentile(route, 0.95), "route_max": max(route, default=0.0),
                          "budget": BUDGET_S, "over_budget": sum(r > BUDGET_S for r in route)},
            "fallbacks": dict(Counter(f.split(":")[0] for lead in result.leads for f in lead.fallbacks)),
            "partial": dict(Counter(p.split(":")[0] for lead in result.leads for p in lead.partial)),
            "monitor": monitor.report(dlq_depth),
            "leads": [{k: v for k, v in asdict(lead).items() if k != "packet"} for lead in result.leads]}  # fmt: skip


# --- sample submissions ---------------------------------------------------------------------------------------

MESSAGES = {
    "demo": "Could we get a demo for our team this week?",
    "pricing": "What does pricing look like for about 200 seats?",
    "general": "Tell me more about how this works.",
    "support": "I can't log in to my account since this morning.",
}


def address_of(contact: Mapping[str, Any], domain: str) -> str | None:
    """Recover a sample contact's address from its hash (sample data only: `first.k@domain`, first from WORDS)."""
    k = str(contact["contact_id"]).rsplit("-", 1)[1]
    for first in sample_data.WORDS:
        address = f"{first}.{k}@{domain}"
        if sample_data.email_hash(address) == contact["email_hash"]:
            return address
    return None


@dataclass(frozen=True)
class Sample:
    submissions: tuple[dict[str, Any], ...]
    outages: Outages
    answer_key: Mapping[str, Any]


def sample(tables: Mapping[str, Sequence[Mapping[str, Any]]], *, plants: bool = True,
           known: Sequence[str] = ()) -> Sample:  # fmt: skip
    """One day of submissions from the warehouse: people at known accounts, at new companies, and (planted) the
    known contacts in `known`, redeliveries, repeats on the other channel, bots, bad addresses and outages."""
    live = sorted((a for a in tables["accounts"] if not a.get("merged_into") and not a["account_id"].startswith(
        "acc-d")), key=lambda a: a["account_id"])  # fmt: skip
    n = max(20, len(live) // 10)
    kinds = ("demo", "pricing", "general", "demo", "support")
    start = sample_data.AS_OF - timedelta(hours=24)
    subs: list[dict[str, Any]] = []

    def add(email: str, kind: str, i: int, channel: str = "", at: datetime | None = None,
            **extra: Any) -> dict[str, Any]:  # fmt: skip
        sub = {"submission_id": f"in-{len(subs):05d}", "channel": channel or CHANNELS[i % 2],
               "received_at": _ts(at or start + timedelta(minutes=6 * len(subs))), "email": email,
               "message": MESSAGES[kind], "website": ""} | extra  # fmt: skip
        subs.append(sub)
        return sub

    step = max(1, len(live) // n)
    for i in range(n):
        acc = live[(i * step) % len(live)]
        if i % 3 == 2:
            add(f"buyer.{i}@newco-{i:04d}.test", kinds[i % 5], i)
        else:
            add(f"inbound.{i}@{acc['domain']}", kinds[i % 5], i)
    key: dict[str, Any] = {"known_contacts": [], "redelivered": 0, "duplicate": 0, "spam": 0, "invalid_email": 0,
                           "bad_shape": 0, "enrichment_timeouts": [], "calendars_down": []}  # fmt: skip
    outages = Outages()
    if plants:
        domains = {a["account_id"]: a["domain"] for a in tables["accounts"]}
        cons = {c["contact_id"]: c for c in tables["contacts"]}
        for cid in known:
            address = address_of(cons[cid], domains[cons[cid]["account_id"]])
            if address is not None:
                add(address, "demo", 0)
                key["known_contacts"].append(cid)
        first = list(subs)
        for sub in first[:3]:
            subs.append(dict(sub))  # the form vendor delivered it again: same submission id
        key["redelivered"] = 3
        owned = {a["domain"] for a in tables["accounts"] if a.get("owner_id")}
        for sub in [s for s in first if s["email"].rsplit("@", 1)[1] in owned and topic(s["message"]) == "demo"][:3]:
            again = datetime.fromisoformat(sub["received_at"]) + timedelta(minutes=30)
            add(sub["email"], "demo", 1, "email" if sub["channel"] == "form" else "form", again)
        key["duplicate"] = 3
        for i in range(2):
            add(f"bot.{i}@newco-bot.test", "demo", i, website="http://spam.test")
        key["spam"] = 2
        for i in range(2):
            add(f"not-an-address-{i}", "demo", i)
        key["invalid_email"] = 2
        subs.append({"channel": "form", "email": "x@y.test"})
        subs.append({"submission_id": "in-bad", "channel": "fax", "received_at": _ts(start), "email": "x@y.test",
                     "message": "", "website": ""})  # fmt: skip
        key["bad_shape"] = 2
        # Outages hit new companies asking for a demo or pricing: they are routed even when enrichment is down.
        new = sorted({s["email"].rsplit("@", 1)[1] for s in first if s["email"].startswith("buyer.")
                      and topic(s["message"]) in ("demo", "pricing")})  # fmt: skip
        # The calendar that goes down is the SDR of the first new company that qualifies, so the outage is always hit.
        lookup = enrichment.MockEnrichment()

        def qualifies(sub: Mapping[str, Any]) -> bool:
            domain, kind = sub["email"].rsplit("@", 1)[1], topic(sub["message"])
            company = lookup.company(guard.Action("enrichment", "company_lookup", "GET", ENRICH_BASE), domain)
            return sub["email"].startswith("buyer.") and domain not in new[:2] and kind != "support" and score(
                kind, company, None) >= QUALIFY_AT  # fmt: skip

        hit = next((sub for sub in first if qualifies(sub)), None)
        down = str(sdr_for(sample_data.email_hash(hit["email"]))) if hit else SDRS[0]
        key["enrichment_timeouts"], key["calendars_down"] = new[:2], [down]
        outages = Outages(frozenset(new[:2]), frozenset({down}))
    return Sample(tuple(subs), outages, key)
