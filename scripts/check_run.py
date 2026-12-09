"""Consistency checker for a finished run folder.

Usage:
    python scripts/check_run.py results_v0.1
    python scripts/check_run.py results_v0.1 --category FIN --category GTM

Checks every scores*.csv against its responses*.jsonl and the items files: each response
has a score and the reverse, item ids exist, no duplicates, awards within the item maximum,
and category and item counts match the items. Use --category for a run limited to some
categories. Findings are printed as a table.
Exit codes: 0 clean, 1 findings, 2 usage error.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import Counter
from pathlib import Path

__tool_version__ = "1.0"

DEFAULT_ITEMS = Path(__file__).resolve().parent.parent / "items" / "public"


def _num(raw):
    """float or None for blank, non-numeric, non-finite or negative values."""
    if isinstance(raw, bool) or raw is None or str(raw).strip() == "":
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v >= 0 else None


def load_items(items_dir: Path, findings: list):
    items = {}
    for path in sorted(items_dir.glob("*.jsonl")):
        with path.open(encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                if not line.strip():
                    continue
                try:
                    it = json.loads(line)
                    iid = it["id"]
                except (json.JSONDecodeError, KeyError, TypeError):
                    findings.append((path.name, n, "items", "unreadable item line"))
                    continue
                items[iid] = {
                    "category": it.get("category"), "difficulty": it.get("difficulty"),
                    "max": sum(int(r["points"]) for r in it.get("rubric", []))
                    + sum(int(c.get("points", 2)) for c in it.get("numeric_checks", [])),
                    "rubric": {r["id"]: int(r["points"]) for r in it.get("rubric", [])},
                }
    return items


def _read_responses(path: Path, findings: list):
    rows = []
    with path.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
                if not isinstance(rec, dict):
                    raise ValueError
            except ValueError:
                findings.append((path.name, n, "parse", "line is not a JSON object"))
                continue
            rows.append((n, rec))
    return rows


def _read_scores(path: Path, findings: list):
    rows = []
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        need = ("model", "item_id", "category", "earned", "available")
        miss = [c for c in need if c not in (reader.fieldnames or [])]
        if miss:
            findings.append((path.name, 1, "parse", "missing column(s): " + ", ".join(miss)))
            return rows
        for r in reader:
            rows.append((reader.line_num, r))
    return rows


def check_pair(scores_path: Path, resp_path, items: dict, categories, findings: list):
    sname = scores_path.name
    srows = _read_scores(scores_path, findings)
    rrows = _read_responses(resp_path, findings) if resp_path else []
    if resp_path is None:
        findings.append((sname, "-", "pairing", "no matching responses file"))
    keep = (lambda iid: items.get(iid, {}).get("category") in categories) if categories else (lambda iid: True)

    s_keys, r_keys = Counter(), Counter()
    s_models = {}
    for n, r in srows:
        iid, model = r.get("item_id", ""), r.get("model", "")
        key = (model, iid, (r.get("run") or "1").strip() or "1")
        s_keys[key] += 1
        if s_keys[key] == 2:
            findings.append((sname, n, "duplicate", f"score repeated for {model} / {iid}"))
        if iid not in items:
            findings.append((sname, n, "unknown item", f"{iid} is not in the items files"))
            continue
        it = items[iid]
        s_models.setdefault(model, set()).add(iid)
        e, a = _num(r.get("earned")), _num(r.get("available"))
        if e is None or a is None:
            findings.append((sname, n, "bad award",
                             f"earned={r.get('earned')!r} available={r.get('available')!r} for {iid}"))
        else:
            if e > a:
                findings.append((sname, n, "award range", f"{iid}: earned {r['earned']} > available {r['available']}"))
            if e > it["max"]:
                findings.append((sname, n, "award range", f"{iid}: earned {r['earned']} > item maximum {it['max']}"))
            if a != it["max"]:
                findings.append((sname, n, "available", f"{iid}: available {r['available']} != item maximum {it['max']}"))
        if r.get("category") != it["category"]:
            findings.append((sname, n, "category", f"{iid}: file says {r.get('category')!r}, items say {it['category']!r}"))
        diff = (r.get("difficulty") or "").strip()
        if diff and diff != str(it["difficulty"]):
            findings.append((sname, n, "difficulty", f"{iid}: file says {diff}, items say {it['difficulty']}"))

    r_models = {}
    scores_by_key = {(m, i, ru): (n, r) for (n, r) in srows for m, i, ru in
                     [(r.get("model", ""), r.get("item_id", ""), (r.get("run") or "1").strip() or "1")]}
    for n, rec in rrows:
        iid, model = rec.get("item_id"), rec.get("model")
        key = (model, iid, str(rec.get("run", "1")))
        r_keys[key] += 1
        if r_keys[key] == 2:
            findings.append((resp_path.name, n, "duplicate", f"response repeated for {model} / {iid}"))
        if iid not in items:
            findings.append((resp_path.name, n, "unknown item", f"{iid} is not in the items files"))
            continue
        r_models.setdefault(model, set()).add(iid)
        it = items[iid]
        e, a = _num(rec.get("earned")), _num(rec.get("available"))
        if e is None or a is None:
            findings.append((resp_path.name, n, "bad award", f"earned={rec.get('earned')!r} available={rec.get('available')!r} for {iid}"))
        elif e > it["max"]:
            findings.append((resp_path.name, n, "award range", f"{iid}: earned {rec['earned']} > item maximum {it['max']}"))
        awarded = rec.get("rubric_awarded")
        if isinstance(awarded, dict):
            for rid, val in sorted(awarded.items()):
                v = _num(val)
                if v is None:
                    findings.append((resp_path.name, n, "bad award", f"{iid} {rid}: {val!r}"))
                elif rid not in it["rubric"]:
                    findings.append((resp_path.name, n, "unknown criterion", f"{iid}: {rid}"))
                elif v > it["rubric"][rid]:
                    findings.append((resp_path.name, n, "award range", f"{iid} {rid}: {val} > {it['rubric'][rid]}"))
        sc = scores_by_key.get(key)
        if sc and e is not None and _num(sc[1].get("earned")) is not None and _num(sc[1].get("earned")) != e:
            findings.append((resp_path.name, n, "mismatch", f"{iid}: responses earned {rec['earned']} vs scores {sc[1]['earned']}"))

    for key in sorted(set(r_keys) - set(s_keys), key=str):
        if keep(key[1]) and key[1] in items:
            findings.append((sname, "-", "no score", f"response without score: {key[0]} / {key[1]}"))
    for key in sorted(set(s_keys) - set(r_keys), key=str):
        if resp_path and keep(key[1]) and key[1] in items:
            findings.append((resp_path.name, "-", "no response", f"score without response: {key[0]} / {key[1]}"))

    expected = {i for i, it in items.items() if keep(i)}
    cat_expected = Counter(items[i]["category"] for i in expected)
    for model in sorted(s_models, key=str):
        got = {i for i in s_models[model] if keep(i)}
        missing = sorted(expected - got)
        if missing:
            findings.append((sname, "-", "missing items", f"{model}: {len(missing)} not scored ({', '.join(missing[:5])}{', ...' if len(missing) > 5 else ''})"))
        cat_got = Counter(items[i]["category"] for i in got)
        for c in sorted(cat_expected, key=str):
            if cat_got.get(c, 0) != cat_expected[c]:
                findings.append((sname, "-", "category count", f"{model} {c}: {cat_got.get(c, 0)} scored, {cat_expected[c]} in items"))


def format_table(findings) -> str:
    rows = [("File", "Row", "Check", "Detail")] + [(f, str(r), c, d) for f, r, c, d in findings]
    widths = [max(len(x[i]) for x in rows) for i in range(4)]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows) + "\n"


def run_checks(results: Path, items_dir: Path, categories):
    findings: list = []
    items = load_items(items_dir, findings)
    score_files = sorted(results.glob("scores*.csv"))
    resp_files = {p.name: p for p in results.glob("responses*.jsonl")}
    paired = set()
    for sp in score_files:
        rname = "responses" + sp.name[len("scores"):-len(".csv")] + ".jsonl"
        rp = resp_files.get(rname)
        if rp:
            paired.add(rname)
        check_pair(sp, rp, items, categories, findings)
    for name in sorted(set(resp_files) - paired):
        findings.append((name, "-", "pairing", "no matching scores file"))
    return findings, len(score_files), len(items)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Check a finished run folder for consistency.")
    p.add_argument("results", help="folder with scores*.csv and responses*.jsonl")
    p.add_argument("--items", default=str(DEFAULT_ITEMS), help="items folder (default items/public)")
    p.add_argument("--category", action="append", default=[], help="limit to a category; repeatable")
    args = p.parse_args(argv)
    results, items_dir = Path(args.results), Path(args.items)
    for d in (results, items_dir):
        if not d.is_dir():
            sys.stderr.write(f"error: not a folder: {d.name}\n")
            return 2
    cats = {c.strip().upper() for v in args.category for c in v.split(",") if c.strip()} or None
    known = {it["category"] for it in load_items(items_dir, []).values()}
    if cats and not cats <= known:
        sys.stderr.write("error: unknown category: " + ", ".join(sorted(cats - known)) + "\n")
        return 2
    findings, nscores, nitems = run_checks(results, items_dir, cats)
    if not nscores:
        sys.stderr.write("error: no scores*.csv files in the results folder\n")
        return 2
    if findings:
        sys.stdout.write(format_table(findings))
        sys.stdout.write(f"\n{len(findings)} finding(s).\n")
        return 1
    sys.stdout.write(f"Clean: {nscores} scores file(s) checked against {nitems} items.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
