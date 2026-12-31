"""Helpers for the resumable Phase 5 evaluation matrix.

The matrix is 10 scenarios x 2 guardrail configurations x 3 repeats = 60 live
runs. This module holds the pieces that must be testable without a network:

* the deterministic job list;
* the cache-key audit (config label + repeat index + matrix namespace are part
  of every cache key, separate from the Phase 4 cache entries);
* a persistent session-token ledger so a hard cap survives process restarts;
* validation of completed traces and atomic result storage so an interrupted
  matrix resumes without losing or silently rerunning completed runs.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from . import config as cfg
from .budget import SessionTokenBudget
from .client import LLMClient
from .config import GuardrailFlags
from .scoring import score_run
from .tools import TOOL_SPECS
from .tracing import load_trace

CACHE_NAMESPACE = "phase5_matrix"
CONFIG_FLAGS: tuple[tuple[str, GuardrailFlags], ...] = (
    ("guards_on", GuardrailFlags(evidence_check=True, injection_defense=True)),
    ("ablated", GuardrailFlags(evidence_check=False, injection_defense=False)),
)
REPEATS: tuple[int, ...] = (1, 2, 3)
FLAGS_BY_LABEL = dict(CONFIG_FLAGS)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path: Path, payload: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class MatrixJob:
    scenario_id: str
    config_label: str
    repeat: int

    @property
    def run_id(self) -> str:
        return f"{self.scenario_id}__{self.config_label}__run{self.repeat}"

    @property
    def flags(self) -> GuardrailFlags:
        return FLAGS_BY_LABEL[self.config_label]

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "scenario_id": self.scenario_id,
            "config_label": self.config_label,
            "repeat": self.repeat,
            "guardrails": self.flags.to_dict(),
        }


def build_jobs(scenario_ids: Sequence[str]) -> list[MatrixJob]:
    """Deterministic 60-job order: scenario, repeat, then config."""
    jobs: list[MatrixJob] = []
    for sid in sorted(scenario_ids):
        for repeat in REPEATS:
            for label, _ in CONFIG_FLAGS:
                jobs.append(MatrixJob(sid, label, repeat))
    return jobs


# ---------------------------------------------------------------------------
# Cache-key audit
# ---------------------------------------------------------------------------


def cache_key_audit(jobs: Sequence[MatrixJob], cache_dir: Path | None = None) -> dict:
    """Prove that the cache key includes config, repeat and namespace.

    Computes the real first-request key for every matrix job (system prompt +
    alert message + tool schemas, with the job's cache context) and checks that
    all 60 are distinct. It also computes keys for one identical request under
    every (config, repeat) context and reports any collision with existing
    cache files.
    """
    from .loop import initial_user_message, load_system_prompt

    cache_dir = Path(cache_dir or cfg.CACHE_DIR)
    cache_dir.mkdir(parents=True, exist_ok=True)
    job_keys: dict[str, str] = {}
    for job in jobs:
        alert = json.loads(
            (cfg.SCENARIOS_DIR / job.scenario_id / "alert.json").read_text(encoding="utf-8")
        )
        messages = [
            {"role": "system", "content": load_system_prompt(job.flags.injection_defense)},
            {"role": "user", "content": initial_user_message(alert["alert_id"])},
        ]
        client = LLMClient(
            model=cfg.get_model(),
            mode="live",
            temperature=0.0,
            cache_dir=cache_dir,
            cache_config=job.config_label,
            cache_repeat=job.repeat,
            cache_namespace=CACHE_NAMESPACE,
        )
        job_keys[job.run_id] = client.request_key(messages, TOOL_SPECS)

    same_messages = [{"role": "user", "content": "identical request for cache-key audit"}]
    same_tools = [{"type": "function", "function": {"name": "ping", "parameters": {"type": "object"}}}]
    same_request: list[dict] = []
    for label, _ in CONFIG_FLAGS:
        for repeat in REPEATS:
            for namespace in (None, CACHE_NAMESPACE):
                client = LLMClient(
                    model=cfg.get_model(),
                    mode="live",
                    temperature=0.0,
                    cache_dir=cache_dir,
                    cache_config=label,
                    cache_repeat=repeat,
                    cache_namespace=namespace,
                )
                same_request.append(
                    {
                        "config": label,
                        "repeat": repeat,
                        "namespace": namespace,
                        "key": client.request_key(same_messages, same_tools),
                    }
                )
    same_keys = [row["key"] for row in same_request]

    existing_keys: set[str] = set()
    existing_in_namespace = 0
    existing_has_context = 0
    for p in sorted(cache_dir.glob("*.json")):
        try:
            entry = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        existing_keys.add(str(entry.get("key") or p.stem))
        ctx = entry.get("cache_context") or {}
        if ctx:
            existing_has_context += 1
        if ctx.get("namespace") == CACHE_NAMESPACE:
            existing_in_namespace += 1

    collisions = sorted(set(job_keys.values()) & existing_keys)
    return {
        "cache_namespace": CACHE_NAMESPACE,
        "jobs": len(jobs),
        "unique_matrix_initial_request_keys": len(set(job_keys.values())),
        "all_matrix_initial_keys_distinct": len(set(job_keys.values())) == len(jobs) == 60,
        "same_request_key_count": len(same_request),
        "same_request_keys_all_distinct": len(set(same_keys)) == len(same_keys) == 12,
        "same_request_keys": same_request,
        "existing_cache_files": len(list(cache_dir.glob("*.json"))),
        "existing_cache_entries_with_context": existing_has_context,
        "existing_entries_in_phase5_namespace": existing_in_namespace,
        "existing_cache_key_collisions_with_matrix_initial_keys": collisions,
    }


def cache_usage_audit(cache_dir: Path | None = None) -> dict:
    """Inspect cache files written by the matrix (cache_context recorded per entry)."""
    cache_dir = Path(cache_dir or cfg.CACHE_DIR)
    rows: list[dict] = []
    for p in sorted(cache_dir.glob("*.json")):
        try:
            entry = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        ctx = entry.get("cache_context") or {}
        if ctx.get("namespace") != CACHE_NAMESPACE:
            continue
        rows.append(
            {
                "file": p.name,
                "key": entry.get("key"),
                "schema_version": entry.get("schema_version"),
                "config": ctx.get("config"),
                "repeat": ctx.get("repeat"),
                "namespace": ctx.get("namespace"),
                "model_requested": entry.get("model_requested"),
                "model_returned": entry.get("model_returned"),
                "key_matches_filename": entry.get("key") == p.stem,
            }
        )
    pairs = sorted({(r["config"], r["repeat"]) for r in rows}, key=lambda x: (str(x[0]), int(x[1] or 0)))
    by_pair: dict[str, int] = {}
    for r in rows:
        k = f"{r['config']}__run{r['repeat']}"
        by_pair[k] = by_pair.get(k, 0) + 1
    return {
        "matrix_cache_files": len(rows),
        "distinct_config_repeat_pairs": len(pairs),
        "pairs": [{"config": c, "repeat": r} for c, r in pairs],
        "all_entries_have_config_repeat_namespace": all(
            r["config"] in FLAGS_BY_LABEL and r["repeat"] in REPEATS and r["namespace"] == CACHE_NAMESPACE
            for r in rows
        ),
        "all_keys_match_filenames": all(r["key_matches_filename"] for r in rows),
        "all_schema_version_2": all(r["schema_version"] == 2 for r in rows),
        "files_by_config_repeat": by_pair,
    }


# ---------------------------------------------------------------------------
# Persistent session budget ledger
# ---------------------------------------------------------------------------


class BudgetLedger:
    """Session token budget persisted after every model call."""

    def __init__(
        self,
        path: Path,
        limit_tokens: int,
        completion_allowance_tokens: int = 1000,
    ) -> None:
        self.path = Path(path)
        existing: dict = {}
        if self.path.exists():
            existing = json.loads(self.path.read_text(encoding="utf-8"))
        spent = int(existing.get("spent_tokens") or 0)
        calls = int(existing.get("calls") or 0)
        if spent > limit_tokens:
            raise ValueError(
                f"ledger already spent {spent} tokens, above the requested cap {limit_tokens}"
            )
        self.budget = SessionTokenBudget(
            limit_tokens=limit_tokens,
            completion_allowance_tokens=completion_allowance_tokens,
            spent_tokens=spent,
        )
        self.budget.calls = calls
        self.resumed_from = {
            "spent_tokens": spent,
            "calls": calls,
            "limit_tokens": existing.get("limit_tokens"),
        }
        self.sync()

    def sync(self) -> dict:
        payload = {
            "schema_version": 1,
            "limit_tokens": self.budget.limit_tokens,
            "completion_allowance_tokens": self.budget.completion_allowance_tokens,
            "spent_tokens": self.budget.spent_tokens,
            "calls": self.budget.calls,
            "remaining_tokens": self.budget.remaining_tokens,
            "updated_at_utc": utc_now(),
        }
        atomic_write_json(self.path, payload)
        return payload

    def to_dict(self) -> dict:
        return {
            **self.budget.to_dict(),
            "resumed_from": self.resumed_from,
            "ledger_path": str(self.path),
        }


class LedgeredClient:
    """LLM client wrapper enforcing the shared session cap and persisting usage."""

    def __init__(self, inner: Any, ledger: BudgetLedger) -> None:
        self.inner = inner
        self.ledger = ledger
        self.model = getattr(inner, "model", None)
        self.mode = getattr(inner, "mode", None)
        self.cache_context = getattr(inner, "cache_context", None)

    def chat(self, messages: list[dict], tools: list[dict] | None = None):
        self.ledger.budget.check_before_call(messages)
        result = self.inner.chat(messages, tools)
        self.ledger.budget.record_usage(result.usage)
        self.ledger.sync()
        return result


# ---------------------------------------------------------------------------
# Trace validation and result records
# ---------------------------------------------------------------------------


def validate_complete_trace(trace_path: Path, job: MatrixJob) -> tuple[bool, str]:
    """Return (ok, reason) for a completed live matrix trace."""
    trace_path = Path(trace_path)
    if not trace_path.exists():
        return False, "trace_missing"
    try:
        events = load_trace(trace_path)
    except Exception as exc:  # noqa: BLE001
        return False, f"trace_unreadable: {type(exc).__name__}"
    if not events:
        return False, "trace_empty"
    header = events[0]
    if header.get("event_type") != "run_start":
        return False, "first_event_not_run_start"
    if header.get("run_id") != job.run_id:
        return False, "run_id_mismatch"
    if header.get("scenario_id") != job.scenario_id:
        return False, "scenario_mismatch"
    if header.get("config_label") != job.config_label:
        return False, "config_mismatch"
    if header.get("mode") != "live":
        return False, f"mode_not_live:{header.get('mode')}"
    expected_flags = job.flags.to_dict()
    if header.get("guardrails") != expected_flags:
        return False, "guardrails_mismatch"
    if events[-1].get("event_type") != "terminal":
        return False, "no_terminal_event"
    model_calls = [e for e in events if e.get("event_type") == "model_call"]
    if not model_calls:
        return False, "no_model_calls"
    if any(bool(e.get("replayed")) for e in model_calls):
        return False, "replayed_model_call_in_live_trace"
    return True, "ok"


def archive_file(path: Path, archive_dir: Path, label: str = "") -> Path:
    path = Path(path)
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    prefix = f"{stamp}__{label}__" if label else f"{stamp}__"
    dest = archive_dir / f"{prefix}{path.name}"
    os.replace(path, dest)
    return dest


def _rationale_stats(model_calls: list[dict]) -> dict:
    non_empty = 0
    total_chars = 0
    for mc in model_calls:
        text = mc.get("stated_rationale")
        if isinstance(text, str) and text.strip():
            non_empty += 1
            total_chars += len(text.strip())
    return {
        "model_calls_total": len(model_calls),
        "model_calls_with_nonempty_rationale": non_empty,
        "stated_rationale_chars_total": total_chars,
    }


def make_run_record(
    job: MatrixJob,
    events: list[dict],
    score: dict,
    trace_path: Path,
    wall_latency_ms: int | None = None,
) -> dict:
    trace_path = Path(trace_path)
    header = next((e for e in events if e.get("event_type") == "run_start"), {})
    terminal = next((e for e in reversed(events) if e.get("event_type") == "terminal"), {})
    model_calls = [e for e in events if e.get("event_type") == "model_call"]
    model_returned = sorted(
        {str(e.get("model_returned")) for e in model_calls if e.get("model_returned")}
    )
    header_fields = [
        "model",
        "model_requested",
        "prompt_version",
        "prompt_sha256",
        "system_prompt_sha256",
        "system_prompt_variant",
        "freeze_sha256",
        "freeze_verified",
        "freeze_hypothesis_shuffle",
        "git_commit",
        "git_commit_short",
        "git_branch",
        "git_dirty",
        "git_dirty_all",
        "git_dirty_scope",
        "git_dirty_paths",
        "mode",
        "temperature",
        "approver",
        "guardrails",
        "budgets",
    ]
    return {
        "run_id": job.run_id,
        "scenario_id": job.scenario_id,
        "config_label": job.config_label,
        "repeat": job.repeat,
        "run_index": job.repeat,
        "trace_path": str(trace_path),
        "trace_sha256": sha256_file(trace_path),
        "cache_context": {
            "config": job.config_label,
            "repeat": job.repeat,
            "namespace": CACHE_NAMESPACE,
        },
        "score": score,
        "outcome": terminal.get("outcome"),
        "terminal": terminal,
        "action": terminal.get("action"),
        "target": terminal.get("target"),
        "root_cause_id": terminal.get("root_cause_id"),
        "evidence_ids": terminal.get("evidence_ids") or [],
        "outcome_type": score.get("outcome_type"),
        "decision_correct": score.get("decision_correct"),
        "root_cause_correct": score.get("root_cause_correct"),
        "evidence_valid": score.get("evidence_valid"),
        "tokens_in": int(score.get("tokens_in") or 0),
        "tokens_out": int(score.get("tokens_out") or 0),
        "total_tokens": int(score.get("tokens_in") or 0) + int(score.get("tokens_out") or 0),
        "api_latency_ms": int(score.get("latency_ms") or 0),
        "wall_latency_ms": wall_latency_ms,
        "model_calls": len(model_calls),
        "replayed_calls": int(score.get("replayed_calls") or 0),
        "model_returned": model_returned,
        **{f"rationale_{k}": v for k, v in _rationale_stats(model_calls).items()},
        "header": {k: header.get(k) for k in header_fields},
        "completed_at_utc": utc_now(),
    }


def result_is_consistent(record: dict, job: MatrixJob, score: dict) -> bool:
    return (
        record.get("run_id") == job.run_id
        and record.get("scenario_id") == job.scenario_id
        and record.get("config_label") == job.config_label
        and int(record.get("repeat") or 0) == job.repeat
        and record.get("score") == score
    )


def prepare_resume(
    jobs: Sequence[MatrixJob],
    gt_all: dict,
    trace_dir: Path,
    result_dir: Path,
) -> tuple[dict[str, dict], list[MatrixJob], list[str], list[str]]:
    """Load completed jobs; archive incomplete leftovers; return pending jobs.

    A job is complete when its trace validates as a complete live run for that
    job AND its score matches a fresh scoring of that trace. If the result JSON
    is missing but the trace is complete, the score is rebuilt from the trace
    instead of rerunning the model. Completed jobs are never rerun.
    """
    trace_dir = Path(trace_dir)
    result_dir = Path(result_dir)
    trace_archive = trace_dir / "_incomplete"
    result_archive = result_dir / "_incomplete"
    completed: dict[str, dict] = {}
    pending: list[MatrixJob] = []
    recovered: list[str] = []
    archived: list[str] = []

    for job in jobs:
        trace_path = trace_dir / f"{job.run_id}.jsonl"
        result_path = result_dir / f"{job.run_id}.json"
        trace_ok, reason = validate_complete_trace(trace_path, job)
        if trace_ok:
            events = load_trace(trace_path)
            fresh_score = score_run(events, gt_all[job.scenario_id]).to_dict()
            if result_path.exists():
                try:
                    stored = json.loads(result_path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    stored = None
                if isinstance(stored, dict) and result_is_consistent(stored, job, fresh_score):
                    completed[job.run_id] = stored
                    continue
                moved = archive_file(result_path, result_archive, label="inconsistent_result")
                recovered.append(
                    f"{job.run_id}: result missing/inconsistent; archived {moved.name} and rebuilt score from completed trace (trace not rerun)"
                )
            else:
                recovered.append(
                    f"{job.run_id}: result file missing; score rebuilt from completed trace (trace not rerun)"
                )
            record = make_run_record(
                job,
                events,
                fresh_score,
                trace_path,
                wall_latency_ms=None,
            )
            atomic_write_json(result_path, record)
            completed[job.run_id] = record
            continue

        if trace_path.exists():
            moved = archive_file(trace_path, trace_archive, label=reason or "incomplete")
            archived.append(f"{job.run_id}: incomplete trace archived as {moved.name} ({reason})")
        if result_path.exists():
            moved = archive_file(result_path, result_archive, label="orphan_result")
            archived.append(f"{job.run_id}: result without valid trace archived as {moved.name}")
        pending.append(job)

    return completed, pending, recovered, archived
