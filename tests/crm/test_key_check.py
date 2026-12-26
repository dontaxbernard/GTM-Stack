"""A key is kept only when the CRM itself says it can't change anything. Every way it can fail to say so is refused."""

from __future__ import annotations

import json
from typing import Any

import pytest

from gtm_stack import core as guard
from gtm_stack.core.client import Monitor, Response
from gtm_stack.crm import key_check
from tests.crm.test_crm_connectors import SF, TOKEN, Fake, reply

READS = ["crm.objects.companies.read", "crm.objects.contacts.read", "crm.objects.deals.read"]
SF_ENV = {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_CLIENT_ID": "cid", "SALESFORCE_CLIENT_SECRET": "made-up-secret"}
NO = {"createable": False, "updateable": False, "deletable": False}


def scopes(*names: Any) -> Response:
    return reply(200, {"userId": 1, "hubId": 2, "appId": 3, "scopes": list(names)})


def objects(**can: Any) -> Response:
    """A Salesforce where everyone may only read, but for what `can` says of an object."""
    listed = [{"name": n, **NO, **can.get(n, {})} for n in ("Account", "Contact", "Opportunity", "Lead", "Case")]
    return reply(200, {"sobjects": listed})


def ask(crm: str, answer: Response, env: dict[str, str] | None = None) -> tuple[Fake, guard.ListAudit]:
    def route(path: str, q: dict[str, str]) -> Response:
        return reply(200, {"access_token": "at-1", "instance_url": SF}) if path.endswith("/token") else answer

    fake, audit = Fake(route), guard.ListAudit()
    given = env or ({"HUBSPOT_TOKEN": TOKEN} if crm == "hubspot" else SF_ENV)
    try:
        key_check.only_reads(crm, given, transport=fake, audit=audit, monitor=Monitor(), sleep=lambda _: None)
    except key_check.KeyRefused as err:
        assert TOKEN not in str(err) and "made-up-secret" not in str(err) and err.__cause__ is None
        raise
    return fake, audit


def test_a_hubspot_key_with_read_scopes_only_passes_and_the_question_changes_nothing() -> None:
    fake, audit = ask("hubspot", scopes("oauth", *READS, "crm.schemas.deals.read"))
    (sent,) = fake.sent
    assert (sent.method, sent.url) == ("POST", "https://api.hubapi.com" + key_check.KEY_SCOPES)
    assert json.loads(sent.body or b"") == {"tokenKey": TOKEN} and TOKEN not in sent.url
    assert [r["decision"] for r in audit.records] == ["allow"] and TOKEN not in json.dumps(audit.records)


@pytest.mark.parametrize("more", ["crm.objects.contacts.write", "crm.objects.deals.sensitive.write", "content", "tickets",
                                  "crm.objects.companies.read ", "crm.lists.readwrite"])  # fmt: skip
def test_one_hubspot_scope_that_is_not_a_read_is_a_key_that_can_write(more: str) -> None:
    with pytest.raises(key_check.KeyRefused, match="can do more than read") as err:
        ask("hubspot", scopes(*READS, more))
    assert err.value.can_write and more in str(err.value) and "companies.read," not in str(err.value)


def test_a_key_that_can_do_a_lot_is_named_in_a_few_words() -> None:
    with pytest.raises(key_check.KeyRefused, match=r"\(a\.write, b\.write, c\.write and 2 more\)"):
        ask("hubspot", scopes("e.write", "d.write", "c.write", "b.write", "a.write", *READS))


@pytest.mark.parametrize("answer", [scopes(), scopes(*READS, None), reply(200, {"scopes": "crm.objects.deals.read"}),
                                    reply(200, {}), reply(200, ["crm.objects.deals.read"])])  # fmt: skip
def test_a_hubspot_answer_that_does_not_say_is_never_a_yes(answer: Response) -> None:
    with pytest.raises(key_check.KeyRefused, match="doesn't say what this key may do") as err:
        ask("hubspot", answer)
    assert not err.value.can_write


@pytest.mark.parametrize(("answer", "why"), [
    (reply(401, {}), "expired or invalid"), (reply(404, {}), "HTTP 404"), (reply(500, {}), "HTTP 500"),
    (reply(200, b"<html>"), "not JSON")])  # fmt: skip
def test_a_service_or_dead_key_hubspot_says_nothing_about_is_refused_with_what_to_do(answer: Response, why: str) -> None:
    with pytest.raises(key_check.KeyRefused, match=why) as err:
        ask("hubspot", answer)
    assert not err.value.can_write and "make a private app key" in str(err.value)


@pytest.mark.parametrize("key", ["", "two words", "line\nbreak"])
def test_a_missing_or_malformed_key_never_leaves_this_computer(key: str) -> None:
    fake = Fake(lambda p, q: scopes(*READS))
    with pytest.raises(key_check.KeyRefused) as err:
        key_check.only_reads("hubspot", {"HUBSPOT_TOKEN": key}, transport=fake, audit=guard.ListAudit(),
                             monitor=Monitor())  # fmt: skip
    assert fake.sent == [] and not err.value.can_write


def test_a_salesforce_user_who_only_reads_passes_whatever_salesforces_own_objects_allow() -> None:
    fake, _ = ask("salesforce", objects(Case={"createable": True}))
    assert [r.method for r in fake.sent] == ["POST", "GET"] and fake.sent[1].url == SF + key_check.OBJECTS
    ask("salesforce", reply(200, {"sobjects": ["odd", {"name": "Account", **NO}]}))  # leads hidden: can't change them


@pytest.mark.parametrize(("name", "may", "said"), [
    ("Account", "createable", "add companies"), ("Contact", "updateable", "change contacts"),
    ("Opportunity", "deletable", "delete deals"), ("Lead", "updateable", "change leads")])  # fmt: skip
def test_a_salesforce_user_who_can_change_one_thing_is_a_key_that_can_write(name: str, may: str, said: str) -> None:
    with pytest.raises(key_check.KeyRefused, match=said) as err:
        ask("salesforce", objects(**{name: {may: True}}))
    assert err.value.can_write and str(err.value).count(",") == 0


@pytest.mark.parametrize("answer", [reply(200, {"sobjects": []}), reply(200, {"sobjects": "Account"}), reply(200, []),
                                    objects(Lead={"deletable": None}), objects(Account={"updateable": "false"})])  # fmt: skip
def test_a_salesforce_answer_that_does_not_say_is_never_a_yes(answer: Response) -> None:
    with pytest.raises(key_check.KeyRefused, match="doesn't say what this key may do") as err:
        ask("salesforce", answer)
    assert not err.value.can_write


def test_a_salesforce_that_does_not_answer_or_a_bad_address_is_refused() -> None:
    with pytest.raises(key_check.KeyRefused, match="HTTP 500") as err:
        ask("salesforce", reply(500, {}))
    assert not err.value.can_write and "service key" not in str(err.value)
    with pytest.raises(key_check.KeyRefused, match="could not be read"):
        ask("salesforce", objects(), SF_ENV | {"SALESFORCE_INSTANCE_URL": "http://evil.example"})
