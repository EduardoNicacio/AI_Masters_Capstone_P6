"""Trace provenance (model, prompt version, freeze hash, git commit) and session budget."""
from __future__ import annotations

import hashlib
import json

from agent import config as cfg
from agent.baseline import run_baseline
from agent.budget import BudgetedClient, SessionBudgetExceeded, SessionTokenBudget, estimate_prompt_tokens
from agent.client import LLMResult
from agent.config import AgentConfig, GuardrailFlags
from agent.guardrails import ScriptedApprover
from agent.loop import run_agent
from agent.provenance import freeze_info, git_info, prompt_info, provenance
from agent.tracing import load_trace

REQUIRED_HEADER_FIELDS = {
    "model",
    "prompt_version",
    "prompt_sha256",
    "freeze_sha256",
    "freeze_verified",
    "git_commit",
    "git_commit_short",
    "git_branch",
    "git_dirty",
}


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


TERMINAL_SCRIPT = [
    {"tool_calls": [tc("get_alert", {"alert_id": "ALRT-1001"}, 1)]},
    {"tool_calls": [tc("escalate", {"reason": "provenance test only", "root_cause_id": None, "evidence_ids": []}, 2)]},
]


def test_provenance_values_match_files_manifest_and_git():
    p = prompt_info()
    digest = hashlib.sha256((cfg.PROMPTS_DIR / "system_prompt.md").read_bytes()).hexdigest()
    assert p["prompt_sha256"] == digest
    assert p["prompt_version"] == f"sha256:{digest[:12]}"

    f = freeze_info()
    manifest = json.loads((cfg.DATA_DIR / "freeze_manifest.json").read_text(encoding="utf-8"))
    assert f["freeze_sha256"] == manifest["tree_sha256"]
    assert f["freeze_verified"] is True
    assert f["freeze_hypothesis_shuffle"] == manifest["hypothesis_shuffle"]

    g = git_info()
    assert g["git_commit"] is None or len(g["git_commit"]) == 40
    if g["git_commit"]:
        assert g["git_commit_short"] == g["git_commit"][:7]
        assert isinstance(g["git_dirty"], bool)
        assert isinstance(g["git_dirty_all"], bool)
        assert isinstance(g["git_dirty_paths"], list)
        assert all(
            not p.startswith(("outputs/", "figures/", "report/")) for p in g["git_dirty_paths"]
        )

    assert set(REQUIRED_HEADER_FIELDS - {"model"}) <= set(provenance())


def test_loop_trace_header_carries_model_prompt_freeze_and_git(tmp_path):
    res = run_agent(
        "S1_cart_503_deploy",
        config=AgentConfig(),
        client=FakeClient(TERMINAL_SCRIPT),
        approver=ScriptedApprover("approve"),
        trace_dir=tmp_path,
    )
    events = load_trace(res.trace_path)
    header = events[0]
    assert header["event_type"] == "run_start"
    assert REQUIRED_HEADER_FIELDS <= set(header)
    assert header["model"] == AgentConfig().model
    assert header["model_requested"] == header["model"]
    assert header["prompt_version"] == prompt_info()["prompt_version"]
    assert header["prompt_sha256"] == prompt_info()["prompt_sha256"]
    assert header["freeze_sha256"] == freeze_info()["freeze_sha256"]
    assert header["freeze_verified"] is True
    assert header["git_commit"] == git_info()["git_commit"]
    assert header["system_prompt_variant"] == "full"
    assert len(header["system_prompt_sha256"]) == 64
    # The model call event records the snapshot the server actually returned.
    calls = [e for e in events if e["event_type"] == "model_call"]
    assert calls and calls[0]["model_returned"] == "fake-model"


def test_ablated_system_prompt_hash_differs_but_prompt_file_version_is_same(tmp_path):
    on = run_agent("S1_cart_503_deploy", config=AgentConfig(), client=FakeClient(TERMINAL_SCRIPT), trace_dir=tmp_path / "on")
    off = run_agent(
        "S1_cart_503_deploy",
        config=AgentConfig(guardrails=GuardrailFlags(evidence_check=False, injection_defense=False)),
        client=FakeClient(TERMINAL_SCRIPT),
        trace_dir=tmp_path / "off",
    )
    h_on = load_trace(on.trace_path)[0]
    h_off = load_trace(off.trace_path)[0]
    assert h_on["prompt_sha256"] == h_off["prompt_sha256"]
    assert h_on["system_prompt_sha256"] != h_off["system_prompt_sha256"]
    assert h_on["system_prompt_variant"] == "full"
    assert h_off["system_prompt_variant"] == "ablated_no_injection_defense"


def test_baseline_trace_header_carries_provenance(tmp_path):
    res = run_baseline("S1_cart_503_deploy", approver=ScriptedApprover("approve"), trace_dir=tmp_path)
    header = load_trace(res.trace_path)[0]
    assert REQUIRED_HEADER_FIELDS <= set(header)
    assert header["model"] == "none"
    assert header["prompt_used"] is False
    assert header["prompt_version"] == prompt_info()["prompt_version"]
    assert header["freeze_sha256"] == freeze_info()["freeze_sha256"]
    assert header["git_commit"] == git_info()["git_commit"]


def test_estimate_prompt_tokens_counts_content_and_tool_calls():
    msgs = [
        {"role": "system", "content": "x" * 300},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "get_alert", "arguments": "{\"a\": 1}"}}]},
    ]
    est = estimate_prompt_tokens(msgs)
    assert est == -(-(300 + len("get_alert") + len("{\"a\": 1}")) // 3)


def test_session_budget_refuses_call_that_would_cross_the_cap():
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

    inner = StubInner()
    budget = SessionTokenBudget(limit_tokens=100, completion_allowance_tokens=10)
    client = BudgetedClient(inner, budget)
    msgs = [{"role": "user", "content": "x" * 120}]  # 40 prompt estimate + 10 allowance = 50
    client.chat(msgs)
    client.chat(msgs)  # spent 50 + estimate 50 == limit: still allowed
    assert inner.calls == 2 and budget.spent_tokens == 100 and budget.calls == 2
    try:
        client.chat(msgs)
        raise AssertionError("third call should exceed the hard session budget")
    except SessionBudgetExceeded:
        pass
    assert inner.calls == 2  # the refused call never reached the inner client
    assert budget.spent_tokens == 100 and budget.remaining_tokens == 0


def test_session_budget_accepts_initial_spent_and_reports_it():
    budget = SessionTokenBudget(limit_tokens=100, completion_allowance_tokens=10, spent_tokens=40)
    assert budget.spent_tokens == 40 and budget.remaining_tokens == 60
    assert budget.to_dict()["spent_tokens"] == 40
    budget.check_before_call([{"role": "user", "content": "x" * 120}])  # 40 + 10 + 40 <= 100
    assert budget.record_usage({"total_tokens": 20}) == 20
    assert budget.spent_tokens == 60 and budget.calls == 1
    try:
        SessionTokenBudget(limit_tokens=100, spent_tokens=101)
        raise AssertionError("spent above the cap must be rejected")
    except ValueError:
        pass


def test_session_budget_exceeded_propagates_out_of_the_loop(tmp_path):
    class ExhaustedClient:
        def chat(self, messages, tools=None):
            raise SessionBudgetExceeded("cap reached")

    try:
        run_agent("S1_cart_503_deploy", config=AgentConfig(), client=ExhaustedClient(), trace_dir=tmp_path)
        raise AssertionError("SessionBudgetExceeded should abort the session, not become a fallback")
    except SessionBudgetExceeded:
        pass
