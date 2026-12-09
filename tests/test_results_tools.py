"""Offline tests for scripts/results_table.py, check_run.py and repro_manifest.py."""
import contextlib
import csv
import importlib.util
import io
import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REAL = ROOT / "results_v0.1"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    import sys

    sys.path.insert(0, str(ROOT / "scripts"))
    spec.loader.exec_module(mod)
    return mod


results_table = _load("results_table")
check_run = _load("check_run")
repro_manifest = _load("repro_manifest")
summarise = _load("summarise_scores")


def run(mod, *argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = mod.main([str(a) for a in argv])
        except SystemExit as exc:  # argparse usage errors
            code = exc.code
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- synthetic fixtures
def make_items(folder):
    folder.mkdir(parents=True)
    spec = {"AAA": [("T-001", 1), ("T-002", 2)], "BBB": [("T-003", 3)]}
    for cat, entries in spec.items():
        lines = []
        for iid, diff in entries:
            lines.append(json.dumps({
                "id": iid, "category": cat, "difficulty": diff,
                "rubric": [{"id": "r1", "points": 3}, {"id": "r2", "points": 2}],
                "numeric_checks": [{"name": "x", "points": 1}],
            }))
        (folder / f"{cat}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


ITEMS = [("AAA", "T-001", 1), ("AAA", "T-002", 2), ("BBB", "T-003", 3)]  # max 6 each


def make_run(folder, suffix, model, judge, earned=(6, 4, 5), skip=(), extra_row=None):
    folder.mkdir(parents=True, exist_ok=True)
    rows, resp = [], []
    for (cat, iid, diff), e in zip(ITEMS, earned):
        if iid in skip:
            continue
        rows.append([model, iid, cat, diff, e, 6, f"{100.0 * e / 6:.1f}", 1, 1])
        resp.append({"model": model, "judge": judge, "item_id": iid, "earned": e, "available": 6,
                     "rubric_awarded": {"r1": min(e, 3), "r2": max(0, min(e - 3, 2))}})
    if extra_row:
        rows.append(extra_row)
    with open(folder / (f"scores_{suffix}.csv" if suffix else "scores.csv"), "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["model", "item_id", "category", "difficulty", "earned", "available", "pct",
                    "numeric_passed", "numeric_total"])
        w.writerows(rows)
    (folder / (f"responses_{suffix}.jsonl" if suffix else "responses.jsonl")).write_text(
        "\n".join(json.dumps(r) for r in resp) + "\n", encoding="utf-8")


def runner_header():
    tree = ast.parse((ROOT / "mgeval" / "runner.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "writerow"
                and node.args and isinstance(node.args[0], ast.List)
                and all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.args[0].elts)):
            cols = [e.value for e in node.args[0].elts]
            if "judge_parse_error" in cols:
                return cols
    raise AssertionError("scores header not found in mgeval/runner.py")


def write_runner_scores(path, flags):
    cols = runner_header()
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for i, flag in enumerate(flags, 1):
            row = {"model": "model-a", "run": 1, "item_id": f"T-00{i}", "category": "AAA", "difficulty": 1,
                   "earned": 4, "available": 6, "pct": "66.7", "numeric_passed": 1, "numeric_total": 1,
                   "error": "", "judge_parse_error": flag}
            w.writerow([row.get(c, "") for c in cols])


@pytest.fixture
def world(tmp_path):
    make_items(tmp_path / "items")
    res = tmp_path / "res"
    make_run(res, "a", "model-a", "judge-x")
    return tmp_path / "items", res


# ---------------------------------------------------------------- results_table
def test_table_one_row_per_model_judge_pair(tmp_path):
    make_run(tmp_path, "a", "model-a", "judge-x", earned=(6, 6, 6))
    make_run(tmp_path, "b", "model-a", "judge-y", earned=(0, 0, 0))
    code, out, _ = run(results_table, tmp_path / "scores_a.csv", tmp_path / "scores_b.csv", "--format", "json")
    assert code == 0
    rows = {(r["model"], r["judge"]): r["overall_pct"] for r in json.loads(out)["overall"]}
    assert rows == {("model-a", "judge-x"): 100.0, ("model-a", "judge-y"): 0.0}


def test_table_sections_counts_and_dash(tmp_path):
    make_run(tmp_path, "a", "model-a", "judge-x")
    make_run(tmp_path, "b", "model-b", "judge-x", skip=("T-003",))
    code, out, _ = run(results_table, tmp_path / "scores_a.csv", tmp_path / "scores_b.csv")
    assert code == 0
    assert "## Overall" in out and "## By category" in out and "## By difficulty" in out
    rows = [ln for ln in out.splitlines() if ln.startswith("| model-b |")]
    cat_row = rows[1]  # overall row first, then category row
    assert "83.3% (n=2)" in cat_row  # AAA: (6+4)/12
    assert cat_row.rstrip().endswith("| - |")  # BBB not scored for model-b
    assert run(results_table, tmp_path / "scores_a.csv", tmp_path / "scores_b.csv")[1] == out


def test_table_output_formats_and_out_file(tmp_path):
    make_run(tmp_path, "a", "model-a", "judge-x")
    target = tmp_path / "t.csv"
    code, out, _ = run(results_table, tmp_path / "scores_a.csv", "--format", "csv", "--out", target)
    assert code == 0 and out == ""
    rows = list(csv.DictReader(target.open(encoding="utf-8")))
    assert rows[0]["table"] == "overall" and rows[0]["items"] == "3"
    assert {r["table"] for r in rows} == {"overall", "category", "difficulty"}


def test_table_bad_awards_reported_with_file_and_row(tmp_path):
    make_run(tmp_path, "a", "model-a", "judge-x", extra_row=["model-a", "T-001", "AAA", 1, "n/a", 6, 0, 0, 0])
    code, out, err = run(results_table, tmp_path / "scores_a.csv")
    assert code == 1 and out == ""
    assert "scores_a.csv" in err and "non-numeric earned" in err and "Traceback" not in err
    assert " 5 " in err  # the bad line is CSV line 5


def test_table_missing_file_and_column(tmp_path):
    code, _, err = run(results_table, tmp_path / "absent.csv")
    assert code == 1 and "cannot read file" in err
    (tmp_path / "scores_x.csv").write_text("model,item_id\nm,i\n", encoding="utf-8")
    code, _, err = run(results_table, tmp_path / "scores_x.csv")
    assert code == 1 and "missing column" in err


def test_table_judge_parse_error_flag_uses_runner_header(tmp_path):
    ok, bad = tmp_path / "ok" / "scores.csv", tmp_path / "bad" / "scores.csv"
    ok.parent.mkdir()
    bad.parent.mkdir()
    write_runner_scores(ok, [False, "False"])
    code, out, err = run(results_table, ok)
    assert code == 0 and "model-a" in out and err == ""
    write_runner_scores(bad, [False, True])
    code, out, err = run(results_table, bad)
    assert code == 1 and "judge_parse_error" in err and "scores.csv" in err and out == ""


def test_table_plain_run_folder(tmp_path):
    make_run(tmp_path / "r1", "", "model-a", "judge-x")
    code, out, _ = run(results_table, tmp_path / "r1" / "scores.csv", "--format", "json")
    assert code == 0
    assert [(r["model"], r["judge"]) for r in json.loads(out)["overall"]] == [("model-a", "judge-x")]
    make_run(tmp_path / "r2", "", "model-a", "judge-x")
    (tmp_path / "r2" / "responses.jsonl").unlink()
    code, out, _ = run(results_table, tmp_path / "r2" / "scores.csv", "--format", "json")
    assert code == 0
    assert [r["judge"] for r in json.loads(out)["overall"]] == ["r2"]


def test_table_usage_error_exit_code():
    assert run(results_table)[0] == 2


# ---------------------------------------------------------------- check_run
def test_check_clean_run(world):
    items, res = world
    code, out, _ = run(check_run, res, "--items", items)
    assert code == 0 and out.startswith("Clean")


def test_check_reports_missing_score_and_missing_item(world):
    items, res = world
    make_run(res, "a", "model-a", "judge-x", skip=("T-003",))
    scores = (res / "scores_a.csv")
    # drop a score only: response stays
    resp_lines = (res / "responses_a.jsonl").read_text(encoding="utf-8")
    resp_lines += json.dumps({"model": "model-a", "judge": "judge-x", "item_id": "T-003", "earned": 1,
                              "available": 6}) + "\n"
    (res / "responses_a.jsonl").write_text(resp_lines, encoding="utf-8")
    code, out, _ = run(check_run, res, "--items", items)
    assert code == 1
    assert "response without score" in out and "missing items" in out and scores.name in out


def test_check_plain_run_folder(tmp_path):
    make_items(tmp_path / "items")
    make_run(tmp_path / "res", "", "model-a", "judge-x")
    code, out, _ = run(check_run, tmp_path / "res", "--items", tmp_path / "items")
    assert code == 0 and out.startswith("Clean")


def test_check_category_filter_not_reported_missing(world):
    items, res = world
    make_run(res, "a", "model-a", "judge-x", skip=("T-003",))
    assert run(check_run, res, "--items", items)[0] == 1
    assert run(check_run, res, "--items", items, "--category", "AAA")[0] == 0
    assert run(check_run, res, "--items", items, "--category", "ZZZ")[0] == 2


def test_check_duplicate_unknown_and_award_range(world):
    items, res = world
    make_run(res, "a", "model-a", "judge-x", extra_row=["model-a", "T-001", "AAA", 1, 9, 6, 0, 0, 0])
    make_run_row = ["model-a", "T-009", "ZZZ", 1, 1, 6, 0, 0, 0]
    with open(res / "scores_a.csv", "a", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerow(make_run_row)
    code, out, _ = run(check_run, res, "--items", items)
    assert code == 1
    for word in ("duplicate", "award range", "unknown item"):
        assert word in out


def test_check_award_above_item_maximum(world):
    items, res = world
    make_run(res, "a", "model-a", "judge-x", earned=(9, 4, 5))
    text = (res / "scores_a.csv").read_text(encoding="utf-8").replace(",9,6,", ",9,9,", 1)
    (res / "scores_a.csv").write_text(text, encoding="utf-8")
    code, out, _ = run(check_run, res, "--items", items)
    assert code == 1
    assert any(ln.startswith("scores_a.csv") and "> item maximum 6" in ln for ln in out.splitlines())


def test_check_non_numeric_award_is_a_finding_not_a_crash(world):
    items, res = world
    make_run(res, "a", "model-a", "judge-x", extra_row=["model-a", "T-003", "BBB", 3, "abc", 6, 0, 0, 0])
    code, out, err = run(check_run, res, "--items", items)
    assert code == 1 and "bad award" in out and "Traceback" not in err


def test_check_category_mismatch_and_usage(world, tmp_path):
    items, res = world
    text = (res / "scores_a.csv").read_text(encoding="utf-8").replace(",AAA,", ",BBB,", 1)
    (res / "scores_a.csv").write_text(text, encoding="utf-8")
    code, out, _ = run(check_run, res, "--items", items)
    assert code == 1 and "category" in out
    assert run(check_run, tmp_path / "nope", "--items", items)[0] == 2
    assert run(check_run)[0] == 2


# ---------------------------------------------------------------- repro_manifest
def test_manifest_write_verify_and_sorted_keys(world):
    items, res = world
    code, _, _ = run(repro_manifest, res, "--items", items, "--write")
    assert code == 0
    text = (res / "repro_manifest.json").read_text(encoding="utf-8")
    data = json.loads(text)
    assert text == json.dumps(data, indent=2, sort_keys=True) + "\n"
    assert data["items_per_category"] == {"AAA": 2, "BBB": 1}
    assert set(data["results_sha256"]) == {"responses_a.jsonl", "scores_a.csv"}
    assert "date" not in data
    assert run(repro_manifest, res, "--items", items, "--verify")[0] == 0


def test_manifest_verify_reports_each_mismatch(world):
    items, res = world
    run(repro_manifest, res, "--items", items, "--write")
    with open(res / "scores_a.csv", "a", encoding="utf-8") as fh:
        fh.write("model-a,T-001,AAA,1,1,6,0,0,0\n")
    (res / "responses_a.jsonl").unlink()
    (items / "AAA.jsonl").write_text("", encoding="utf-8")
    code, out, _ = run(repro_manifest, res, "--items", items, "--verify")
    assert code == 1
    assert "scores_a.csv: hash differs" in out
    assert "responses_a.jsonl: listed in manifest, missing on disk" in out
    assert "AAA.jsonl: hash differs" in out and "item counts" in out


def test_manifest_line_endings_do_not_change_hashes(world, tmp_path):
    items, res = world
    run(repro_manifest, res, "--items", items, "--write")
    first = (res / "repro_manifest.json").read_bytes()
    for p in list(res.glob("*.csv")) + list(res.glob("responses_*.jsonl")) + list(items.glob("*.jsonl")):
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    run(repro_manifest, res, "--items", items, "--write")
    assert (res / "repro_manifest.json").read_bytes() == first
    assert b"\r" not in first


def test_manifest_has_no_local_details_and_optional_date(world):
    items, res = world
    run(repro_manifest, res, "--items", items, "--write", "--date", "2026-01-02")
    text = (res / "repro_manifest.json").read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["date"] == "2026-01-02"
    assert str(res.parent) not in text and "/" not in text.replace("sha256", "")
    assert set(data) == {"schema", "package_version", "tool_versions", "items_sha256",
                         "items_per_category", "results_sha256", "date"}


def test_manifest_plain_run_folder(tmp_path):
    make_items(tmp_path / "items")
    make_run(tmp_path / "res", "", "model-a", "judge-x")
    code, _, _ = run(repro_manifest, tmp_path / "res", "--items", tmp_path / "items", "--write")
    assert code == 0
    data = json.loads((tmp_path / "res" / "repro_manifest.json").read_text(encoding="utf-8"))
    assert set(data["results_sha256"]) == {"responses.jsonl", "scores.csv"}


def test_manifest_malformed_items_line(world):
    items, res = world
    with open(items / "AAA.jsonl", "a", encoding="utf-8") as fh:
        fh.write("{not json\n")
    code, out, err = run(repro_manifest, res, "--items", items, "--write")
    assert code == 2 and "AAA.jsonl line 3" in err and "Traceback" not in err
    assert not (res / "repro_manifest.json").exists()


def test_manifest_usage_errors(world):
    items, res = world
    assert run(repro_manifest, res, "--items", items)[0] == 2
    assert run(repro_manifest, res, "--items", items, "--verify")[0] == 2  # no manifest yet


# ---------------------------------------------------------------- real results
def test_real_results_tools_complete_and_match_summarise(tmp_path):
    files = sorted(REAL.glob("scores_*.csv"))
    assert files
    ref = io.StringIO()
    with contextlib.redirect_stdout(ref):
        assert summarise.main([str(f) for f in files]) == 0
    expected = {}
    for ln in ref.getvalue().splitlines()[2:]:
        c = [x.strip() for x in ln.strip("|").split("|")]
        expected[c[0]] = (c[1], c[3], c[4])  # items, overall, CI
    code, out, _ = run(results_table, *files, "--format", "json")
    assert code == 0
    got = {r["model"]: (str(r["items"]), f"{r['overall_pct']:.1f}%", f"{r['ci_low']:.1f}-{r['ci_high']:.1f}")
           for r in json.loads(out)["overall"]}
    assert got == expected
    md = run(results_table, *files)[1]
    for model, (_, overall, ci) in expected.items():
        assert any(ln.startswith(f"| {model} |") and f"| {overall} | {ci} |" in ln for ln in md.splitlines())
    assert run(check_run, REAL)[0] == 0
    assert run(repro_manifest, REAL, "--write", "--manifest", tmp_path / "m.json")[0] == 0
    assert run(repro_manifest, REAL, "--verify", "--manifest", tmp_path / "m.json")[0] == 0
