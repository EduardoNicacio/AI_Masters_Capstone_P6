"""Provenance recorded in every trace header.

Every run (agent loop or no-model baseline) stamps its ``run_start`` event with:

* the model ID requested;
* the prompt version (SHA-256 of ``prompts/system_prompt.md``);
* the frozen-dataset hash (``tree_sha256`` from ``data/freeze_manifest.json``,
  re-checked against the files on disk at run time);
* the git commit (HEAD) and whether the working tree was dirty at run time.

The helpers never raise for missing optional tools; they return ``None`` fields
and the trace shows exactly what could not be resolved.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from functools import lru_cache
from pathlib import Path

from . import config as cfg


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def prompt_info() -> dict:
    """Content hash of the system-prompt file (the prompt 'version')."""
    p = cfg.PROMPTS_DIR / "system_prompt.md"
    if not p.exists():
        return {"prompt_path": "prompts/system_prompt.md", "prompt_sha256": None, "prompt_version": None}
    digest = _sha256_file(p)
    return {
        "prompt_path": "prompts/system_prompt.md",
        "prompt_sha256": digest,
        "prompt_version": f"sha256:{digest[:12]}",
    }


def _compute_freezes() -> tuple[dict[str, str], str]:
    files = sorted(p for p in cfg.SCENARIOS_DIR.rglob("*") if p.is_file())
    files.append(cfg.GROUND_TRUTH_DIR / "ground_truth.json")
    hashes = {p.relative_to(cfg.ROOT).as_posix(): _sha256_file(p) for p in files if p.exists()}
    material = "".join(f"{rel}:{hashes[rel]}\n" for rel in sorted(hashes))
    return hashes, hashlib.sha256(material.encode("utf-8")).hexdigest()


def freeze_info() -> dict:
    """Freeze hash from the manifest, verified against the data on disk."""
    manifest_path = cfg.DATA_DIR / "freeze_manifest.json"
    if not manifest_path.exists():
        return {"freeze_sha256": None, "freeze_verified": False, "freeze_status": "manifest_missing"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    declared = manifest.get("tree_sha256")
    try:
        current_hashes, current_tree = _compute_freezes()
        declared_hashes = manifest.get("files") or {}
        verified = bool(
            current_tree == declared
            and current_hashes == declared_hashes
            and manifest.get("scenario_count") == len(json.loads(
                (cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8")
            ).get("scenarios", {}))
        )
    except Exception:  # noqa: BLE001 - provenance must never crash a run
        verified = False
    return {
        "freeze_sha256": declared,
        "freeze_verified": verified,
        "freeze_frozen_at_utc": manifest.get("frozen_at_utc"),
        "freeze_hypothesis_shuffle": manifest.get("hypothesis_shuffle"),
        "freeze_scenario_count": manifest.get("scenario_count"),
    }


def _git(*args: str, strip: bool = True) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cfg.ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:  # noqa: BLE001 - git may be unavailable
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() if strip else proc.stdout


GENERATED_OUTPUT_PREFIXES = ("outputs/", "figures/", "report/")


def _status_entries(status: str) -> list[tuple[str, str]]:
    """Parse porcelain v1 lines into (status_xy, path) pairs."""
    entries: list[tuple[str, str]] = []
    for ln in status.splitlines():
        if not ln.strip():
            continue
        code = ln[:2]
        rest = ln[3:] if len(ln) >= 3 else ln.strip()
        if " -> " in rest:
            rest = rest.split(" -> ", 1)[1]
        path = rest.strip().strip('"').replace("\\", "/")
        entries.append((code, path))
    return entries


@lru_cache(maxsize=1)
def git_info() -> dict:
    """HEAD commit and working-tree state at run time (sampled once per process).

    ``git_dirty`` covers code, data, prompts and other repository inputs: it
    excludes generated output directories (outputs/, figures/, report/) so that
    writing traces and scores during a run cannot make the inputs look dirty.
    ``git_dirty_all`` reports the whole tree separately for transparency.
    """
    commit = _git("rev-parse", "HEAD")
    if commit is None:
        return {
            "git_commit": None,
            "git_commit_short": None,
            "git_branch": None,
            "git_dirty": None,
            "git_dirty_all": None,
            "git_dirty_scope": "excludes outputs/, figures/, report/",
            "git_dirty_paths": None,
            "git_untracked_files": None,
            "git_untracked_files_all": None,
        }
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    # Do not strip the raw porcelain output: the first status column may be a space.
    raw = _git("status", "--porcelain=v1", "--untracked-files=all", strip=False)
    entries = _status_entries(raw or "")
    scoped = [
        (code, path)
        for code, path in entries
        if not path.startswith(GENERATED_OUTPUT_PREFIXES)
    ]
    return {
        "git_commit": commit,
        "git_commit_short": commit[:7],
        "git_branch": branch,
        "git_dirty": bool(scoped),
        "git_dirty_all": bool(entries),
        "git_dirty_scope": "excludes outputs/, figures/, report/",
        "git_dirty_paths": sorted(path for _, path in scoped),
        "git_untracked_files": sum(1 for code, _ in scoped if code == "??"),
        "git_untracked_files_all": sum(1 for code, _ in entries if code == "??"),
    }


def provenance() -> dict:
    """All trace-header provenance fields in one dict."""
    return {**prompt_info(), **freeze_info(), **git_info()}
