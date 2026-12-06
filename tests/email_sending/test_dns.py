from __future__ import annotations

from pathlib import Path

import pytest

from gtm_stack import email_sending as mail
from gtm_stack.cli import connect
from gtm_stack.email_sending import dns

D = "example.com"
GOOD = f"""{D} MX 10 route1.mx.example.net.
{D} TXT "v=spf1 include:_spf.google.com " "~all"
{D} TXT "some-site-verification=abc"
_dmarc.{D} TXT "v=DMARC1; p=quarantine; rua=mailto:dmarc@example.com"
google._domainkey.{D} TXT "v=DKIM1; k=rsa; p=MIIBIjANBg"
selector1._domainkey.{D} CNAME
"""


def by_name(text: str, sender: str = "gmail") -> dict[str, dns.Check]:
    return {c.name: c for c in dns.check(D.upper() + ".", dns.parse(text), sender)}


def test_a_domain_set_up_for_its_sender_passes_every_check() -> None:
    checks = dns.check(D, dns.parse(GOOD), "gmail")
    assert [c.status for c in checks] == ["pass"] * 7 and dns.passed(checks)
    assert dns.parse(GOOD)[(D, "TXT")][0] == "v=spf1 include:_spf.google.com ~all"  # split TXT strings joined


def test_receive_only_routing_with_no_dkim_or_dmarc_is_not_ready() -> None:
    text = f'{D} MX 26 route1.mx.example.net.\n{D} TXT "v=spf1 include:_spf.mx.example.net ~all"\n_dmarc.{D} TXT\n'
    got = by_name(text)
    assert got["spf sender"].status == "fail" and "include:_spf.google.com" in got["spf sender"].detail
    assert got["dkim"].status == "fail" and got["dmarc"].status == "fail" and "no DMARC record" in got["dmarc"].detail
    assert not dns.passed(list(got.values()))


def test_missing_mx_and_spf_fail() -> None:
    got = by_name(f'_dmarc.{D} TXT "v=DMARC1; p=none"\n')
    assert got["mx"].status == "fail" and got["spf"].status == "fail"
    assert (got["dmarc"].status, got["dmarc reports"].status) == ("warn", "warn")


def test_two_spf_records_fail_and_a_permissive_or_long_spf_fails() -> None:
    two = f'{D} TXT "v=spf1 -all"\n{D} TXT "v=spf1 ~all"\n'
    assert "2 SPF records" in by_name(two)["spf"].detail
    many = " ".join(f"include:s{i}.example.net" for i in range(10))
    got = by_name(f'{D} TXT "v=spf1 include:_spf.google.com {many} +all"\n')
    assert got["spf ending"].status == "fail" and got["spf lookups"].status == "fail"
    assert "11 DNS lookups" in got["spf lookups"].detail
    assert by_name(f'{D} TXT "v=spf1 include:_spf.google.com redirect=_spf.example.net"\n')["spf ending"].status \
        == "pass"
    assert by_name(f'{D} TXT "v=spf1"\n')["spf ending"].status == "fail"


def test_dkim_by_cname_a_revoked_key_and_each_sender() -> None:
    assert by_name(f"selector2._domainkey.{D} CNAME selector2-x.onmicrosoft.example.\n", "outlook")["dkim"].status \
        == "pass"
    revoked = by_name(f'google._domainkey.{D} TXT "v=DKIM1; p="\n')["dkim"]
    assert revoked.status == "fail" and "revoked" in revoked.detail
    assert by_name(f'google._domainkey.{D} TXT "unrelated"\n')["dkim"].status == "fail"
    assert set(dns.SENDERS) == {"gmail", "outlook", "sendgrid", "mailgun"}


def test_dmarc_policies() -> None:
    assert by_name(f'_dmarc.{D} TXT "v=DMARC1; p=reject; rua=mailto:r@example.com"\n')["dmarc"].status == "pass"
    assert by_name(f'_dmarc.{D} TXT "v=DMARC1; rua=mailto:r@example.com"\n')["dmarc"].status == "fail"
    two = by_name(f'_dmarc.{D} TXT "v=DMARC1; p=none"\n_dmarc.{D} TXT "v=DMARC1; p=reject"\n')["dmarc"]
    assert two.status == "fail" and "2 DMARC records" in two.detail


def test_cli_reports_each_check_and_exits_by_readiness(tmp_path: Path) -> None:
    good, bad = tmp_path / "good.txt", tmp_path / "bad.txt"
    good.write_text(GOOD, encoding="utf-8")
    bad.write_text(f"{D} MX 10 mx.example.net.\n", encoding="utf-8")
    lines: list[str] = []
    db = ["--db", str(tmp_path / "w.db")]
    assert connect.run([*db, "dns-check", D, "--records", str(good), "--sender", "gmail"], say=lines.append) == 0
    assert lines[-1] == "example.com: ready to send through gmail" and lines[0].startswith("pass  mx:")
    assert connect.run([*db, "dns-check", D, "--records", str(bad), "--sender", "gmail"], say=lines.append) == 1
    assert lines[-1] == "example.com: not ready to send through gmail"


def test_cli_refuses_a_missing_records_file(tmp_path: Path) -> None:
    lines: list[str] = []
    missing = str(tmp_path / "none.txt")
    code = connect.run(["--db", str(tmp_path / "w.db"), "dns-check", D, "--records", missing, "--sender", "gmail"],
                       say=lines.append)  # fmt: skip
    assert code == 1 and "run make dns-check first" in lines[-1]
    with pytest.raises(mail.MailError, match="can't be read"):
        connect._dns_check(type("A", (), {"records": missing, "domain": D, "sender": "gmail"})(), print)
