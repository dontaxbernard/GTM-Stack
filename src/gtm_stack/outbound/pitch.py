"""LinkedIn opens with value, not a pitch: the standard play for every business that uses GTM Stack.

A connection note doesn't sell, and the first message after someone accepts gives something useful and asks a question.
So a note or first message that asks for a meeting, names or offers a product, or talks price is held for a person to
look at, and so is a first message that asks nothing. Words can show a pitch; whether a message is worth reading is
for the person who sends it.

A held text is best rewritten. When it is fine as it is, that person types the words it was held for in a
`LinkedIn Copy Checked` column. The yes is for those words only, so it can't cover a pitch written there later.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping

from gtm_stack.outbound import humanizer
from gtm_stack.outbound.own_copy import CHECKED, Copy

NO_QUESTION = "no question"
NAMED = 20  # people named for one reason: past that a count, so a long list never buries the rest
MEET = r"(?:calls?|meetings?|demos?|chats?|zoom|coffee|walk-?through|conversation|invite|appointment)"
GAP = r"(?:[\w'-]+ ){0,4}?"  # a few words between
MINUTES = r"(?:\d+|ten|fifteen|twenty|thirty|a few|a couple of)(?:\s*(?:-|–|to)\s*\d+)?[ -]?min(?:ute)?s?\b"
DAY = r"(?:today|tomorrow|this week|next week|(?:mon|tues|wednes|thurs|fri)day)"
# What anyone says to a new contact: `I'd like to connect`, `I'd love to hear how you do it`. Not `connect by phone`.
POLITE = (r" (?:to (?:connect|be connected|stay in touch|"
          r"keep in touch|follow|learn(?! more about you)|read|know|hear)\b"
          r"(?! (?:live|by|on|over|via|for|this week|next week))|"
          r"to be in touch|your take|your view)")
PITCHES = [re.compile(p) for p in (
    # Asks for a meeting, a call or a time.
    rf"\b(?:book|schedule|set up|arrange|grab|hop on|jump on|get on|fancy|love|like|open to|up for|"
    rf"against|down for|time for|worth|join me for|send) (?:a|an|some|another)? ?{GAP}{MEET}\b(?! center)",
    rf"\b(?:have|find|do) (?:a|an|some|another|time for a) {GAP}{MEET}\b(?! center)",
    r"\b(?:quick|short|brief|intro|introductory|discovery|sales) (?:phone )?(?:call|chat|demo|meeting|zoom)\b",
    rf"\b(?:have|got|spare|for|grab|take|find|give me|need|worth|quick|free) (?:just |only |about |a )*"
    rf"(?:quick |spare )?{MINUTES}(?! (?:a|per|each|every|before|after|late) )",
    rf"\b{MINUTES} {MEET}\b",
    r"\bhalf an hour (?:with|of|to|for|this|next)\b",
    r"\b(?:an hour|some time|your time|time) (?:with you|to talk|to chat|to speak)\b",
    r"\b(?:good time|time that works|times? that suits?|what time works|when works|when suits|book you in|grab a slot|"
    r"pick a (?:slot|time))\b",
    r"\b(?:over|by|on|via) (?:the )?phone\b",
    r"\b(?:let'?s|can we|could we|shall we|should we|happy to|love to|like to|want to) (?:meet|talk|chat|speak|"
    r"connect live|hop on|jump on|get together|catch up)\b",
    rf"\b(?:are you |you )?(?:free|available|around) (?:on |at )?{DAY}\b|\bwhen are you (?:free|available)\b",
    r"\b(?:my|your) calendar\b|\bcalendly\b|\bcal\.\w+|\bcalendar link\b",
    r"\b(?:can|could|let|may) (?:i|me|we|us) (?:quickly )?(?:show|call|ring|phone|walk) you\b",
    r"\bgive you a (?:quick )?(?:call|ring)\b|\bdemos?\b",
    # Offers a product or a service, or asks to buy.
    r"\bour (?:[\w'-]+ ){0,2}?(?:platform|product|tool|software|solution|app|services?|system|offer|offering|pricing|"
    r"clients|customers|idea|agency)\b",
    r"\bour (?:team|company|firm) (?:offers?|provides?|helps?|sells?|builds?|can)\b",
    r"\bwe (?:(?:also|now|just|can|could) )?(?:help|built|build|offer|sell|provide|make|specialize|specialise)\b",
    r"\bwe (?:can|could|would) (?:[\w'-]+ ){1,3}?(?:you|your)\b|\b(?:do|does|did) the same for you\b|\bwant the same\b",
    r"\bwe(?:'re|'ve| are| have)? (?:just )?(?:offering|launched|launching|selling)\b",
    r"\bi (?:help|sell|offer|built|run (?:a|an) (?:agency|company|business) that)\b",
    r"\b(?:free trial|(?<!would )sign up|sign you up|set you up|discount|special offer|per month|"
    r"money back|buy now|budget|"
    r"proposal|partnership|partner with|pitch you|good fit|a fit|right person|decision maker|your needs)\b",
    r"\b(?:send|share|see|discuss) (?:you )?(?:our |the |some )?(?:pricing|prices|a quote|a brochure)\b",
    r"\binterested in (?:a|an|our|buying|trying|seeing|hearing|learning)\b",
    r"\b(?:talk to|speak to|speak with|talk with) about (?:buying|using|your)\b|\d% (?:off|discount)\b",
    r"\b(?:your number|call you|spare (?:a|some) (?:moment|minute|time)|have a (?:minute|moment)|over lunch|"
    r"for lunch|in town)\b",
    r"\b(?:want in|ready to (?:switch|start|buy)|win your business|in charge of|your boss|a deck|what we do)\b",
    r"\b(?:for free|it free|free (?:audit|consultation|month|week)|no cost|limited time|no card|no obligation)\b",
    # A price; not a figure from a case study, such as `sales went from $1 million to $1.7 million`.
    r"\b(?:for|only|just|costs?|is|at|around|about|pay) "
    r"(?:only |just )?[$€£]\d[\d,.]*"
    r"(?![\d,.]| ?(?:million|billion|m\b|bn\b))|"
    r"[$€£]\d[\d,.]* ?(?:a|per|/|each|every) ?(?:month|week|year|user|seat|lead|job)\b",
    # What the writer can do for them, has, or would like from them.
    r"\bi (?:can|could) (?:also |easily |quickly )?(?:help|show|save|send|fix|get you|give|offer|do|take|make|"
    r"set|walk|introduce|cut|share|bring|put|add|double|tell you|call)\b|"
    r"\blet me\b(?! know (?:if|whether|how|what|which) (?:that|this|it|you see|you've|yours|your))",
    r"\b(?:i'll|i have a|i represent|i'm with|i am with|i work for|i'm reaching out)\b|"
    r"\bi would\b(?! (?:love|like|be|welcome|say|guess|think)\b)|"
    r"\bi would be (?:grateful|thankful)\b",
    r"\bmy (?:company|firm|team|agency|website|business|services?|product|software)\b|\b(?:with|from|to) us\b",
    r"\b(?:your schedule|be better for|works? best for you|looking for (?:clients|customers|partners|more)|"
    r"if you'd be|considered (?:using|buying|outsourcing|switching|hiring)|look at another|running a promotion|"
    r"(?:handles?|approves?|signs off on|buys) (?:your |the |new )?(?:software|tools?|vendors?|purchas\w+))\b",
    rf"\b(?:i'd|i would) (?:love|like|be happy|be glad|welcome|appreciate)\b(?!{POLITE})",
    # Any other "we" or "our" is the seller talking about itself, unless it is about what others do or say.
    r"\b(?<!companies )(?<!people )(?<!teams )(?<!owners )(?<!customers )(?<!clients )we(?:'re|'ve|'ll|'d)?\b(?!')"
    r"(?! (?:(?:often|also|both|all|keep|have) )?(?:see|saw|hear|hearing|heard|notice|noticed|met|share|know|"
    r"work with|both|can connect(?! (?:on|by|over|live))|met)\b| have (?:[\w'-]+ ){1,4}in common\b)",
    r"\bour\b(?! (?:mutual|shared|trade|industry|last|first|chat|post))",
)]  # fmt: skip
# A question that wants them to do something for the writer. A good one asks about their own work.
ASKS = re.compile(
    r"(?:^|[.!?,:] )((?:do you |are you |would you be )?(?:want|wanna|interested|curious|mind if|shall i|shall we|"
    r"should i|should we|can i|can we|could i|could we|may i|can you(?! (?:tell|see|spot|name))|could you|will you|"
    r"would you(?! (?:use that|try it|say|agree|guess|expect|recognize|recognise|call that))|who should i|"
    r"when can|when could|where should i|need|ready|sound good|sound interesting|fancy|up for|open to|willing to|"
    rf"have you got|do you have (?:time|an hour|a few|a moment)|does {DAY} work|is {DAY} good)\b[^.!?]*\?)")
# Offering something to read is value, not a pitch.
TO_READ = re.compile(r"\b(?:article|case study|checklist|guide|list|report|study|template|write-?up|wrote up)\b")


_plain = humanizer.plain


def flags(text: str, products: Collection[str] = (), *, first_message: bool = False) -> list[str]:
    """The words in a text that make it a pitch, once each and as a person reads them, or none."""
    plain = _plain(text)
    names = [re.compile(rf"(?<!\w){re.escape(_plain(p))}(?!\w)") for p in products]
    out = [m[0].strip() for p in (*names, *PITCHES) for m in p.finditer(plain)]
    if not TO_READ.search(plain):
        out += [m[1] for m in ASKS.finditer(plain)]
    if first_message and "?" not in plain:
        out.append(NO_QUESTION)
    return list(dict.fromkeys(f for f in out if not any(f != other and f in other for other in out)))


def held(copy: Copy, cells: Mapping[str, set[str]], name: str = "") -> dict[str, str]:
    """Why each text a person sends or says by hand is held, by its column; one with nothing to look at isn't here.
    `name`: their company's, which is never a sign of AI."""
    checked = " ".join(_plain(c) for c in cells.get(CHECKED, ()))
    out: dict[str, str] = {}
    for column in (copy.linkedin[0], copy.message) if copy.linkedin else ():
        text = " ".join(sorted(cells.get(column, ())))
        left = [f for f in flags(text, copy.products, first_message=column == copy.message)
                if text and f not in checked]  # fmt: skip
        if left:
            out[column] = (f'held, since LinkedIn opens with value and not a pitch: "{", ".join(left)}". Rewrite it, '
                           f"or if it is fine, type those words in a {CHECKED} column and import again")  # fmt: skip
    for column in filter(None, (*(copy.linkedin or ())[:1], copy.message, copy.second_message,
                                *(copy.phone or ())[:1])):  # fmt: skip
        if why := humanizer.held(cells.get(column, ()), (*copy.wording_ok, name)):
            out[column] = "; ".join(filter(None, (out.get(column), why)))
    return out


def report(copy: Copy, cells: Mapping[str, Mapping[str, set[str]]], contacts: Mapping[str, str],
           say: Callable[[str], None], names: Mapping[str, str]) -> None:  # fmt: skip
    """Say which people's texts for LinkedIn and calls are held, the first `NAMED` for each reason and then how many
    more. `contacts`: id by address hash. `names`: each one's company, by contact id."""
    counts = Counter[tuple[str, str]]()
    for person, contact_id in contacts.items():
        for column, why in held(copy, cells.get(person, {}), names.get(contact_id, "")).items():
            kind = why.partition(': "')[0]  # the words themselves differ from person to person
            counts[column, kind] += 1
            if counts[column, kind] <= NAMED:
                say(f"  contact {contact_id}: {column}: {why}")
    for (column, kind), n in counts.items():
        if n > NAMED:
            say(f"  {n - NAMED} more contacts: {column}: {kind}")
    if copy.linkedin and not copy.products:
        say("  check: [linkedin] has no products list, so a note that names what you sell isn't noticed. Add products "
            '= ["Your Product"]')
