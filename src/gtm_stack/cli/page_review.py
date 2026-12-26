"""The page's step between "Get it ready" and the last question: ask the manager, and take their answer.

    /review/ask        write the page that asks them (`crm_writeback/review.py`)
    /review/request    that page, to attach to an email
    /review/here       the same page, opened on this computer when the manager is here
    /review/answer     their signed answer, pasted, or posted by the page opened here
    /approvals         who approved each change, when, and what came of it
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode

from gtm_stack.cli import page_view as view
from gtm_stack.cli.page_work import NAMES, Work
from gtm_stack.crm_writeback import cleanup, desk, review, review_page

SHOWN = 100  # lines of the trail on the screen; the file has them all


def day(at: str) -> str:
    return datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone().strftime("%B %d, %Y at %I:%M %p")


def step(work: Work, crm: str, r: review.Review | None) -> str:
    """What stands between a cleanup that is ready and the last question."""
    if r is None or r.status == "replaced":
        return _ask(work, crm)
    manager = view.text(r.manager)
    if r.status == "asked":
        return _waiting(crm, r)
    if r.status == "returned":
        return (f'<p class="problem"><b>{manager} sent this back:</b> {view.text(r.note, review.LONGEST_NOTE)}</p>'
                "<p>Change your answers above, then get it ready again.</p>")  # fmt: skip
    skipped = f", and skipped {r.said(yes=False)}" if r.skipped else ""
    return (f'<p class="note"><b>{manager} approved {r.said(yes=True)}</b>{skipped}, on '
            f'{day(r.answered_at)}.</p><p><a class="button" href="/confirm">Look over every change</a></p>')


def _ask(work: Work, crm: str) -> str:
    c = work.connection(crm)
    manager = view.text(cleanup.approver(c.settings)) if c else "Your manager"
    return (f"<h3>Ask {manager}</h3><p>{manager} approves every change before it is made. Next you get a page to "
            "email them, with each one side by side.</p>"
            '<form method="post" action="/review/ask" autocomplete="off">'
            + view.field("by", "Your full name, so they know who is asking")
            + '<button class="go">Make the request</button></form>')  # fmt: skip


def _waiting(crm: str, r: review.Review) -> str:
    n, manager = r.asks or "some changes", view.text(r.manager)
    found = "details to correct" if n.endswith(("correction", "corrections")) else "duplicates"
    found = "duplicates and details to correct" if " and " in n else found
    said = {"subject": f"Can you approve {n} in our {NAMES[crm]}?",
            "body": f"Hi {r.manager.split()[0]},\n\nI found {found} in our {NAMES[crm]}. Nothing changes until you "
                    "approve it.\n\nPlease save the attached page and open it on a computer. Approve or skip each "
                    "one, then reply with the answer it gives you.\n\nThanks,\n" + r.asked_by}  # fmt: skip
    mail = html.escape("mailto:?" + urlencode(said, quote_via=quote))
    return (f"<h3>Waiting for {manager}</h3><p>Asked by {view.text(r.asked_by)} on {day(r.asked_at)}. Nothing is "
            "changed until they answer.</p><ol>"
            '<li><a class="button" href="/review/request">Download the page for them</a></li>'
            f'<li><a class="button" href="{mail}">Write the email</a> Then attach the page, and send it.</li>'
            '<li><form method="post" action="/review/answer" autocomplete="off"><label for="answer">Paste their reply '
            'here</label><textarea id="answer" name="answer" rows="4" required></textarea><br>'
            '<button class="go">Read the answer</button></form></li></ol>'
            f'<p>Is {manager} at this computer? <a href="/review/here">Open the page here</a> and let them answer.</p>'
            f"<details><summary>Ask again</summary><p>The page you sent before stops counting.</p>"
            '<form method="post" action="/review/ask" autocomplete="off">'
            + view.field("by", "Your full name") + "<button>Make a new request</button></form></details>")  # fmt: skip


def request(work: Work, crm: str) -> Path | None:
    """The page that was made for the manager, while it is waiting for an answer."""
    r = work.asked(crm)
    path = work.folder(crm) / "runs" / r.run_id / desk.REQUEST if r and r.status == "asked" else None
    return path if path and path.is_file() else None


def file_name(work: Work, crm: str) -> str:
    return f"merge-request-{re.sub(r'[^a-z0-9]+', '-', work.tenant.lower())}-{crm}-{datetime.now():%Y-%m-%d}.html"


def here(path: Path) -> tuple[bytes, Mapping[str, str]]:
    """The same page, which posts its answer straight back, and the browser's rules for its one script."""
    page = review_page.document(review_page.shown_in(path.read_text(encoding="ascii")), here="/review/answer")
    rules = f"{review_page.rules(here=True)}; frame-ancestors 'none'"
    return page.encode("ascii"), {"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": rules}


def approvals(rows: list[dict[str, str]]) -> str:
    if not rows:
        return "<h2>Who approved what</h2><p>Nothing was asked or changed yet.</p>"
    lines = "".join(
        f"<tr><td>{view.text(r['name'] or r['record_id'] or r['change'])}</td><td>{view.text(r['manager_said'])}</td>"
        f"<td>{view.text(r['manager'])}</td><td>{day(r['answered_on']) if r['answered_on'] else ''}</td>"
        f"<td>{view.text(r['asked_by'])}</td><td>{view.text(r['outcome'])}</td></tr>" for r in rows[:SHOWN])
    return ("<h2>Who approved what</h2><table><tr><th>Change</th><th>Answer</th><th>Manager</th><th>When</th>"
            f"<th>Asked by</th><th>What happened</th></tr>{lines}</table>"
            f'<p class="soft">Showing {min(SHOWN, len(rows))} of {len(rows)}. '
            f'<a href="/approvals/file">Download all of it</a>, with the dates and record numbers.</p>')  # fmt: skip
