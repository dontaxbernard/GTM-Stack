"""Write the copilot's golden set: python scripts/make_copilot_golden.py fixtures/eval/copilot-golden-v1.json

Labels come straight from the sample tables by fixed rules, never from the copilot's own retrieval, so a
retrieval bug cannot label itself correct. A test checks this script still writes the committed file; changing
a label means a new golden version and a reviewed PR.

Rules:
- research: cite one of the account's deals or fresh signals; mention the account's name.
- call prep: cite one of its open deals, touches or contacts, and every engine lesson for its segment.
- objection: cite one deal lost for that reason in the account's own segment; mention the reason. The segment's
  engine lessons may also be cited (`allow`); anything else cited fails the precision check.
- refuse: an account the warehouse doesn't have, or a planted duplicate with no history of its own.
- hard: for an account whose segment has such a loss, objections worded so that no source shares a word with
  them. Still labelled as answerable, because a rep would expect an answer; plain word-matching retrieval
  misses them, and the results say so.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from gtm_stack.data import sample_data

ROOT = Path(__file__).resolve().parent.parent
LESSON_SEGMENTS = {"les-20261128-question-subjects-technical-buyers-x8r2": "vertical=fintech"}
PHRASES = {
    "price": ("Your price is too high for our budget", "Honestly this is too expensive"),
    "timing": ("Not now, ask me next quarter", "We are too busy this year"),
    "no_decision": ("It stalled, there is no champion", "Nobody owns this decision"),
}
REASON_WORD = {"price": "price", "timing": "timing", "no_decision": "no decision"}
HARD = (("price", "Feels pricey to me"), ("no_decision", "Leadership has other priorities"))


def _fresh(seen_at: str) -> bool:
    seen = datetime.fromisoformat(seen_at.replace("Z", "+00:00"))
    return sample_data.AS_OF - seen <= sample_data.STALE_AFTER


def lessons_for(segment: str) -> list[str]:
    return sorted(k for k, seg in LESSON_SEGMENTS.items() if seg == segment)


def build(n_accounts: int = 200) -> dict[str, Any]:
    t = sample_data.generate(n_accounts, usage_days=0).tables
    accounts = {a["account_id"]: a for a in t["accounts"]}
    opps = t["opportunities"]
    with_opp = sorted({o["account_id"] for o in opps})
    cases: list[dict[str, Any]] = []

    def case(task: str, inp: dict[str, Any], expected: dict[str, Any], *tags: str) -> None:
        cases.append({"id": f"{task}-{len(cases) + 1:03d}", "input": {"task": task} | inp, "expected": expected,
                      "tags": [task, *tags]})  # fmt: skip

    # Every 9th account with deals, and a few without: varied segments, stages and outcomes.
    for acc_id in [*with_opp[::9][:8], "acc-00150", "acc-00180"]:
        a = accounts[acc_id]
        cite = [o["opp_id"] for o in opps if o["account_id"] == acc_id]
        cite += [s["signal_id"] for s in t["signals"] if s["account_id"] == acc_id and _fresh(s["seen_at"])]
        case("research", {"account_id": acc_id}, {"cite_any": sorted(cite), "mention": [a["name"]]})
    dup = next(a for a in t["accounts"] if a["account_id"].startswith("acc-d"))
    case("research", {"account_id": dup["account_id"]}, {"refuse": True}, "duplicate")
    case("research", {"account_id": "acc-99999"}, {"refuse": True}, "unknown")

    contacts = {c["contact_id"]: c for c in t["contacts"]}
    picked = [a for a in t["accounts"] if a["segment_id"] == "vertical=fintech"][:4]
    picked += [a for a in t["accounts"] if a["segment_id"] != "vertical=fintech"][:6]
    for a in picked:
        acc_id = a["account_id"]
        cite = [o["opp_id"] for o in opps if o["account_id"] == acc_id and o["outcome"] is None]
        cite += [x["touch_id"] for x in t["touches"] if x["account_id"] == acc_id]
        cite += [c for c, row in contacts.items() if row["account_id"] == acc_id]
        lessons = lessons_for(a["segment_id"])
        case("call_prep", {"account_id": acc_id},
             {"cite_any": sorted(cite), "mention": [a["name"]]} | ({"cite_all": lessons} if lessons else {}))

    lost = [o for o in opps if o["outcome"] == "lost"]
    asked = [(r, p) for r, ps in PHRASES.items() for p in ps] * 2
    for n, (reason, phrase) in enumerate(asked):
        acc_id = with_opp[(n * 7 + 3) % len(with_opp)]
        seg = accounts[acc_id]["segment_id"]
        cite = sorted(o["opp_id"] for o in lost if o["loss_reason"] == reason
                      and accounts[o["account_id"]]["segment_id"] == seg)  # fmt: skip
        case("objection", {"account_id": acc_id, "objection": phrase},
             {"cite_any": cite, "mention": [REASON_WORD[reason]], "allow": lessons_for(seg)} if cite else
             {"refuse": True})  # fmt: skip
    for reason, phrase in HARD:
        # An account whose segment has such a loss, so a right answer exists and can be cited.
        acc_id = next(o["account_id"] for o in lost if o["loss_reason"] == reason)
        seg = accounts[acc_id]["segment_id"]
        cite = sorted(o["opp_id"] for o in lost if o["loss_reason"] == reason
                      and accounts[o["account_id"]]["segment_id"] == seg)  # fmt: skip
        case("objection", {"account_id": acc_id, "objection": phrase},
             {"cite_any": cite, "mention": [REASON_WORD[reason]], "allow": lessons_for(seg)}, "hard")
    return {"version": "v1", "accounts": n_accounts, "seed": sample_data.SEED, "cases": cases}


def main(out: Path) -> int:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(build(), indent=1) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
