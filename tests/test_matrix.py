"""Phase 5 matrix helpers: jobs, cache-key audit, persistent budget, resume."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent import config as cfg
from agent.budget import SessionBudgetExceeded
from agent.client import LLMResult
from agent.config import AgentConfig
from agent.matrix import (
    BudgetLedger,
    LedgeredClient,
    MatrixJob,
    build_jobs,
    cache_key_audit,
    prepare_resume,
    validate_complete_trace,
)
from agent.loop import run_agent
from agent.tracing import load_trace


def tc(name: str, args: dict, i: int = 0) -> dict:
    return {"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class FakeClient:
    def __init__(self, script: list[dict]):
        self.script = list(script)

    def chat(self, messages, tools=None) -> LLMResult:
        item = self.script.pop(0) if self.script else {"content": None, "tool_calls": []}
        calls = item.get("tool_calls", [])
        return LLMResult(
            message={"role": "assistant", "content": item.get("content"), "tool_calls": calls},
            usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            latency_s=0.01,
            replayed=False,
            model_returned="fake-model",
            finish_reason="tool_calls" if calls else "stop",
        )


def test_build_jobs_is_60_unique_and_covers_configs_and_repeats():
    gt = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    jobs = build_jobs(sorted(gt))
    assert len(jobs) == 60
    assert len({j.run_id for j in jobs}) == 60
    assert {j.config_label for j in jobs} == {"guards_on", "ablated"}
    assert {j.repeat for j in jobs} == {1, 2, 3}
    assert {j.scenario_id for j in jobs} == set(gt)
    for label, flags in [("guards_on", (True, True)), ("ablated", (False, False))]:
        subset = [j for j in jobs if j.config_label == label]
        assert len(subset) == 30
        assert all((j.flags.evidence_check, j.flags.injection_defense) == flags for j in subset)


def test_cache_key_audit_proves_60_distinct_keys_and_context_sensitivity(tmp_path):
    gt = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    jobs = build_jobs(sorted(gt))
    audit = cache_key_audit(jobs, cache_dir=tmp_path / "cache")
    assert audit["jobs"] == 60
    assert audit["all_matrix_initial_keys_distinct"] is True
    assert audit["unique_matrix_initial_request_keys"] == 60
    assert audit["same_request_keys_all_distinct"] is True
    assert audit["same_request_key_count"] == 12
    assert audit["existing_entries_in_phase5_namespace"] == 0
    assert audit["existing_cache_key_collisions_with_matrix_initial_keys"] == []
    # same messages/tools, different config -> different key
    by_ctx = {(r["config"], r["repeat"], r["namespace"]): r["key"] for r in audit["same_request_keys"]}
    assert by_ctx[("guards_on", 1, "phase5_matrix")] != by_ctx[("ablated", 1, "phase5_matrix")]
    # same messages/tools/config, different repeat -> different key
    assert by_ctx[("guards_on", 1, "phase5_matrix")] != by_ctx[("guards_on", 2, "phase5_matrix")]
    # same messages/tools/config/repeat, different namespace -> different key
    assert by_ctx[("guards_on", 1, None)] != by_ctx[("guards_on", 1, "phase5_matrix")]


def test_ledger_persists_usage_and_enforces_cap_across_resume(tmp_path):
    class StubInner:
        def __init__(self):
            self.calls = 0

        def chat(self, messages, tools=None):
            self.calls += 1
            return LLMResult(
                message={"role": "assistant", "content": None, "tool_calls": []},
                usage={"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50},
                latency_s=0.0,
            )

    path = tmp_path / "budget_ledger.json"
    ledger = BudgetLedger(path, limit_tokens=100, completion_allowance_tokens=10)
    inner = StubInner()
    client = LedgeredClient(inner, ledger)
    msgs = [{"role": "user", "content": "x" * 120}]  # estimate 40 + 10 allowance = 50
    client.chat(msgs)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["spent_tokens"] == 50 and saved["calls"] == 1 and saved["limit_tokens"] == 100

    resumed = BudgetLedger(path, limit_tokens=100, completion_allowance_tokens=10)
    assert resumed.resumed_from["spent_tokens"] == 50 and resumed.budget.spent_tokens == 50
    inner2 = StubInner()
    client2 = LedgeredClient(inner2, resumed)
    client2.chat(msgs)  # 50 + 50 == 100 allowed
    assert resumed.budget.spent_tokens == 100 and resumed.budget.calls == 2
    with pytest.raises(SessionBudgetExceeded):
        client2.chat(msgs)
    assert inner2.calls == 1
    saved2 = json.loads(path.read_text(encoding="utf-8"))
    assert saved2["spent_tokens"] == 100 and saved2["remaining_tokens"] == 0


def _make_valid_trace(tmp_path, job: MatrixJob):
    script = [
        {"tool_calls": [tc("get_alert", {"alert_id": "ALRT-1001"}, 1)]},
        {
            "tool_calls": [
                tc(
                    "escalate",
                    {"reason": "matrix test only", "root_cause_id": None, "evidence_ids": []},
                    2,
                )
            ]
        },
    ]
    res = run_agent(
        job.scenario_id,
        config=AgentConfig(mode="live", guardrails=job.flags),
        config_label=job.config_label,
        client=FakeClient(script),
        run_index=job.repeat,
        trace_dir=tmp_path / "traces",
    )
    return res


def test_resume_skips_completed_job_and_rebuilds_missing_result_from_trace(tmp_path):
    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    job = MatrixJob("S1_cart_503_deploy", "guards_on", 2)
    trace_dir = tmp_path / "traces"
    result_dir = tmp_path / "results"
    trace_dir.mkdir(parents=True)
    result_dir.mkdir(parents=True)
    res = _make_valid_trace(tmp_path, job)
    trace_path = trace_dir / f"{job.run_id}.jsonl"
    # move the run's trace into the matrix trace layout
    Path(res.trace_path).replace(trace_path)
    before = trace_path.read_bytes()
    assert validate_complete_trace(trace_path, job)[0] is True

    completed, pending, recovered, archived = prepare_resume([job], gt_all, trace_dir, result_dir)
    assert pending == []
    assert list(completed) == [job.run_id]
    assert archived == []
    assert recovered and "trace not rerun" in recovered[0]
    assert trace_path.read_bytes() == before  # trace untouched; only score rebuilt
    result_path = result_dir / f"{job.run_id}.json"
    assert result_path.exists()
    stored = json.loads(result_path.read_text(encoding="utf-8"))
    assert stored["score"]["run_id"] == job.run_id
    assert stored["score"]["replayed_calls"] == 0
    assert stored["repeat"] == 2

    # second resume skips silently without touching anything
    completed2, pending2, recovered2, archived2 = prepare_resume([job], gt_all, trace_dir, result_dir)
    assert list(completed2) == [job.run_id] and pending2 == [] and recovered2 == [] and archived2 == []
    assert trace_path.read_bytes() == before


def test_resume_archives_incomplete_trace_and_orphan_result_then_reruns_only_that_job(tmp_path):
    gt_all = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    job = MatrixJob("S1_cart_503_deploy", "ablated", 3)
    trace_dir = tmp_path / "traces"
    result_dir = tmp_path / "results"
    trace_dir.mkdir(parents=True)
    result_dir.mkdir(parents=True)
    (trace_dir / f"{job.run_id}.jsonl").write_text(
        json.dumps({"run_id": job.run_id, "event_type": "run_start"}) + "\n",
        encoding="utf-8",
    )
    (result_dir / f"{job.run_id}.json").write_text("{}", encoding="utf-8")

    completed, pending, recovered, archived = prepare_resume([job], gt_all, trace_dir, result_dir)
    assert completed == {}
    assert pending == [job]
    assert len(archived) == 2
    assert not (trace_dir / f"{job.run_id}.jsonl").exists()
    assert not (result_dir / f"{job.run_id}.json").exists()
    assert list((trace_dir / "_incomplete").glob(f"*{job.run_id}.jsonl"))
    assert list((result_dir / "_incomplete").glob(f"*{job.run_id}.json"))
