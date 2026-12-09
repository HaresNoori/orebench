"""Command line entry point.

Examples
--------
Dry run (no keys, no network; mock candidates and mock judge):
    python -m mgeval --dry-run

Live run (keys from env vars ANTHROPIC_API_KEY / OPENAI_API_KEY / GOOGLE_API_KEY):
    python -m mgeval --split public \
        --model anthropic:<model-id> --model openai:<model-id> --model google:<model-id> \
        --judge openai:<judge-model-id>
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from .items import ROOT, check_items, load_split
from .costs import PriceError, SpendTracker, load_prices, require_prices
from .providers import ReplayProvider, available_keys, is_api_spec, make_provider, region_present
from .runner import results_markdown, run
from .scoring import LLMJudge, MockJudge, ReplayJudge


def heldout_violations(items: list[dict], split: str) -> list[str]:
    """Reasons these items count as held-out material that an API provider must not see."""
    why = []
    if split in ("private", "all") and any(it.get("split") == "private" for it in items):
        why.append("private split")
    for it in items:
        tier = str(it.get("tier", "")).lower()
        if it.get("split") == "private" or tier in ("hard", "visual") or str(it.get("modality", "")).lower() == "visual"                 or it.get("image") or it.get("images"):
            why.append("held-out items (split private, tier hard/visual or image items)")
            break
    return why


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="mgeval", description="Mining geoscience and mining finance LLM eval")
    ap.add_argument("--split", default="public", choices=["public", "private", "all"])
    ap.add_argument("--model", action="append", default=[], help="provider:model_id (repeatable)")
    ap.add_argument("--judge", default=None, help="provider:model_id for the rubric judge")
    ap.add_argument("--dry-run", action="store_true", help="offline: mock candidates and mock judge, no keys")
    ap.add_argument("--category", action="append", default=[], help="limit to category code(s)")
    ap.add_argument("--limit", type=int, default=0, help="max items (0 = all)")
    ap.add_argument("--max-tokens", type=int, default=4000)
    ap.add_argument("--out", default=None, help="output directory (default results/<timestamp>)")
    ap.add_argument("--replay", action="append", default=[], metavar="FILE=LABEL",
                    help="score answers recorded elsewhere (JSONL with item_id, response)")
    ap.add_argument("--runs", type=int, default=1, help="repeat each candidate N times (run-to-run spread)")
    ap.add_argument("--workers", type=int, default=1, help="parallel items per candidate")
    ap.add_argument("--check-keys", action="store_true", help="report which API keys are set, then exit")
    ap.add_argument("--prices", default=None, metavar="FILE",
                    help="JSON price table: {model_id: {input, output}} in USD per million tokens")
    ap.add_argument("--max-spend", type=float, default=None, metavar="USD",
                    help="stop scheduling new calls once total spend reaches this (needs --prices for every API model)")
    ap.add_argument("--temperature", type=float, default=None, help="sampling temperature (default: provider default)")
    ap.add_argument("--seed", type=int, default=0, help="fixed seed, sent where the API supports one (default 0)")
    ap.add_argument("--allow-heldout", action="store_true",
                    help="permit API providers to see private-split or hard/visual-tier items (refused by default)")
    args = ap.parse_args(argv)

    if args.check_keys:
        for prov, present in available_keys().items():
            print(f"{prov:10s} {'set' if present else 'not set'}")
        print(f"{'aws-region':10s} {'set' if region_present() else 'not set'}")
        return 0

    items = load_split(args.split)
    if not items:
        print(f"no items found for split '{args.split}'", file=sys.stderr)
        return 2
    problems = check_items(items)
    if problems:
        print("item validation failed:", *problems[:20], sep="\n  ", file=sys.stderr)
        return 2
    if args.category:
        items = [it for it in items if it["category"] in set(args.category)]
    if args.limit:
        items = items[: args.limit]

    prices = {}
    if args.dry_run:
        candidates = [make_provider("mock:reference"), make_provider("mock:garbage")]
        judge = MockJudge()
    else:
        if not args.model and not args.replay:
            ap.error("give at least one --model provider:model_id or --replay, or use --dry-run")
        if not args.judge:
            ap.error("give --judge provider:model_id (ideally a different vendor from the candidates)")
        specs = list(args.model) + ([args.judge] if args.judge and not args.judge.startswith("replay:") else [])
        if any(is_api_spec(x) for x in specs) and not args.allow_heldout:
            why = heldout_violations(items, args.split)
            if why:
                print("refusing to send held-out material to an API provider (" + "; ".join(why)
                      + "). Re-run with --allow-heldout if this is intended.", file=sys.stderr)
                return 2
        try:
            prices = load_prices(args.prices)
            if args.max_spend is not None:
                require_prices(specs, prices)
        except (PriceError, OSError, ValueError) as exc:
            print(f"price check failed: {exc}", file=sys.stderr)
            return 2
        candidates = [make_provider(m, args.temperature, args.seed) for m in args.model]
        for spec in args.replay:
            path, _, label = spec.partition("=")
            candidates.append(ReplayProvider(path, label or Path(path).stem))
        if args.judge.startswith("replay:"):
            jdir, _, jlabel = args.judge[len("replay:"):].partition("=")
            judge = ReplayJudge(jdir, jlabel or "replay-judge")
        else:
            judge = LLMJudge(make_provider(args.judge, args.temperature, args.seed))

    out = Path(args.out) if args.out else ROOT / "results" / time.strftime("%Y%m%d-%H%M%S")
    print(f"{len(items)} items, {len(candidates)} candidate(s), judge {judge.name}, writing {out}")
    tracker = SpendTracker(prices, args.max_spend)
    settings = {"temperature": args.temperature, "seed": args.seed, "max_tokens": args.max_tokens,
                "runs": args.runs, "workers": args.workers, "max_spend_usd": args.max_spend,
                "prices_file": args.prices, "allow_heldout": args.allow_heldout, "split": args.split}
    summary = run(items, candidates, judge, out, max_tokens=args.max_tokens, workers=args.workers, runs=args.runs,
                  tracker=tracker, settings=settings)
    sp = summary["spend"]
    print(f"\nSpend: total ${sp['total_usd']:.4f}" + (f" of cap ${sp['cap_usd']:.2f}" if sp["cap_usd"] is not None else ""))
    for name, usd in sp["by_provider_usd"].items():
        print(f"  {name}: ${usd:.4f}")
    if sp["cap_reached"]:
        print("Spend cap reached: remaining items recorded as errors.")
    print()
    print(results_markdown(summary))
    if summary["errors"]:
        print(f"\n{len(summary['errors'])} call(s) failed; see summary.json")
    if args.dry_run:
        ref = summary["models"]["mock:reference"]["overall_pct"]
        bad = summary["models"]["mock:garbage"]["overall_pct"]
        ok = ref >= 90.0 and bad <= 10.0
        print(f"\nDRY RUN {'PASSED' if ok else 'FAILED'}: reference mock {ref}%, garbage mock {bad}% "
              "(mock scores test the pipeline only; they are not model results)")
        return 0 if ok else 1
    return 0
