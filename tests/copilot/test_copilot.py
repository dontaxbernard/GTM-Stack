import json
import re
from pathlib import Path
from typing import Any

import make_copilot_golden
import pytest

from gtm_stack import copilot as cp
from gtm_stack import core as guard
from gtm_stack import evals as ev
from gtm_stack.data import engine_link, sample_data, warehouse

LESSONS = engine_link.read_lessons(cp.LESSONS)
CORPUS, DATA, _ = cp.eval_corpus()
CASES = ev.load_golden(cp.GOLDEN, version=cp.GOLDEN_VERSION)
MODEL = cp.MockModel(cp.load_prompt(cp.ACCEPTED))


def doc(id_: str, kind: str = "lost", text: str = "x", account: str | None = "acc-1") -> cp.Doc:
    return cp.Doc(id_, kind, account, ("vertical=fintech",), "", text)


def test_corpus_leaves_out_exactly_the_planted_stale_signals_and_orphan_contacts() -> None:
    assert CORPUS.report.passed
    assert list(CORPUS.dropped["stale_signals"]) == DATA.answer_key["stale_signals"]
    assert list(CORPUS.dropped["orphan_contacts"]) == DATA.answer_key["orphan_contacts"]
    text = " ".join(d.text for d in CORPUS.docs)
    assert "email" not in json.dumps([d.id for d in CORPUS.docs]) and "@" not in text
    assert not any(c["email_hash"] in text for c in DATA.tables["contacts"][:50])


def test_rows_of_missing_accounts_are_left_out_and_a_mostly_stale_feed_fails_the_corpus() -> None:
    orphan = dict(DATA.tables["signals"][0], signal_id="sig-orphan", account_id="acc-gone")
    tables = dict(DATA.tables, signals=[*DATA.tables["signals"], orphan])
    built = cp.build_corpus(tables, LESSONS, now=sample_data.AS_OF)
    assert built.report.passed and built.dropped["orphan_rows"] == ("sig-orphan",)
    late = cp.build_corpus(DATA.tables, LESSONS, now=sample_data.AS_OF + sample_data.STALE_AFTER)
    assert [r.name for r in late.report.results if not r.passed] == ["stale_signals"]
    empty = cp.build_corpus(dict(DATA.tables, signals=[], touches=[], opportunities=[], contacts=[]), [],
                            now=sample_data.AS_OF)
    assert [r.name for r in empty.report.results if not r.passed] == ["row_count", "null_rate:text", "stale_signals",
                                                                      "orphans"]


def test_corpus_checks_fail_on_repeated_ids_and_then_every_request_is_refused() -> None:
    tables = dict(DATA.tables, signals=DATA.tables["signals"] + DATA.tables["signals"][:1])
    bad = cp.build_corpus(tables, LESSONS, now=sample_data.AS_OF)
    assert not bad.report.passed
    assert [r.name for r in bad.report.results if not r.passed] == ["unique_ids"]
    assert cp.ask(bad, MODEL, {"task": "research", "account_id": "acc-00000"})["refused"] is True


def test_unknown_account_is_refused_before_retrieval() -> None:
    out = cp.ask(CORPUS, MODEL, {"task": "research", "account_id": "acc-99999"})
    assert out["refused"] is True and out["citations"] == [] and out["account_id"] == "acc-99999"
    assert cp.ask(CORPUS, MODEL, {})["task"] == ""


def test_nothing_retrieved_is_a_refusal_not_a_guess() -> None:
    dup = next(a["account_id"] for a in DATA.tables["accounts"] if a["account_id"].startswith("acc-d"))
    for task in ("research", "call_prep"):
        assert cp.ask(CORPUS, MODEL, {"task": task, "account_id": dup})["refused"] is True
    nothing = cp.ask(CORPUS, MODEL, {"task": "objection", "account_id": "acc-00000", "objection": "pricey"})
    assert nothing["refused"] is True and "can't answer" in nothing["answer"]


def test_answers_cite_only_retrieved_sources_and_follow_the_prompt_settings() -> None:
    v1 = cp.MockModel(cp.load_prompt("copilot-v1"))
    req = {"task": "call_prep", "account_id": "acc-00003"}  # a fintech account: the engine lesson applies
    a1, a2 = cp.ask(CORPUS, v1, req), cp.ask(CORPUS, MODEL, req)
    assert len(a1["citations"]) == 1 and len(a2["citations"]) == 3
    assert a2["citations"][0].startswith("les-") and not a1["citations"][0].startswith("les-")
    check = cp.grounded_check(CORPUS)
    assert check(a2, CASES[0]).passed and set(a2) == set(cp.OUTPUT_SCHEMA)


def test_objection_scope_segment_keeps_to_the_accounts_own_segment() -> None:
    req = {"task": "objection", "account_id": "acc-00010", "objection": "The cost is too high"}
    seg = CORPUS.accounts["acc-00010"]["segment_id"]
    docs = cp.retrieve(CORPUS, req, MODEL.prompt.settings)
    lost = [d for d in docs if d.kind == "lost"]
    assert lost and all(seg in d.segments for d in lost) and "price" in lost[0].text
    anywhere = cp.retrieve(CORPUS, req, {"objection_scope": "all"})
    assert any(seg not in d.segments for d in anywhere)


def test_grounded_check_catches_invented_and_unshown_citations() -> None:
    check, case = cp.grounded_check(CORPUS), CASES[0]
    assert not check({"answer": "x [opp-99999]", "citations": ["opp-99999"]}, case).passed
    assert not check({"answer": "x", "citations": ["opp-00000"]}, case).passed  # cited but not shown
    assert not check({"answer": "x [opp-00000]", "citations": []}, case).passed  # shown but not cited
    assert not check({"answer": "x [opp-00000]", "citations": "opp-00000"}, case).passed
    assert check({"answer": "x [opp-00000]", "citations": ["opp-00000"]}, case).passed
    # Any bracketed mark counts, so an outside model's own id style can't slip past as uncited.
    assert not check({"answer": "x [ACC-1] [opp-00000]", "citations": ["opp-00000"]}, case).passed
    assert not check({"answer": "x [ opp-00000 ]", "citations": ["opp-00000"]}, case).passed


def test_bm25_ranks_by_shared_words_and_returns_nothing_without_one() -> None:
    docs = [doc("b", text="price budget"), doc("a", text="timing later"), doc("c", text="price price")]
    assert [d.id for _, d in cp.bm25("price", docs)] == ["c", "b"]
    assert cp.bm25("pricey", docs) == [] and cp.bm25("the a", docs) == [] and cp.bm25("price", []) == []
    tied = [doc("z", text="price"), doc("y", text="price")]
    assert [d.id for _, d in cp.bm25("price", tied)] == ["y", "z"]


@pytest.mark.parametrize(
    "text",
    ["version: copilot-v9\nmax_citations: 1\n---\nx", "version: copilot-v1\n---\nx", "version: copilot-v1\nmax_citations: 1"],
)
def test_a_bad_prompt_file_is_refused(tmp_path: Path, text: str) -> None:
    (tmp_path / "copilot-v1.md").write_text(text)
    with pytest.raises(ev.GoldenSetError, match=r"copilot-v1\.md"):
        cp.load_prompt("copilot-v1", tmp_path)


def test_every_prompt_version_has_a_changelog_entry_and_a_committed_result_that_matches() -> None:
    log = (cp.PROMPTS / "CHANGELOG.md").read_text()
    versions = sorted(p.stem for p in cp.PROMPTS.glob("copilot-v*.md"))
    assert cp.ACCEPTED in versions and f"## {cp.ACCEPTED} (accepted)" in log
    for v in versions:
        report = cp.run_version(CORPUS, v, CASES)
        assert f"## {v}" in log and f"{report.pass_rate:.1%} ({sum(r.passed for r in report.results)} of 36)" in log
        assert (cp.RESULTS / f"{v}.json").read_text() == cp.results_json(report, cp.load_prompt(v))


def test_an_edited_prompt_no_longer_matches_its_committed_result(tmp_path: Path) -> None:
    raw = (cp.PROMPTS / f"{cp.ACCEPTED}.md").read_text()
    (tmp_path / f"{cp.ACCEPTED}.md").write_text(raw + "\nBe brief.\n")
    edited = cp.load_prompt(cp.ACCEPTED, tmp_path)
    report = cp.run_version(CORPUS, cp.ACCEPTED, CASES, tmp_path)
    assert cp.results_json(report, edited) != (cp.RESULTS / f"{cp.ACCEPTED}.json").read_text()


def test_the_gate_passes_the_accepted_version_and_blocks_the_older_ones() -> None:
    base = ev.Baseline.from_json(cp.ACCEPTED_RESULT.read_text())
    assert base.prompt_version == cp.ACCEPTED == "copilot-v3"
    rates = {}
    for v in ("copilot-v1", "copilot-v2", "copilot-v3"):
        report = cp.run_version(CORPUS, v, CASES)
        rates[v] = sum(r.passed for r in report.results)
        gate = ev.gate(report, base, min_pass_rate=cp.MIN_PASS_RATE, max_drop=cp.MAX_DROP)
        assert gate.passed is (v == cp.ACCEPTED), (v, gate)
        if v == cp.ACCEPTED:
            assert [r.case_id for r in report.results if not r.passed] == ["objection-035", "objection-036"]
    assert rates == {"copilot-v1": 20, "copilot-v2": 32, "copilot-v3": 34}
    assert all("hard" in c.tags for c in CASES if c.id in ("objection-035", "objection-036"))


def test_citing_everything_fails_the_precision_check(tmp_path: Path) -> None:
    raw = (cp.PROMPTS / "copilot-v2.md").read_text().replace("max_citations: 3", "max_citations: 1000")
    (tmp_path / "copilot-v2.md").write_text(raw)
    report = cp.run_version(CORPUS, "copilot-v2", CASES, tmp_path)
    assert report.pass_rate < cp.MIN_PASS_RATE
    assert any(c.name == "precision" and not c.passed for r in report.results for c in r.checks)


def test_the_golden_script_still_writes_the_committed_golden_set(tmp_path: Path) -> None:
    assert make_copilot_golden.main(tmp_path / "g.json") == 0
    assert (tmp_path / "g.json").read_text() == cp.GOLDEN.read_text()
    tags = [c.tags[0] for c in CASES]
    assert len(CASES) == 36 and (tags.count("research"), tags.count("call_prep"), tags.count("objection")) == (12, 10, 14)


def test_exported_answers_from_the_company_supplied_ai_run_through_the_same_checks(tmp_path: Path) -> None:
    lines = [json.dumps({"input": dict(c.input), "output": cp.ask(CORPUS, MODEL, c.input)}) for c in CASES[:-1]]
    path = tmp_path / "company.jsonl"
    path.write_text("\n".join(lines) + "\n\n")
    report = ev.run_eval(CASES, cp.exported_system(path), prompt_version="company-ai", golden_version="v1",
                         judge_provider=cp.source_judge(CORPUS), checks=cp.checks(CORPUS), rubric=cp.RUBRIC)
    assert [r.case_id for r in report.results if not r.passed] == ["objection-035", "objection-036"]
    assert report.results[-1].case_id == "objection-036" and report.results[-1].metrics["schema_valid_rate"] == 0.0  # no exported answer: a failed case


@pytest.mark.parametrize("line", ['[1, 2]', '"text"', '{"input": {}, "output": "an answer"}', '{"input": {}}'])
def test_an_exported_row_that_is_not_an_object_with_an_object_output_is_refused(tmp_path: Path, line: str) -> None:
    path = tmp_path / "company.jsonl"
    path.write_text(line + "\n")
    with pytest.raises(ValueError, match="object output"):
        cp.exported_system(path)


def test_the_accepted_baseline_must_match_todays_prompt_and_golden_set() -> None:
    accepted = json.loads(cp.ACCEPTED_RESULT.read_text())
    assert cp.baseline_problems(accepted) == []
    for key in ("prompt_version", "prompt_sha256", "golden_sha256"):
        problems = cp.baseline_problems(accepted | {key: "0" * 64})
        assert len(problems) == 1 and problems[0].startswith(f"accepted.json {key} does not match"), problems
    assert len(cp.baseline_problems({})) == 3  # nothing recorded: every check fails, none is skipped


def test_read_sources_goes_through_declared_reads_only(tmp_path: Path) -> None:
    conn = warehouse.connect(":memory:")
    warehouse.migrate(conn)
    for t in sample_data.TABLES:
        warehouse.load(conn, t, DATA.tables[t])
    audit = guard.ListAudit()
    tables, lessons = cp.read_sources(conn, cp.LESSONS, audit=audit)
    assert set(tables) == set(cp.TABLES) and len(tables["accounts"]) == len(DATA.tables["accounts"])
    assert lessons == LESSONS
    assert [(r["system"], r["decision"], r["rule_id"]) for r in audit.records][-1] == ("engine", "allow", "GG5")
    assert all(r["rule_id"] == "GG5" for r in audit.records) and len(audit.records) == 6
    for bad in (guard.Action("warehouse", "read_table", "POST", "warehouse://local/tables/accounts"),
                guard.Action("warehouse", "read_table", "GET", "warehouse://elsewhere/tables/accounts"),
                guard.Action("warehouse", "write_table", "GET", "warehouse://local/tables/accounts")):
        assert guard.decide(bad, cp.POLICY).decision is guard.Decision.DENY


def test_traffic_is_seeded_and_the_plant_is_only_in_the_last_week() -> None:
    planted, clean = cp.traffic(CORPUS), cp.traffic(CORPUS, plant=False)
    assert planted == cp.traffic(CORPUS) and len(planted) == 400
    new = [r for r in planted if r["request"]["account_id"].startswith("acc-new-")]
    assert len(new) == cp.NEW_TERRITORY and {r["week"] for r in new} == {cp.WEEKS[-1]}
    assert not any(r["request"]["account_id"].startswith("acc-new-") for r in clean)


def test_weekly_drift_alerts_only_in_the_planted_week() -> None:
    logged = cp.log_traffic(CORPUS, MODEL, cp.traffic(CORPUS))
    assert set(logged[0]) == {"week", *ev.METRICS} and all(isinstance(r["length"], float) for r in logged)
    weekly = dict(cp.weekly_drift(logged))
    assert [w for w, d in weekly.items() if not d.passed] == [cp.WEEKS[-1]]
    assert weekly[cp.WEEKS[-1]].reasons == ("refusal_rate moved 31 points (allowed 20 points)",)
    clean = cp.weekly_drift(cp.log_traffic(CORPUS, MODEL, cp.traffic(CORPUS, plant=False)))
    assert all(d.passed for _, d in clean) and len(clean) == 3
    assert cp.weekly_drift([]) == []


@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_the_planted_week_alerts_and_clean_weeks_do_not_on_other_seeds(seed: int) -> None:
    planted = cp.weekly_drift(cp.log_traffic(CORPUS, MODEL, cp.traffic(CORPUS, seed=seed)))
    assert [w for w, d in planted if not d.passed] == [cp.WEEKS[-1]]
    clean = cp.weekly_drift(cp.log_traffic(CORPUS, MODEL, cp.traffic(CORPUS, seed=seed, plant=False)))
    assert all(d.passed for _, d in clean)


def test_a_model_that_starts_changing_amounts_moves_the_judge_score() -> None:
    """The old fixed score could never move. Same length, same refusals, wrong amounts: only the judge sees it."""

    class Wrong(cp.MockModel):
        def answer(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            out = super().answer(*args, **kwargs)
            return out | {"answer": re.sub(r"\$(\d)", lambda m: f"${9 - int(m[1]) or 1}", out["answer"])}

    requests = cp.traffic(CORPUS, plant=False)
    last = [r for r in requests if r["week"] == cp.WEEKS[-1]]
    logged = cp.log_traffic(CORPUS, MODEL, [r for r in requests if r not in last])
    logged += cp.log_traffic(CORPUS, Wrong(MODEL.prompt), last)
    drifted = {w: d.reasons for w, d in cp.weekly_drift(logged) if not d.passed}
    assert list(drifted) == [cp.WEEKS[-1]]
    assert len(drifted[cp.WEEKS[-1]]) == 1 and drifted[cp.WEEKS[-1]][0].startswith("judge_score moved ")


def test_drift_fails_closed_when_the_reference_week_lacks_a_metric() -> None:
    rows: list[dict[str, Any]] = [{"week": "w1", "length": 1.0}, {"week": "w2", "length": 1.0}]
    ((week, report),) = cp.weekly_drift(rows)
    assert week == "w2" and not report.passed


def test_what_a_real_crm_leaves_empty_is_left_unsaid_not_a_crash() -> None:
    account = DATA.tables["accounts"][0]
    i = account["account_id"]
    deal = {"account_id": i, "stage": None, "amount": None, "created_at": "2026-05-01T00:00:00Z", "closed_at": None,
            "outcome": None, "loss_reason": None}  # fmt: skip
    deals = [deal | {"opp_id": "open"}, deal | {"opp_id": "won", "outcome": "won"},
             deal | {"opp_id": "lost", "outcome": "lost", "amount": 1200, "closed_at": "2026-06-01T00:00:00Z"},
             deal | {"opp_id": "own words", "outcome": "lost", "loss_reason": "ask Bo, 555-0101"},
             deal | {"opp_id": "known", "outcome": "lost", "loss_reason": "price"}]  # fmt: skip
    person = {"contact_id": "c1", "account_id": i, "role": None, "seniority": None}
    touch = {"touch_id": "t1", "contact_id": "c1", "account_id": i, "sequence_step": 0, "at": "2026-05-02T00:00:00Z"}
    built = cp.build_corpus({"accounts": [account], "contacts": [person], "signals": [], "touches": [touch],
                             "opportunities": deals}, [], now=sample_data.AS_OF)  # fmt: skip
    said = {d.id: d.text.removeprefix(f"{account['name']} ") for d in built.docs}
    assert said == {
        "c1": "contact: job title not recorded.",
        "t1": "was emailed: the contact, step 0, on 2026-05-02.",
        "open": "has an open deal, created 2026-05-01.",
        "won": "won a deal.",
        "lost": "lost a $1,200 deal on 2026-06-01.",
        "own words": "lost a deal.",
        "known": f"lost a deal. Loss reason {cp.REASONS['price']}.",
    }
