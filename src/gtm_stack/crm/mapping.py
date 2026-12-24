"""A company's own CRM fields: which CRM property fills each warehouse field, deal stage names and segments.

Optional, one TOML file per company (`make crm-sync CRM=hubspot MAPPING=crm-mapping.toml`):

    [hubspot.fields]                       # warehouse field = CRM properties, the first non-empty one wins
    industry = ["industry", "clay_industry"]          # Clay writes its enrichment into CRM properties
    employees = ["numberofemployees", "clay_employee_count"]

    [hubspot.stages]                       # an open deal's stage id -> the name the warehouse keeps
    appointmentscheduled = "Discovery"

    [hubspot.segments]                     # an industry value -> a segment, kept as `vertical=<name>`
    COMPUTER_SOFTWARE = "saas"

    [salesforce.fields]
    loss_reason = ["Loss_Reason__c"]

Outbound reads two kinds of field no CRM has as standard, so both are empty until a mapping names them:

    [hubspot.fields]
    funding_at = ["clay_last_funding_date"]   # a date: when the company last raised (a funding signal)
    hiring_at = ["clay_hiring_signal_date"]   # likewise hiring, usage and onchain (`usage_at`, `onchain_at`)
    verified_at = ["clay_email_verified_at"]  # a contact: when its email was last verified

Where the signals were read can be named too. A page that is not on the company's own website may be about another
company with the same name, so those signals are left out until a person opens it and types its site (`news.example`)
in the second field:

    signal_source = ["clay_funding_link"]
    signal_confirmed = ["funding_link_site_checked"]

CSV files take the same sections under `[csv]`, with column headers in place of property names.

A signal field's value must be a date or time; the account gets one signal of that kind, seen at that time.

Property names are checked against each CRM's naming rules before they reach a request, so a mapping file can
never change what a query does, only which fields it reads. Names are not checked against the CRM's schema:
HubSpot leaves a property it doesn't know out of its reply, so `hits` counts the records that gave each property a
value, and the sync names any mapped property that gave none.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Outbound's signal kinds, each read from a date field on the account (see the module docstring).
SIGNALS = {"funding": "funding_at", "hiring": "hiring_at", "usage": "usage_at", "onchain": "onchain_at"}
# The page an account's signals were read on, and the site a person typed after checking it (`crm.unproven`).
SOURCE = ("signal_source", "signal_confirmed")
EMPTY: dict[str, tuple[str, ...]] = {**dict.fromkeys(SIGNALS.values(), ()), "verified_at": (),
                                     **dict.fromkeys(SOURCE, ())}  # fmt: skip
# Warehouse field -> each CRM's standard property. A mapping replaces the list for a field, so a company that
# wants its standard field first lists it first.
DEFAULTS: dict[str, dict[str, tuple[str, ...]]] = {
    "hubspot": {
        "name": ("name",), "domain": ("domain",), "industry": ("industry",), "employees": ("numberofemployees",),
        "region": ("country",), "owner": ("hubspot_owner_id",), "email": ("email",), "role": ("jobtitle",),
        "stage": ("dealstage",), "amount": ("amount",), "loss_reason": ("closed_lost_reason",),
        "company_activity": ("notes_last_updated", "notes_last_contacted"),
        "deal_owner": ("hubspot_owner_id",), "deal_activity": ("notes_last_updated", "notes_last_contacted"),
        "deal_next": ("notes_next_activity_date",), "currency": ("deal_currency_code",),
        "lead_owner": ("hubspot_owner_id",), "lead_activity": ("notes_last_updated", "notes_last_contacted"),
        "lead_next": ("notes_next_activity_date",), "lead_status": ("hs_lead_status",),
        "lead_phone": ("phone", "mobilephone"), "do_not_call": (), **EMPTY,
    },
    "salesforce": {
        "name": ("Name",), "domain": ("Website",), "industry": ("Industry",), "employees": ("NumberOfEmployees",),
        "region": ("BillingCountry",), "owner": ("OwnerId",), "email": ("Email",), "role": ("Title",),
        "stage": ("StageName",), "amount": ("Amount",), "loss_reason": (),
        "company_activity": ("LastActivityDate",), "deal_owner": ("OwnerId",),
        "deal_activity": ("LastActivityDate",), "deal_next": (), "currency": (),
        "lead_owner": ("OwnerId",), "lead_activity": ("LastActivityDate",), "lead_next": (),
        "lead_status": ("Status",), "lead_phone": ("Phone", "MobilePhone"), "do_not_call": ("DoNotCall",), **EMPTY,
    },
    # Column headers, compared without case, spaces or punctuation ("Number of Employees" = "numberOfEmployees"), as
    # HubSpot, Salesforce (reports and Data Loader), Clay and plain spreadsheets name them. See `crm.csv_files`.
    "csv": {
        "record_id": ("Record ID", "ID"),
        "company_id": ("Associated Company IDs (Primary)", "Primary Associated Company ID", "Associated Company IDs",
                       "Associated Company ID", "Company ID", "Account ID", "Record ID - Company"),
        "name": ("Primary Associated Company", "Associated Company", "Associated Companies", "Primary Company",
                 "Company Name", "Account Name", "Company", "Company / Account", "Account", "Organization",
                 "Organization Name", "Organisation", "Business Name", "Current Company", "Employer", "Client"),
        "domain": ("Company Domain Name", "Company Domain", "Domain", "Domain Name", "Website", "Company Website",
                   "Website URL", "Company URL", "Web Site", "Web", "URL"),
        "industry": ("Industry", "Company Industry", "Primary Industry"),
        "employees": ("Number of Employees", "Employees", "Employee Count", "Company Size", "Headcount", "Size",
                      "No. of Employees", "# Employees", "# of Employees", "Company Employee Count",
                      "Company Employee Range"),
        "region": ("Company Country", "Billing Country", "Billing Country/Territory", "Country/Region", "Country",
                   "HQ Country", "Region"),
        "owner": ("Company Owner", "Account Owner", "Owner", "Contact Owner", "Lead Owner", "Owner Name", "Owner ID"),
        "email": ("Email", "Work Email", "Email Address", "E-mail Address", "Business Email", "Contact Email",
                  "Company Email", "Primary Email", "Email 1", "Final Email", "Find Work Email"),
        "role": ("Job Title", "Title", "Role", "Position", "Current Job"),
        "stage": ("Deal Stage", "Stage", "Stage Name", "Opportunity Stage"),
        "amount": ("Amount", "Deal Amount", "Deal Value", "Value", "Deal Size", "Opportunity Amount",
                   "Amount (converted)"),
        "created_at": ("Create Date", "Created Date", "Created At", "Created", "Date Created"),
        "closed_at": ("Close Date", "Closed Date", "Closed At"),
        "is_closed": ("Is Closed", "Closed", "Is Deal Closed?"),
        "is_won": ("Is Closed Won", "Is Won", "Won"),
        "loss_reason": ("Closed Lost Reason", "Loss Reason", "Lost Reason"),
        "deal_owner": ("Deal Owner", "Opportunity Owner"),
        "last_activity": ("Last Activity Date", "Last Activity", "Last Contacted", "Last Contacted Date"),
        "next_activity": ("Next Activity Date", "Next Activity"),
        "currency": ("Currency", "Deal Currency", "Opportunity Currency", "Amount Currency"),
        "lead_status": ("Lead Status",),
        "lifecycle": ("Lifecycle Stage",),
        "deal_count": ("Number of Associated Deals",),
        "converted": ("Converted", "Is Converted"),
        # Any of these with a yes in it counts. "Do Not Contact" means both.
        "do_not_call": ("Do Not Call", "DNC", "Do Not Contact", "Do Not Phone", "Don't Call", "Don't Contact"),
        "email_opt_out": ("Unsubscribed from all email", "Email Opt Out", "Has Opted Out Of Email", "Do Not Contact",
                          "Don't Contact", "Do Not Email", "Don't Email", "Email Opted Out", "Opted Out Of Email",
                          "Opted Out", "Opt Out", "Unsubscribed"),
        **EMPTY,
        "signal_source": ("Signal Source", "Signal Source URL", "Signal URL", "Source URL", "Source Link", "Source"),
        "signal_confirmed": ("Confirmed Source Domain", "Confirmed Signal Source"),
    },
}  # fmt: skip
# Which object each mappable field is read from.
OBJECT = {"name": "accounts", "domain": "accounts", "industry": "accounts", "employees": "accounts",
          "region": "accounts", "owner": "accounts", "email": "contacts", "role": "contacts",
          "stage": "opportunities", "amount": "opportunities", "loss_reason": "opportunities",
          "company_activity": "accounts",
          **dict.fromkeys(("deal_owner", "deal_activity", "deal_next", "currency"), "opportunities"),
          **dict.fromkeys(("lead_owner", "lead_activity", "lead_next", "lead_status", "lead_phone", "do_not_call"),
                          "leads"),
          **dict.fromkeys((*SIGNALS.values(), *SOURCE), "accounts"),
          "verified_at": "contacts"}  # fmt: skip
# HubSpot internal names are lower case; Salesforce API names may end in __c (custom) and are case-insensitive.
NAMES = {"hubspot": re.compile(r"[a-z0-9][a-z0-9_]{0,99}"), "salesforce": re.compile(r"[A-Za-z][A-Za-z0-9_]{0,79}"),
         "csv": re.compile(r"[^\x00-\x1f\x7f]{1,100}")}  # fmt: skip
SEGMENT = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
MAX_PROPERTIES = 5  # per field: a fallback chain, not a field dump


def refused(value: Any) -> bool:
    """A "do not call" or "opted out" field: anything in it but a no counts, because calling one person who said no is
    worse than leaving one out."""
    return (str("" if value is None else value).strip() or "no").lower() not in {"no", "n", "false", "0"}


class MappingError(ValueError):
    """The mapping file is unusable. The message names the file's key, never a record's value."""


@dataclass(frozen=True)
class Mapping_:
    crm: str
    fields: dict[str, tuple[str, ...]]
    stages: dict[str, str] = field(default_factory=dict)
    segments: dict[str, str] = field(default_factory=dict)
    # Records that gave each property a non-empty value, across a run (see the module docstring).
    hits: Counter[str] = field(default_factory=Counter, compare=False)

    def same(self, a: str, b: str) -> bool:
        """Salesforce API names are case-insensitive; HubSpot names are exact."""
        return a.lower() == b.lower() if self.crm == "salesforce" else a == b

    def properties(self, obj: str) -> list[str]:
        """Every property to request for one object, in a fixed order, without repeats."""
        out: list[str] = []
        for f, props in self.fields.items():
            if OBJECT[f] == obj:
                out += [p for p in props if not any(self.same(p, q) for q in out)]
        return out

    def pick(self, record: Mapping[str, Any], name: str) -> Any:
        """The first non-empty value among a field's properties, or None. Salesforce replies use each field's own
        casing, which a mapping file may not, so there the lookup ignores case."""
        if self.crm == "salesforce":
            record = {str(k).lower(): v for k, v in record.items()}
        found = None
        for prop in self.fields[name]:
            value = record.get(prop.lower() if self.crm == "salesforce" else prop)
            if value is not None and str(value).strip():
                self.hits[prop] += 1
                found = value if found is None else found
        return found

    def said_no(self, record: Mapping[str, Any], name: str) -> bool:
        """Whether any of a "do not call" field's properties holds a yes: a "no" in the first hides none in the next."""
        one = (Mapping_(self.crm, {name: (p,)}, hits=self.hits) for p in self.fields[name])
        return any([refused(m.pick(record, name)) for m in one])

    def signals(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Each signal kind's date from an account record (None where the mapping names no field, or it's empty)."""
        return {kind: self.pick(record, name) for kind, name in SIGNALS.items()}

    def digest(self) -> str:
        """Changes whenever the mapping does; a sync runs full after a change."""
        body = json.dumps([self.fields, self.stages, self.segments], sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()[:16]

    def silent(self, returned: Mapping[str, int]) -> list[tuple[str, str]]:
        """(field, property) pairs, among fields the mapping file changed, whose property gave no value although
        records of its object came back: often a misspelled name, or one the token can't read."""
        base = DEFAULTS.get(self.crm, {})
        return [(f, p) for f, props in self.fields.items() if props != base.get(f)
                for p in props if returned.get(OBJECT[f], 0) and not self.hits[p]]


def default(crm: str) -> Mapping_:
    return Mapping_(crm, dict(DEFAULTS.get(crm, {})))


def parse(data: Mapping[str, Any], crm: str) -> Mapping_:
    """Check one CRM's section of a parsed mapping file. Other CRMs' sections are ignored."""
    section = data.get(crm, {})
    if not isinstance(section, dict) or set(section) - {"fields", "stages", "segments"}:
        raise MappingError(f"[{crm}] may hold only fields, stages and segments")
    fields = dict(DEFAULTS[crm])
    for name, props in _table(section, crm, "fields").items():
        if name not in DEFAULTS[crm]:
            raise MappingError(f"[{crm}.fields] {name} is not a field that can be mapped")
        if (not isinstance(props, list) or not 1 <= len(props) <= MAX_PROPERTIES
                or not all(isinstance(p, str) and NAMES[crm].fullmatch(p) for p in props)):
            raise MappingError(f"[{crm}.fields] {name} must list 1 to {MAX_PROPERTIES} {crm} property names")
        fields[name] = tuple(props)
    stages = _table(section, crm, "stages")
    if not all(isinstance(v, str) and v.strip() and len(v) <= 100 for v in stages.values()):
        raise MappingError(f"[{crm}.stages] each stage needs a name of up to 100 characters")
    segments = _table(section, crm, "segments")
    if not all(isinstance(v, str) and SEGMENT.fullmatch(v) for v in segments.values()):
        raise MappingError(f"[{crm}.segments] each segment must be lower case letters, digits, - or _")
    return Mapping_(crm, fields, {k: v.strip() for k, v in stages.items()}, dict(segments))


def _table(section: Mapping[str, Any], crm: str, name: str) -> dict[str, Any]:
    table = section.get(name, {})
    if not isinstance(table, dict):
        raise MappingError(f"[{crm}.{name}] must be a table")
    return table


def load(path: Path | None, crm: str) -> Mapping_:
    """The mapping for one CRM: the defaults, changed by the file's section for that CRM if a file is given."""
    if path is None:
        return default(crm)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise MappingError(f"mapping file {path.name} can't be read") from None
    except tomllib.TOMLDecodeError as err:
        raise MappingError(f"mapping file {path.name} is not valid TOML: {err}") from None
    return parse(data, crm)
