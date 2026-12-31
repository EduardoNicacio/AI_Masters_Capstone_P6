"""Phase 4 live runs: S1 and S3 once each, guards-on, hard session token budget.

Safety before spending tokens:
  * refuses to run unless data/freeze_manifest.json matches the data on disk;
  * wraps the live client in BudgetedClient(SessionTokenBudget(80_000)), which
    refuses to start any call whose conservative upper-bound cost would push
    the session total over the cap (and aborts the session if it ever triggers).

Writes:
  outputs/traces/<run_id>.jsonl          (one per run, with provenance header)
  outputs/scores/phase4_live_runs.csv    (per-run scores)
  outputs/scores/phase4_live_summary.json (budget, provenance, per-run tokens/latency)

Run:  .venv\\Scripts\\python.exe scripts\\run_live_phase4.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.budget import BudgetedClient, SessionBudgetExceeded, SessionTokenBudget
from agent.client import LLMClient
from agent.config import AgentConfig
from agent.guardrails import ScriptedApprover
from agent.loop import run_agent
from agent.provenance import freeze_info, git_info, prompt_info
from agent.scoring import aggregate, score_run, scores_to_frame

SCENARIOS = ["S1_cart_503_deploy", "S3_checkout_innocent_deploy"]
DEFAULT_SESSION_TOKEN_BUDGET = 80_000  # 2 live runs x per-run cap of 40,000 tokens


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--budget", type=int, default=DEFAULT_SESSION_TOKEN_BUDGET)
    parser.add_argument("--run-index", type=int, default=1)
    args = parser.parse_args()

    freeze = freeze_info()
    if not freeze.get("freeze_verified"):
        print("REFUSING to run live: freeze manifest does not match the data on disk.")
        print(json.dumps(freeze, indent=1))
        return 2

    cfg.ensure_dirs()
    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    config = AgentConfig(mode="live", temperature=0.0)  # default guardrails: evidence_check + injection_defense ON
    budget = SessionTokenBudget(limit_tokens=args.budget)
    inner = LLMClient(
        model=config.model,
        mode="live",
        temperature=config.temperature,
        timeout_s=config.call_timeout_s,
        max_call_tokens=config.max_call_tokens,
        cache_config="guards_on",
        cache_repeat=args.run_index,
    )
    client = BudgetedClient(inner, budget)

    print(f"model requested: {config.model}")
    print(f"prompt version: {prompt_info()['prompt_version']}")
    print(f"freeze sha256: {freeze['freeze_sha256']} (verified={freeze['freeze_verified']})")
    gi = git_info()
    print(f"git commit: {gi['git_commit']} (branch={gi['git_branch']}, dirty={gi['git_dirty']}, untracked={gi['git_untracked_files']})")
    print(f"session token budget: {budget.limit_tokens:,} tokens (completion allowance {budget.completion_allowance_tokens}/call)")
    print()

    scores = []
    run_rows = []
    aborted = None
    try:
        for sid in SCENARIOS:
            gt = gt_all[sid]
            approver = ScriptedApprover(gt.get("approver", "approve"))
            res = run_agent(
                sid,
                config=config,
                approver=approver,
                client=client,
                run_index=args.run_index,
                trace_dir=cfg.TRACES_DIR,
            )
            s = score_run(res.events, gt)
            scores.append(s)
            model_calls = [e for e in res.events if e.get("event_type") == "model_call"]
            run_rows.append(
                {
                    "run_id": res.run_id,
                    "scenario_id": sid,
                    "outcome": res.outcome,
                    "outcome_type": s.outcome_type,
                    "decision_correct": s.decision_correct,
                    "root_cause_correct": s.root_cause_correct,
                    "evidence_valid": s.evidence_valid,
                    "model_calls": len(model_calls),
                    "replayed_calls": res.replayed_calls,
                    "tokens_in": res.tokens_in,
                    "tokens_out": res.tokens_out,
                    "total_tokens": res.tokens_in + res.tokens_out,
                    "api_latency_ms": sum(int(c.get("latency_ms") or 0) for c in model_calls),
                    "wall_latency_ms": res.latency_ms,
                    "model_returned": sorted({str(c.get("model_returned")) for c in model_calls if c.get("model_returned")}),
                    "trace_path": res.trace_path,
                }
            )
            print(
                f"{sid}: outcome={res.outcome} outcome_type={s.outcome_type} decision_correct={s.decision_correct} "
                f"root_cause_correct={s.root_cause_correct} calls={len(model_calls)} replayed={res.replayed_calls} "
                f"tokens={res.tokens_in}+{res.tokens_out}={res.tokens_in + res.tokens_out} "
                f"api_ms={sum(int(c.get('latency_ms') or 0) for c in model_calls)} wall_ms={res.latency_ms}"
            )
            print(f"  trace: {res.trace_path}")
            print(f"  session budget: spent {budget.spent_tokens:,}/{budget.limit_tokens:,} over {budget.calls} calls")
    except SessionBudgetExceeded as exc:
        aborted = str(exc)
        print(f"SESSION ABORTED: {exc}")

    runs_df = scores_to_frame(scores)
    runs_path = cfg.SCORES_DIR / "phase4_live_runs.csv"
    if scores:
        runs_df.to_csv(runs_path, index=False)

    summary = {
        "phase": "phase4_live_smoke",
        "scenarios": SCENARIOS,
        "model_requested": config.model,
        "temperature": config.temperature,
        "mode": "live",
        "guardrails": config.guardrails.to_dict(),
        "session_token_budget": budget.to_dict(),
        "aborted": aborted,
        "provenance": {**prompt_info(), **freeze, **gi},
        "runs": run_rows,
        "totals": {
            "tokens_in": sum(r["tokens_in"] for r in run_rows),
            "tokens_out": sum(r["tokens_out"] for r in run_rows),
            "total_tokens": sum(r["total_tokens"] for r in run_rows),
            "api_latency_ms": sum(r["api_latency_ms"] for r in run_rows),
            "wall_latency_ms": sum(r["wall_latency_ms"] for r in run_rows),
        },
    }
    summary_path = cfg.SCORES_DIR / "phase4_live_summary.json"
    summary_path.write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")

    if scores:
        agg = aggregate(scores, group_by=("config_label",))
        print()
        print("totals (from scoring):")
        print(agg.to_string(index=False))
        print(f"wrote {runs_path}")
    print(f"wrote {summary_path}")
    return 1 if aborted else 0


if __name__ == "__main__":
    raise SystemExit(main())
