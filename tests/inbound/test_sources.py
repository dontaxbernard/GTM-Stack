import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import Monitor, Request, Response
from gtm_stack.inbound import sources

FORM = "0a1b2c3d-1111-2222-3333-444455556666"
OTHER = "9f8e7d6c-1111-2222-3333-444455556666"
TOKEN = "test-access-value"  # made up
SINCE = datetime(2026, 12, 1, 6, tzinfo=UTC)


def ms(day: int, hour: int = 12) -> int:
    return int(datetime(2026, 12, day, hour, tzinfo=UTC).timestamp() * 1000)


def sub(cid: Any, day: int, hour: int = 12, **values: str) -> dict[str, Any]:
    return {"conversionId": cid, "submittedAt": ms(day, hour), "pageUrl": "https://www.example.com/contact",
            "values": [{"name": k, "value": v} for k, v in values.items()]}  # fmt: skip


class Forms:
    """HubSpot's form-submissions API: two pages for FORM (newest first), one for OTHER; every request kept."""

    def __init__(self, status: int = 200, body: Any = None) -> None:
        self.sent: list[Request] = []
        self.status, self.body = status, body

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        path, q = urlsplit(request.url).path, parse_qs(urlsplit(request.url).query)
        if self.body is not None or self.status != 200:
            return Response(self.status, {}, json.dumps(self.body).encode())
        if path.endswith(OTHER):
            data: Any = {"results": [sub("c-9", 4, email="kim@example.org", message="Pricing for 50 seats?")]}
        elif "after" not in q:
            data = {"results": [sub("c-3", 5, email="ana@example.com", message="Can we see a demo?", notes="Today"),
                                sub(None, 4, email="no-id@example.com"),
                                {"conversionId": "c-x", "submittedAt": "not a time", "values": "odd"}],
                    "paging": {"next": {"after": "p2"}}}  # fmt: skip
        else:
            data = {"results": [sub("c-2", 2, email="ben@example.com"), sub("c-1", 1, 0, email="old@example.com")]}
        return Response(200, {}, json.dumps(data).encode())


def read(fake: Forms, forms: list[str], **kw: Any) -> tuple[list[dict[str, Any]], guard.ListAudit]:
    audit = guard.ListAudit()
    got = list(sources.hubspot_forms(TOKEN, forms, since=SINCE, transport=fake, audit=audit, monitor=Monitor(),
                                     sleep=lambda s: None, **kw))  # fmt: skip
    return got, audit


def test_hubspot_forms_reads_each_form_back_to_since_in_inbounds_shape() -> None:
    fake = Forms()
    got, audit = read(fake, [FORM, OTHER], message_fields=("message", "notes"))
    assert [s["submission_id"] for s in got] == ["hubspot-form:c-3", "", "hubspot-form:c-x", "hubspot-form:c-2",
                                                 "hubspot-form:c-9"]  # c-1 (Dec 1 00:00) is before `since`: stop
    first = got[0]
    assert first == {"submission_id": "hubspot-form:c-3", "channel": "form", "received_at": "2026-12-05T12:00:00Z",
                     "email": "ana@example.com", "message": "Can we see a demo? Today", "website": ""}  # fmt: skip
    assert got[2]["received_at"] == "" and got[2]["email"] == ""  # unreadable: inbound counts it as bad_shape
    assert [r.method for r in fake.sent] == ["GET"] * 3
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" and TOKEN not in r.url for r in fake.sent)
    assert parse_qs(urlsplit(fake.sent[0].url).query) == {"limit": ["50"]}
    assert parse_qs(urlsplit(fake.sent[1].url).query) == {"limit": ["50"], "after": ["p2"]}
    assert all(r["rule_id"] == "GG5" for r in audit.records) and len(audit.records) == 3


@pytest.mark.parametrize(("forms", "message"), [
    ([], "name at least one HubSpot form id"),
    (["contact-us"], "not a HubSpot form id: 'contact-us'"),
])  # fmt: skip
def test_hubspot_forms_needs_real_form_ids(forms: list[str], message: str) -> None:
    with pytest.raises(sources.SourceError, match=message):
        read(Forms(), forms)


@pytest.mark.parametrize(("fake", "message"), [
    (Forms(403, {"category": "MISSING_SCOPES"}), "the token is missing a read scope"),
    (Forms(body={"status": "error"}), "reply has no results list"),
])  # fmt: skip
def test_hubspot_forms_failures_name_the_form_never_the_token(fake: Forms, message: str) -> None:
    with pytest.raises(crm.ImportFailed, match=f"hubspot form {FORM} page 1: {message}") as err:
        read(fake, [FORM])
    assert TOKEN not in str(err.value)


def test_hubspot_forms_needs_a_token() -> None:
    with pytest.raises(crm.ImportFailed, match="no token given"):
        list(sources.hubspot_forms(" ", [FORM], since=SINCE, transport=Forms(), audit=guard.ListAudit(),
                                   monitor=Monitor()))  # fmt: skip


def write(tmp_path: Path, text: str, encoding: str = "utf-8") -> Path:
    path = tmp_path / "typeform.csv"
    path.write_text(text, encoding=encoding)
    return path


CSV = ("Response ID,Submitted At,Work email,What do you need?,Team size,company_url\n"
       "r1,2026-12-05 14:03:00,ana@example.com,A demo please,50,\n"
       "r2,2026-12-05T15:00:00Z,bot@example.com,Buy now,,http://spam.example\n"
       "r3,yesterday,ben@example.com,Hi,,\n")  # fmt: skip


def test_a_csv_export_from_any_form_tool_is_read_with_its_own_column_names(tmp_path: Path) -> None:
    got = sources.from_csv(write(tmp_path, CSV), id_column="Response ID", time_column="Submitted At",
                           email_column="Work email", message_columns=["What do you need?", "Team size"],
                           honeypot_column="company_url")  # fmt: skip
    assert got[0] == {"submission_id": "typeform:r1", "channel": "form", "received_at": "2026-12-05T14:03:00Z",
                      "email": "ana@example.com", "message": "A demo please 50", "website": ""}  # fmt: skip
    assert got[1]["website"] == "http://spam.example" and got[2]["received_at"] == ""
    plain = sources.from_csv(write(tmp_path, CSV), id_column="Response ID", time_column="Submitted At",
                             email_column="Work email", message_columns=["What do you need?"])  # fmt: skip
    assert plain[1]["website"] == ""


def test_a_csv_with_no_id_local_times_and_short_rows_is_still_read(tmp_path: Path) -> None:
    path = tmp_path / "Google Form (responses).csv"
    path.write_text("Timestamp,Email,Message\n12/06/2026 9:00:00,ana@example.com,Hi\n12/06/2026 9:05:00\n",
                    encoding="utf-8")  # fmt: skip
    got = sources.from_csv(path, time_column="Timestamp", email_column="Email", message_columns=["Message"],
                           time_format="%m/%d/%Y %H:%M:%S", zone=ZoneInfo("America/Los_Angeles"))  # fmt: skip
    assert got[0]["received_at"] == "2026-12-06T17:00:00Z" and got[1]["email"] == ""
    assert got[0]["submission_id"].startswith("Google-Form--responses-:") and len(got[0]["submission_id"]) == 40
    assert got[0]["submission_id"] != got[1]["submission_id"]
    again = sources.from_csv(path, time_column="Timestamp", email_column="Email", message_columns=["Message"])
    assert again[0]["submission_id"] == got[0]["submission_id"] and again[0]["received_at"] == ""
    empty_id = tmp_path / "x.csv"
    empty_id.write_text("id,t,e,m\n,2026-12-06T09:00:00+02:00,a@example.com,Hi\n", encoding="utf-8")
    (row,) = sources.from_csv(empty_id, id_column="id", time_column="t", email_column="e", message_columns=["m"])
    assert row["submission_id"] == "" and row["received_at"] == "2026-12-06T07:00:00Z"


@pytest.mark.parametrize(("text", "email", "message"), [
    (CSV, "Email", "typeform.csv has no column 'Email'"),
    (CSV, "bad\ncolumn", "column names must be"),
    (None, "Work email", "typeform.csv is not a UTF-8 CSV file"),
])  # fmt: skip
def test_a_csv_that_does_not_match_is_refused(tmp_path: Path, text: str | None, email: str, message: str) -> None:
    path = write(tmp_path, CSV) if text else tmp_path / "typeform.csv"
    if text is None:
        path.write_bytes(b"\xff\xfe\x00bad")
    with pytest.raises(sources.SourceError, match=message):
        sources.from_csv(path, id_column="Response ID", time_column="Submitted At", email_column=email,
                         message_columns=["What do you need?"])  # fmt: skip


def test_a_missing_csv_is_named(tmp_path: Path) -> None:
    with pytest.raises(sources.SourceError, match=r"gone\.csv can't be read"):
        sources.from_csv(tmp_path / "gone.csv", id_column="id", time_column="t", email_column="e",
                         message_columns=["m"])  # fmt: skip
