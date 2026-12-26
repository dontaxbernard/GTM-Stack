"""The HTML of the page (`page.py`). Everything a CRM or a person typed goes through `text`; there is no JavaScript."""

from __future__ import annotations

import html
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from gtm_stack import crm_writeback as wb
from gtm_stack.cli import page_work as work
from gtm_stack.crm_writeback import cleanup, csv_desk, desk, salesforce, worklist

LONGEST = 300
WARNING = 5_000  # our own lines, which quote a few names: a warning must be read to its end
FIELDS = (("Name", "name"), ("Website", "domain"), ("Industry", "segment_id"), ("Country", "region"),
          ("Employees", "employees"), ("Owner", "owner_id"))  # fmt: skip

CSS = """
:root { color-scheme: light; --ink: #1c2430; --soft: #596275; --line: #d9dee7; --go: #1f5fbf; --bad: #a3261d; }
* { box-sizing: border-box; }
body { margin: 0; background: #f5f7fa; color: var(--ink); font: 17px/1.5 system-ui, sans-serif; }
main { max-width: 60rem; margin: 0 auto; padding: 1.5rem 1rem 4rem; }
header { display: flex; justify-content: space-between; align-items: center; gap: 1rem; }
h1 { font-size: 1.5rem; } h2 { font-size: 1.2rem; display: inline; } h3 { font-size: 1.05rem; margin: 0 0 .5rem; }
.step, .card { background: #fff; border: 1px solid var(--line); border-radius: 10px; padding: 1rem 1.2rem;
  margin: 1rem 0; }
.card { padding: 1rem; } summary { cursor: pointer; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; margin: .5rem 0; }
th, td { text-align: left; vertical-align: top; padding: .35rem .5rem; border-top: 1px solid var(--line);
  overflow-wrap: anywhere; }
label { display: block; margin: .8rem 0 .2rem; font-weight: 600; }
input, select, textarea { font: inherit; padding: .5rem; width: 100%; max-width: 32rem; }
input[type=checkbox] { width: auto; }
button, .button { font: inherit; padding: .55rem 1rem; border-radius: 8px; border: 1px solid #8791a3; background: #fff;
  color: var(--ink); cursor: pointer; display: inline-block; margin: .3rem .4rem .3rem 0; text-decoration: none; }
button.go { background: var(--go); border-color: var(--go); color: #fff; }
button.danger { background: var(--bad); border-color: var(--bad); color: #fff; }
button.picked { outline: 3px solid var(--go); outline-offset: 1px; font-weight: 700; }
:focus-visible { outline: 3px solid #e08a00; outline-offset: 2px; }
.note { border-left: 5px solid var(--go); background: #eaf1fc; padding: .7rem 1rem; }
.problem { border-left: 5px solid var(--bad); background: #fdeeec; padding: .7rem 1rem; }
.soft { color: var(--soft); } .lost { color: var(--bad); } [id^=q-] { scroll-margin-top: 4rem; }
bdi { white-space: pre-wrap; }
.hidden { background: #ffe08a; font-size: .8em; }
.sum { font-size: 1.7rem; line-height: 1.25; font-weight: 700; margin: .4rem 0 1rem; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr)); gap: .8rem;
  margin: .8rem 0 1.2rem; }
.tile { border-radius: 12px; padding: .9rem 1rem; background: #dbe6ff; } .tile.found { background: #ffe3a1; }
.tile.won { background: #cdeedd; } .tile.none { background: #eef1f6; }
.tile b { display: block; font-size: 2rem; line-height: 1.2; } .tile.none b { font-size: 1.2rem; padding: .4rem 0; }
.tile span { display: block; font-size: .9rem; }
.months { margin-top: 1.2rem; } .wide { overflow-x: auto; } .wide table { min-width: 44rem; }
@media print { body { background: #fff; } main { padding: 0; } form, .screen { display: none; }
  .wide table { min-width: 0; } .step { border: 0; padding: 0; }
  .tile { print-color-adjust: exact; -webkit-print-color-adjust: exact; } }
""".lstrip()


# Characters that show as nothing, or as a plain space, and that Unicode calls neither a control nor a format character.
UNSEEN = frozenset({0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, *range(0x180B, 0x1810),
                    *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)})  # fmt: skip


def _hidden(ch: str, before: str) -> bool:
    if ch == "\ufe0f" and unicodedata.category(before).startswith("S"):  # it colors an emoji
        return ord(before) in UNSEEN
    if ch in "\n\t":
        return False
    return unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or ord(ch) in UNSEEN


def text(value: object, most: int = LONGEST) -> str:
    """Untrusted text, safe in HTML and shown as it is: characters that would hide or reorder it are spelled out."""
    raw = "" if value is None else str(value)
    out = []
    for before, ch in zip(" " + raw, raw[:most], strict=False):
        if _hidden(ch, before):
            out.append(f'<span class="hidden">[hidden character {ord(ch):X}]</span>')
        else:
            out.append(html.escape(ch))
    more = f' <span class="hidden">[cut: {len(raw)} characters]</span>' if len(raw) > most else ""
    return f"<bdi>{''.join(out)}</bdi>{more}"


def cell(value: str) -> str:
    """A list's cell without the quote `review_lists.save` puts before what a spreadsheet would run."""
    return text(value[1:] if value[:1] == "'" and value[1:].lstrip()[:1] in ("=", "+", "-", "@") else value)


def document(title: str, body: str, *, refresh: bool = False, close: bool = True) -> str:
    tick = '<meta http-equiv="refresh" content="2">' if refresh else ""
    shut = '<form method="post" action="/close"><button>Close</button></form>' if close else ""
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">{tick}<meta name="viewport" '
            f'content="width=device-width"><title>{html.escape(title)}</title><link rel="stylesheet" '
            f'href="/style.css"></head><body><main><header><h1>GTM Stack</h1>{shut}</header>{body}</main></body>'
            "</html>")  # fmt: skip


def message(said: str, *, bad: bool) -> str:
    return f'<p role="status" class="{"problem" if bad else "note"}">{text(said)}</p>' if said else ""


def step(number: int, title: str, body: str, *, opened: bool) -> str:
    return (f'<details class="step"{" open" if opened else ""}><summary><h2>{number}. {html.escape(title)}</h2>'
            f"</summary>{body}</details>")  # fmt: skip


def field(name: str, label: str, *, secret: bool = False, hint: str = "") -> str:
    kind = 'type="password" autocomplete="new-password"' if secret else 'type="text" autocomplete="off"'
    return (f'<label for="{name}">{label}</label><input id="{name}" name="{name}" {kind} spellcheck="false" '
            f'placeholder="{html.escape(hint)}">')  # fmt: skip


KEYS_NOTE = ('<p class="soft">This only reads. Nothing in your CRM changes. {} This page never saves it, so you '
             "paste it again next time.</p>")  # fmt: skip
ONCE, KEPT = "The key is used for this one read.", "The key is held until you close this page, to clean with later."


def source(chosen: str, ready: Mapping[str, bool], *, cleaning: bool = False, end_follow_ups: bool = False) -> str:
    """Step 1: which of the three places the customers are in, then only that one's form."""
    links = "".join(f'<a class="button" href="/?from={k}">{v}</a>' for k, v in
                    (("hubspot", "HubSpot"), ("salesforce", "Salesforce"), ("csv", "A file (CSV)")))  # fmt: skip
    ask = f"<p>Where are your customers kept?</p><p>{links}</p>"
    have = '<p class="note">A key is already set up on this computer. Leave the boxes empty to use it.</p>'
    if chosen == "hubspot":
        return ask + (
            '<form method="post" action="/read" autocomplete="off"><input type="hidden" name="crm" value="hubspot">'
            f'{have if ready["hubspot"] else ""}{field("HUBSPOT_TOKEN", "HubSpot key", secret=True)}'
            "<details><summary>Where do I find this?</summary><p>A HubSpot admin does this once. In HubSpot, open "
            "<b>Development</b>, <b>Keys</b>, <b>Service keys</b> and click <b>Create service key</b>. Name it "
            "GTM Stack (read-only). Under <b>Add new scope</b>, tick only these three: crm.objects.companies.read, "
            "crm.objects.contacts.read and crm.objects.deals.read. Click <b>Create</b>, open the key, then "
            "<b>Show</b> and <b>Copy</b>. If cleaning is set up for you, use the key that was made for that."
            f"</p></details>{KEYS_NOTE.format(KEPT if cleaning else ONCE)}"
            '<button class="go">Read my HubSpot</button></form>')  # fmt: skip
    if chosen == "salesforce":
        return ask + (
            '<form method="post" action="/read" autocomplete="off"><input type="hidden" name="crm" value="salesforce">'
            + (have if ready["salesforce"] else "")
            + field("SALESFORCE_INSTANCE_URL", "Salesforce address", hint="https://yourcompany.my.salesforce.com")
            + field("SALESFORCE_CLIENT_ID", "Consumer key", secret=True)
            + field("SALESFORCE_CLIENT_SECRET", "Consumer secret", secret=True)
            + "<details><summary>Where do I find these?</summary><p>A Salesforce admin does this once. In "
            "<b>Setup</b>, open <b>External Client App Manager</b>, then the app named GTM Stack (read-only). Under "
            "<b>Settings</b>, <b>OAuth Settings</b>, click <b>Consumer Key and Secret</b>. If there is no such app "
            f"yet, ask the person who set up GTM Stack for you.</p></details>{KEYS_NOTE.format(ONCE)}"
            '<button class="go">Read my Salesforce</button></form>')  # fmt: skip
    if chosen == "csv":
        stop = ('<p><label><input type="checkbox" name="end_follow_ups" value="yes"> These files are right: stop '
                "contacting the people who are not in them</label></p>") if end_follow_ups else ""  # fmt: skip
        return ask + (
            '<form method="post" action="/files" enctype="multipart/form-data" autocomplete="off">'
            '<label for="files">Your CSV files</label><input id="files" type="file" name="files" accept=".csv" '
            'multiple required><p class="soft">Exports from HubSpot, Salesforce or Clay, or your own spreadsheet '
            "saved as CSV. You can choose several at once. The files stay on this computer.</p>"
            '<label for="dates">A date like 03/04/2026 means</label><select id="dates" name="dates">'
            '<option value="">Work it out for me</option><option value="mdy">March 4</option>'
            f'<option value="dmy">3 April</option></select>{stop}'
            '<p><button class="go">Read my files</button></p></form>')  # fmt: skip
    return ask


def found(crm: str, when: str, counts: Mapping[str, int], pairs: int, fixes: Sequence[Mapping[str, str]],
          left_out: Sequence[str] = ()) -> str:  # fmt: skip
    """Step 2: what the read found."""
    rows = "".join(f"<tr><td>{text(r['record'])}</td><td>{cell(r['name']) if r['name'] else cell(r['record_id'])}</td>"
                   f"<td>{cell(r['problem'])}</td></tr>" for r in fixes[:10])  # fmt: skip
    table = (f"<table><tr><th>Record</th><th>Name or number</th><th>What is wrong</th></tr>{rows}</table>"
             f'<p class="soft">Showing {min(10, len(fixes))} of {len(fixes)}. '
             '<a href="/file/records_to_fix.csv">Download the full list</a></p>') if fixes else ""  # fmt: skip
    more = "" if crm == csv_desk.CRM else (
        '<p class="soft">Duplicate contacts and deals are looked for once cleaning is turned on for this CRM.'
        + f" {salesforce.NO_DEALS}." * (crm == salesforce.NAME) + "</p>")  # fmt: skip
    more = "".join(f'<p class="note"><b>{html.escape(x)}.</b></p>' for x in left_out) + more
    return (f"<p>Read from {work.NAMES[crm]} on {html.escape(when)}: {counts['accounts']} companies, "
            f"{counts['contacts']} contacts and {counts['opportunities']} deals.</p>"
            f"<p><b>{pairs}</b> possible duplicates. "
            f"<b>{len(fixes)}</b> records with something missing or wrong.</p>{more}{table}")  # fmt: skip


def look_alikes(n: int) -> str:
    return (f'<p class="soft">{n} more pair(s) of rows look alike, but one row can\'t hold what both say, '
            f'so both stay. <a href="/file/{csv_desk.ALIKE}">See why for each</a></p>')  # fmt: skip


def _value(field: str, value: Any) -> str:
    raw = "" if value is None else str(value)
    raw = raw.split("=", 1)[1] if field == "segment_id" and "=" in raw else raw
    return raw.rsplit(":", 1)[1] if field == "owner_id" and ":" in raw else raw


def anchor(p: worklist.Proposal) -> str:
    return "q-" + work.seen(p)[:16]


def _form(p: worklist.Proposal, inside: str, choices: Sequence[tuple[str, str]]) -> str:
    on = ' class="picked" aria-pressed="true"'
    buttons = "".join(f'<button name="answer" value="{v}"{on if v == p.decision else ""}>{label}</button>'
                      for v, label in choices)  # fmt: skip
    return (f'<form method="post" action="/answer" autocomplete="off"><input type="hidden" name="id" '
            f'value="{html.escape(p.id)}"><input type="hidden" name="seen" value="{work.seen(p)}">{inside}{buttons}'
            "</form>")  # fmt: skip


def pair(p: worklist.Proposal, keep: Mapping[str, Any], gone: Mapping[str, Any]) -> str:
    """One question: the record that stays, the one that goes into it, and what is left after."""
    d = p.details
    if p.record != "company":
        return _twin(p)
    keep = {**keep, "name": p.name, "domain": d["keep_domain"]}
    gone = {**gone, "name": p.merge_name, "domain": d["merge_domain"]}
    lines = []
    for label, name in FIELDS:
        a, b = _value(name, keep.get(name)), _value(name, gone.get(name))
        if not a and not b:
            continue
        lost = f'{text(b)} <span class="lost">(not kept)</span>' if a and b and a != b else text(b)
        lines.append(f"<tr><th>{label}</th><td>{text(a)}</td><td>{lost}</td><td>{text(a or b)}</td></tr>")
    for label, name in (("Contacts", "contacts"), ("Deals", "deals")):
        a, b = d[f"keep_{name}"], d[f"merge_{name}"]
        both = str(int(a) + int(b)) if a.isdecimal() and b.isdecimal() else ""
        lines.append(f"<tr><th>{label}</th><td>{text(a)}</td><td>{text(b)}</td><td>{text(both)}</td></tr>")
    hint = "Looks safe" if p.suggestion == "merge" else "Check first"
    return (f'<p id="{anchor(p)}"><b>{hint}:</b> {text(p.why)}.</p><table><tr><td></td><th>This one stays</th><th>This '
            f"one goes into it</th><th>After merging</th></tr>{''.join(lines)}<tr><th>Record number</th>"
            f"<td>{text(p.record_id)}</td><td>{text(p.merge_record_id)}</td><td>{text(p.record_id)}</td></tr></table>"
            + _form(p, "", (("yes", "Same company: merge"), ("no", "Different: keep both"), ("not sure", "Not sure"),
                            ("swap", "Keep the other one instead"))))  # fmt: skip


def _twin(p: worklist.Proposal) -> str:
    """The same for two people or two deals, by what tells them apart."""
    hint, d = "Looks safe" if p.suggestion == "merge" else "Check first", p.details
    who = "person" if p.record == "contact" else p.record
    return (f'<p id="{anchor(p)}"><b>{hint}:</b> {text(p.why)}.</p><table><tr><td></td><th>This one stays</th><th>This '
            f"one goes into it</th></tr><tr><th>Name</th><td>{text(p.name)}</td><td>{text(p.merge_name)}</td></tr><tr>"
            f"<th>Known by</th><td>{text(d['keep_about'])}</td><td>{text(d['merge_about'])}</td></tr><tr><th>Record "
            f"number</th><td>{text(p.record_id)}</td><td>{text(p.merge_record_id)}</td></tr></table>"
            + _form(p, "", (("yes", f"Same {who}: merge"), ("no", "Different: keep both"), ("not sure", "Not sure"),
                            ("swap", "Keep the other one instead"))))  # fmt: skip


def detail(p: worklist.Proposal) -> str:
    """One empty or messy value, and a box for the right one. A guess is asked about in words, never filled in."""
    now = f"Now: {text(p.value_now)}. " if p.value_now else ""
    box = (f'<label for="{anchor(p)}">{text(p.field)}</label><input id="{anchor(p)}" name="change_to" type="text" '
           f'value="{html.escape(p.change_to)}"> ')  # fmt: skip
    why, choices = p.why.split(": ")[0], [("yes", "Use this value")]
    if p.guess:
        hint = p.why.partition("(")[2].rpartition(")")[0]
        why = f"Is it {p.guess}? We are not sure: {hint}"
        choices = [("guess", f"Yes, it is {text(p.guess)}"), ("yes", "Use what I typed")]
    said = text(why[:1].upper() + why[1:])
    return (f'<div class="card"><h3>{text(p.name or p.record_id)}</h3><p class="soft">{text(p.record)} '
            f"{text(p.record_id)}. {now}{said}.</p>"
            + _form(p, box, (*choices, ("no", "Leave it as it is"), ("not sure", "Not sure")))
            + "</div>")  # fmt: skip


def in_bulk(some: Mapping[str, Sequence[worklist.Proposal]]) -> str:
    """One button per kind of detail, with every value it says yes to, to answer them all at once."""
    out = ""
    for name, ps in some.items():
        rows = "".join(f"<tr><td>{text(p.name or p.record_id)}</td><td>{text(p.value_now)}</td>"
                       f"<td>{text(p.change_to)}</td><td>{text(p.why)}</td></tr>" for p in ps[:CELLS])  # fmt: skip
        more = f"<p>And {len(ps) - CELLS} more, in the list to download.</p>" if len(ps) > CELLS else ""
        out += (f'<div class="card"><h3>{text(name)}: {len(ps)} ready</h3><details><summary>See each one</summary>'
                f"<table><tr><th>Record</th><th>Now</th><th>After</th><th>Why</th></tr>{rows}</table>{more}</details>"
                f'<form method="post" action="/answer-all"><input type="hidden" name="field" '
                f'value="{html.escape(name)}">'
                f'<input type="hidden" name="seen" value="{work.seen_all(ps)}">'
                f'<button name="answer" value="yes">Use all {len(ps)}</button>'
                f'<button name="answer" value="no">Leave all {len(ps)} as they are</button></form></div>')  # fmt: skip
    return out


def groups(pairs: Sequence[worklist.Proposal]) -> list[list[worklist.Proposal]]:
    """Pairs that share a record, together, in the list's order: they are one question about one company
    or person."""
    root: dict[tuple[str, str], tuple[str, str]] = {}  # HubSpot numbers each kind of record on its own

    def top(key: tuple[str, str]) -> tuple[str, str]:
        while root.setdefault(key, key) != key:
            key = root[key]
        return key

    for p in pairs:
        root[top((p.record, p.merge_record_id))] = top((p.record, p.record_id))
    out: dict[tuple[str, str], list[worklist.Proposal]] = {}
    for p in pairs:
        out.setdefault(top((p.record, p.record_id)), []).append(p)
    return list(out.values())


# --- cleaning ---


def button(action: str, label: str, **fields: str) -> str:
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(v)}">' for k, v in fields.items())
    return f'<form method="post" action="{action}">{hidden}<button class="go">{html.escape(label)}</button></form>'


# What a person calls each key on the page, as pairs: these are labels, and no key is in them.
KEY_NAMES = dict((("token", "Cleaning key"), ("client_id", "Consumer key"), ("client_secret", "Consumer secret")))


def key_box(crm: str, asked: Iterable[str], *, load: bool = False) -> str:
    """A box for each thing that signs in to clean (or to load files), by its name in `KEY_NAMES`."""
    boxes = "".join(field(k, "Key that may make changes" if load and k == "token" else KEY_NAMES[k], secret=True)
                    for k in asked)  # fmt: skip
    where = f'<input type="hidden" name="load" value="{crm}">' if load else ""
    return (f'<form method="post" action="/key" autocomplete="off">{where}{boxes}'
            f'<p class="soft">{"Loading files" if load else "Cleaning"} needs the {work.NAMES[crm]} key that may make '
            "changes. It is held until you close this page, which never saves it.</p><button>Use this key</button>"
            "</form>")  # fmt: skip


def result(crm: str, last: work.Last, *, key: bool, asked: Iterable[str] = ()) -> str:
    """What the last cleanup did, from the journal. `key`: the cleaning key is here, to check it with."""
    check = button("/check", "Check what happened", run=last.run_id) if key else key_box(crm, asked)
    if last.open:
        return message(f"The last cleanup of {work.NAMES[crm]} was cut off before it finished. Check what it did "
                       "before anything else.", bad=True) + check  # fmt: skip
    counts = "".join(f"<tr><td>{word.removesuffix(', run --check')}</td><td>{n}</td></tr>"
                     for status, word in cleanup.OUTCOMES.items()
                     if status not in ("declined", "blocked")
                     and (n := last.fixes.get(status, 0) + last.merges.get(status, 0)))  # fmt: skip
    look = message(f"{last.unsettled} change(s) need a look. If {work.NAMES[crm]} never answered, wait "
                   f"{wb.SETTLE_MINUTES} minutes, then check.", bad=True) + check if last.unsettled else ""
    if last.rest:
        seen = "".join(f'<li><a href="{html.escape(page)}" rel="noreferrer">{text(name)}</a></li>'
                       for name, page in last.pages[:LISTED])  # fmt: skip
        look += (f"<h3>{last.rest} merge{'s' * (last.rest != 1)} still to do</h3>"
                 f"<p>Open what was merged in {work.NAMES[crm]}, and see whether it is as you want it.</p>"
                 f"<ul>{seen}</ul>"
                 + (button("/go-on", f"Go on with the other {last.rest}", run=last.run_id) if key else
                    key_box(crm, asked)))  # fmt: skip
    return (f"<h3>The last cleanup</h3><table><tr><th>What happened</th><th>Changes</th></tr>{counts}</table>{look}"
            f'<p><a href="/file/{cleanup.RESULT_CSV}">What happened to each change</a>, '
            f'<a href="/file/{cleanup.BEFORE_CSV}">the records before</a> and '
            f'<a href="/file/{cleanup.LIVE_CSV}">the records after</a></p>')  # fmt: skip


def doing(crm: str, merges: Mapping[str, int], changes: int) -> str:
    """What the last button says it does, in full."""
    if crm == csv_desk.CRM:
        return "Make these my clean files"
    parts = [f"merge {n} pair{'s' * (n != 1)} of {cleanup.PLURAL[obj]}" for obj, n in merges.items()]
    parts += [f"change {changes} value{'s' * (changes != 1)}"] * bool(changes)
    return f"Permanently {desk.listed(parts)} in {work.NAMES[crm]}"


STOP = '<p><a class="button" href="/">Stop, change nothing</a></p>'


LISTED = 500  # merges shown on the screen; with more, the doubtful ones come first and a file has them all
CELLS = 500  # changed cells shown on the screen; more would make it too slow to scroll, and the list has them all


def copies(names: Sequence[str], folder: str) -> str:
    links = ((html.escape(urlencode({"in": folder, "name": n}, errors="replace")), text(n)) for n in names)
    return "<ul>" + "".join(f'<li><a href="/copy?{where}">{n}</a></li>' for where, n in links) + "</ul>"


def clean_files(names: Mapping[str, Sequence[str]], *, old: str = "") -> str:
    """What a cleanup of CSV files left: the clean copies first, then everything the originals held. `old`: the run,
    when files were brought in after it."""
    gone = names[csv_desk.TAKEN]
    head, use = "Your clean files", ("Use the clean ones from now on, and bring them in above next month. If they came "
                                     "from a CRM, it still has every record it had.")  # fmt: skip
    if old:
        day = datetime.strptime(old[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).astimezone().strftime("%B %d, %Y")
        head, use = f"From your last cleanup, {day}", "These don't have what you brought in after that."
    out = (f"<h3>{head}</h3>{copies(names[csv_desk.CLEAN], csv_desk.CLEAN)}<p>Your own files were not "
           f"changed. {use}</p><h3>Nothing was thrown "
           f'away</h3><p><a href="/file/{cleanup.AFTER_CSV}">Every value that changed</a> and '
           f'<a href="/file/{cleanup.RESULT_CSV}">what happened to each answer</a>. Your files as they were:</p>'
           f"{copies(names[csv_desk.BEFORE], csv_desk.BEFORE)}")  # fmt: skip
    return out + (f"<p>The rows left out, because another row holds the same company, person or deal:</p>"
                  f"{copies(gone, csv_desk.TAKEN)}" if gone else "")  # fmt: skip


def confirm(r: work.Ready, c: desk.Confirmation, after: Sequence[Mapping[str, object]],
            names: Mapping[str, Sequence[str]]) -> str:  # fmt: skip
    """The first of the approver's two screens: everything that will change."""
    fixes = "".join(f"<tr><td>{text(x['name'] or x['record_id'])}</td><td>{text(x['field'])}</td>"
                    f"<td>{text(x['before'])}</td><td>{text(x['after'])}</td></tr>"
                    for x in c.corrections[:CELLS])  # fmt: skip
    gone = [x for x in after if x["value_replaced"] and x["from_record_id"] not in (x["record_id"], "")]
    lost = "".join(f"<tr><td>{text(x['name'])}</td><td>{text(x['field'])}</td><td>{text(x['value_after'])}</td>"
                   f"<td>{text(x['value_replaced'])}</td></tr>" for x in gone[:CELLS])  # fmt: skip
    changed = [x for x in after if x["what"] == "cell"]
    cells = "".join(f"<tr><td>{text(x['name'])}</td><td>{text(x['field'])}</td><td>{text(x['value_replaced'])}</td>"
                    f"<td>{text(x['value_after'])}</td></tr>" for x in changed[:CELLS])  # fmt: skip
    body = (f"<p>These are the clean copies. Your own files are not changed.</p>"
            f"{copies(names[csv_desk.DRAFT], csv_desk.DRAFT)}" if names else
            f"<p>This changes {work.NAMES[r.crm]} account <b>{text(c.account)}</b>.</p>")  # fmt: skip
    if c.merges:
        first = c.merges if len(c.merges) <= LISTED else sorted(c.merges, key=lambda m: desk.DOUBT not in m)[:LISTED]
        body += ("<h3>Records that become one</h3><ul>"
                 + "".join(f"<li>{text(m, WARNING)}</li>" for m in first) + "</ul>")  # fmt: skip
        if c.listed:
            more = f"And {len(c.merges) - LISTED} more. " if len(c.merges) > LISTED else ""
            body += f'<p>{more}<a href="/file/{desk.PLANNED}">Every merge in one list</a>, for a spreadsheet.</p>'
    if lost:
        body += ("<h3>Values that will not be kept</h3><table><tr><th>Record</th><th>Detail</th><th>Stays</th>"
                 f"<th>Not kept</th></tr>{lost}</table>")  # fmt: skip
        if len(gone) > CELLS:
            body += f"<p>And {len(gone) - CELLS} more, all in the records after, below.</p>"
    if cells:
        body += ("<h3>Every cell that changes</h3><table><tr><th>Where</th><th>Column</th><th>Now</th><th>After</th>"
                 f"</tr>{cells}</table>")  # fmt: skip
        if len(changed) > CELLS:
            body += f"<p>And {len(changed) - CELLS} more, all in the list below.</p>"
    if fixes:
        body += ("<h3>Values that change</h3><table><tr><th>Record</th><th>Detail</th><th>Now</th><th>After</th></tr>"
                 f"{fixes}</table>")  # fmt: skip
        if len(c.corrections) > CELLS:
            body += f"<p>And {len(c.corrections) - CELLS} more, all in the records after, below.</p>"
    if r.blocked:
        body += ("<h3>Not merged, although you said yes</h3><ul>"
                 + "".join(f"<li>{text(a)}: {text(why, WARNING)}</li>" for a, why in r.blocked) + "</ul>")  # fmt: skip
    if r.left_out:
        body += ("<h3>Not changed, although you said yes</h3><ul>"
                 + "".join(f"<li>{text(x, WARNING)}</li>" for x in r.left_out) + "</ul>")  # fmt: skip
    if r.waiting:
        body += (f'<p class="note">{r.waiting} more merge(s) with a yes wait for the next cleanup. After this '
                 "one, read your CRM in again and clean once more: your answers are kept.</p>")  # fmt: skip
    saved = (f'<p>Your files as they are now are saved too. <a href="/file/{cleanup.AFTER_CSV}">Every value that '
             "differs</a> is in one list, with the old and the new.</p>" if names else
             f'<p>Both copies are saved on this computer: <a href="/file/{cleanup.BEFORE_CSV}">the records before</a> '
             f'and <a href="/file/{cleanup.AFTER_CSV}">the records after</a>.</p>')  # fmt: skip
    ask = f"{text(c.approver)} approved this. To start it, type your full name" if c.reviewed else (
        "If you have read this and may approve it, type your full name")
    return (f'<div class="step"><h2>Look over every change</h2>{body}{saved}'
            f'<form method="post" action="/approve" autocomplete="off"><input type="hidden" name="digest" '
            f'value="{c.digest}">{field("name", ask)}'
            f'<p class="soft">This records who {"started it" if c.reviewed else "said yes"}. It does not '
            f'prove who is typing.</p><button class="go">Go on</button></form>{STOP}</div>')  # fmt: skip


def sure(r: work.Ready, c: desk.Confirmation) -> str:
    """The second: what is permanent, and the words to type."""
    lines = "".join(f"<li>{text(line, WARNING)}</li>" for line in c.warning)
    if any(csv_desk.LOOK in line for line in c.warning):
        lines += f'<li><a href="/file/{csv_desk.LOOK}">Every row to look at</a>, in full.</li>'
    trial = (f'<p class="note">We suggest a small trial first. Type {html.escape(c.trial)} instead, and only '
             f"{desk.TRY} merges are made. Look at them in your CRM, then go on with the rest from this page. You can "
             "try any number, or skip this.</p>") if c.trial else ""  # fmt: skip
    return (f'<div class="step"><h2>Are you sure?</h2><ul>{lines}</ul>{trial}<p><b>Nothing has changed yet.</b></p>'
            f'<form method="post" action="/clean" autocomplete="off"><input type="hidden" name="digest" '
            f'value="{c.digest}">{field("phrase", f"To go ahead, type {html.escape(c.phrase)}")}<p>'
            f'<button class="danger">{doing(r.crm, c.pairs, len(c.corrections))}</button></p></form>{STOP}</div>')
