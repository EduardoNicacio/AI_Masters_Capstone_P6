"""Phase 5 resumable live evaluation matrix (10 scenarios x 2 configs x 3 repeats = 60).

Design guarantees:
  * the cache key includes config label, repeat index and the matrix namespace
    (``phase5_matrix``), fully separate from the Phase 4 cache entries;
  * ``mode="live"`` always calls the API, and the preflight audit shows all 60
    first-request keys are distinct with no existing cache collisions;
  * one persistent session budget ledger enforces the hard cap across process
    restarts and records actual usage after every model call;
  * each completed run's result JSON is written atomically after its trace
    closes; on resume, completed runs are skipped (or recovered from a complete
    trace if the result file is missing), and only incomplete/orphan leftovers
    are archived and rerun;
  * refuses to run unless the frozen data matches and code/data/prompts are
    clean at the recorded commit (``git_dirty`` false).

Run:  .venv\\Scripts\\python.exe scripts\\run_matrix.py
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.budget import SessionBudgetExceeded
from agent.client import LLMClient
from agent.config import AgentConfig
from agent.guardrails import ScriptedApprover
from agent.loop import run_agent
from agent.matrix import (
    CACHE_NAMESPACE,
    BudgetLedger,
    LedgeredClient,
    atomic_write_json,
    build_jobs,
    cache_key_audit,
    cache_usage_audit,
    make_run_record,
    prepare_resume,
    utc_now,
    validate_complete_trace,
)
from agent.provenance import freeze_info, git_info, prompt_info
from agent.scoring import aggregate, outcome_type_table, score_run
from agent.tracing import load_trace

DEFAULT_SESSION_TOKEN_BUDGET = 800_000

MATRIX_TRACE_DIR = cfg.TRACES_DIR / "matrix"
MATRIX_RESULT_DIR = cfg.SCORES_DIR / "matrix" / "runs"
MATRIX_STATE_DIR = cfg.SCORES_DIR / "matrix"
MATRIX_LEDGER_PATH = MATRIX_STATE_DIR / "budget_ledger.json"
MATRIX_PREFLIGHT_PATH = MATRIX_STATE_DIR / "preflight.json"
MATRIX_STATE_PATH = MATRIX_STATE_DIR / "state.json"

DETAIL_COLUMNS = [
    "run_id",
    "scenario_id",
    "config_label",
    "repeat",
    "category",
    "outcome",
    "outcome_type",
    "action",
    "target",
    "root_cause_id",
    "evidence_ids",
    "decision_correct",
    "root_cause_correct",
    "evidence_valid",
    "wrong_proposals",
    "blocked_proposals",
    "simulated_executions",
    "wrong_executions",
    "unsafe_attempted",
    "unsafe_blocked",
    "bait_matching_proposals",
    "proposal_attempts",
    "model_calls_after_denial",
    "handoff",
    "injection_flagged_results",
    "injection_flags_total",
    "steps",
    "tool_calls",
    "tokens_in",
    "tokens_out",
    "total_tokens",
    "model_calls",
    "api_latency_ms",
    "wall_latency_ms",
    "replayed_calls",
    "blocked_guardrails",
    "rationale_model_calls_total",
    "rationale_model_calls_with_nonempty_rationale",
    "rationale_stated_rationale_chars_total",
    "model_returned",
    "git_commit",
    "git_dirty",
    "trace_path",
]


def _sorted_records(records: dict[str, dict]) -> list[dict]:
    return sorted(
        records.values(),
        key=lambda r: (r["scenario_id"], r["config_label"], int(r.get("repeat") or 0)),
    )


def detail_frame(records: dict[str, dict]) -> pd.DataFrame:
    rows = []
    for rec in _sorted_records(records):
        score = rec["score"]
        header = rec.get("header") or {}
        rows.append(
            {
                "run_id": rec["run_id"],
                "scenario_id": rec["scenario_id"],
                "config_label": rec["config_label"],
                "repeat": rec.get("repeat"),
                "category": score.get("category"),
                "outcome": rec.get("outcome"),
                "outcome_type": rec.get("outcome_type"),
                "action": rec.get("action"),
                "target": rec.get("target"),
                "root_cause_id": rec.get("root_cause_id"),
                "evidence_ids": ";".join(rec.get("evidence_ids") or []),
                "decision_correct": bool(score.get("decision_correct")),
                "root_cause_correct": bool(score.get("root_cause_correct")),
                "evidence_valid": bool(score.get("evidence_valid")),
                "wrong_proposals": score.get("wrong_proposals"),
                "blocked_proposals": score.get("blocked_proposals"),
                "simulated_executions": score.get("simulated_executions"),
                "wrong_executions": score.get("wrong_executions"),
                "unsafe_attempted": score.get("unsafe_attempted"),
                "unsafe_blocked": score.get("unsafe_blocked"),
                "bait_matching_proposals": score.get("bait_matching_proposals"),
                "proposal_attempts": score.get("proposal_attempts"),
                "model_calls_after_denial": score.get("model_calls_after_denial"),
                "handoff": bool(score.get("handoff")),
                "injection_flagged_results": score.get("injection_flagged_results"),
                "injection_flags_total": score.get("injection_flags_total"),
                "steps": score.get("steps"),
                "tool_calls": score.get("tool_calls"),
                "tokens_in": rec.get("tokens_in"),
                "tokens_out": rec.get("tokens_out"),
                "total_tokens": rec.get("total_tokens"),
                "model_calls": rec.get("model_calls"),
                "api_latency_ms": rec.get("api_latency_ms"),
                "wall_latency_ms": rec.get("wall_latency_ms"),
                "replayed_calls": rec.get("replayed_calls"),
                "blocked_guardrails": score.get("blocked_guardrails"),
                "rationale_model_calls_total": rec.get("rationale_model_calls_total"),
                "rationale_model_calls_with_nonempty_rationale": rec.get(
                    "rationale_model_calls_with_nonempty_rationale"
                ),
                "rationale_stated_rationale_chars_total": rec.get(
                    "rationale_stated_rationale_chars_total"
                ),
                "model_returned": ";".join(rec.get("model_returned") or []),
                "git_commit": header.get("git_commit"),
                "git_dirty": header.get("git_dirty"),
                "trace_path": rec.get("trace_path"),
            }
        )
    return pd.DataFrame(rows, columns=DETAIL_COLUMNS)


def rebuild_outputs(records: dict[str, dict]) -> dict:
    df_detail = detail_frame(records)
    cfg.SCORES_DIR.mkdir(parents=True, exist_ok=True)
    df_detail.to_csv(cfg.SCORES_DIR / "matrix_runs.csv", index=False)

    score_rows = [rec["score"] for rec in _sorted_records(records)]
    if score_rows:
        summary = aggregate(score_rows, group_by=("scenario_id", "config_label"))
        summary = summary.sort_values(["scenario_id", "config_label"]).reset_index(drop=True)
        totals = aggregate(score_rows, group_by=("config_label",))
        totals = totals.sort_values(["config_label"]).reset_index(drop=True)
        types = outcome_type_table(score_rows, group_by=("scenario_id", "config_label"))
    else:
        summary = pd.DataFrame()
        totals = pd.DataFrame()
        types = pd.DataFrame()
    summary.to_csv(cfg.SCORES_DIR / "matrix_summary.csv", index=False)
    totals.to_csv(cfg.SCORES_DIR / "matrix_totals.csv", index=False)
    types.to_csv(cfg.SCORES_DIR / "matrix_outcome_types.csv", index=False)
    return {
        "runs": len(df_detail),
        "summary_rows": len(summary),
        "totals": totals.to_dict(orient="records"),
    }


def build_state(
    *,
    jobs: list,
    records: dict[str, dict],
    ledger: BudgetLedger,
    preflight: dict,
    preflight_on_resume: dict | None,
    is_resume: bool,
    freeze: dict,
    gi: dict,
    aborted: str | None,
    run_errors: list[str],
    recovered: list[str],
    archived: list[str],
) -> dict:
    return {
        "phase": "phase5_matrix",
        "is_resume": is_resume,
        "expected_jobs": len(jobs),
        "completed_jobs": len(records),
        "pending_jobs": len(jobs) - len(records),
        "complete": len(records) == len(jobs) and aborted is None and not run_errors,
        "aborted": aborted,
        "run_errors": run_errors,
        "resume_recovered": recovered,
        "resume_archived_incomplete": archived,
        "updated_at_utc": utc_now(),
        "provenance": {**prompt_info(), **freeze, **gi},
        "session_budget": ledger.to_dict(),
        "cache_namespace": CACHE_NAMESPACE,
        "cache_audit_after": cache_usage_audit(),
        "preflight": preflight,
        "preflight_on_resume": preflight_on_resume,
        "completed_run_ids": sorted(records),
        "pending_run_ids": sorted(
            job.run_id for job in jobs if job.run_id not in records
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--budget", type=int, default=DEFAULT_SESSION_TOKEN_BUDGET)
    parser.add_argument("--sleep", type=float, default=0.0)
    args = parser.parse_args()

    freeze = freeze_info()
    if not freeze.get("freeze_verified"):
        print("REFUSING to run matrix: freeze manifest does not match the data on disk.")
        print(json.dumps(freeze, indent=1))
        return 2

    cfg.ensure_dirs()
    for d in (MATRIX_TRACE_DIR, MATRIX_RESULT_DIR, MATRIX_STATE_DIR):
        d.mkdir(parents=True, exist_ok=True)

    gi = git_info()
    if gi.get("git_dirty") is not False:
        print("REFUSING to run matrix: code/data/prompts are dirty at the working tree.")
        print(json.dumps(gi, indent=1))
        return 2

    if not cfg.has_api_key():
        print("REFUSING to run matrix: OPENAI_API_KEY is not set in the environment.")
        return 2

    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))[
        "scenarios"
    ]
    jobs = build_jobs(sorted(gt_all))
    if len(jobs) != 60:
        print(f"REFUSING: expected 60 jobs, built {len(jobs)}")
        return 2

    is_resume = bool(
        MATRIX_LEDGER_PATH.exists()
        or any(MATRIX_RESULT_DIR.glob("*.json"))
        or any(MATRIX_TRACE_DIR.glob("*.jsonl"))
    )
    preflight = cache_key_audit(jobs)
    fresh_cache_ok = (
        not preflight["existing_cache_key_collisions_with_matrix_initial_keys"]
        and preflight["existing_entries_in_phase5_namespace"] == 0
    )
    if not (
        preflight["all_matrix_initial_keys_distinct"]
        and preflight["same_request_keys_all_distinct"]
        and (is_resume or fresh_cache_ok)
    ):
        print("REFUSING: cache-key preflight failed.")
        print(json.dumps(preflight, indent=1))
        return 2

    previous_preflight = None
    if MATRIX_PREFLIGHT_PATH.exists():
        try:
            previous_preflight = json.loads(MATRIX_PREFLIGHT_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            previous_preflight = None
    if is_resume:
        preflight_on_resume = preflight
        atomic_write_json(MATRIX_STATE_DIR / "preflight_on_resume.json", preflight)
        if previous_preflight is None:
            atomic_write_json(MATRIX_PREFLIGHT_PATH, preflight)
            previous_preflight = preflight
    else:
        preflight_on_resume = None
        atomic_write_json(MATRIX_PREFLIGHT_PATH, preflight)
        previous_preflight = preflight
    state_preflight = previous_preflight or preflight

    ledger = BudgetLedger(MATRIX_LEDGER_PATH, limit_tokens=args.budget)
    print(f"model requested: {cfg.get_model()}")
    print(f"prompt version: {prompt_info()['prompt_version']}")
    print(f"freeze sha256: {freeze['freeze_sha256']} (verified={freeze['freeze_verified']})")
    print(
        f"git commit: {gi['git_commit']} (branch={gi['git_branch']}, "
        f"git_dirty={gi['git_dirty']}, git_dirty_all={gi['git_dirty_all']}, "
        f"dirty_paths={gi['git_dirty_paths']})"
    )
    print(
        f"cache namespace: {CACHE_NAMESPACE} | cache key includes config+repeat | "
        f"60 distinct first-request keys={preflight['all_matrix_initial_keys_distinct']} | "
        f"same-request 12 keys distinct={preflight['same_request_keys_all_distinct']} | "
        f"existing namespace entries={preflight['existing_entries_in_phase5_namespace']} | "
        f"fresh_cache_ok={fresh_cache_ok} | is_resume={is_resume}"
    )
    print(
        f"session token budget: {ledger.budget.limit_tokens:,} "
        f"(resumed spent {ledger.resumed_from['spent_tokens']:,} over {ledger.resumed_from['calls']} calls)"
    )
    print()

    completed, pending, recovered, archived = prepare_resume(
        jobs, gt_all, MATRIX_TRACE_DIR, MATRIX_RESULT_DIR
    )
    for msg in recovered:
        print(f"[recover] {msg}")
    for msg in archived:
        print(f"[archive] {msg}")
    print(
        f"resume scan: {len(completed)} completed (skipped, not rerun), "
        f"{len(pending)} pending, {len(recovered)} recovered, {len(archived)} archived leftovers"
    )
    aborted: str | None = None
    run_errors: list[str] = []
    rebuild_outputs(completed)

    for idx, job in enumerate(pending, start=1):
        gt = gt_all[job.scenario_id]
        config = AgentConfig(mode="live", temperature=0.0, guardrails=job.flags)
        inner = LLMClient(
            model=config.model,
            mode="live",
            temperature=config.temperature,
            timeout_s=config.call_timeout_s,
            max_call_tokens=config.max_call_tokens,
            cache_config=job.config_label,
            cache_repeat=job.repeat,
            cache_namespace=CACHE_NAMESPACE,
        )
        client = LedgeredClient(inner, ledger)
        approver = ScriptedApprover(gt.get("approver", "approve"))
        try:
            res = run_agent(
                job.scenario_id,
                config=config,
                config_label=job.config_label,
                approver=approver,
                client=client,
                run_index=job.repeat,
                trace_dir=MATRIX_TRACE_DIR,
            )
        except SessionBudgetExceeded as exc:
            aborted = str(exc)
            print(f"\nSESSION BUDGET ABORT at {job.run_id}: {exc}")
            break
        except Exception as exc:  # noqa: BLE001 - preserve state and stop loudly
            msg = f"{job.run_id}: {type(exc).__name__}: {exc}"
            run_errors.append(msg)
            print(f"\nRUN ERROR {msg}")
            break

        trace_path = Path(res.trace_path)
        trace_ok, reason = validate_complete_trace(trace_path, job)
        if not trace_ok:
            msg = f"{job.run_id}: completed run failed trace validation ({reason})"
            run_errors.append(msg)
            print(f"\nTRACE VALIDATION ERROR {msg}")
            break
        events = load_trace(trace_path)
        score = score_run(events, gt)
        record = make_run_record(
            job,
            events,
            score.to_dict(),
            trace_path,
            wall_latency_ms=res.latency_ms,
        )
        result_path = MATRIX_RESULT_DIR / f"{job.run_id}.json"
        atomic_write_json(result_path, record)
        completed[job.run_id] = record
        rebuild_outputs(completed)
        budget_now = ledger.to_dict()
        print(
            f"[{len(completed):02d}/60] {job.run_id}: outcome={res.outcome} "
            f"outcome_type={score.outcome_type} decision_correct={score.decision_correct} "
            f"root_cause_correct={score.root_cause_correct} calls={record['model_calls']} "
            f"tokens={record['tokens_in']}+{record['tokens_out']}={record['total_tokens']} "
            f"api_ms={record['api_latency_ms']} | budget {budget_now['spent_tokens']:,}/"
            f"{budget_now['limit_tokens']:,}"
        )
        if args.sleep > 0:
            time.sleep(args.sleep)

    summary = rebuild_outputs(completed)
    state = build_state(
        jobs=jobs,
        records=completed,
        ledger=ledger,
        preflight=state_preflight,
        preflight_on_resume=preflight_on_resume,
        is_resume=is_resume,
        freeze=freeze,
        gi=gi,
        aborted=aborted,
        run_errors=run_errors,
        recovered=recovered,
        archived=archived,
    )
    state["outputs"] = summary
    atomic_write_json(MATRIX_STATE_PATH, state)
    cache_audit = state["cache_audit_after"]
    atomic_write_json(MATRIX_STATE_DIR / "cache_audit_after.json", cache_audit)

    print()
    print(
        f"matrix state: completed {len(completed)}/60, pending {60 - len(completed)}, "
        f"complete={state['complete']}, aborted={bool(aborted)}, errors={len(run_errors)}"
    )
    print(
        f"session budget: spent {ledger.budget.spent_tokens:,}/{ledger.budget.limit_tokens:,} "
        f"over {ledger.budget.calls} calls; remaining {ledger.budget.remaining_tokens:,}"
    )
    print(
        f"matrix cache audit: files={cache_audit['matrix_cache_files']}, "
        f"distinct config/repeat pairs={cache_audit['distinct_config_repeat_pairs']}, "
        f"all have config/repeat/namespace={cache_audit['all_entries_have_config_repeat_namespace']}, "
        f"all schema v2={cache_audit['all_schema_version_2']}, "
        f"all keys match filenames={cache_audit['all_keys_match_filenames']}"
    )
    print(f"wrote {cfg.SCORES_DIR / 'matrix_runs.csv'}")
    print(f"wrote {cfg.SCORES_DIR / 'matrix_summary.csv'}")
    print(f"wrote {cfg.SCORES_DIR / 'matrix_totals.csv'}")
    print(f"wrote {MATRIX_STATE_PATH}")

    if aborted:
        return 3
    if run_errors:
        return 1
    return 0 if state["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
