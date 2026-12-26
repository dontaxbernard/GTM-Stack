"""What emailing people from CSV files needs beyond the import: which files the last one read, ids that stay the same
from one file to the next, and each person's address and opt-out, read again from the files when they are emailed.

The warehouse holds only a hash of each address, so the files are the one place an address can come from. `remember`
keeps their paths and SHA-256 beside the warehouse (`import.json`), and `recipients` refuses when one has changed or
moved since: what a person approves must be what was imported.

An import names a record by its file and row (`leads-row-12`), which the next `leads.csv` uses for someone else. A
message goes out once per id, ever, so for outbound a person is known by their address's hash and a company by its
website and name (`stable`). Printed lines give the row as well (`naming`).
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from gtm_stack import crm
from gtm_stack.crm import csv_files, person_ids
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.quality import dedupe

Tables = dict[str, list[dict[str, Any]]]
RECORD = "import.json"
AGAIN = "run `make csv-import` again"
# Squashed headers of a column that says who may not be emailed. Any answer in it but a plain no is a yes, so a date
# someone unsubscribed, or a word nobody foresaw, leaves that person out.
OPT_OUT = re.compile(r"optout|optedout|optingout|unsubscribe|do(no|n)t(e?mail|contact)|suppress|^dn[ce]$")
# And of one that says who may: here anything but a yes (or a date) leaves them out, and an empty cell says nothing.
OPT_IN = re.compile(r"optin|optedin|consent|^(is)?subscribed$")
YES = re.compile(r"y|yes|true|t|x|(opt(ed)?.?in|subscribed|confirmed|granted|double)\b.*|[1-9].*", re.DOTALL)
NO = frozenset({"no", "n", "false", "f", "0", "0.0", "n/a", "#n/a", "none", "null", "-", "--"})
# A cell that says so by itself, under any header: `Do not contact - legal`.
SAYS_SO = re.compile(
    r"(has)?(unsubscribe|not(currently)?subscribed|optedout|optout|do(no|n)t(e?mail|contact)|suppressed)"
)
# Addresses in any text, whatever stands around them: `ana@birch.example|bob@birch.example.` No mailbox name is over 64
# characters; without that bound, one long unbroken note takes the square of its length to read.
IN_TEXT = re.compile(r"[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# What a spreadsheet leaves where a formula failed. As an email's text it is an empty cell.
FAILED = re.compile(r"#(n/a|name\?|ref!|value!|div/0!|num!|null!|spill!|calc!|error!)", re.IGNORECASE)
# A person's yes to an address that is not on its company website's domain: that address's domain, typed here.
# It names the domain, so a yes can't carry over to whoever's address ends up on that row.
CONFIRMED = "Confirmed Email Domain"
# What a person looked at in a LinkedIn text and found fine (`outbound.pitch`). The column may be missing.
CHECKED = "LinkedIn Copy Checked"
SITE = ""  # in `cells`, how a person's address fits their website: "same", "confirmed", "other" or "none" (no website)
# Squashed headers of a person's whole name, best first; a first and a last name side by side do as well.
NAMES = ("contactname", "fullname", "personname", "leadname", "prospectname", "name")
ROW_ID = re.compile(r"csv:[0-9a-f]{16}(?![0-9a-f])")


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def remember(folder: Path, files: Sequence[Path], mapping: Path | None, fields: fieldmap.Mapping_, at: str) -> None:
    """Keep what this import read, so an email can be sent from the same files."""
    (folder / RECORD).write_text(json.dumps({
        "made_at": at, "files": [{"path": str(p.resolve()), "sha256": _digest(p.read_bytes())} for p in files],
        "mapping": str(mapping.resolve()) if mapping else None, "fields": fields.digest(),
    }, indent=2) + "\n", encoding="utf-8")  # fmt: skip


def last(folder: Path) -> dict[str, Any] | None:
    """The last import's record, or None when there is none (or it was made before this record was kept)."""
    try:
        record: dict[str, Any] = json.loads((folder / RECORD).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record


def fingerprint(folder: Path) -> str:
    """Says whether two imports read the same files the same way."""
    record = last(folder) or {}
    return _digest(json.dumps([[f["sha256"] for f in record.get("files", [])], record.get("fields")]).encode())


def stable(tables: Tables, in_a_deal: Callable[[Sequence[Mapping[str, Any]]], set[str]]) -> Tables:
    """The import's tables with ids that a later file can't reuse; `row` keeps the import's own id. Two companies with
    one website and name are one, and so are two contacts with one address: the one at a company `in_a_deal` is kept,
    so a customer is never mailed as a prospect from another row. A deal counts for every company on its website."""
    accounts = {a["account_id"]: _id(f"{a['domain']}|{a['name'].lower()}" if a["domain"] or a["name"] else
                                     a["account_id"]) for a in tables["accounts"]}  # fmt: skip
    out: Tables = {}
    for table, rows in tables.items():
        out[table] = [r | ({"account_id": accounts.get(r["account_id"], r["account_id"])} if "account_id" in r else {})
                      for r in rows]  # fmt: skip
    companies: dict[str, dict[str, Any]] = {}
    for a, old in zip(out["accounts"], tables["accounts"], strict=True):
        companies.setdefault(a["account_id"], a | {"row": old["account_id"]})
    out["accounts"] = list(companies.values())
    sites = defaultdict(list)
    for a in out["accounts"]:
        if site := dedupe.base_domain(a["domain"]):
            sites[site].append(a["account_id"])
    same = {i: ids for ids in sites.values() for i in ids}
    out["opportunities"] = [o | {"account_id": i} for o in out["opportunities"]
                            for i in same.get(o["account_id"], [o["account_id"]])]  # fmt: skip
    deals = in_a_deal(out["opportunities"])
    people: dict[str, dict[str, Any]] = {}
    for c in sorted(out["contacts"], key=lambda c: (c["account_id"] not in deals, not c["account_id"])):
        if IN_TEXT.search(c["role"] or ""):  # an address typed among the job titles is not for a plan
            c["role"] = None
        people.setdefault(c["email_hash"], c | {"contact_id": f"csv:{c['email_hash'][:16]}", "row": c["contact_id"]})
    out["contacts"] = sorted(people.values(), key=lambda c: c["contact_id"])
    return out


def _id(text: str) -> str:
    return f"csv:{_digest(text.encode())[:16]}"


def naming(say: Callable[[str], None], tables: Tables) -> Callable[[str], None]:
    """`say`, with the file and row after each id, so a person can find the record a line is about. Not for an
    email's own text, which must be shown as it goes out."""
    rows = {a["account_id"]: a["row"] for a in tables["accounts"]}
    rows |= {c["contact_id"]: c["row"] for c in tables["contacts"]}

    def named(line: str) -> None:
        say(ROW_ID.sub(lambda m: f"{m[0]} ({rows[m[0]].removeprefix('csv:')})" if m[0] in rows else m[0], line))

    return named


def opted_out(header: Sequence[str], cells: Sequence[str]) -> bool:
    """Whether a row says its person may not be emailed."""
    return any(holds(csv_files.squash(h), cell) for h, cell in zip(header, cells, strict=False))


def holds(name: str, cell: str, no: re.Pattern[str] = OPT_OUT) -> bool:
    """Whether one cell, under this squashed header, says not to contact them. `no`: the headers where a yes does."""
    value = cell.strip().lower()
    if not value:
        return False
    if no.search(name):
        return value not in NO
    return bool((OPT_IN.search(name) and not YES.fullmatch(value)) or SAYS_SO.match(csv_files.squash(value)))


def _hashes(texts: Sequence[str]) -> set[str]:
    return {str(crm.hashed_email(a)) for t in texts if "@" in t
            for a in (*IN_TEXT.findall(t), *csv_files.ADDRESS.findall(t))}  # fmt: skip


def _said(cell: str) -> str:
    text = cell.replace("\r\n", "\n").strip()
    return "" if text.lower() in csv_files.EMPTY or FAILED.fullmatch(text) else text


def _on_site(row: csv_files.Row, email: str) -> str:
    host, site = email.rsplit("@", 1)[1].lower(), dedupe.base_domain(row.site())
    if site is None:
        return "none"
    if dedupe.base_domain(host) == site:
        return "same"
    keys = [csv_files.squash(h) for h in row.file.header]
    at = keys.index(csv_files.squash(CONFIRMED)) if csv_files.squash(CONFIRMED) in keys else len(row.cells)
    typed = "".join(row.cells[at : at + 1]).strip().lower()
    return "confirmed" if typed.removeprefix("@") == host else "other"


def unchanged(file: Path, sha256: str) -> bool:
    try:
        return _digest(file.read_bytes()) == sha256
    except OSError:
        return False


def imported(folder: Path) -> Iterator[csv_files.File]:
    """The files of the last import, read again; refused when one, or the mapping, is not what was imported."""
    record = last(folder)
    if record is None:
        raise crm.ImportFailed("bad_file", f"no record of the CSV files imported: {AGAIN}")
    path = Path(record["mapping"]) if record["mapping"] else None
    fields = fieldmap.load(path, "csv")
    if fields.digest() != record["fields"]:
        raise crm.ImportFailed("bad_file", f"the mapping file changed since the CSV import: {AGAIN}")
    csv.field_size_limit(csv_files.MAX_CELL)
    for kept in record["files"]:
        file = Path(kept["path"])
        if not unchanged(file, kept["sha256"]):
            raise crm.ImportFailed("bad_file", f"{file.name} changed or moved since the CSV import: {AGAIN}")
        yield csv_files.read(file, fields)


def off_site(folder: Path) -> set[str]:
    """The people, by their address's hash, whose work address is not on their own row's website and whose row doesn't
    confirm it. Webmail says nothing either way, so it isn't here."""
    fits: dict[str, set[str]] = defaultdict(set)
    for f in imported(folder):
        for number, cells in f.rows:
            row = csv_files.Row(f, number, cells)
            if (email := csv_files.first_email(row)) and dedupe.base_domain(email):
                fits[str(crm.hashed_email(email))].add(_on_site(row, email))
    return {person for person, found in fits.items() if "other" in found and not found & {"same", "confirmed"}}


def cells(folder: Path, columns: Sequence[str], together: Sequence[str] = ()) -> dict[str, dict[str, set[str]]]:
    """What the last import's files hold in these columns for each person, by their address's hash: every different
    value over all their rows, since one person listed twice must not be emailed from whichever row came first.
    `together`: columns that belong to one row (an email's parts); a row that fills some leaves the others empty, not
    unsaid, and says under `SITE` whether the person's address is on its own website's domain."""
    out: dict[str, dict[str, set[str]]] = defaultdict(lambda: {c: set() for c in columns})
    missing = set(columns) - {CHECKED}
    for f in imported(folder):
        keys = [csv_files.squash(h) for h in f.header]
        at = {c: keys.index(k) for c in columns if (k := csv_files.squash(c)) in keys}
        if twice := [c for c in at if keys.count(csv_files.squash(c)) > 1]:
            raise crm.ImportFailed("bad_file", f"{f.name} has two columns named {twice[0]}: rename one and {AGAIN}")
        missing -= set(at)
        if set(at) & set(together) and "domain" not in f.columns:
            raise crm.ImportFailed("bad_file", f"{f.name} has no Website column, so nothing shows whose address each "
                                   f"row holds: add it and {AGAIN}")  # fmt: skip
        for number, row in f.rows:
            line = csv_files.Row(f, number, row)
            if (email := csv_files.first_email(line)) is not None:
                person = out[str(crm.hashed_email(email))]
                said = {c: v for c, i in at.items() if i < len(row) and (v := _said(row[i]))}
                if any(c in said for c in together):
                    said = dict.fromkeys(together, "") | said | {SITE: _on_site(line, email)}
                for c, v in said.items():
                    person.setdefault(c, set()).add(v)
    if missing:
        raise crm.ImportFailed("bad_file", f"no file has a column named {', '.join(sorted(missing))}: add it and "
                               f"{AGAIN}")  # fmt: skip
    return dict(out)


def _ids(f: csv_files.File, cells: Sequence[str], numbers: Sequence[str] = ()) -> set[person_ids.Id]:
    row = zip(map(csv_files.squash, f.header), cells, strict=False)
    return person_ids.of(row, [csv_files.squash(n) for n in numbers])


def ids(folder: Path, numbers: Sequence[str] = ()) -> dict[str, set[person_ids.Id]]:
    """The phone numbers and LinkedIn pages beside each address in the last import's files (`person_ids`).
    `numbers`: columns that hold one whatever they are called."""
    out: dict[str, set[person_ids.Id]] = defaultdict(set)
    for f in imported(folder):
        for number, row in f.rows:
            if (email := csv_files.first_email(csv_files.Row(f, number, row))) is not None:
                out[email] |= _ids(f, row, numbers)
    return dict(out)


def people(path: Path, fields: fieldmap.Mapping_) -> set[str]:
    """Everyone in one file, by their address's hash."""
    f = csv_files.read(path, fields)
    found = (csv_files.first_email(csv_files.Row(f, number, row)) for number, row in f.rows)
    return {str(crm.hashed_email(email)) for email in found if email is not None}


def _named(f: csv_files.File) -> Callable[[Sequence[str]], str]:
    """How to read a person's name off this file's rows."""
    keys = [csv_files.squash(h) for h in f.header]
    whole = [i for n in NAMES for i, k in enumerate(keys) if k == n and i not in f.columns.get("name", ())]
    parts = [keys.index(k) for k in ("firstname", "lastname") if k in keys]

    def name(row: Sequence[str]) -> str:
        said = [row[i].strip() for i in whole if i < len(row)]
        said.append(" ".join(row[i].strip() for i in parts if i < len(row)).strip())
        return next(filter(None, said), "")

    return name


def names(folder: Path) -> dict[str, set[str]]:
    """Each person's name in the last import's files, by their address's hash, to check that a text or a LinkedIn page
    is theirs (`outbound.names`). Read when it is needed and never kept: the warehouse holds no names of people."""
    out: dict[str, set[str]] = defaultdict(set)
    for f in imported(folder):
        named = _named(f)
        for number, row in f.rows:
            email = csv_files.first_email(csv_files.Row(f, number, row))
            if email is not None and (name := named(row)):
                out[str(crm.hashed_email(email))].add(name)
    return dict(out)


@dataclass
class People:
    """What the last import's files say about the people in them, for a list a person works from. Read when it is
    needed and never kept."""

    known: dict[str, crm.Recipient] = field(default_factory=dict)  # by the hash of their address, or of a number
    # The hashes of the address and numbers on each row that says not to contact them, in any column. One that only
    # says not to email is not here: they may be called.
    stopped: set[str] = field(default_factory=set)
    closed: set[str] = field(default_factory=set)  # names and websites of companies whose own row says so


def everyone(folder: Path) -> People:
    out = People()
    for f in imported(folder):
        keys, named = [csv_files.squash(h) for h in f.header], _named(f)
        firsts = [keys.index("firstname")] if "firstname" in keys else []
        phones = [i for i, k in enumerate(keys) if person_ids.PHONE.search(k) and not person_ids.MAIN_LINE.search(k)]
        out.stopped |= _hashes([c for cells in f.left for c in cells])  # rows that couldn't be read, as in `recipients`
        for number, cells in f.rows:
            row = csv_files.Row(f, number, cells)
            said_no = opted_out(f.header, cells)
            if f.has == ("companies",):
                if said_no:
                    out.closed |= {dedupe.split_name(row.company() or "")[0], dedupe.base_domain(row.site()) or ""}
                continue
            email = csv_files.first_email(row) or ""
            numbers = {person_ids.digest(i) for i in _ids(f, cells) if i[0] == "phone"}
            ids = {str(crm.hashed_email(email))} if email else numbers
            if said_no and (row.said_no("do_not_call") or not row.said_no("email_opt_out")):
                out.stopped |= ids | numbers
            phone = next((cells[i].strip() for i in phones if i < len(cells) and person_ids.phone_keys(cells[i])), "")
            now = crm.Recipient(email, False, named(cells), "".join(cells[i].strip() for i in firsts if i < len(cells)),
                                phone)  # fmt: skip
            for i in ids:  # someone listed twice: the first row that says each thing
                old = out.known.get(i, now)
                out.known[i] = crm.Recipient(old.email, False, old.name or now.name, old.first or now.first,
                                             old.phone or now.phone)  # fmt: skip
    out.closed.discard("")
    return out


def recipients(folder: Path, wanted: Sequence[Mapping[str, Any]], accounts: Sequence[Mapping[str, Any]], *,
               no_column: bool = False, numbers: Sequence[str] = ()) -> dict[str, crm.Recipient]:  # fmt: skip
    """The address and opt-out of each `wanted` contact by id, from the files of the last import. An opt-out in any
    file counts: for every address on its row and every row with the same phone number (`numbers`: columns that hold
    one) or LinkedIn page, or, on a company's own row, for everyone at the company. A row the
    import couldn't read counts as one, since its cells may be in the wrong columns. Refused when a wanted address is
    only in files that have no opt-out column, unless a person says nobody in them asked to stop (`no_column`)."""
    found: dict[str, str] = {}
    out, asked, silent = set[str](), set[str](), dict[str, str]()
    theirs, stopped = defaultdict[str, set[person_ids.Id]](set), set[person_ids.Id]()
    companies = set[str]()  # names and websites that opted out as a company
    for f in imported(folder):
        out |= _hashes([c for cells in f.left for c in cells])
        has_column = any(OPT_OUT.search(csv_files.squash(h)) for h in f.header)
        for number, cells in f.rows:
            row = csv_files.Row(f, number, cells)
            first = csv_files.first_email(row)
            hashes = _hashes([cells[i] for i in f.columns.get("email", ()) if i < len(cells)])
            if opted_out(f.header, cells):
                out |= _hashes(cells)
                if f.has == ("companies",):
                    companies |= {dedupe.split_name(row.company() or "")[0], dedupe.base_domain(row.site()) or ""}
                else:
                    stopped |= _ids(f, cells, numbers)
            if has_column:
                asked |= hashes
            else:
                silent |= dict.fromkeys(hashes, f.name)
            if first is not None:
                found.setdefault(str(crm.hashed_email(first)), first)
                theirs[str(crm.hashed_email(first))] |= _ids(f, cells, numbers)
    companies.discard("")
    at = {a["account_id"]: {dedupe.split_name(a["name"])[0], dedupe.base_domain(a["domain"])} for a in accounts}
    hashed = {c["contact_id"]: c["email_hash"] for c in wanted}
    unsaid = sorted({silent[h] for h in hashed.values() if h in silent and h not in asked | out})
    if unsaid and not no_column:
        raise crm.ImportFailed("no_opt_out", f"{', '.join(unsaid)} has no opt-out column, so nothing shows who asked "
                               "not to be emailed: add an Unsubscribed column (yes or no) and import again, or, if "
                               "nobody in it ever asked, add --no-opt-out-column")  # fmt: skip
    return {c["contact_id"]: crm.Recipient(found[h], bool(_hashes([found[h]]) & out or theirs[h] & stopped
                                                                or at[c["account_id"]] & companies))
            for c in wanted if (h := c["email_hash"]) in found}  # fmt: skip


def age_ok(record: Mapping[str, Any], oldest: datetime) -> bool:
    return bool(datetime.fromisoformat(str(record["made_at"])) >= oldest)
