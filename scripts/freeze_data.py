"""Freeze the scenario dataset and ground truth: SHA-256 per file + tree hash.

Writes data/freeze_manifest.json and prints a Markdown table for notes.md.
Run AFTER all scenario/ground-truth edits. tests/test_freeze.py verifies the
manifest against the files on disk, so any later change forces a conscious
re-freeze.

Run:  .venv\\Scripts\\python.exe scripts\\freeze_data.py
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCEN_DIR = ROOT / "data" / "scenarios"
GT_FILE = ROOT / "data" / "ground_truth" / "ground_truth.json"
MANIFEST = ROOT / "data" / "freeze_manifest.json"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_hashes() -> tuple[dict[str, str], str]:
    files = sorted([p for p in SCEN_DIR.rglob("*") if p.is_file()]) + [GT_FILE]
    hashes = {p.relative_to(ROOT).as_posix(): sha256_file(p) for p in files}
    tree_material = "".join(f"{rel}:{hashes[rel]}\n" for rel in sorted(hashes))
    tree_hash = hashlib.sha256(tree_material.encode("utf-8")).hexdigest()
    return dict(sorted(hashes.items())), tree_hash


def main() -> None:
    hashes, tree_hash = compute_hashes()
    gt = json.loads(GT_FILE.read_text(encoding="utf-8"))
    manifest = {
        "frozen_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ground_truth_schema_version": gt.get("schema_version"),
        "hypothesis_shuffle": gt.get("hypothesis_shuffle"),
        "scenario_count": len(gt.get("scenarios", {})),
        "file_count": len(hashes),
        "tree_sha256": tree_hash,
        "files": hashes,
    }
    MANIFEST.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(f"frozen_at_utc: {manifest['frozen_at_utc']}")
    print(f"scenario_count: {manifest['scenario_count']}")
    print(f"file_count: {manifest['file_count']}")
    print(f"tree_sha256: {tree_hash}")
    print()
    print("| File | SHA-256 |")
    print("| --- | --- |")
    for rel, digest in hashes.items():
        print(f"| `{rel}` | `{digest}` |")


if __name__ == "__main__":
    main()
