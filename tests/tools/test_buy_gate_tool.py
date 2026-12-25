"""The buy gate (tools/buy-gate): what blocks a purchase, and every way around it. Made-up companies and people."""
import csv
import importlib.util
import json
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

GATE = Path(__file__).resolve().parents[2] / "tools" / "buy-gate" / "gate.py"
TODAY = date.today()
AGO = lambda n: (TODAY - timedelta(days=n)).isoformat()  # noqa: E731
OWN = "https://acme.example/about"


@pytest.fixture
def g(tmp_path: Any, monkeypatch: Any) -> Any:
    monkeypatch.setenv("BUY_GATE_HOME", str(tmp_path / "home"))
    spec = importlib.util.spec_from_file_location("gate", GATE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LOCKED", "")
    (tmp_path / "home/.local/bin").mkdir(parents=True)
    mod.TREG.write_text("#!/bin/sh\necho real \"$@\"\n")
    mod.TREG.chmod(0o755)
    assert mod.install(lambda _: None) == 0
    return mod


def good() -> Any:
    ev = lambda check, value, url=OWN, who="", quote="", when="", why="": {  # noqa: E731
        "Website": "acme.example", "Check": check, "Contact Name": who, "Value": value, "Quote": quote,
        "Source URL": url, "Checked On": AGO(0), "Happened On": when, "Why It Matters": why}
    why = "Orders from the empty territory may be slipping; show Sam who stopped ordering"
    lead = lambda name, title, page: {  # noqa: E731
        "Account": "Acme", "Website": "acme.example", "Contact Name": name, "Contact Title": title,
        "Contact LinkedIn URL": f"https://www.linkedin.com/in/{page}", "Work Email": "", "Phone": ""}
    pf = lambda name, title, url: {  # noqa: E731
        "Account": "Acme", "Contact Name": name, "Source": "page" if url else "Clay people search", "Source URL": url, "Checked On": AGO(1),
        "Name Seen": name, "Company Website Seen": "acme.example", "Title Seen": title, "Still There": "yes"}
    return {
        "companies.csv": [{"Account": "Acme", "Website": "acme.example"}],
        "evidence.csv": [
            ev("owner", "family", quote="owned by the Reed family"),
            ev("sales", "20-40", "https://one.example/a"), ev("sales", "31.5", "https://two.example/a"),
            ev("staff", "60", "https://one.example/a"), ev("staff", "50-100", "https://two.example/a"),
            ev("sales team", "9", "https://one.example/a"),
            ev("software team", "none found"), ev("software team", "none found", "https://two.example/a"),
            ev("reorders", "yes", quote="parts for every shop"), ev("state", "TX"),
            ev("signal", "sales job open", "https://jobs.example/1", "Sam Reed", "outside sales Houston", AGO(80), why),
            ev("signal", "sales job open", "https://jobs.example/1", "Kim Lott", "outside sales Houston", AGO(80), why),
            ev("signal", "new owner or leader", OWN, "Kim Lott", "Kim Lott joined as VP", AGO(100), why)],
        "leads.csv": [lead("Sam Reed", "President", "samreed"), lead("Kim Lott", "VP Sales", "kimlott")],
        "proof.csv": [pf("Sam Reed", "President", OWN), pf("Sam Reed", "President", "https://two.example/s"),
                      pf("Kim Lott", "Vice President of Sales", "https://three.example/k"),
                      pf("Kim Lott", "VP Sales", ""),
                      pf("Kim Lott", "VP Sales", "https://two.example/k")]}


PAGES = {OWN: "owned by reed family parts for every shop kim lott joined as vice president", "https://jobs.example/1": "outside sales houston"}


def write(g: Any, folder: Any, data: Any, **council: Any) -> Any:
    folder.mkdir(exist_ok=True)
    (folder / "council").mkdir(exist_ok=True)
    for name, rows in data.items():
        with (folder / name).open("w", newline="") as f:
            out = csv.DictWriter(f, rows[0])
            out.writeheader()
            out.writerows(rows)
    for name in g.COUNCIL:
        (folder / "council" / name).write_text("x" * 300)
    ruling = {"digest": g.load(folder)[1], "finished": True, "chairman": True, "advisors": 5, "reviews": 5,
              "companies": {"acme.example": {"ruling": "buy", "holds": []}}, **council}
    (folder / "council.json").write_text(json.dumps(ruling))
    return folder


def check(g, folder, pages=PAGES):
    said = []
    return g.check(folder, said.append, pages.get), "\n".join(said)


def test_a_finished_batch_passes_and_names_the_price(g: Any, tmp_path: Any) -> None:
    code, said = check(g, write(g, tmp_path / "b", good()))
    assert code == 0, said
    assert "The most it can cost: $0.52" in said


# One thing wrong at a time: (file, row, column, value, what must be said)
WRONG = [
    ("evidence.csv", 0, "Value", "bigger group", "owner is 'bigger group'"),
    ("evidence.csv", 0, "Quote", "owned by someone else entirely", "owner: I opened its page"),
    ("evidence.csv", 0, "Quote", "", "at least 3 words"),
    ("evidence.csv", 0, "Source URL", "", "no https page"),
    ("evidence.csv", 0, "Checked On", AGO(9), "over 7 days ago"),
    ("evidence.csv", 0, "Checked On", "soon", "isn't a past day"),
    ("evidence.csv", 0, "Check", "vibes", "isn't a check I know"),
    ("evidence.csv", 1, "Value", "big", "isn't a number"),
    ("evidence.csv", 1, "Value", "40-20", "isn't a number"),
    ("evidence.csv", 1, "Value", "25-75", "not settled: 1 source(s) inside"),
    ("evidence.csv", 1, "Value", "120", "1 inside 10-50, 1 outside, 3 inside needed".replace("1 inside", "1 source(s) inside")),
    ("evidence.csv", 2, "Source URL", "https://www.one.example/b", "not settled: 1 source(s)"),
    ("evidence.csv", 3, "Value", "900", "staff not settled"),
    ("evidence.csv", 5, "Value", "1", "no confirmed sales team"),
    ("evidence.csv", 6, "Value", "two developers", "own software"),
    ("evidence.csv", 7, "Source URL", OWN, "two different places"),
    ("evidence.csv", 8, "Source URL", "https://two.example/a", "businesses reorder"),
    ("evidence.csv", 9, "Value", "NY", "state we sell in"),
    ("evidence.csv", 10, "Value", "nice website", "isn't one of our signals"),
    ("evidence.csv", 10, "Happened On", "", "no confirmed date"),
    ("evidence.csv", 10, "Happened On", AGO(-3), "no confirmed date"),
    ("evidence.csv", 10, "Happened On", AGO(400), "over a year old"),
    ("evidence.csv", 10, "Happened On", AGO(52), "counts from"),
    ("evidence.csv", 10, "Why It Matters", "good fit", "why it matters to them"),
    ("evidence.csv", 10, "Contact Name", "Ann Other", "Sam Reed: no dated signal"),
    ("evidence.csv", 12, "Value", "price increase", "signals too weak: 2 different, 4 points"),
    ("evidence.csv", 12, "Value", "sales job open", "signals too weak: 1 different, 3 points"),
    ("evidence.csv", 12, "Quote", "Kim Lott became CEO", "signal 'new owner or leader': I opened"),
    ("evidence.csv", 10, "Website", "other.example", "isn't in companies.csv"),
    ("leads.csv", 0, "Contact Title", "", "no job title"),
    ("leads.csv", 0, "Contact LinkedIn URL", "https://linkedin.com/company/acme", "no LinkedIn page of their own"),
    ("leads.csv", 1, "Contact LinkedIn URL", "https://linkedin.com/in/SamReed/", "needs 2 different people"),
    ("leads.csv", 0, "Contact Name", "Sam R.", "no full name"),
    ("leads.csv", 0, "Contact Title", "Vice President", "nobody on it is the owner"),
    ("proof.csv", 0, "Still There", "no", "still working there"),
    ("proof.csv", 0, "Title Seen", "Former President", "still working there"),
    ("proof.csv", 1, "Title Seen", "Vice President", "shows another job title"),
    ("proof.csv", 0, "Name Seen", "Sam Reid", "shows another name"),
    ("proof.csv", 0, "Company Website Seen", "acme.test", "this company's website"),
    ("proof.csv", 0, "Checked On", AGO(30), "over 7 days ago"),
    ("proof.csv", 0, "Source URL", "", "has no page address"),
    ("proof.csv", 0, "Source URL", "https://three.example/s", "isn't proven"),
    ("proof.csv", 2, "Source URL", "https://linkedin.com/in/kimlott", "never opened"),
    ("proof.csv", 3, "Source", "guess", "has no page address"),
    ("proof.csv", 4, "Source URL", "https://www.three.example/k2", "Kim Lott: still working there isn't proven"),
    ("proof.csv", 0, "Contact Name", "Sam Read", "fits nobody"),
    ("companies.csv", 0, "Website", "", "no website"),
]


@pytest.mark.parametrize("name,row,column,value,expected", WRONG, ids=range(len(WRONG)))
def test_one_thing_wrong_blocks_the_batch(g: Any, tmp_path: Any, name: Any, row: Any, column: Any, value: Any, expected: Any) -> None:
    data = good()
    data[name][row][column] = value
    code, said = check(g, write(g, tmp_path / "b", data))
    assert code == 1 and expected in said and "BLOCKED" in said, said
    assert g.passed() == {}


@pytest.mark.parametrize("row", [n for n in range(13) if n != 11])
def test_leaving_out_any_piece_of_company_research_blocks(g: Any, tmp_path: Any, row: Any) -> None:
    data = good()
    del data["evidence.csv"][row]
    assert check(g, write(g, tmp_path / "b", data))[0] == 1


@pytest.mark.parametrize("change,expected", [
    ({"finished": False}, "hasn't finished"), ({"advisors": 4}, "hasn't finished"), ({"digest": "old"}, "changed after"),
    ({"companies": {}}, "no ruling"), ({"companies": {"acme.example": {"ruling": "hold", "holds": []}}}, "'hold'"),
    ({"companies": {"acme.example": {"ruling": "buy", "holds": ["size"]}}}, "1 open hold"),
    ({"companies": []}, "no council verdict"), ({"companies": {"acme.example": {}}}, "no council verdict")])
def test_no_purchase_without_the_councils_final_yes(g: Any, tmp_path: Any, change: Any, expected: Any) -> None:
    code, said = check(g, write(g, tmp_path / "b", good(), **change))
    assert code == 1 and expected in said, said


def test_council_and_batch_files_must_be_there(g: Any, tmp_path: Any) -> None:
    b = write(g, tmp_path / "b", good())
    (b / "council/reviews.md").write_text("done")
    assert "council/reviews.md is missing or empty" in check(g, b)[1]
    (b / "council.json").unlink()
    assert "no council verdict" in check(g, b)[1]
    (b / "proof.csv").write_text("Account\nAcme\n")
    with pytest.raises(g.Refused, match="missing column"):
        check(g, b)
    (b / "proof.csv").write_text("Account\n")
    with pytest.raises(g.Refused, match="no rows"):
        check(g, b)
    (b / "leads.csv").write_text((b / "leads.csv").read_text().replace("Acme,", "Acme,extra,", 1))
    with pytest.raises(g.Refused, match="too many or too few"):
        g.load(b)
    (b / "leads.csv").unlink()
    with pytest.raises(g.Refused, match="missing from the batch"):
        check(g, b)


def test_pages_that_dont_open_block(g: Any, tmp_path: Any) -> None:
    code, said = check(g, write(g, tmp_path / "b", good()), {})
    assert code == 1 and "signal 'sales job open': I opened" in said and "owner: I opened" in said
    assert g.open_page("https://127.0.0.1:9/") is None


def test_a_page_is_read_as_a_person_sees_it(g: Any, monkeypatch: Any) -> None:
    class Page:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, _): return b"<script>hidden words</script><p>Owned by the <b>Reed</b> family &amp; sons</p>"
    monkeypatch.setattr(g.urllib.request, "urlopen", lambda *_, **__: Page())
    text = g.open_page("https://acme.example/")
    assert g.words("owned by the Reed family") in text and "hidden" not in text


def test_the_size_rule_gives_the_councils_own_two_rulings(g: Any) -> None:
    rows = lambda *v: [{"Value": x, "Source URL": f"https://s{n}.example/"} for n, x in enumerate(v)]  # noqa: E731
    # Passed: three sources agree, one stands alone. Held: $6.4M to $62.2M.
    assert g.in_range(rows("40.3", "40.3", "46.4", "25-75", "100-250"), g.SALES, "sales") == []
    assert g.in_range(rows("10-25", "25-75", "10-100", "6.4", "62.2"), g.SALES, "sales")


# ---- buying ----
def approved(g, tmp_path, data=None):
    b = write(g, tmp_path / "b", data or good())
    assert check(g, b)[0] == 0
    digest = g.passed()["digest"]
    answer = ask(g, f"python3 {g.SELF} run {b} {digest}")
    assert answer[0] == "ask" and "$0.52" in answer[1] and "Acme" in answer[1] and "Sam Reed" in answer[1]
    return b, digest


def ask(g, command, tool="Bash", mode="auto", **given):
    raw = g.hook(json.dumps({"tool_name": tool, "permission_mode": mode, "cwd": str(g.HOME),
                             "tool_input": {"command": command, **given}}))
    out = json.loads(raw)["hookSpecificOutput"] if raw else None
    return out and (out["permissionDecision"], out["permissionDecisionReason"])


def test_an_approved_batch_is_bought_once(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    calls = []
    buyer = lambda item, x: (calls.append((item, x["Contact Name"])), (f"{item}-found", 0.02))[1]  # noqa: E731
    assert g.run(b, digest, lambda _: None, buyer) == 0
    assert [c[0] for c in calls] == ["email", "email", "phone", "phone"]
    assert "phone-found" in (b / "bought.csv").read_text()
    with pytest.raises(g.Refused, match="no pass"):
        g.run(b, digest, print, buyer)
    assert "already paid for before" in check(g, b)[1] and len(calls) == 4


def test_no_phones_when_an_email_is_missing(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    calls = []
    g.run(b, digest, lambda _: None, lambda item, x: (calls.append(item), (None, 0.01))[1])
    assert calls == ["email", "email"]


def test_run_refuses_without_dontas_prompt_or_after_a_change(g: Any, tmp_path: Any) -> None:
    b = write(g, tmp_path / "b", good())
    check(g, b)
    digest = g.passed()["digest"]
    with pytest.raises(g.Refused, match="Donta wasn't asked"):
        g.run(b, digest, print, None)
    ask(g, f"python3 {g.SELF} run {b} {digest}")
    data = good()
    data["leads.csv"].append({**data["leads.csv"][0], "Contact Name": "Extra Person"})
    write(g, b, data)
    with pytest.raises(g.Refused, match="changed after it passed"):
        g.run(b, digest, print, None)


def test_spending_stops_at_the_approved_amount(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    with pytest.raises(g.Refused, match="over its"):
        g.run(b, digest, lambda _: None, lambda *_: ("x", 0.50))
    assert g.ledger()[-1]["cost"] == 0.50


def test_the_approved_total_holds_even_when_the_record_is_smaller(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    g.save(g.PASSED, {**g.passed(), "most": 0.10})
    with pytest.raises(g.Refused, match="could pass what Donta approved"):
        g.run(b, digest, lambda _: None, lambda *_: ("x", None))
    assert len([e for e in g.ledger() if e["state"] == "started"]) == 1


def seller(g: Any, answer: Any) -> Any:
    g.REAL.write_text(f"#!/bin/sh\necho \"$@\" >> {g.BASE}/args\ncat <<'X'\n{answer}\nX\n")
    g.REAL.chmod(0o755)


def reply(item, verdict, cost=9000, outcome="hit", checked=True, match=True, **more):
    return json.dumps({"result": {"output": {item: "it", **more}, "_treg": {"outcome": outcome, "domain_match": match,
                       "verification": {"verdict": verdict, "checked": checked}}}, "_treg": {"charged_micro": cost}})


def test_a_lookup_sends_the_cap_and_keeps_only_checked_answers(g: Any) -> None:
    lead = good()["leads.csv"][0]
    seller(g, reply("email", "valid"))
    assert g.buy("email", lead) == ("it", 0.009)
    assert "X-Treg-Route-Max-Cost: 0.06" in (g.BASE / "args").read_text()
    for bad in (reply("email", "unknown"), reply("email", "valid", outcome="weak"), reply("email", "valid", match=False),
                reply("email", "valid", checked=False)):
        seller(g, bad)
        assert g.buy("email", lead) == (None, 0.009)
    seller(g, reply("phone", "match"))
    assert g.buy("phone", lead)[0] == "it"
    seller(g, reply("phone", "match", line_type="switchboard"))
    assert g.buy("phone", lead)[0] is None
    for broken in ("oops", "{}", "[]", reply("email", "valid", cost=None)):
        seller(g, broken)
        with pytest.raises(g.Refused, match="cost isn't known"):
            g.buy("email", lead)


def test_a_run_stops_when_the_gate_is_out_of_place(g: Any, tmp_path: Any) -> None:
    b, digest = approved(g, tmp_path)
    g.TREG.write_text("#!/bin/sh\necho updated\n")  # what an update of the command would do
    with pytest.raises(g.Refused, match="out of place"):
        g.run(b, digest)
    assert g.ledger() == []


# ---- ways around it ----
BLOCKED = [
    "treg call treg.people.phone.find --data '{}'", "~/.local/bin/treg --json call treg.people.email.find",
    "treg topup", "treg --json topup", "tr''eg call x", "tr\\eg call x", "bash -c 'treg call x'", "T=~/.local/bin/treg; $T call x",
    "treg balance; treg call x", "treg balance && treg call x", "treg balance | sh", "treg balance $(treg call x)",
    "treg balance\ntreg call x", "cd /tmp && treg call x", "env treg call x", "xargs treg call < ids",
    "curl https://treg.to/call/x -d '{}'", "curl -H 'X-Treg-Token: a' https://example.com", "claude mcp call treg call",
    "python3 -c \"import subprocess; subprocess.run(['treg','call'])\"", "python3 - <<E\nimport os\nos.system('treg call')\nE",
    "python3 lookup.py", "./lookup.py", "cd . && python3 -u lookup.py", "python3 ~/lookup.py", "nohup sh lookup.py &",
    "treg call contactout.people.phone.available --query profile=https://x --data '{}'",
    "treg call contactout.people.phone.find --query profile=https://x",
]


@pytest.mark.parametrize("command", BLOCKED)
def test_ways_to_pay_are_blocked(g: Any, command: Any) -> None:
    (g.HOME / "lookup.py").write_text("import subprocess\nsubprocess.run(['/x/treg', 'call', 'y'])\n")
    for mode in ("auto", "bypassPermissions", "default"):
        assert ask(g, command, mode=mode)[0] == "deny"


@pytest.mark.parametrize("command", [
    "treg balance", "treg --json balance", "treg catalog search phone | head -5", "treg catalog get treg.people.phone.find",
    "~/.local/bin/treg --json balance 2>/dev/null",
    "treg --json call contactout.people.phone.available --query profile=https://www.linkedin.com/in/samreed",
    "ls -la", "git status", "cat leads/treg-to-clay/README.md", "python3 prepare_batch.py treg.csv out.json", "python3 fine.py"])
def test_free_looks_and_other_work_carry_on(g: Any, command: Any) -> None:
    (g.HOME / "fine.py").write_text("print('hello')\n")
    assert ask(g, command) is None


def test_the_gate_cannot_be_edited_around(g: Any) -> None:
    for command in (f"rm -rf {g.BASE}", "echo '{}' > ~/.hilkane/buy-gate/passed.json", f"{g.REAL} call x",
                    f"python3 {g.SELF} uninstall; ls", f"python3 {g.SELF} run a b; ls", f"python3 {g.SELF} run a"):
        assert ask(g, command)[0] == "deny"
    for command in (f"python3 {g.SELF} uninstall", "python3 '/x/GTM Stack/gate.py' install"):
        assert ask(g, command)[0] == "ask" and ask(g, command, mode="bypassPermissions")[0] == "deny"
    for path in (g.SELF, g.PASSED, g.TREG):
        assert ask(g, "", "Write", file_path=str(path))[0] == "deny"
    assert ask(g, "", "Edit", file_path=str(g.SETTINGS))[0] == "ask"
    assert ask(g, "sed -i '' s/a/b/ ~/.claude/settings.json")[0] == "ask"
    assert ask(g, "", "Edit", file_path=str(g.HOME / "notes.md")) is None


def test_connected_tools(g: Any) -> None:
    for name in ("mcp__treg__call", "mcp__treg__call_media", "mcp__claude_ai_Treg__call", "mcp__treg__new_thing",
                 "mcp__Clay__add-contact-data-points", "mcp__claude_ai_Clay__run_subroutine"):
        assert ask(g, "", name)[0] == "deny"
    for name in ("mcp__treg__balance", "mcp__treg__catalog_get", "mcp__Clay__search-contacts", "mcp__github__call"):
        assert ask(g, "", name) is None
    assert ask(g, "", "WebFetch", url="https://treg.to/call/x")[0] == "deny"
    assert ask(g, "", "WebFetch", url="https://treg.to/llms.txt") is None


def test_run_needs_a_pass_and_a_session_that_can_ask(g: Any, tmp_path: Any) -> None:
    assert "hasn't passed" in ask(g, f"python3 {g.SELF} run b 123")[1]
    b = write(g, tmp_path / "b", good())
    check(g, b)
    line = f"python3 {g.SELF} run {b} {g.passed()['digest']}"
    for mode in ("bypassPermissions", "dontAsk", ""):
        assert ask(g, line, mode=mode)[0] == "deny"
    g.save(g.PASSED, {**g.passed(), "at": time.time() - 90000})
    assert ask(g, line)[0] == "deny"
    assert ask(g, f"python3 {g.SELF} check {b}") is None


def test_a_broken_gate_stays_shut_only_around_buying(g: Any) -> None:
    assert '"deny"' in g.hook("{not json treg")
    assert g.hook("{not json") == ""


# ---- on and off ----
def test_install_keeps_other_settings_and_uninstall_puts_everything_back(g: Any) -> None:
    g.uninstall(lambda _: None)
    assert g.TREG.read_text().startswith("#!/bin/sh\necho real")
    mine = {"model": "x", "hooks": {"Stop": [1], "PreToolUse": [{"matcher": "Read", "hooks": []}]}}
    g.SETTINGS.write_text(json.dumps(mine))
    for _ in range(2):
        assert g.install(lambda _: None) == 0
    now = json.loads(g.SETTINGS.read_text())
    assert now["model"] == "x" and now["hooks"]["Stop"] == [1] and len(now["hooks"]["PreToolUse"]) == 2
    g.uninstall(lambda _: None)
    assert json.loads(g.SETTINGS.read_text()) == mine


def test_an_update_of_the_command_is_seen_and_install_repairs_it(g: Any) -> None:
    g.TREG.write_text("#!/bin/sh\necho newer \"$@\"\n")
    said = []
    assert g.status(said.append) == 1 and "may have replaced it" in said[0]
    assert g.install(lambda _: None) == 0 and "newer" in g.REAL.read_text()


def test_unreadable_settings_are_left_alone(g: Any) -> None:
    g.SETTINGS.write_text("{oops")
    with pytest.raises(g.Refused, match="nothing was changed"):
        g.install()
    assert g.SETTINGS.read_text() == "{oops"
    g.SETTINGS.write_text(json.dumps({"disableAllHooks": True}))
    assert g.status(lambda _: None) == 1


def test_a_linked_command_goes_behind_the_gate_and_back(g: Any, tmp_path: Any) -> None:
    g.uninstall(lambda _: None)
    target = tmp_path / "elsewhere"
    g.TREG.rename(target)
    g.TREG.symlink_to(target)
    assert g.install(lambda _: None) == 0 and "echo real" in target.read_text()
    g.uninstall(lambda _: None)
    assert g.TREG.is_symlink() and g.TREG.resolve() == target


def test_the_stand_in_blocks_scripts_the_hook_never_saw(g: Any) -> None:
    env = {**os.environ, "BUY_GATE_HOME": str(g.HOME)}
    ran = subprocess.run([str(g.TREG), "--json", "call", "x"], capture_output=True, text=True, env=env)
    assert ran.returncode == 1 and "blocked" in ran.stderr and "real" not in ran.stdout
    ran = subprocess.run([str(g.TREG), "balance"], capture_output=True, text=True, env=env)
    assert ran.stdout.strip() == "real balance"


def test_command_line(g: Any, tmp_path: Any, capsys: Any, monkeypatch: Any) -> None:
    b = write(g, tmp_path / "b", good())
    monkeypatch.setattr(g, "open_page", PAGES.get)
    assert g.main(["check", str(tmp_path / "none")]) == 1 and "REFUSED" in capsys.readouterr().err
    assert g.main(["run", str(b), "x"]) == 1 and g.main(["log"]) == 0 and g.main(["status"]) == 0 and g.main([]) == 2
    g.note(who="a", item="email")
    assert g.main(["log"]) == 0 and '"who": "a"' in capsys.readouterr().out
    g.LEDGER.write_text("oops")
    assert g.main(["log"]) == 1


def test_a_batch_over_the_limit_or_with_nothing_to_buy(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    data = good()
    for lead in data["leads.csv"]:
        lead.update({"Work Email": "a@acme.example", "Phone": "713-555-0100"})
    code, said = check(g, write(g, tmp_path / "b", data))
    assert code == 1 and "Nothing to buy" in said
    monkeypatch.setattr(g, "BATCH_MAX", 0.40)
    assert "one batch may not pass $0.40" in check(g, write(g, tmp_path / "c", good()))[1]


def test_check_works_where_the_gate_is_not_installed(g: Any, tmp_path: Any) -> None:
    g.SELF.unlink()
    code, said = check(g, write(g, tmp_path / "b", good()))
    assert code == 0 and "nothing can be bought from here" in said and not g.PASSED.exists()


def test_only_missing_details_are_bought(g: Any, tmp_path: Any) -> None:
    data = good()
    data["leads.csv"][0]["Work Email"] = "sam@acme.example"
    b = write(g, tmp_path / "b", data)
    check(g, b)
    digest = g.passed()["digest"]
    ask(g, f"python3 {g.SELF} run {b} {digest}")
    calls = []
    g.run(b, digest, lambda _: None, lambda item, x: (calls.append((item, x["Contact Name"])), ("v", 0.01))[1])
    assert calls == [("email", "Kim Lott"), ("phone", "Sam Reed"), ("phone", "Kim Lott")]


def test_odd_commands_and_files(g: Any, monkeypatch: Any) -> None:
    assert ask(g, "treg balance 'oops")[0] == "deny"
    assert ask(g, "echo 'oops") is None and ask(g, f"python3 {g.SELF} 'oops")[0] == "deny"
    (g.HOME / "data.bin").write_bytes(b"\0treg call")
    assert ask(g, "python3 data.bin") is None
    monkeypatch.setattr(g.Path, "is_file", lambda _: (_ for _ in ()).throw(OSError()))
    assert list(g.scripts("python3 x.py", None)) == []


def test_hook_from_the_command_line_and_a_hook_that_fails_open(g: Any, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO('{"tool_name": "mcp__treg__call"}'))
    assert g.main(["hook"]) == 0 and '"deny"' in capsys.readouterr().out
    g.SELF.write_text("print('')")
    assert any("trial purchase" in w for w in g.faults())


def test_uninstall_when_nothing_is_there(g: Any) -> None:
    g.uninstall(lambda _: None)
    g.SETTINGS.unlink()
    g.TREG.unlink()
    assert g.uninstall(lambda _: None) == 0 and g.head(g.TREG) == ""
    g.SETTINGS.write_text('{"hooks": {"PreToolUse": 5}}')
    with pytest.raises(g.Refused):
        g.settings()


def test_nothing_is_bought_while_the_gate_is_locked(g: Any, tmp_path: Any, monkeypatch: Any) -> None:
    b, digest = approved(g, tmp_path)
    monkeypatch.setattr(g, "LOCKED", "locked for now")
    assert ask(g, f"python3 {g.SELF} run {b} {digest}")[0] == "deny"
    with pytest.raises(g.Refused, match="locked for now"):
        g.run(b, digest)
