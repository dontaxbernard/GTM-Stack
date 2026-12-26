"""Outreach that sounds like AI is held until someone rewords it, or says they wrote it that way on purpose.

The rules are those of humanizer (https://github.com/blader/humanizer, MIT, version 5.0.2), whose full guide is in
`.claude/skills/humanizer/` for whoever writes the text, a person or an AI. This is the part of it that code can check.
The numbers below are the guide's sections. Like the guide, one `STRONG` sign is enough and one `WEAK` sign proves
nothing: two different ones in the same text hold it.

Nothing is ever reworded here. A writer keeps a phrase by adding it to `wording_ok` in the emails file, and only that
phrase is let through.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Iterable, Sequence

HELD = "it sounds like AI"
FIX = "Reword it, or to keep it as it is, add those words to wording_ok at the top of the emails file"
SHOWN = 3  # phrases named for one text: enough to find the passage


def _any(*patterns: str) -> re.Pattern[str]:
    return re.compile("|".join(patterns))


STRONG = (
    # 1. Not X but Y, and the clipped "No hacks. No workarounds."
    _any(r"\b(?:it|this|that)(?:'s not| is not| isn't) (?:just|only|merely|simply|about)\b(?=[^.?!]{0,80}[.,;:–—-] ?"
         r"(?:it|this|that)(?:'s| is)\b)",
         r"\bnot (?:just|only|merely|simply)\b(?=[^.?!]{1,80}\bbut\b)",
         r"\bno [\w-]+(?: [\w-]+)?\. no [\w-]+(?: [\w-]+)?[.!]"),
    # 2. One-line closers.
    _any(r"\bthat(?:'s| is) (?:the (?:real|true) (?:win|power|value|difference|magic|cost|secret|question|test)|"
         r"where the magic happens|the power of)\b", r"\blet that sink in\b",
         r"\bthis matters because\b"),
    # 3. Sayings that sound deep.
    _any(r"\bat its core\b", r"\bwhat (?:really|truly) matters\b", r"\bthe deeper issue\b", r"\bthe currency of\b"),
    # 4. A staged run-up before the point.
    _any(r"\bhere(?:'s| is) (?:the (?:thing|kicker|catch|deal)|what (?:you need to know|you'd get|you get)|"
         r"why (?:this|that|it) matters)\b",
         r"\blet's (?:dive|delve|unpack)\b", r"\b(?:the best part|the result|the kicker|the catch|sound familiar)\?",
         r"\b(?:i'm|i am|we're|we are) (?:so |very )?(?:thrilled|excited|delighted) to "
         r"(?:announce|share|introduce|unveil)\b",
         r"\bthe part nobody\b", r"\bthe short version(?: is|:)"),
    # 5. Arguing with no one.
    _any(r"\bdon't get me wrong\b", r"\bi'm not saying\b", r"\bsome might say\b"),
    # 9. Stacked qualifiers.
    _any(r"\b(?:could|may|might) (?:potentially|possibly|arguably|perhaps)\b"),
    # 13. Inflated significance.
    _any(r"\bin today's (?:[\w-]+ ){0,3}(?:world|landscape|market|environment|economy)\b", r"\bnow more than ever\b",
         r"\b(?:ever|rapidly|constantly)[- ](?:evolving|changing)\b", r"\bgame[- ]chang(?:er|ing)\b"),
    # 16. Sales language.
    _any(r"\bto the next level\b", r"\bcutting[- ]edge\b", r"\bbest[- ]in[- ]class\b", r"\bgroundbreaking\b",
         r"\brevolutioni[sz]\w+", r"\bsupercharg\w+", r"\bunlock (?:the|your|new|more|growth|revenue|value)\b"),
    # 17. Borrowed authority.
    _any(r"\b(?:industry )?experts (?:say|agree|believe)\b",
         r"(?:^|[.!?:,] |\b(?:and|that|but) )(?:studies|research) (?:show|prove)s?\b"),
    # 22 and 23. What an assistant left behind.
    _any(r"\bhope this (?:(?:email|message|note) )?finds you\b", r"\bi hope this helps\b",
         r"(?:^|[.!?] )great question[.!]",
         r"\byou're absolutely right\b", r"\bas an ai\b", r"\bas of my last (?:update|training)\b",
         r"\[(?:your|insert|first|last|company|recipient|name)\b[^\]]*\]"),
)  # fmt: skip
WEAK = (
    re.compile(r"\w ?— ?\w|\w (?:–|--) \w"),  # 8
    _any(r"\badditionally\b", r"\bcrucial\w*", r"\bdelv\w+", r"\benduring\b", r"\bintricate\w*",  # 12
         r"\b(?:competitive|digital|business|sales|current) landscape\b", r"\bmeaningful\w*", r"\bpivotal\b",
         r"\bquietly\b", r"\brobust\b", r"\bshowcas\w+", r"\btapestry\b", r"\btestament\b", r"\bunderscor\w+",
         r"\bseamless\w*", r"\bstreamlin\w+", r"\bleverag(?:e|es|ing)\b", r"\belevat(?:e|es|ing)\b", r"\bempower\w*",
         r"\bholistic\w*", r"\bsynerg\w+", r"\btransformative\b", r"\bfurthermore\b", r"\bmoreover\b",
         r"\beffortless\w*", r"\bactionable\b",
         r"\b(?:drive|boost) (?:growth|efficiency|productivity|engagement|results|revenue)\b"),
    _any(r", (?:highlighting|reflecting|symboli[sz]ing|ensuring|fostering|enabling)\b"),  # 15
    _any(r"\b(?:serves|stands) as\b", r"\bboasts\b"),  # 18
)  # fmt: skip
SAMPLE = 5  # with fewer people on a list, a sentence they share says nothing
SAME_START = 3  # 7. this many sentences in a row that open with the same two words
# 1. The parts of a first email that code can see: a figure as the proof, and the ask.
MINUTES = re.compile(r"\b(?:\d+|ten|fifteen|twenty|thirty)(?: ?(?:to|or|-|–) ?(?:\d+|fifteen|twenty|thirty))?"
                     r"[ -]min(?:ute)?s?\b|\bhalf an hour\b")
FIGURE = re.compile(r"(?<![\w.,])(?!(?:19|20)\d\d(?![\w%]))[$€£]?\d")  # not a year, nor part of a name such as A1
HIDDEN = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")  # characters nobody sees, which would split a word


def plain(text: str) -> str:
    text = HIDDEN.sub("", unicodedata.normalize("NFKC", text)).replace("’", "'").replace("\u2010", "-")
    return " ".join(text.lower().split())


def _same_start(text: str) -> list[str]:
    opens = [" ".join(s.split()[:2]) for s in re.split(r"(?<=[.!?]) ", text)]
    return [a for n, a in enumerate(opens) if a and "¶" not in a and opens[n : n + SAME_START] == [a] * SAME_START]


def tells(text: str, wording_ok: Collection[str] = ()) -> list[str]:
    """The words that make a text sound like AI, once each, or none. `wording_ok`: phrases that are fine as they stand,
    such as the company's own name. Only the phrase itself is, not its words elsewhere in the text."""
    read = plain(text)
    for phrase in sorted(filter(None, map(plain, wording_ok)), key=len, reverse=True):
        read = re.sub(rf"(?<!\w){re.escape(phrase)}(?!\w)", "¶", read)

    def found(patterns: Iterable[re.Pattern[str]]) -> list[str]:
        return list(dict.fromkeys(m[0].strip(" ,.:!?") for p in patterns for m in p.finditer(read)))

    weak = found(WEAK) + list(dict.fromkeys(_same_start(read)))
    return found(STRONG) + (weak if len(weak) > 1 else [])


def held(texts: Iterable[str], wording_ok: Collection[str] = ()) -> str | None:
    """Why these texts wait, or None. Each text is judged by itself."""
    words = list(dict.fromkeys(w for t in texts for w in tells(t, wording_ok)))
    if not words:
        return None
    more = f" and {len(words) - SHOWN} more" if len(words) > SHOWN else ""
    named = '", "'.join(words[:SHOWN])
    return f'{HELD}: "{named}"{more}. {FIX}'


def shared(bodies: Sequence[str]) -> int:
    """How many sentences more than half of these people would get word for word."""
    seen = Counter(s for b in bodies for s in set(re.split(r"(?<=[.!?]) ", plain(b))))
    return sum(n > len(bodies) / 2 for n in seen.values()) if len(bodies) >= SAMPLE else 0


def missing(body: str) -> list[str]:
    """Which parts of a good first email code can see are not there (docs/email.md, "What a first email looks like")."""
    read = plain(body)
    return [what for what, there in (("figure from a case or study", FIGURE.search(MINUTES.sub("", read))),
                                     ("question", "?" in read),
                                     ("ask for 15 to 20 minutes", MINUTES.search(read))) if not there]  # fmt: skip
