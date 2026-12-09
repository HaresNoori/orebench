"""Write or verify a reproducibility manifest for a results folder.

Usage:
    python scripts/repro_manifest.py results_v0.1 --write
    python scripts/repro_manifest.py results_v0.1 --verify
    python scripts/repro_manifest.py results_v0.1 --write --date 2026-12-09

The manifest lists the SHA-256 of each items file and each response and score file in the
folder, the item count per category, the package version and the tool versions. Text files
are hashed after line endings are normalised to LF, so the same files give the same manifest
on Linux and Windows. The manifest is written as JSON with sorted keys, to
<results>/repro_manifest.json unless --manifest is given. --date adds the date you pass.
Exit codes: 0 ok / verified, 1 mismatch, 2 usage error.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from pathlib import Path

__tool_version__ = "1.0"

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEFAULT_ITEMS = ROOT / "items" / "public"
MANIFEST_NAME = "repro_manifest.json"
TOOLS = ("check_run", "repro_manifest", "results_table")
SCHEMA = 1


class ItemsError(Exception):
    def __init__(self, name, line):
        super().__init__(f"{name} line {line}")
        self.name, self.line = name, line


def sha256_text_file(path: Path) -> str:
    data = path.read_bytes().replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def package_version() -> str:
    init = (ROOT / "mgeval" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', init, re.M)
    return m.group(1) if m else "unknown"


def tool_versions() -> dict:
    out = {}
    for name in TOOLS:
        if name == "repro_manifest":
            out[name] = __tool_version__
            continue
        text = (HERE / f"{name}.py").read_text(encoding="utf-8")
        m = re.search(r'^__tool_version__\s*=\s*["\']([^"\']+)["\']', text, re.M)
        out[name] = m.group(1) if m else "unknown"
    return out


def build(results: Path, items_dir: Path, date=None) -> dict:
    items_files, counts = {}, Counter()
    for p in sorted(items_dir.glob("*.jsonl")):
        items_files[p.name] = sha256_text_file(p)
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                try:
                    cat = json.loads(line).get("category")
                except (ValueError, AttributeError):
                    raise ItemsError(p.name, n) from None
                counts[str(cat)] += 1
    result_files = {}
    for pattern in ("responses*.jsonl", "scores*.csv"):
        for p in sorted(results.glob(pattern)):
            result_files[p.name] = sha256_text_file(p)
    manifest = {
        "schema": SCHEMA,
        "package_version": package_version(),
        "tool_versions": tool_versions(),
        "items_sha256": items_files,
        "items_per_category": dict(sorted(counts.items())),
        "results_sha256": result_files,
    }
    if date:
        manifest["date"] = date
    return manifest


def dumps(manifest: dict) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def compare(old: dict, new: dict) -> list:
    """List of (what, detail) mismatches between a stored manifest and a fresh one."""
    out = []
    for section, label in (("items_sha256", "items file"), ("results_sha256", "result file")):
        a, b = old.get(section, {}), new.get(section, {})
        for name in sorted(set(a) | set(b)):
            if name not in b:
                out.append((label, f"{name}: listed in manifest, missing on disk"))
            elif name not in a:
                out.append((label, f"{name}: on disk, not in manifest"))
            elif a[name] != b[name]:
                out.append((label, f"{name}: hash differs"))
    if old.get("items_per_category") != new.get("items_per_category"):
        out.append(("item counts", f"manifest {old.get('items_per_category')} vs now {new.get('items_per_category')}"))
    if old.get("package_version") != new.get("package_version"):
        out.append(("package version", f"manifest {old.get('package_version')} vs now {new.get('package_version')}"))
    if old.get("tool_versions") != new.get("tool_versions"):
        out.append(("tool versions", f"manifest {old.get('tool_versions')} vs now {new.get('tool_versions')}"))
    return out


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Write or verify a reproducibility manifest for a results folder.")
    p.add_argument("results", help="results folder")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="create the manifest")
    mode.add_argument("--verify", action="store_true", help="re-compute and report mismatches")
    p.add_argument("--items", default=str(DEFAULT_ITEMS), help="items folder (default items/public)")
    p.add_argument("--manifest", help=f"manifest path (default <results>/{MANIFEST_NAME})")
    p.add_argument("--date", help="optional date text to record (e.g. 2026-12-09)")
    args = p.parse_args(argv)
    results, items_dir = Path(args.results), Path(args.items)
    for d in (results, items_dir):
        if not d.is_dir():
            sys.stderr.write(f"error: not a folder: {d.name}\n")
            return 2
    mpath = Path(args.manifest) if args.manifest else results / MANIFEST_NAME
    try:
        fresh = build(results, items_dir, args.date)
    except ItemsError as exc:
        sys.stderr.write(f"error: unreadable items line: {exc.name} line {exc.line}\n")
        return 2
    if args.write:
        with open(mpath, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(dumps(fresh))
        sys.stdout.write(f"Wrote {mpath.name}: {len(fresh['items_sha256'])} items file(s), "
                         f"{len(fresh['results_sha256'])} result file(s).\n")
        return 0
    if not mpath.is_file():
        sys.stderr.write(f"error: manifest not found: {mpath.name}\n")
        return 2
    try:
        old = json.loads(mpath.read_text(encoding="utf-8"))
    except ValueError:
        sys.stderr.write(f"error: {mpath.name} is not valid JSON\n")
        return 2
    if args.date is None and "date" in old:
        fresh["date"] = old["date"]
    problems = compare(old, fresh)
    if problems:
        for what, detail in problems:
            sys.stdout.write(f"MISMATCH  {what}: {detail}\n")
        sys.stdout.write(f"{len(problems)} mismatch(es).\n")
        return 1
    sys.stdout.write("Verified: manifest matches.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
