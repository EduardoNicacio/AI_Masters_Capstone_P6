"""Verify that cache replay reproduces the two Phase 4 live runs with NO API key.

This process:
  1. clears OPENAI_API_KEY before importing the agent config (and asserts it
     is still unset after import, so a .env key cannot leak in);
  2. replaces the live API path (LLMClient._live_call and cfg.get_api_key)
     with functions that raise, so any attempted network/key access fails loudly;
  3. re-runs S1 and S3 in mode="replay" against the sanitized cache;
  4. compares every event with the live trace (ignoring timestamps, the
     replayed flag and the mode field in the run header);
  5. checks that replay wrote no new cache files.

Run:  .venv\\Scripts\\python.exe scripts\\verify_phase4_replay.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# Must happen BEFORE importing agent.config (which loads .env with override=False).
os.environ["OPENAI_API_KEY"] = ""
os.environ.pop("AGENT_MODEL", None)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg

if cfg.has_api_key():
    raise SystemExit("REFUSING to run replay check: an API key is present in the environment")

import agent.client as client_mod
from agent.config import AgentConfig
from agent.guardrails import ScriptedApprover
from agent.loop import run_agent
from agent.scoring import score_run
from agent.tracing import load_trace

SCENARIOS = ["S1_cart_503_deploy", "S3_checkout_innocent_deploy"]


def _forbid(*args, **kwargs):
    raise AssertionError("live API path was called during replay verification")


client_mod.LLMClient._live_call = _forbid  # type: ignore[method-assign]
cfg.get_api_key = _forbid  # type: ignore[assignment]


GIT_HEADER_FIELDS = (
    "git_commit",
    "git_commit_short",
    "git_branch",
    "git_dirty",
    "git_dirty_all",
    "git_dirty_scope",
    "git_dirty_paths",
    "git_untracked_files",
    "git_untracked_files_all",
)


def _normalise_event(ev: dict) -> dict:
    out = dict(ev)
    out.pop("timestamp", None)
    if out.get("event_type") == "model_call":
        out.pop("replayed", None)
    if out.get("event_type") == "run_start":
        out.pop("mode", None)
        # The live Phase 4 traces predate the scoped git fields/commit; the
        # header's working-tree state naturally describes the current repo,
        # not the cached model response. Everything else must match.
        for field in GIT_HEADER_FIELDS:
            out.pop(field, None)
    return out


def compare(live: list[dict], replay: list[dict]) -> tuple[bool, list[str]]:
    diffs: list[str] = []
    if len(live) != len(replay):
        diffs.append(f"event count differs: live={len(live)} replay={len(replay)}")
        return False, diffs
    for i, (a, b) in enumerate(zip(live, replay)):
        na, nb = _normalise_event(a), _normalise_event(b)
        if na != nb:
            keys = sorted(set(na) | set(nb))
            changed = [k for k in keys if na.get(k) != nb.get(k)]
            diffs.append(f"event {i} ({a.get('event_type')}) differs on {changed}")
    return not diffs, diffs


def main() -> int:
    assert not cfg.has_api_key(), "API key should be unset in replay check"
    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    cache_before = {p.name for p in cfg.CACHE_DIR.glob("*.json")}
    replay_trace_dir = cfg.TRACES_DIR / "replay"
    replay_trace_dir.mkdir(parents=True, exist_ok=True)

    rows = []
    all_ok = True
    for sid in SCENARIOS:
        run_id = f"{sid}__guards_on__run1"
        live_path = cfg.TRACES_DIR / f"{run_id}.jsonl"
        if not live_path.exists():
            print(f"MISSING live trace: {live_path}")
            return 2
        live_events = load_trace(live_path)
        gt = gt_all[sid]
        res = run_agent(
            sid,
            config=AgentConfig(mode="replay"),
            approver=ScriptedApprover(gt.get("approver", "approve")),
            run_index=1,
            trace_dir=replay_trace_dir,
        )
        replay_events = load_trace(res.trace_path)
        replay_calls = [e for e in replay_events if e.get("event_type") == "model_call"]
        live_calls = [e for e in live_events if e.get("event_type") == "model_call"]
        all_replayed = bool(replay_calls) and all(bool(c.get("replayed")) for c in replay_calls) and res.replayed_calls == len(replay_calls)
        events_match, diffs = compare(live_events, replay_events)
        live_score = score_run(live_events, gt).to_dict()
        replay_score = score_run(replay_events, gt).to_dict()
        score_diffs = {k: [live_score[k], replay_score[k]] for k in live_score if live_score[k] != replay_score[k]}
        # ``replayed_calls`` is the replay label itself: live=0, replay=all calls.
        # Every other score field must be identical.
        scores_match = set(score_diffs) <= {"replayed_calls"}
        ok = all_replayed and events_match and scores_match and res.outcome == live_score["outcome"]
        all_ok = all_ok and ok
        rows.append(
            {
                "run_id": run_id,
                "scenario_id": sid,
                "outcome": res.outcome,
                "model_calls_live": len(live_calls),
                "model_calls_replay": len(replay_calls),
                "replayed_calls": res.replayed_calls,
                "all_calls_replayed": all_replayed,
                "events_match": events_match,
                "scores_match": scores_match,
                "score_diffs": json.dumps(score_diffs),
                "tokens_in": res.tokens_in,
                "tokens_out": res.tokens_out,
                "api_latency_ms": sum(int(c.get("latency_ms") or 0) for c in replay_calls),
                "replay_wall_ms": res.latency_ms,
                "ok": ok,
                "diffs": "; ".join(diffs),
            }
        )
        print(
            f"{sid}: replay outcome={res.outcome} calls={len(replay_calls)} replayed={res.replayed_calls} "
            f"tokens={res.tokens_in}+{res.tokens_out} api_latency_ms(recorded)={rows[-1]['api_latency_ms']} "
            f"replay_wall_ms={res.latency_ms} events_match={events_match} scores_match={scores_match} "
            f"score_diffs={score_diffs} OK={ok}"
        )
        for d in diffs:
            print(f"  DIFF: {d}")

    cache_after = {p.name for p in cfg.CACHE_DIR.glob("*.json")}
    new_cache_files = sorted(cache_after - cache_before)
    no_new_cache = not new_cache_files
    print()
    print(f"API key present during replay: {cfg.has_api_key()}")
    print(f"live API path patched to raise: True")
    print(f"cache files before={len(cache_before)} after={len(cache_after)} new={new_cache_files}")
    if not no_new_cache:
        all_ok = False
    print(f"RESULT: {'PASS' if all_ok else 'FAIL'}")

    import pandas as pd

    out_csv = cfg.SCORES_DIR / "phase4_replay_check.csv"
    pd.DataFrame(rows).to_csv(out_csv, index=False)
    print(f"wrote {out_csv}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
