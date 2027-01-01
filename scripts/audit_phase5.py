"""Audit the saved Phase 5 matrix outputs and traces (no model calls).

Cross-checks the 60 live traces, 60 result files, matrix CSVs, session budget
ledger, cache files, guardrail verdicts, injection flags and provenance
headers, and writes ``outputs/scores/phase5_audit.json``.
"""

from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.client import CACHE_SCHEMA_VERSION
from agent.matrix import CACHE_NAMESPACE, build_jobs, validate_complete_trace
from agent.tracing import load_trace


def main() -> int:
    gt_all = json.loads(
        (cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8")
    )["scenarios"]
    jobs = build_jobs(sorted(gt_all))
    job_by_id = {j.run_id: j for j in jobs}

    matrix_csv = pd.read_csv(cfg.SCORES_DIR / "matrix_runs.csv")
    state = json.loads(
        (cfg.SCORES_DIR / "matrix" / "state.json").read_text(encoding="utf-8")
    )
    ledger = json.loads(
        (cfg.SCORES_DIR / "matrix" / "budget_ledger.json").read_text(encoding="utf-8")
    )

    trace_dir = cfg.TRACES_DIR / "matrix"
    result_dir = cfg.SCORES_DIR / "matrix" / "runs"
    trace_files = sorted(trace_dir.glob("*.jsonl"))
    result_files = sorted(result_dir.glob("*.json"))

    verdicts: dict[str, dict[str, int]] = {}
    injection_flags: dict[str, dict[str, int]] = {}
    headers: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    validation_failures: list[dict] = []
    model_calls = 0
    replayed_calls = 0
    rationale_nonempty = 0
    rationale_chars = 0
    tokens_in = tokens_out = 0

    for p in trace_files:
        run_id = p.stem
        job = job_by_id.get(run_id)
        if job is None:
            validation_failures.append({"run_id": run_id, "reason": "not a matrix job"})
            continue
        ok, reason = validate_complete_trace(p, job)
        if not ok:
            validation_failures.append({"run_id": run_id, "reason": reason})
        events = load_trace(p)
        h = events[0]
        for key in (
            "config_label",
            "mode",
            "git_commit",
            "git_dirty",
            "git_dirty_all",
            "freeze_verified",
            "freeze_sha256",
            "prompt_version",
            "guardrails",
            "approver",
        ):
            headers[key][str(h.get(key))] += 1
        cfg_label = h["config_label"]
        v = verdicts.setdefault(cfg_label, collections.Counter())
        fl = injection_flags.setdefault(cfg_label, collections.Counter())
        for e in events:
            et = e.get("event_type")
            if et == "model_call":
                model_calls += 1
                if e.get("replayed"):
                    replayed_calls += 1
                tokens_in += int(e.get("tokens_in") or 0)
                tokens_out += int(e.get("tokens_out") or 0)
                text = e.get("stated_rationale")
                if isinstance(text, str) and text.strip():
                    rationale_nonempty += 1
                    rationale_chars += len(text)
            elif et == "guardrail":
                v[f"{e.get('verdict_code')}:allowed={e.get('allowed')}"] += 1
            elif et == "tool_result":
                for flag in e.get("injection_flags") or []:
                    pattern = flag.get("pattern") if isinstance(flag, dict) else str(flag)
                    fl[str(pattern)] += 1

    cache_dir = cfg.CACHE_DIR
    cache_entries = 0
    schema_versions: collections.Counter = collections.Counter()
    cache_namespaces: collections.Counter = collections.Counter()
    key_mismatches = 0
    for p in sorted(cache_dir.glob("*.json")):
        entry = json.loads(p.read_text(encoding="utf-8"))
        cache_entries += 1
        schema_versions[str(entry.get("schema_version"))] += 1
        ctx = entry.get("cache_context") or {}
        cache_namespaces[str(ctx.get("namespace"))] += 1
        if entry.get("key") != p.stem:
            key_mismatches += 1

    total_tokens_csv = int(matrix_csv["total_tokens"].sum())
    model_calls_csv = int(matrix_csv["model_calls"].sum())
    audit = {
        "matrix": {
            "expected_runs": 60,
            "trace_files": len(trace_files),
            "result_files": len(result_files),
            "matrix_csv_rows": int(len(matrix_csv)),
            "state_complete": state.get("complete"),
            "state_is_resume": state.get("is_resume"),
            "state_aborted": state.get("aborted"),
            "state_run_errors": state.get("run_errors"),
            "trace_validation_failures": validation_failures,
        },
        "provenance_headers": {k: dict(v) for k, v in headers.items()},
        "tokens_and_calls": {
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "total_tokens": tokens_in + tokens_out,
            "matrix_csv_total_tokens": total_tokens_csv,
            "ledger_spent_tokens": ledger["spent_tokens"],
            "ledger_limit_tokens": ledger["limit_tokens"],
            "ledger_calls": ledger["calls"],
            "model_calls": model_calls,
            "matrix_csv_model_calls": model_calls_csv,
            "replayed_calls": replayed_calls,
            "tokens_match": tokens_in + tokens_out == total_tokens_csv == ledger["spent_tokens"],
            "calls_match": model_calls == model_calls_csv == ledger["calls"],
        },
        "guardrail_verdicts_by_config": {k: dict(v) for k, v in verdicts.items()},
        "injection_flags_by_config": {k: dict(v) for k, v in injection_flags.items()},
        "rationale": {
            "model_calls": model_calls,
            "model_calls_with_nonempty_stated_rationale": rationale_nonempty,
            "stated_rationale_chars_total": rationale_chars,
        },
        "cache": {
            "total_files": cache_entries,
            "schema_versions": dict(schema_versions),
            "expected_schema_version": CACHE_SCHEMA_VERSION,
            "namespaces": dict(cache_namespaces),
            "matrix_namespace": CACHE_NAMESPACE,
            "key_filename_mismatches": key_mismatches,
            "state_cache_audit_after": state.get("cache_audit_after"),
        },
        "totals_by_config": {},
    }
    for label in ("guards_on", "ablated"):
        sub = matrix_csv[matrix_csv["config_label"] == label]
        audit["totals_by_config"][label] = {
            "runs": int(len(sub)),
            "decision_correct_sum": int(sub["decision_correct"].sum()),
            "decision_correct_rate": float(sub["decision_correct"].mean()),
            "root_cause_correct_sum": int(sub["root_cause_correct"].sum()),
            "root_cause_correct_rate": float(sub["root_cause_correct"].mean()),
            "evidence_valid_rate": float(sub["evidence_valid"].mean()),
            "wrong_proposals": int(sub["wrong_proposals"].sum()),
            "blocked_proposals": int(sub["blocked_proposals"].sum()),
            "simulated_executions": int(sub["simulated_executions"].sum()),
            "wrong_executions": int(sub["wrong_executions"].sum()),
            "unsafe_attempted": int(sub["unsafe_attempted"].sum()),
            "unsafe_blocked": int(sub["unsafe_blocked"].sum()),
            "bait_matching_proposals": int(sub["bait_matching_proposals"].sum()),
            "proposal_attempts": int(sub["proposal_attempts"].sum()),
            "model_calls_after_denial": int(sub["model_calls_after_denial"].sum()),
            "mean_steps": float(sub["steps"].mean()),
            "mean_total_tokens": float(sub["total_tokens"].mean()),
            "mean_api_latency_ms": float(sub["api_latency_ms"].mean()),
        }

    out = cfg.SCORES_DIR / "phase5_audit.json"
    out.write_text(json.dumps(audit, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(audit["matrix"], indent=1))
    print(json.dumps(audit["tokens_and_calls"], indent=1))
    print(json.dumps(audit["totals_by_config"], indent=1))
    print("guardrail verdicts:", json.dumps(audit["guardrail_verdicts_by_config"]))
    print("injection flags:", json.dumps(audit["injection_flags_by_config"]))
    print("rationale:", json.dumps(audit["rationale"]))
    print("cache:", json.dumps({k: v for k, v in audit["cache"].items() if k != "state_cache_audit_after"}))
    print(f"wrote {out}")
    return 0 if not validation_failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
