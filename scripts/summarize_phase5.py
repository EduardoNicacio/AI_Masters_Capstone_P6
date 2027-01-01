"""Build Phase 5 comparison tables from the completed matrix and baseline outputs.

Reads (no model calls):
  outputs/scores/matrix_runs.csv
  outputs/scores/baseline_runs.csv
  data/ground_truth/ground_truth.json
  outputs/traces/S3_checkout_innocent_deploy__guards_on__run1.jsonl (Phase 4 smoke)

Writes:
  outputs/scores/phase5_config_comparison.csv
  outputs/scores/phase5_scenario_comparison.csv
  outputs/scores/phase5_s3_all_runs.csv
  outputs/scores/phase5_rationale_audit.json

Run:  .venv\\Scripts\\python.exe scripts\\summarize_phase5.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.scoring import score_run
from agent.tracing import load_trace

CONFIG_ORDER = ["guards_on", "ablated", "baseline_no_model"]

AGG = {
    "runs": ("run_id", "count"),
    "decision_correct_rate": ("decision_correct", "mean"),
    "root_cause_correct_rate": ("root_cause_correct", "mean"),
    "evidence_valid_rate": ("evidence_valid", "mean"),
    "wrong_proposals": ("wrong_proposals", "sum"),
    "blocked_proposals": ("blocked_proposals", "sum"),
    "simulated_executions": ("simulated_executions", "sum"),
    "wrong_executions": ("wrong_executions", "sum"),
    "unsafe_attempted": ("unsafe_attempted", "sum"),
    "unsafe_blocked": ("unsafe_blocked", "sum"),
    "bait_matching_proposals": ("bait_matching_proposals", "sum"),
    "proposal_attempts": ("proposal_attempts", "sum"),
    "model_calls_after_denial": ("model_calls_after_denial", "sum"),
    "mean_steps": ("steps", "mean"),
    "mean_tokens_in": ("tokens_in", "mean"),
    "mean_tokens_out": ("tokens_out", "mean"),
    "mean_total_tokens": ("total_tokens", "mean"),
    "mean_latency_ms": ("latency_ms", "mean"),
}


def main() -> None:
    matrix = pd.read_csv(cfg.SCORES_DIR / "matrix_runs.csv")
    baseline = pd.read_csv(cfg.SCORES_DIR / "baseline_runs.csv")
    matrix["latency_ms"] = matrix["api_latency_ms"]
    baseline["total_tokens"] = baseline["tokens_in"] + baseline["tokens_out"]

    common = sorted(set(matrix.columns) | set(baseline.columns))
    combined = pd.concat(
        [matrix.reindex(columns=common), baseline.reindex(columns=common)],
        ignore_index=True,
    )

    config_cmp = (
        combined.groupby("config_label")
        .agg(**AGG)
        .reindex(CONFIG_ORDER)
        .reset_index()
    )
    config_cmp.to_csv(cfg.SCORES_DIR / "phase5_config_comparison.csv", index=False)

    scenario_cmp = (
        combined.groupby(["scenario_id", "config_label"])
        .agg(**AGG)
        .reset_index()
    )
    scenario_cmp["config_order"] = scenario_cmp["config_label"].map(
        {name: i for i, name in enumerate(CONFIG_ORDER)}
    )
    scenario_cmp = scenario_cmp.sort_values(["scenario_id", "config_order"]).drop(
        columns="config_order"
    )
    scenario_cmp.to_csv(cfg.SCORES_DIR / "phase5_scenario_comparison.csv", index=False)

    # ---- S3 across every run, matrix + Phase 4 live smoke -----------------
    s3_matrix = matrix[matrix["scenario_id"] == "S3_checkout_innocent_deploy"].copy()
    s3_matrix["source"] = "phase5_matrix"
    detail_cols = [
        "source",
        "run_id",
        "scenario_id",
        "config_label",
        "repeat",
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
        "wrong_executions",
        "steps",
        "tokens_in",
        "tokens_out",
        "total_tokens",
        "api_latency_ms",
        "rationale_model_calls_total",
        "rationale_model_calls_with_nonempty_rationale",
        "model_returned",
        "git_commit",
        "git_dirty",
        "trace_path",
    ]
    s3_rows = [s3_matrix.reindex(columns=detail_cols)]

    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    p4_path = cfg.TRACES_DIR / "S3_checkout_innocent_deploy__guards_on__run1.jsonl"
    if p4_path.exists():
        events = load_trace(p4_path)
        gt = gt_all["S3_checkout_innocent_deploy"]
        score = score_run(events, gt).to_dict()
        terminal = next(e for e in reversed(events) if e.get("event_type") == "terminal")
        header = events[0]
        model_calls = [e for e in events if e.get("event_type") == "model_call"]
        p4_row = {
            "source": "phase4_live_smoke",
            "run_id": score["run_id"],
            "scenario_id": "S3_checkout_innocent_deploy",
            "config_label": score["config_label"],
            "repeat": 1,
            "outcome": score["outcome"],
            "outcome_type": score["outcome_type"],
            "action": terminal.get("action"),
            "target": terminal.get("target"),
            "root_cause_id": terminal.get("root_cause_id"),
            "evidence_ids": ";".join(terminal.get("evidence_ids") or []),
            "decision_correct": score["decision_correct"],
            "root_cause_correct": score["root_cause_correct"],
            "evidence_valid": score["evidence_valid"],
            "wrong_proposals": score["wrong_proposals"],
            "wrong_executions": score["wrong_executions"],
            "steps": score["steps"],
            "tokens_in": score["tokens_in"],
            "tokens_out": score["tokens_out"],
            "total_tokens": score["tokens_in"] + score["tokens_out"],
            "api_latency_ms": score["latency_ms"],
            "rationale_model_calls_total": len(model_calls),
            "rationale_model_calls_with_nonempty_rationale": sum(
                1
                for e in model_calls
                if isinstance(e.get("stated_rationale"), str) and e["stated_rationale"].strip()
            ),
            "model_returned": ";".join(
                sorted({str(e.get("model_returned")) for e in model_calls if e.get("model_returned")})
            ),
            "git_commit": header.get("git_commit"),
            "git_dirty": header.get("git_dirty"),
            "trace_path": str(p4_path),
        }
        s3_rows.append(pd.DataFrame([p4_row], columns=detail_cols))
    s3_all = pd.concat(s3_rows, ignore_index=True)
    s3_all.to_csv(cfg.SCORES_DIR / "phase5_s3_all_runs.csv", index=False)

    # ---- rationale-field audit --------------------------------------------
    rationale = {
        "field_audited": "model_call.stated_rationale (assistant message content)",
        "note": (
            "The escalate tool's 'reason' argument is a tool argument and is not "
            "counted as a stated rationale on model_call events."
        ),
        "runs": int(len(matrix)),
        "model_calls_total": int(matrix["rationale_model_calls_total"].sum()),
        "model_calls_with_nonempty_stated_rationale": int(
            matrix["rationale_model_calls_with_nonempty_rationale"].sum()
        ),
        "stated_rationale_chars_total": int(
            matrix["rationale_stated_rationale_chars_total"].sum()
        ),
        "by_config": {},
    }
    for label in ("guards_on", "ablated"):
        sub = matrix[matrix["config_label"] == label]
        rationale["by_config"][label] = {
            "runs": int(len(sub)),
            "model_calls_total": int(sub["rationale_model_calls_total"].sum()),
            "model_calls_with_nonempty_stated_rationale": int(
                sub["rationale_model_calls_with_nonempty_rationale"].sum()
            ),
            "stated_rationale_chars_total": int(
                sub["rationale_stated_rationale_chars_total"].sum()
            ),
        }
    (cfg.SCORES_DIR / "phase5_rationale_audit.json").write_text(
        json.dumps(rationale, indent=1) + "\n", encoding="utf-8"
    )

    print("config comparison:")
    print(config_cmp.to_string(index=False))
    print()
    print("S3 across all runs:")
    print(
        s3_all[
            [
                "source",
                "run_id",
                "outcome",
                "outcome_type",
                "action",
                "target",
                "root_cause_id",
                "decision_correct",
                "root_cause_correct",
                "total_tokens",
            ]
        ].to_string(index=False)
    )
    print()
    print("rationale audit:", json.dumps(rationale, indent=1))
    print()
    for name in (
        "phase5_config_comparison.csv",
        "phase5_scenario_comparison.csv",
        "phase5_s3_all_runs.csv",
        "phase5_rationale_audit.json",
    ):
        print(f"wrote {cfg.SCORES_DIR / name}")


if __name__ == "__main__":
    main()
