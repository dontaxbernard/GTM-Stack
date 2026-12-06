"""Where inbound submissions come from: the business's own form tools, read-only. More than one can feed a run.

- **HubSpot Forms** (`hubspot_forms`): each named form's submissions through HubSpot's form-submissions API
  (`GET /form-integrations/v1/submissions/forms/<form id>`, newest first, 50 a page), back to `since`. The
  HubSpot key needs the `forms` read scope. HubSpot filters spam itself, so the honeypot field is empty.
- **Any other form tool** (`from_csv`): its CSV export (Typeform, Webflow, Google Forms, Jotform and the like),
  with the export's column names given for the time, email, message and (if it has one) id.

Each submission comes out in inbound's shape (`inbound.SUBMISSION_SCHEMA`), its id prefixed with where it came
from so two tools can't collide. A submission that can't be read keeps its id and an empty time, so inbound's
intake counts it as `bad_shape` instead of it vanishing. Field values are passed to inbound, which keeps only the
address's hash and the message's topic.
"""

from __future__ import annotations

import csv
import hashlib
import re
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import quote

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import Monitor, Transport

HUBSPOT = "https://api.hubapi.com"
SUBMISSIONS = "/form-integrations/v1/submissions/forms/"
FORM_ID = re.compile(r"[0-9a-fA-F-]{36}")  # HubSpot form ids are GUIDs
FIELD = re.compile(r"[^\x00-\x1f\x7f]{1,100}")  # an export's header text, such as "What do you need?"
PAGE = 50  # the API's most per page


class SourceError(ValueError):
    """A source can't be read as given; the message names the setting, never a submission's values."""


def _iso(ms: Any) -> str:
    """ISO-8601 UTC from epoch milliseconds, or "" (inbound counts the submission as bad)."""
    try:
        return datetime.fromtimestamp(int(ms) / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def _message(values: Mapping[str, str], fields: Sequence[str]) -> str:
    return " ".join(v for f in fields if (v := values.get(f, "").strip()))


def hubspot_forms(token: str, forms: Sequence[str], *, since: datetime, transport: Transport,
                  audit: guard.AuditSink, monitor: Monitor, email_field: str = "email",
                  message_fields: Sequence[str] = ("message",), base_url: str = HUBSPOT,
                  sleep: Callable[[float], None] = time.sleep) -> Iterator[dict[str, Any]]:  # fmt: skip
    """Every submission to the named forms at or after `since`. Reads only: the client's policy has one GET."""
    if not forms:
        raise SourceError("name at least one HubSpot form id")
    bad = [f for f in forms if not FORM_ID.fullmatch(f)]
    if bad:
        raise SourceError(f"not a HubSpot form id: {bad[0][:40]!r} (Marketing > Forms, the id in the form's URL)")
    client = crm.read_only_client("hubspot", base_url, {"submissions": SUBMISSIONS}, token, transport=transport,
                                  audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    floor = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    for form in forms:
        where = f"hubspot form {form}"

        def fetch(cursor: str | None, page: int, form: str = form,
                  where: str = where) -> tuple[list[Any], str | None]:  # fmt: skip
            params = {"limit": str(PAGE)} | ({"after": cursor} if cursor else {})
            data = crm.get_json(client, "submissions", SUBMISSIONS + quote(form, safe=""), params,
                                f"{where} page {page}")  # fmt: skip
            results = crm.dig(data, "results")
            if not isinstance(results, list):
                raise crm.ImportFailed("no_records_list", f"{where} page {page}: reply has no results list")
            return results, crm.text(crm.dig(data, "paging", "next", "after"))

        for r in crm.pages(fetch, where):
            rec = crm.obj(r)
            received = _iso(rec.get("submittedAt"))
            if received and received < floor:
                break  # newest first: everything after this is older
            values = {str(v.get("name")): str(v.get("value") or "") for v in rec.get("values") or []
                      if isinstance(v, dict)}  # fmt: skip
            cid = crm.text(rec.get("conversionId"))
            yield {"submission_id": f"hubspot-form:{cid}" if cid else "", "channel": "form",
                   "received_at": received, "email": values.get(email_field, ""),
                   "message": _message(values, message_fields), "website": ""}  # fmt: skip


def from_csv(path: Path, *, time_column: str, email_column: str, message_columns: Sequence[str],
             id_column: str | None = None, honeypot_column: str | None = None, time_format: str | None = None,
             zone: tzinfo = UTC) -> list[dict[str, Any]]:  # fmt: skip
    """A form tool's CSV export. Ids are prefixed with the file's name, so two tools' exports can't collide; with no
    id column (Webflow, Google Forms), a row's id is a hash of the row, so the same row is the same sign-up. Times
    are ISO-8601 (`2026-12-06T14:03:00Z`, `2026-12-06 14:03:00`) or `time_format` (strptime, such as
    `%m/%d/%Y %H:%M:%S`); a time with no zone is in `zone`. Every named column must be in the header, so a renamed
    export fails loudly; a short row reads as empty cells."""
    names = [time_column, email_column, *message_columns, *(c for c in (id_column, honeypot_column) if c)]
    if not all(FIELD.fullmatch(n) for n in names):
        raise SourceError("column names must be 1 to 100 characters on one line")
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            missing = [n for n in names if n not in (reader.fieldnames or [])]
            if missing:
                raise SourceError(f"{path.name} has no column {missing[0]!r}")
            rows = [{k: v or "" for k, v in r.items() if isinstance(k, str)} for r in reader]
    except OSError:
        raise SourceError(f"{path.name} can't be read") from None
    except (UnicodeDecodeError, csv.Error):
        raise SourceError(f"{path.name} is not a UTF-8 CSV file") from None
    tool = re.sub(r"[^A-Za-z0-9._-]", "-", path.stem)[:40] or "file"
    out = []
    for row in rows:
        whole = hashlib.sha256(repr(sorted(row.items())).encode()).hexdigest()[:16]
        rid = row[id_column].strip() if id_column else whole
        out.append({"submission_id": f"{tool}:{rid}" if rid else "", "channel": "form",
                    "received_at": _when(row[time_column], time_format, zone), "email": row[email_column],
                    "message": _message(row, message_columns),
                    "website": row[honeypot_column] if honeypot_column else ""})  # fmt: skip
    return out


def _when(raw: str, time_format: str | None, zone: tzinfo) -> str:
    """ISO-8601 UTC text, or "" (inbound counts the submission as bad)."""
    try:
        ts = datetime.strptime(raw.strip(), time_format) if time_format else datetime.fromisoformat(
            raw.strip().replace("Z", "+00:00"))  # fmt: skip
    except ValueError:
        return ""
    ts = ts.replace(tzinfo=zone) if ts.tzinfo is None else ts
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
