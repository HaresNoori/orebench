"""Results tables from scores CSV files: one row per (model, judge) pair.

Usage:
    python scripts/results_table.py results_v0.1/scores*.csv
    python scripts/results_table.py results_v0.1/scores*.csv --format csv --out table.csv

Tables: overall, by category, by difficulty (when the data has it). Each cell shows the
score and the number of items behind it; an empty cell is shown as "-". The judge of each
row is read from the matching responses*.jsonl file next to the scores file (or from a
`judge` column). Bad or missing awards are listed with file and row and the exit code is 1.
Exit codes: 0 ok, 1 data errors, 2 usage error.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

__tool_version__ = "1.0"

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# Same CI routine (and rounding) as scripts/summarise_scores.py.
from summarise_scores import bootstrap_ci  # noqa: E402

REQUIRED = ("model", "item_id", "category", "earned", "available")
UNKNOWN_JUDGE = "(unknown)"


def _number(raw, what):
    if raw is None or str(raw).strip() == "":
        return None, f"missing {what}"
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None, f"non-numeric {what}: {raw!r}"
    if not math.isfinite(val) or val < 0:
        return None, f"invalid {what}: {raw!r}"
    return val, None


def _judge_map(scores_path: Path) -> dict:
    """(model, item_id) -> judge from the sibling responses file, if any."""
    name = scores_path.name
    if not (name.startswith("scores") and name.endswith(".csv")):
        return {}
    resp = scores_path.with_name("responses" + name[len("scores"):-len(".csv")] + ".jsonl")
    out: dict = {}
    if resp.is_file():
        with resp.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict) and rec.get("judge"):
                    out[(rec.get("model"), rec.get("item_id"))] = str(rec["judge"])
    return out


def load_records(paths: list[Path]):
    """Return (records, errors). Each error is (file, row, message); row is the CSV line number."""
    records, errors = [], []
    for path in paths:
        try:
            fh = path.open(encoding="utf-8", newline="")
        except OSError as exc:
            errors.append((path.name, "-", f"cannot read file: {exc.strerror or exc}"))
            continue
        with fh:
            reader = csv.DictReader(fh)
            missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
            if missing:
                errors.append((path.name, 1, "missing column(s): " + ", ".join(missing)))
                continue
            judges = _judge_map(path)
            plain = path.name == "scores.csv"
            fallback = (path.resolve().parent.name or UNKNOWN_JUDGE) if plain else UNKNOWN_JUDGE
            for r in reader:
                line = reader.line_num
                e, err_e = _number(r.get("earned"), "earned")
                a, err_a = _number(r.get("available"), "available")
                bad = [m for m in (err_e, err_a) if m]
                if not bad and e > a:
                    bad.append(f"earned {r['earned']} exceeds available {r['available']}")
                if not (r.get("model") or "").strip() or not (r.get("item_id") or "").strip():
                    bad.append("missing model or item_id")
                value = (r.get("error") or "").strip()
                if value:
                    bad.append(f"error set: {value[:60]!r}")
                value = (r.get("judge_parse_error") or "").strip()
                if value.lower() in ("true", "1"):
                    bad.append(f"judge_parse_error set: {value[:60]!r}")
                for msg in bad:
                    errors.append((path.name, line, msg))
                if bad:
                    continue
                judge = (r.get("judge") or "").strip() or judges.get((r["model"], r["item_id"]), fallback)
                records.append({
                    "model": r["model"], "judge": judge, "item_id": r["item_id"],
                    "category": r["category"], "difficulty": (r.get("difficulty") or "").strip(),
                    "run": (r.get("run") or "1").strip() or "1", "earned": e, "available": a,
                })
    return records, errors


def _pct(e, a):
    return 100.0 * e / a if a else None


def build_tables(records: list[dict]) -> dict:
    keys = sorted({(r["model"], r["judge"]) for r in records})
    by_item = {k: defaultdict(lambda: [0.0, 0.0]) for k in keys}
    by_run = {k: defaultdict(lambda: [0.0, 0.0]) for k in keys}
    cells = {"category": {}, "difficulty": {}}
    for r in records:
        k = (r["model"], r["judge"])
        for b in (by_item[k][r["item_id"]], by_run[k][r["run"]]):
            b[0] += r["earned"]
            b[1] += r["available"]
        for dim in ("category", "difficulty"):
            g = r[dim]
            if g == "":
                continue
            c = cells[dim].setdefault((k, g), [0.0, 0.0, set()])
            c[0] += r["earned"]
            c[1] += r["available"]
            c[2].add(r["item_id"])
    overall = []
    for k in keys:
        items = by_item[k]
        e = sum(v[0] for v in items.values())
        a = sum(v[1] for v in items.values())
        lo, hi = bootstrap_ci([tuple(v) for v in items.values()])
        runs = [100.0 * v[0] / v[1] for v in by_run[k].values() if v[1]]
        overall.append({
            "model": k[0], "judge": k[1], "items": len(items), "runs": len(runs),
            "overall_pct": _pct(e, a), "ci_low": lo, "ci_high": hi,
            "run_sd": round(statistics.stdev(runs), 1) if len(runs) > 1 else None,
        })

    def grouped(dim, order):
        groups = sorted({g for (_, g) in cells[dim]}, key=order)
        rows = []
        for k in keys:
            row = {"model": k[0], "judge": k[1], "cells": {}}
            for g in groups:
                c = cells[dim].get((k, g))
                row["cells"][g] = None if c is None else {"pct": _pct(c[0], c[1]), "items": len(c[2])}
            rows.append(row)
        return {"groups": groups, "rows": rows}

    cat_order = _category_order()
    result = {
        "overall": overall,
        "by_category": grouped("category", lambda g: (cat_order.get(g, len(cat_order)), g)),
        "by_difficulty": grouped("difficulty", lambda g: (0, int(g)) if g.lstrip("-").isdigit() else (1, g)),
    }
    return result


def _category_order() -> dict:
    sys.path.insert(0, str(HERE.parent))
    try:
        from mgeval.schema import CATEGORIES
        return {c: i for i, c in enumerate(CATEGORIES)}
    except ImportError:
        return {}


def _fmt_cell(c):
    if c is None or c["pct"] is None:
        return "-"
    return f"{c['pct']:.1f}% (n={c['items']})"


def _md_row(cells):
    return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"


def to_markdown(t: dict) -> str:
    out = ["## Overall", "",
           _md_row(["Model", "Judge", "Items", "Runs", "Overall", "95% CI (items)", "Run SD"]),
           _md_row(["---"] * 7)]
    for r in t["overall"]:
        pct = "-" if r["overall_pct"] is None else f"{r['overall_pct']:.1f}%"
        sd = "-" if r["run_sd"] is None else f"{r['run_sd']:.1f}"
        out.append(_md_row([r["model"], r["judge"], r["items"], r["runs"], pct,
                            f"{r['ci_low']:.1f}-{r['ci_high']:.1f}", sd]))
    for key, title, label in (("by_category", "By category", "Category"),
                              ("by_difficulty", "By difficulty", "Difficulty")):
        block = t[key]
        if not block["groups"]:
            continue
        out += ["", f"## {title}", "", _md_row(["Model", "Judge"] + block["groups"]),
                _md_row(["---"] * (2 + len(block["groups"])))]
        for r in block["rows"]:
            out.append(_md_row([r["model"], r["judge"]] + [_fmt_cell(r["cells"][g]) for g in block["groups"]]))
    return "\n".join(out) + "\n"


def to_csv_text(t: dict) -> str:
    import io
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["table", "model", "judge", "group", "items", "score_pct", "ci_low", "ci_high", "run_sd"])

    def f(x):
        return "" if x is None else f"{x:.1f}"
    for r in t["overall"]:
        w.writerow(["overall", r["model"], r["judge"], "", r["items"], f(r["overall_pct"]),
                    f"{r['ci_low']:.1f}", f"{r['ci_high']:.1f}", f(r["run_sd"])])
    for key, name in (("by_category", "category"), ("by_difficulty", "difficulty")):
        for r in t[key]["rows"]:
            for g in t[key]["groups"]:
                c = r["cells"][g]
                w.writerow([name, r["model"], r["judge"], g, "" if c is None else c["items"],
                            "" if c is None else f(c["pct"]), "", "", ""])
    return buf.getvalue()


def to_json_text(t: dict) -> str:
    def rnd(x):
        return None if x is None else round(x, 1)
    obj = {
        "overall": [dict(r, overall_pct=rnd(r["overall_pct"])) for r in t["overall"]],
    }
    for key in ("by_category", "by_difficulty"):
        obj[key] = {"groups": t[key]["groups"], "rows": [
            {"model": r["model"], "judge": r["judge"],
             "cells": {g: (None if c is None else {"pct": rnd(c["pct"]), "items": c["items"]})
                       for g, c in r["cells"].items()}} for r in t[key]["rows"]]}
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


def format_errors(errors) -> str:
    rows = [("File", "Row", "Problem")] + [(f, str(r), m) for f, r, m in errors]
    widths = [max(len(x[i]) for x in rows) for i in range(3)]
    lines = ["  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Results tables from scores CSV files, one row per (model, judge).")
    p.add_argument("scores", nargs="+", help="scores*.csv files")
    p.add_argument("--format", choices=("md", "csv", "json"), default="md", help="output format (default md)")
    p.add_argument("--out", help="write to this file instead of stdout")
    args = p.parse_args(argv)
    paths = []
    for s in args.scores:  # expand wildcards ourselves so Windows shells work too
        hits = sorted(Path(h) for h in glob.glob(s)) if glob.has_magic(s) else [Path(s)]
        paths.extend(hits or [Path(s)])
    records, errors = load_records(paths)
    if errors:
        sys.stderr.write(f"{len(errors)} problem(s) found; no table written.\n" + format_errors(errors))
        return 1
    if not records:
        sys.stderr.write("No score rows found.\n")
        return 1
    tables = build_tables(records)
    text = {"md": to_markdown, "csv": to_csv_text, "json": to_json_text}[args.format](tables)
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
