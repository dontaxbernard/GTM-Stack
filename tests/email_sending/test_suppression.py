"""The do-not-email list: Donta's schema, hashes only, scopes and expiry, and an export/import that round-trips."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest

from gtm_stack import email_sending as mail
from gtm_stack.cli import connect as cli
from gtm_stack.data import warehouse
from gtm_stack.email_sending import suppression as sup


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def rows(conn: sqlite3.Connection) -> list[dict[str, object]]:
    return [dict(r) for r in conn.execute("SELECT * FROM email_suppressions ORDER BY email_sha256, scope")]


def later(days: int) -> str:
    return sup.stamp(datetime.now(UTC) + timedelta(days=days))


# --- normalizing ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("address, want", [
    ("Jane+News@Acme.Example", "jane@acme.example"), (" jane@acme.example ", "jane@acme.example"),
    ("+tag@acme.example", "+tag@acme.example"), ("a+b+c@acme.example", "a@acme.example"),
])  # fmt: skip
def test_addresses_are_lowercased_and_lose_their_tag(address: str, want: str) -> None:
    assert sup.normalize_email(address) == want and sup.email_digest(address) == sha(want)


@pytest.mark.parametrize("domain, want", [("WWW.Acme.Example", "acme.example"), ("jane@www.acme.example",
                                          "acme.example"), ("eu.acme.example", "eu.acme.example")])  # fmt: skip
def test_domains_are_lowercased_and_lose_a_leading_www(domain: str, want: str) -> None:
    assert sup.normalize_domain(domain) == want and sup.domain_digest(domain) == sha(want)


def test_a_send_matches_the_tag_free_hash_and_the_old_plain_hash() -> None:
    assert sup.match_digests("Jane+x@acme.example") == (sha("jane@acme.example"), sha("jane+x@acme.example"))
    assert sup.match_digests("jane@acme.example") == (sha("jane@acme.example"),)


# --- what stops a send ----------------------------------------------------------------------------------------------


def test_a_tagged_opt_out_stops_every_form_of_the_address(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "Jane+news@acme.example")
    for to in ("jane@acme.example", "JANE+other@acme.example", "jane+news@acme.example"):
        assert sup.blocked(conn, "acme", to)
    assert not sup.blocked(conn, "acme", "john@acme.example") and not sup.blocked(conn, "other", "jane@acme.example")


def test_an_entry_kept_before_tags_were_removed_still_matches(conn: sqlite3.Connection) -> None:
    with conn:
        mail.suppress_hash(conn, "acme", mail.email_hash("jane+x@acme.example"), "unsubscribe")
    assert sup.blocked(conn, "acme", "jane+x@acme.example")


def test_a_scoped_entry_stops_only_its_campaign_or_list(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane@acme.example", "manual", scope="campaign:q1")
    mail.suppress(conn, "acme", "john@acme.example", "soft_bounce", scope="list:events")
    assert sup.blocked(conn, "acme", "jane@acme.example", campaign="q1")
    assert not sup.blocked(conn, "acme", "jane@acme.example", campaign="q2")
    assert not sup.blocked(conn, "acme", "jane@acme.example")
    assert sup.blocked(conn, "acme", "john@acme.example", list_id="events")
    assert not sup.blocked(conn, "acme", "john@acme.example", campaign="events")


def test_an_expired_entry_stops_nothing(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane@acme.example", "soft_bounce", expires_at=later(1))
    assert sup.blocked(conn, "acme", "jane@acme.example")
    assert not sup.blocked(conn, "acme", "jane@acme.example", now=datetime.now(UTC) + timedelta(days=2))


@pytest.mark.parametrize("reason", sorted(sup.PERMANENT))
def test_opt_outs_complaints_and_hard_bounces_are_always_global_and_permanent(conn: sqlite3.Connection,
                                                                              reason: str) -> None:  # fmt: skip
    with pytest.raises(sup.SuppressionError, match="always global and never expires"):
        mail.suppress(conn, "acme", "jane@acme.example", reason, scope="campaign:q1")
    with pytest.raises(sup.SuppressionError, match="always global and never expires"):
        mail.suppress(conn, "acme", "jane@acme.example", reason, expires_at=later(30))
    assert rows(conn) == []


def test_a_send_to_a_scoped_entry_is_stopped_with_the_campaign_on_the_message(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane@acme.example", "manual", scope="campaign:q1")
    with conn:
        reason = mail._checks(conn, cast(Any, _Conn()), mail.Message("m1", "jane@acme.example", "s", "b", campaign="q1"))
    assert reason == "the recipient is on the do-not-email list"


class _Conn:
    """The parts of a connection `_checks` reads before the do-not-email list."""

    tenant = "acme"


# --- never weakened -------------------------------------------------------------------------------------------------


def test_a_soft_entry_never_replaces_a_permanent_one(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane@acme.example", "unsubscribe")
    with conn:
        assert sup.put(conn, "acme", sup.entry(reason="soft_bounce", address="jane@acme.example",
                                               expires_at=later(5))) == "unchanged"  # fmt: skip
    assert [(r["reason"], r["expires_at"]) for r in rows(conn)] == [("unsubscribe", None)]


def test_a_permanent_entry_replaces_a_soft_one(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane@acme.example", "soft_bounce", expires_at=later(5))
    with conn:
        assert sup.put(conn, "acme", sup.entry(reason="complaint", address="jane@acme.example")) == "merged"
    assert [(r["reason"], r["expires_at"]) for r in rows(conn)] == [("complaint", None)]


@pytest.mark.parametrize("old, new, want", [(5, 9, 9), (9, 5, 9), (None, 5, None), (5, None, None)])
def test_between_soft_entries_the_later_expiry_wins(conn: sqlite3.Connection, old: int | None, new: int | None,
                                                    want: int | None) -> None:  # fmt: skip
    mail.suppress(conn, "acme", "jane@acme.example", "manual", expires_at=None if old is None else later(old))
    mail.suppress(conn, "acme", "jane@acme.example", "soft_bounce", expires_at=None if new is None else later(new))
    got = rows(conn)
    assert len(got) == 1 and got[0]["reason"] == "soft_bounce"
    assert got[0]["expires_at"] == (None if want is None else later(want))


def test_a_hash_only_entry_keeps_the_domain_it_already_had(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane@acme.example", "manual")
    with conn:
        sup.put(conn, "acme", sup.entry(reason="unsubscribe", digest=sup.email_digest("jane@acme.example")))
    assert rows(conn)[0]["domain_sha256"] == sha("acme.example")


# --- export and import ----------------------------------------------------------------------------------------------


def test_export_import_export_is_byte_identical(conn: sqlite3.Connection) -> None:
    mail.suppress(conn, "acme", "jane+n@acme.example")
    mail.suppress(conn, "acme", "john@www.corp.example", "manual", scope="list:events", expires_at=later(30))
    with conn:
        mail.suppress_hash(conn, "acme", "a" * 64, "hard_bounce", source="sendgrid", metadata={"code": "5.1.1"})
    first = sup.export(conn, "acme")
    other = warehouse.connect(":memory:")
    warehouse.migrate(other)
    assert sup.load(other, "acme", first) == {"added": 3, "merged": 0, "unchanged": 0}
    assert sup.export(other, "acme") == first
    assert sup.load(other, "acme", first) == {"added": 0, "merged": 0, "unchanged": 3}
    assert sup.export(other, "acme") == first
    lines = [json.loads(line) for line in first.splitlines()]
    assert all(list(obj) == list(sup.FIELDS) for obj in lines)
    assert "@" not in first and "jane" not in first
    assert {o["source"]: o["metadata"] for o in lines}["sendgrid"] == {"code": "5.1.1"}
    other.close()


def test_import_hashes_plain_addresses_and_domains(conn: sqlite3.Connection) -> None:
    text = "\n".join(json.dumps(o) for o in (
        {"email": "Jane+x@WWW.Acme.Example", "reason": "unsubscribe", "timestamp": "2026-12-01T10:00:00+00:00"},
        {"email_sha256": "b" * 64, "domain": "www.corp.example", "reason": "manual", "scope": "campaign:q1"},
        {"email_sha256": "c" * 64, "domain_sha256": None, "reason": "manual"},
    )) + "\n\n"  # fmt: skip
    assert sup.load(conn, "acme", text) == {"added": 3, "merged": 0, "unchanged": 0}
    got = {r["email_sha256"]: r for r in rows(conn)}
    jane = got[sha("jane@www.acme.example")]
    assert (jane["domain_sha256"], jane["at"], jane["source"]) == (sha("acme.example"), "2026-12-01T10:00:00Z",
                                                                   "import")  # fmt: skip
    assert got["b" * 64]["domain_sha256"] == sha("corp.example") and got["c" * 64]["domain_sha256"] is None
    assert "jane" not in json.dumps([dict(r) for r in rows(conn)])


@pytest.mark.parametrize("line, why", [
    ("not json", "not a JSON object"),
    ("[1]", "not a JSON object"),
    ('{"email": "a@b.example", "reason": "manual", "colour": 1}', "unknown field 'colour'"),
    ('{"email": "a@b.example", "email_sha256": "' + "a" * 64 + '", "reason": "manual"}', "not both"),
    ('{"email": "a@b.example", "domain": "b.example", "domain_sha256": null, "reason": "manual"}', "not both"),
    ('{"email": "nope", "reason": "manual"}', "email is not an email address"),
    ('{"email": 7, "reason": "manual"}', "email is not an email address"),
    ('{"reason": "manual"}', "needs email or email_sha256"),
    ('{"email_sha256": "ABC", "reason": "manual"}', "email_sha256 must be"),
    ('{"email_sha256": "' + "a" * 64 + '", "domain_sha256": "x", "reason": "manual"}', "domain_sha256 must be"),
    ('{"email_sha256": "' + "a" * 64 + '", "domain_sha256": 5, "reason": "manual"}', "domain_sha256 must be"),
    ('{"email": "a@b.example", "domain": "no domain", "reason": "manual"}', "domain is not a domain"),
    ('{"email": "a@b.example", "reason": "bounced"}', "reason must be one of"),
    ('{"email": "a@b.example", "reason": 3}', "reason must be text"),
    ('{"email": "a@b.example", "reason": "manual", "scope": "team:x"}', "scope must be"),
    ('{"email": "a@b.example", "reason": "manual", "source": "Bad Tool"}', "source must be"),
    ('{"email": "a@b.example", "reason": "manual", "expires_at": "soon"}', "expires_at must be an ISO 8601"),
    ('{"email": "a@b.example", "reason": "manual", "expires_at": 5}', "expires_at must be an ISO 8601"),
    ('{"email": "a@b.example", "reason": "manual", "timestamp": "2026-12-01T10:00:00"}', "needs a time zone"),
    ('{"email": "a@b.example", "reason": "manual", "timestamp": "0001-01-01T00:00:00+14:00"}', "out of range"),
    ('{"email": "a@b.example", "reason": "unsubscribe", "scope": "list:x"}', "always global"),
    ('{"email": "a@b.example", "reason": "manual", "metadata": [1]}', "metadata must be a JSON object"),
    ('{"email": "a@b.example", "reason": "manual", "metadata": {"who": "x@y.example"}}', "may not hold an email"),
    ('{"email": "a@b.example", "reason": "manual", "metadata": {"x": "' + "y" * 1000 + '"}}', "at most 1000"),
])  # fmt: skip
def test_import_refuses_a_bad_line_and_takes_nothing(conn: sqlite3.Connection, line: str, why: str) -> None:
    good = '{"email": "ok@b.example", "reason": "manual"}'
    with pytest.raises(sup.SuppressionError, match=why) as err:
        sup.load(conn, "acme", f"{good}\n{line}\n")
    assert str(err.value).startswith("line 2: ") and rows(conn) == []
    assert "a@b.example" not in str(err.value)


def test_an_entry_needs_an_address_or_its_hash() -> None:
    with pytest.raises(sup.SuppressionError, match="needs the address or its hash"):
        sup.entry(reason="manual")
    with pytest.raises(sup.SuppressionError, match="not an email address"):
        sup.entry(reason="manual", address="nope")


def test_the_old_list_moves_to_the_new_reasons() -> None:
    c = warehouse.connect(":memory:")
    old = sorted(p for p in warehouse.MIGRATIONS.glob("*.sql") if p.name < "009")
    for p in old:
        c.executescript(p.read_text(encoding="utf-8"))
    for i, reason in enumerate(("bounced", "bounced (soft, repeated)", "complained", "unsubscribed", "erasure", "x")):
        c.execute("INSERT INTO email_suppressions VALUES ('acme', ?, '2026-11-01T00:00:00Z', ?)", (f"{i}" * 64, reason))
    c.executescript((warehouse.MIGRATIONS / "009_deliverability.sql").read_text(encoding="utf-8"))
    got = [(r["reason"], r["source"], r["scope"], r["expires_at"]) for r in rows(c)]
    assert got == [("hard_bounce", "manual", "global", None), ("soft_bounce", "manual", "global", None),
                   ("complaint", "manual", "global", None), ("unsubscribe", "manual", "global", None),
                   ("manual", "erasure", "global", None), ("manual", "manual", "global", None)]  # fmt: skip
    c.close()


# --- command line -------------------------------------------------------------------------------------------------


def test_command_line_export_and_import(tmp_path: Path) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()

    def run(*args: str) -> int:
        return cli.run(["--db", db, "--tenant", "acme", *args], say=out.append)

    assert run("suppress", "jane@acme.example") == 0 and out[-1] == "added to the do-not-email list"
    assert run("suppress", "john@acme.example", "--reason", "manual", "--scope", "campaign:q1",
               "--expires", later(10)) == 0  # fmt: skip
    assert run("suppress", "jo@acme.example", "--scope", "campaign:q1") == 1
    assert out[-1] == "refused: unsubscribe is always global and never expires"
    first = tmp_path / "list.jsonl"
    assert run("suppress-export", str(first)) == 0 and out[-1] == f"2 entries written to {first}"
    assert run("suppress-import", str(first)) == 0 and out[-1] == "0 added, 0 merged, 2 unchanged"
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"email": "x@y.example"}\n', encoding="utf-8")
    assert run("suppress-import", str(bad)) == 1 and out[-1].startswith("refused: line 1: reason must be one of")
    second = tmp_path / "again.jsonl"
    assert run("suppress-export", str(second)) == 0 and second.read_bytes() == first.read_bytes()
