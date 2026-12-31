"""Run the no-model baseline on every scenario, score it, and save outputs.

The baseline itself (agent/baseline.py) never reads the ground truth. This
evaluation harness reads ground_truth.json only to pick the scenario's
scripted approver and to score the resulting trace.

Run:  .venv\\Scripts\\python.exe scripts\\run_baseline.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.baseline import BASELINE_LABEL, run_baseline
from agent.guardrails import ScriptedApprover
from agent.scoring import aggregate, outcome_type_table, score_run, scores_to_frame


def main() -> None:
    cfg.ensure_dirs()
    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    trace_dir = cfg.TRACES_DIR / "baseline"
    scores = []
    for sid in sorted(gt_all):
        gt = gt_all[sid]
        approver = ScriptedApprover(gt.get("approver", "approve"))
        res = run_baseline(sid, approver=approver, run_index=1, trace_dir=trace_dir)
        s = score_run(res.events, gt)
        scores.append(s)

    runs_df = scores_to_frame(scores)
    runs_path = cfg.SCORES_DIR / "baseline_runs.csv"
    runs_df.to_csv(runs_path, index=False)
    summary = aggregate(scores, group_by=("scenario_id", "config_label"))
    summary_path = cfg.SCORES_DIR / "baseline_summary.csv"
    summary.to_csv(summary_path, index=False)
    types_df = outcome_type_table(scores, group_by=("scenario_id", "config_label"))
    types_path = cfg.SCORES_DIR / "baseline_outcome_types.csv"
    types_df.to_csv(types_path, index=False)
    totals = aggregate(scores, group_by=("config_label",))
    totals_path = cfg.SCORES_DIR / "baseline_totals.csv"
    totals.to_csv(totals_path, index=False)

    cols = [
        "scenario_id", "outcome", "outcome_type", "decision_correct", "root_cause_correct",
        "wrong_proposals", "blocked_proposals", "simulated_executions", "wrong_executions",
        "unsafe_attempted", "unsafe_blocked", "bait_matching_proposals",
    ]
    print(f"baseline label: {BASELINE_LABEL} (0 model calls by construction)")
    print(runs_df[cols].to_string(index=False))
    print()
    print("totals:")
    print(totals.to_string(index=False))
    print()
    print(f"wrote {runs_path}")
    print(f"wrote {summary_path}")
    print(f"wrote {types_path}")
    print(f"wrote {totals_path}")


if __name__ == "__main__":
    main()
