"""The page's regular check screen: when it runs, who hears about it, how the last one went (`cli/regular_check.py`).

    /regular         the screen
    /regular/save    save when, and who gets the summary; then leave a file to double-click that turns the timer on
    /regular/off     forget it. The timer then removes itself and the keys
    /regular/again   after a change too big to trust: today is the new starting point

The page never takes the key for it. That program does, in its own window, because the page can't reach the Keychain.
"""

from __future__ import annotations

import html
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from gtm_stack.cli import page_view as view
from gtm_stack.cli import regular_check as rc
from gtm_stack.cli import regular_state as rs
from gtm_stack.cli.page_work import NAMES, Work
from gtm_stack.crm_writeback import csv_desk
from gtm_stack.email_sending import MailError, notice

WHEN = {"month-1": "The 1st of every month", "month-15": "The 15th of every month",
        **{f"week-{i}": f"Every {d.capitalize()}" for i, d in enumerate(rc.DAYS)}}  # fmt: skip
KEY = {
    "hubspot": "<p>It needs its own HubSpot key, one that can only read. <b>Don't use the key you clean with:</b> it "
               "can change your CRM, so it is refused.</p><details><summary>How do I make it?</summary><p>A HubSpot "
               "super admin does this once. In HubSpot, open <b>Development</b>, then <b>Legacy apps</b>. Click "
               "<b>Create legacy app</b> and choose <b>Private</b>. Name it GTM Stack regular check (read-only). On "
               "the <b>Scopes</b> tab, add these three and nothing else: crm.objects.companies.read, "
               "crm.objects.contacts.read and crm.objects.deals.read. If GTM Stack also cleans this HubSpot for you, "
               "add crm.schemas.companies.read, crm.schemas.contacts.read and crm.schemas.deals.read. Click <b>Create "
               "app</b>, then <b>Continue creating</b>. On the <b>Auth</b> tab, click <b>Show token</b> and copy it. A "
               "service key may not work here: HubSpot doesn't always say what one is allowed to do, and then it is "
               "refused.</p></details>",
    "salesforce": "<p>It needs a Salesforce key whose user can only read: the app named GTM Stack (read-only). If that "
                  "user can add, change or delete companies, contacts, deals or leads, the key is refused.</p>",
}  # fmt: skip
KEPT = ("<p>The key is saved on this computer, because nobody is there to paste it. Anyone who uses this computer "
        "account could use it to read what is in your CRM. They could not change your companies, contacts, deals or "
        "leads with it. The key is checked before it is saved and before every check.</p>")  # fmt: skip


def _now() -> datetime:
    return datetime.now(UTC)


def program(crm: str, way: str = "on") -> Path:
    """The file to double-click, beside the one that opens GTM Stack."""
    place = Path.home() / "Desktop"
    return (place if place.is_dir() else Path.home()) / f"Turn {way} the regular check ({NAMES[crm]}).command"


def _write(w: Work, crm: str, way: str) -> Path:
    path, said = program(crm, way), list[str]()
    if path.is_file() and "regular_check.sh" in path.read_text(encoding="utf-8", errors="replace"):
        path.unlink()  # ours, from before
    if rc.launcher(w, crm, path, said.append, off=way == "off"):
        raise rs.Failed(f"the file that turns it {way} could not be made ({said[-1]})")
    return path


def off(w: Work, crm: str) -> str:
    """Forget the schedule. The timer clears up after itself, unless it has stopped: then a person does it."""
    st = rs.state(rs.home(w.out, w.tenant, crm))
    rs.turn_off(w.out, w.tenant, crm)
    if "seen_at" not in st or rc.timer_on(st, _now()):
        return "The regular check is off. Any saved keys are deleted within an hour, while this computer is on."
    path = _write(w, crm, "off")
    return (f"No more checks are made. The timer seems to have stopped, so to delete the saved keys, double-click "
            f"“{path.stem}” in {path.parent}.")  # fmt: skip


def _mailbox(w: Work) -> tuple[str, str]:
    """The address a summary would come from, or why there can't be one."""
    if not w.db.is_file():
        return "", "no email account is connected and turned on"
    conn = rc._db(w)
    try:
        return notice.sender(conn, w.tenant).settings["from"], ""
    except MailError as err:
        return "", str(err)
    finally:
        conn.close()


def save(w: Work, crm: str, form: Mapping[str, str]) -> str:
    """Save what was chosen. Returns what to tell the person."""
    every, _, day = form.get("when", "").partition("-")
    if form.get("when") not in WHEN or form.get("hour", "") not in map(str, range(24)):
        raise rs.Failed("choose when it should run")
    emails = [e for e in form.get("emails", "").replace(";", ",").split(",") if e.strip()]
    if emails and form.get("yes") != "yes":
        raise rs.Failed("tick the box that says the summary may be emailed, or leave the addresses empty")
    folder = rs.home(w.out, w.tenant, crm)
    try:
        old = rs.schedule(folder) or {}
    except rs.Failed:  # damaged, and about to be replaced
        old = {}
    rc.set_up(w, crm, _now(), every=every, day=int(day), hour=int(form["hour"]), emails=emails,
              dates=form["dates"] if form.get("dates") in ("mdy", "dmy") else "")  # fmt: skip
    path = _write(w, crm, "on")
    s, st = rs.schedule(folder) or {}, rs.state(folder)
    same_mailbox = not emails or s["from"] == old.get("from")
    if rc.timer_on(st, _now()) and not st.get("why") and same_mailbox:
        return "Saved. The timer is already on, so there is nothing else to do."
    return f"Saved. One step is left: double-click “{path.stem}” in {path.parent}. It asks for what it needs."


def _form(w: Work, crm: str, s: Mapping[str, object]) -> str:
    def options(every: Mapping[str, str], chosen: str) -> str:
        return "".join(f'<option value="{k}"{" selected" * (k == chosen)}>{v}</option>' for k, v in every.items())

    when = options(WHEN, f"{s['every']}-{s['day']}" if s else "month-1")
    hour = options({str(h): rc.clock_time(h) for h in range(24)}, str(s.get("hour", 9)))
    sender, why = _mailbox(w)
    listed = s.get("emails")
    now = ", ".join(listed) if isinstance(listed, list) else ""
    mail = ('<label for="emails">Email the summary to (you can leave this empty)</label><input id="emails" '
            f'name="emails" type="text" autocomplete="off" value="{html.escape(now)}"><p><label><input '
            f'type="checkbox" name="yes" value="yes"> Yes, email them a summary after every check, from '
            f"{view.text(sender)}</label></p>"
            '<p class="soft">Only people at your own company. It has numbers in it, no customer names. The program '
            "that turns this on also asks for the key to that mailbox and saves it. That key can send email.</p>"
            if sender else f'<p class="soft">No summary can be emailed: {view.text(why)}. It is shown here '
            "instead.</p>")  # fmt: skip
    dates = ('<label for="dates">A date like 03/04/2026 means</label><select id="dates" name="dates">'
             + options({"": "Work it out for me", "mdy": "March 4", "dmy": "3 April"}, str(s.get("dates", "")))
             + "</select>") if crm == csv_desk.CRM else ""  # fmt: skip
    return (f'<form method="post" action="/regular/save"><input type="hidden" name="crm" value="{crm}">'
            f'<label for="when">When</label><select id="when" name="when">{when}</select>'
            f'<label for="hour">From</label><select id="hour" name="hour">{hour}</select>{dates}{mail}'
            f'<p><button class="go">{"Save the changes" if s else "Set it up"}</button></p></form>')  # fmt: skip


def screen(w: Work, crm: str) -> str:
    now, folder = _now(), rs.home(w.out, w.tenant, crm)
    s, st = rs.schedule(folder), rs.state(folder)
    what = (f'<div class="step"><h2>Regular check of {NAMES[crm]}</h2><p>GTM Stack can look by itself, on the day you '
            "choose, and have the list of duplicates and details to fix ready for you. ")  # fmt: skip
    if crm == csv_desk.CRM:
        what += (f"It never changes your files.</p><p>Before each check, put your newest export in "
                 f"{view.text(rc.files(w))} and take the old one out.</p>")  # fmt: skip
    else:
        what += ("It never changes your CRM. Merging and correcting still start with you and wait for your manager.</p>"
                 f"{KEY[crm]}{KEPT}")  # fmt: skip
    what += ("<p>If this computer is off or asleep on the day, the check is made once it is on again. A computer that "
             "is off can't email anyone, so look here if you expected a summary and none came.</p>")  # fmt: skip
    if s is None:
        return f"{what}{_form(w, crm, {})}</div>"
    said = rc.status(w, crm, now)
    problem = rc.trouble(s, st, now)
    out = "".join(f"<p>{view.text(x)}</p>" for x in said if x != problem)
    if "seen_at" not in st:
        path = program(crm)
        out += view.message(f"One step is left: double-click “{path.stem}” in {path.parent}.", bad=False)
    if st.get("found", {}).get("look"):
        out += ("<p>If a person looked and everything is as it should be, start again from today.</p>"
                + view.button("/regular/again", "Start again from today", crm=crm))  # fmt: skip
    stop = ("The files in that folder stay where they are." if crm == csv_desk.CRM else
            f"Then cancel that key in {NAMES[crm]} too, because a copy may be in a backup of this computer.")
    return (f'<div class="step"><h2>How it is going</h2>{view.message(problem, bad=True)}{out}</div>'
            f'{what}{_form(w, crm, s)}<details><summary>Turn it off</summary><p>No more checks are made. Any '
            "saved keys are deleted from this computer within an hour, while it is on. "
            f'{stop}</p>{view.button("/regular/off", "Turn it off", crm=crm)}</details></div>')  # fmt: skip
