"""The frozen scenario/ground-truth manifest must match the files on disk."""
from __future__ import annotations

import hashlib
import json

from agent import config as cfg

MANIFEST = cfg.DATA_DIR / "freeze_manifest.json"


def _sha256(path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def test_freeze_manifest_matches_data_on_disk():
    assert MANIFEST.exists(), "run scripts/freeze_data.py before the tests"
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert manifest["scenario_count"] == 10
    assert manifest["hypothesis_shuffle"] == "p6-hypotheses-v4"
    assert manifest["ground_truth_schema_version"] == 2

    files = sorted(p for p in cfg.SCENARIOS_DIR.rglob("*") if p.is_file())
    files.append(cfg.GROUND_TRUTH_DIR / "ground_truth.json")
    actual = {p.relative_to(cfg.ROOT).as_posix(): _sha256(p) for p in files}
    assert actual == manifest["files"]
    material = "".join(f"{rel}:{actual[rel]}\n" for rel in sorted(actual))
    assert hashlib.sha256(material.encode("utf-8")).hexdigest() == manifest["tree_sha256"]
