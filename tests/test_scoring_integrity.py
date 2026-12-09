import csv
import json

import pytest

from mgeval.items import ROOT, load_jsonl, load_split
from mgeval.providers import ProviderError, ReplayProvider, make_provider
from mgeval.runner import run
from mgeval.scoring import (
    LLMJudge,
    MockJudge,
    ReplayJudge,
    parse_judge_with_status,
    score_item,
)

EXAMPLE = load_jsonl(ROOT / "docs" / "example_item.jsonl")[0]


class _FlakyProvider:
    name = "flaky:test"

    def __init__(self, fail_ids: set[str]):
        self.fail_ids = fail_ids

    def respond_item(self, item: dict) -> str:
        if item["id"] in self.fail_ids:
            raise ProviderError(f"simulated failure on {item['id']}")
        final = {c["name"]: c["value"] for c in item["numeric_checks"]}
        return item["reference_answer"] + "\n\nFINAL_JSON: " + json.dumps(final)


class _StubJudgeProvider:
    name = "stub-judge:test"

    def __init__(self, replies: list[str]):
        self._replies = list(replies)

    def complete(self, system: str, prompt: str, max_tokens: int) -> str:
        return self._replies.pop(0)


def test_errored_items_counted_as_zero_in_denominator(tmp_path):
    items = load_split("public")[:4]
    fail_ids = {it["id"] for it in items[1:]}  # 3 of 4 items fail
    cand = _FlakyProvider(fail_ids)

    summary = run(items, [cand], MockJudge(), tmp_path / "out", runs=2, log=lambda *a: None)
    row = summary["models"][cand.name]

    # All 4 items stay in the denominator; no survivorship-bias drop.
    assert row["items"] == 4
    assert row["runs"] == 2
    assert row["error_count"] == 6  # 3 failed items x 2 runs
    assert row["error_rate"] == pytest.approx(0.75)
    assert summary["error_count"] == 6
    assert summary["error_rate"] == pytest.approx(0.75)

    # Exact denominator check: only item[0] earns points; items[1:] contribute full available to denominator.
    earned_0 = sum(int(r["points"]) for r in items[0]["rubric"]) + sum(
        int(c.get("points", 2)) for c in items[0]["numeric_checks"]
    )
    total_avail = sum(
        sum(int(r["points"]) for r in it["rubric"]) + sum(int(c.get("points", 2)) for c in it["numeric_checks"])
        for it in items
    )
    expected_pct = round(100.0 * earned_0 / total_avail, 1)
    assert row["overall_pct"] == expected_pct
    assert row["overall_pct"] < 50.0
    assert row["run_pcts"] == [expected_pct, expected_pct]

    # responses.jsonl and scores.csv record all 8 calls (including failed 0.0 calls)
    resp_rows = [json.loads(line) for line in (tmp_path / "out" / "responses.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(resp_rows) == 8
    assert sum(1 for r in resp_rows if r["error"] is not None) == 6
    assert all(r["earned"] == 0 for r in resp_rows if r["error"] is not None)

    with (tmp_path / "out" / "scores.csv").open(encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 8
    assert sum(1 for r in csv_rows if r["error"]) == 6


def test_judge_provider_error_also_counts_zero_in_denominator(tmp_path):
    items = load_split("public")[:2]
    # Only write judge output for item 0; item 1 raises ProviderError in ReplayJudge.
    (tmp_path / f"{items[0]['id']}.json").write_text(
        json.dumps({"criteria": [{"id": r["id"], "awarded": r["points"]} for r in items[0]["rubric"]]}),
        encoding="utf-8",
    )
    judge = ReplayJudge(str(tmp_path), "partial-judge")
    cand = make_provider("mock:reference")
    summary = run(items, [cand], judge, tmp_path / "out", log=lambda *a: None)
    row = summary["models"][cand.name]
    assert row["items"] == 2
    assert row["error_count"] == 1
    assert row["error_rate"] == pytest.approx(0.5)
    assert row["overall_pct"] < 100.0


def test_parse_judge_with_status_distinguishes_malformed_from_genuine_zero():
    genuine_zero = json.dumps({"criteria": [{"id": r["id"], "awarded": 0} for r in EXAMPLE["rubric"]]})
    awarded_ok, err_ok = parse_judge_with_status(genuine_zero, EXAMPLE)
    assert err_ok is False
    assert all(v == 0 for v in awarded_ok.values())

    malformed_cases = [
        "",
        "not json at all",
        "{broken json",
        '{"wrong_key": []}',
        '{"criteria": "not-a-list"}',
        '{"criteria": []}',
        '{"criteria": [{"id": "r1", "awarded": "n/a"}]}',
    ]
    for bad in malformed_cases:
        awarded_bad, err_bad = parse_judge_with_status(bad, EXAMPLE)
        assert err_bad is True, f"expected parse error for {bad!r}"
        assert all(v == 0 for v in awarded_bad.values())


def test_malformed_judge_json_tracked_through_scoring_and_runner(tmp_path):
    items = load_split("public")[:2]
    # Ensure items have no numeric checks skewing, or just use reference mock
    genuine_zero_reply = json.dumps({"criteria": [{"id": r["id"], "awarded": 0} for r in items[0]["rubric"]]})
    malformed_reply = "Sorry, I cannot output JSON right now."

    judge_direct = LLMJudge(_StubJudgeProvider([genuine_zero_reply, malformed_reply]))
    sc0 = score_item(items[0], "answer", judge_direct)
    sc1 = score_item(items[1], "answer", judge_direct)
    assert sc0.judge_parse_error is False
    assert sc1.judge_parse_error is True

    # End-to-end runner tracking via ReplayJudge
    jdir = tmp_path / "judge"
    jdir.mkdir()
    (jdir / f"{items[0]['id']}.json").write_text(genuine_zero_reply, encoding="utf-8")
    (jdir / f"{items[1]['id']}.json").write_text(malformed_reply, encoding="utf-8")

    rec = tmp_path / "answers.jsonl"
    with rec.open("w", encoding="utf-8") as fh:
        for it in items:
            fh.write(json.dumps({"item_id": it["id"], "response": "irrelevant"}) + "\n")

    summary = run(
        items,
        [ReplayProvider(str(rec), "cand")],
        ReplayJudge(str(jdir), "replay-judge"),
        tmp_path / "out",
        log=lambda *a: None,
    )
    row = summary["models"]["cand"]
    assert row["error_count"] == 0
    assert row["parse_error_count"] == 1
    assert row["parse_error_rate"] == pytest.approx(0.5)
    assert summary["parse_error_count"] == 1

    resp_by_id = {
        r["item_id"]: r
        for r in (json.loads(line) for line in (tmp_path / "out" / "responses.jsonl").read_text(encoding="utf-8").splitlines())
    }
    assert resp_by_id[items[0]["id"]]["judge_parse_error"] is False
    assert resp_by_id[items[1]["id"]]["judge_parse_error"] is True

    with (tmp_path / "out" / "scores.csv").open(encoding="utf-8") as fh:
        csv_by_id = {r["item_id"]: r for r in csv.DictReader(fh)}
    assert csv_by_id[items[0]["id"]]["judge_parse_error"] == "False"
    assert csv_by_id[items[1]["id"]]["judge_parse_error"] == "True"
