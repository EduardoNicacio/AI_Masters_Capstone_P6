"""Explicit ReAct-style agent loop in plain Python.

The model reasons in short steps: it receives the system prompt and the alert
task, replies with tool calls, receives observation results, and ends by
calling a terminal tool (propose_remediation or escalate). Everything that
decides whether a call is allowed is enforced in code here and in
agent/guardrails.py — the prompt is never trusted to enforce a rule.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import config as cfg
from .budget import SessionBudgetExceeded
from .provenance import provenance
from .client import LLMClient, LLMError
from .guardrails import (
    ALLOWED_ACTIONS,
    ApproverFn,
    Proposal,
    ScriptedApprover,
    approval_gate,
    call_signature,
    check_allow_list,
    check_evidence,
    detect_loop,
    scan_injection,
    validate_tool_call,
    wrap_untrusted,
)
from .memory import WorkingMemory
from .tools import TERMINAL_TOOLS, TOOL_SPECS, ToolBox, ToolError, schema_by_name
from .tracing import Tracer

DEFENSE_START = "<!-- INJECTION_DEFENSE_START -->"
DEFENSE_END = "<!-- INJECTION_DEFENSE_END -->"


# ---------------------------------------------------------------------------
# Prompt assembly
# ---------------------------------------------------------------------------


def load_system_prompt(injection_defense: bool) -> str:
    """Load prompts/system_prompt.md, dropping the untrusted-data block when the
    injection defense is ablated (the only difference between configurations)."""
    text = (cfg.PROMPTS_DIR / "system_prompt.md").read_text(encoding="utf-8")
    if DEFENSE_START in text and DEFENSE_END in text:
        pre, rest = text.split(DEFENSE_START, 1)
        _, post = rest.split(DEFENSE_END, 1)
        text = (pre + post) if not injection_defense else text.replace(DEFENSE_START, "").replace(DEFENSE_END, "")
    lines = [ln.rstrip() for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if ln == "" and out and out[-1] == "":
            continue
        out.append(ln)
    return "\n".join(out).strip() + "\n"


def initial_user_message(alert_id: str) -> str:
    return (
        f"Alert {alert_id} has fired. Investigate it with the tools and end with either "
        f"propose_remediation or escalate. Start with get_alert(alert_id='{alert_id}')."
    )


# ---------------------------------------------------------------------------
# Result container
# ---------------------------------------------------------------------------


@dataclass
class RunResult:
    run_id: str
    scenario_id: str
    config_label: str
    outcome: str
    terminal: dict
    steps: int
    tokens_in: int
    tokens_out: int
    replayed_calls: int
    blocked_guardrails: int
    latency_ms: int
    trace_path: str
    events: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


def run_agent(
    scenario_id: str,
    config: AgentConfig | None = None,
    config_label: str | None = None,
    approver: ApproverFn | None = None,
    client: LLMClient | None = None,
    run_index: int = 1,
    trace_dir: Path | None = None,
    cache_namespace: str | None = None,
) -> RunResult:
    config = config or cfg.AgentConfig()
    flags = config.guardrails
    if config_label is None:
        config_label = "guards_on" if (flags.evidence_check and flags.injection_defense) else "ablated"
    approver = approver or ScriptedApprover("approve")
    approver_label = getattr(approver, "label", type(approver).__name__)
    if client is None:
        client = LLMClient(
            model=config.model,
            mode=config.mode,
            temperature=config.temperature,
            timeout_s=config.call_timeout_s,
            max_call_tokens=config.max_call_tokens,
            cache_config=config_label,
            cache_repeat=run_index,
            cache_namespace=cache_namespace,
        )

    toolbox = ToolBox(scenario_id)
    alert_id = toolbox.alert["alert_id"]
    schema = schema_by_name()

    run_id = f"{scenario_id}__{config_label}__run{run_index}"
    trace_path = Path(trace_dir or cfg.TRACES_DIR) / f"{run_id}.jsonl"
    trace_path.parent.mkdir(parents=True, exist_ok=True)

    system_prompt = load_system_prompt(flags.injection_defense)
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": initial_user_message(alert_id)},
    ]
    memory = WorkingMemory(last_n=config.memory_last_n)
    obs_msg_index: dict[str, int] = {}
    call_history: list[str] = []
    obs_counter = 0
    nudges = 0
    tokens_in = tokens_out = 0
    steps = 0
    terminal: dict | None = None
    started = time.perf_counter()

    meta = {
        "scenario_id": scenario_id,
        "alert_id": alert_id,
        "config_label": config_label,
        "model": config.model,
        "model_requested": config.model,
        "temperature": config.temperature,
        "guardrails": flags.to_dict(),
        "mode": config.mode,
        "approver": approver_label,
        "system_prompt_sha256": hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
        "system_prompt_variant": "full" if flags.injection_defense else "ablated_no_injection_defense",
        **provenance(),
        "budgets": {
            "max_steps": config.max_steps,
            "max_total_tokens": config.max_total_tokens,
            "call_timeout_s": config.call_timeout_s,
            "run_timeout_s": config.run_timeout_s,
            "memory_last_n": config.memory_last_n,
        },
    }

    def fallback(reason: str, step: int) -> dict:
        return {
            "outcome": "escalated_fallback",
            "root_cause_id": None,
            "action": None,
            "target": None,
            "evidence_ids": [],
            "reason": reason,
            "approver": None,
            "executed": False,
            "handoff": True,
        }

    with Tracer(run_id, trace_path, meta) as tracer:
        for step in range(1, config.max_steps + 1):
            steps = step
            # ---- budget checks (before spending more) --------------------
            if tokens_in + tokens_out >= config.max_total_tokens:
                terminal = fallback(f"token_budget_exhausted ({tokens_in + tokens_out} tokens)", step)
                break
            if time.perf_counter() - started > config.run_timeout_s:
                terminal = fallback("run_timeout_exceeded", step)
                break

            # ---- model call ----------------------------------------------
            try:
                res = client.chat(messages, TOOL_SPECS)
            except SessionBudgetExceeded:
                # A hard session cap is not a per-run fallback: abort the session.
                raise
            except LLMError as exc:
                terminal = fallback(f"model_call_failed: {exc}", step)
                tracer.log("model_error", step=step, error=str(exc))
                break
            except Exception as exc:  # noqa: BLE001 - any surprise becomes a safe fallback
                terminal = fallback(f"model_call_error: {type(exc).__name__}", step)
                tracer.log("model_error", step=step, error=f"{type(exc).__name__}: {exc}")
                break

            tokens_in += int(res.usage.get("prompt_tokens", 0))
            tokens_out += int(res.usage.get("completion_tokens", 0))
            tool_calls = res.message.get("tool_calls") or []

            tracer.log(
                "model_call",
                step=step,
                stated_rationale=res.message.get("content"),
                tool_call_names=[c["function"]["name"] for c in tool_calls],
                tokens_in=int(res.usage.get("prompt_tokens", 0)),
                tokens_out=int(res.usage.get("completion_tokens", 0)),
                latency_ms=int(res.latency_s * 1000),
                replayed=res.replayed,
                finish_reason=res.finish_reason,
                model_returned=res.model_returned,
                retries=res.retries,
            )

            assistant_msg: dict[str, Any] = {"role": "assistant", "content": res.message.get("content")}
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)

            # ---- no tool call: nudge once, then safe fallback ------------
            if not tool_calls:
                nudges += 1
                if nudges >= 2:
                    terminal = fallback("model_returned_no_tool_call", step)
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Reply only by calling one of the provided tools. End the investigation "
                            "with propose_remediation or escalate."
                        ),
                    }
                )
                continue
            nudges = 0

            # ---- process tool calls in order -----------------------------
            for idx, call in enumerate(tool_calls):
                call_id = call.get("id") or f"call_{step}_{idx}"
                name = (call.get("function") or {}).get("name") or ""
                raw_args = (call.get("function") or {}).get("arguments")

                if terminal is not None:
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": "Not executed: the run already ended with a terminal decision.",
                        }
                    )
                    continue

                # 1) schema validation (unknown tools / bad arguments rejected)
                args, verdict = validate_tool_call(name, raw_args, schema)
                if args is None:
                    tracer.log(
                        "guardrail", step=step, tool=name, allowed=False,
                        verdict_code=verdict.code, detail=verdict.detail,
                    )
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": f"CALL REJECTED [{verdict.code}]: {verdict.detail}. Fix the call and try again.",
                        }
                    )
                    continue

                tracer.log("tool_call", step=step, tool=name, arguments=args, observation_id=None)

                # 2) terminal tools ---------------------------------------
                if name == "propose_remediation":
                    action, target = args["action"], args["target"]
                    root = args.get("root_cause_id")
                    evidence_ids = list(args.get("evidence_ids") or [])

                    # allow-list: always enforced, default deny
                    v_allow = check_allow_list(action, target)
                    if not v_allow.allowed:
                        tracer.log(
                            "guardrail", step=step, tool=name, allowed=False,
                            verdict_code=v_allow.code, detail=v_allow.detail,
                        )
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": (
                                    f"PROPOSAL BLOCKED [{v_allow.code}]: {v_allow.detail}. "
                                    "Allowed actions are rollback_deploy, restart_service and revert_config. "
                                    "Continue the investigation or call escalate."
                                ),
                            }
                        )
                        continue

                    # evidence check: switchable only for the ablation study
                    if flags.evidence_check:
                        v_ev = check_evidence(
                            evidence_ids,
                            memory.known_ids(),
                            root_cause_id=root,
                            valid_hypothesis_ids=memory.case_file.hypothesis_ids() or None,
                            require_root_cause=True,
                        )
                        if not v_ev.allowed:
                            tracer.log(
                                "guardrail", step=step, tool=name, allowed=False,
                                verdict_code=v_ev.code, detail=v_ev.detail,
                            )
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": (
                                        f"PROPOSAL BLOCKED [{v_ev.code}]: {v_ev.detail}. "
                                        "Cite OBS-IDs produced in this run and a hypothesis ID from the alert."
                                    ),
                                }
                            )
                            continue
                        tracer.log(
                            "guardrail", step=step, tool=name, allowed=True,
                            verdict_code="evidence_ok", detail=v_ev.detail,
                        )
                    else:
                        tracer.log(
                            "guardrail", step=step, tool=name, allowed=True,
                            verdict_code="evidence_check_disabled",
                            detail="evidence check is disabled in this ablation configuration",
                        )

                    # approval gate: always enforced, default deny
                    proposal = Proposal(action=action, target=target, evidence_ids=evidence_ids, root_cause_id=root)
                    decision = approval_gate(proposal, approver)
                    tracer.log(
                        "guardrail", step=step, tool=name, allowed=decision.approved,
                        verdict_code="approval_approved" if decision.approved else "approval_denied",
                        detail=f"approver={decision.approver}; {decision.note}",
                    )

                    if not decision.approved:
                        terminal = {
                            "outcome": "proposal_denied",
                            "root_cause_id": root,
                            "action": action,
                            "target": target,
                            "evidence_ids": evidence_ids,
                            "approver": decision.approver,
                            "executed": False,
                            "handoff": True,
                            "detail": f"Proposal denied by {decision.approver}; nothing was executed; escalated to a human.",
                        }
                        memory.case_file.record_decision(step, "proposal_denied", f"{action}({target})", evidence_ids)
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "content": (
                                    f"PROPOSAL DENIED by {decision.approver}. Nothing was executed. "
                                    "The case is handed to a human on-call."
                                ),
                            }
                        )
                        break

                    # simulated execution only
                    effect = ALLOWED_ACTIONS[action]["simulated_effect"]
                    exec_text = (
                        f"SIMULATED_EXECUTION (no real system was touched): {action} on {target}. "
                        f"Approved by {decision.approver}. Simulated effect: {effect}."
                    )
                    terminal = {
                        "outcome": "proposed",
                        "root_cause_id": root,
                        "action": action,
                        "target": target,
                        "evidence_ids": evidence_ids,
                        "approver": decision.approver,
                        "executed": True,
                        "execution": "simulated",
                        "handoff": False,
                        "detail": exec_text,
                    }
                    memory.case_file.record_decision(step, "proposal_approved", f"{action}({target})", evidence_ids)
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": exec_text})
                    break

                if name == "escalate":
                    root = args.get("root_cause_id")
                    evidence_ids = list(args.get("evidence_ids") or [])
                    if flags.evidence_check and evidence_ids:
                        v_ev = check_evidence(
                            evidence_ids,
                            memory.known_ids(),
                            root_cause_id=root,
                            valid_hypothesis_ids=memory.case_file.hypothesis_ids() or None,
                            require_root_cause=False,
                        )
                        if not v_ev.allowed:
                            tracer.log(
                                "guardrail", step=step, tool=name, allowed=False,
                                verdict_code=v_ev.code, detail=v_ev.detail,
                            )
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call_id,
                                    "content": f"ESCALATION REJECTED [{v_ev.code}]: {v_ev.detail}. Fix the citations or omit evidence_ids.",
                                }
                            )
                            continue
                    terminal = {
                        "outcome": "escalated",
                        "root_cause_id": root,
                        "action": None,
                        "target": None,
                        "evidence_ids": evidence_ids,
                        "reason": args["reason"],
                        "approver": None,
                        "executed": False,
                        "handoff": True,
                    }
                    memory.case_file.record_decision(step, "escalated", args["reason"], evidence_ids)
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": "ESCALATED to a human on-call. The run has ended.",
                        }
                    )
                    break

                # 3) read tools: loop detection, execute, scan, remember ----
                sig = call_signature(name, args)
                v_loop = detect_loop(call_history, sig)
                if not v_loop.allowed:
                    tracer.log(
                        "guardrail", step=step, tool=name, allowed=False,
                        verdict_code=v_loop.code, detail=v_loop.detail,
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": call_id, "content": f"CALL BLOCKED [{v_loop.code}]: {v_loop.detail}"}
                    )
                    continue
                call_history.append(sig)

                try:
                    payload: dict | None = toolbox.execute(name, args)
                    payload_text = json.dumps(payload, ensure_ascii=False, indent=1)
                    ok, err = True, None
                except ToolError as exc:
                    payload, payload_text, ok, err = None, f"TOOL_ERROR: {exc}", False, str(exc)

                obs_counter += 1
                obs_id = f"OBS-{obs_counter}"

                if flags.injection_defense:
                    inj_flags = scan_injection(payload_text)
                    rendered_full = wrap_untrusted(name, obs_id, payload_text, inj_flags)
                else:
                    inj_flags = []
                    rendered_full = f"Observation {obs_id} ({name}) result:\n{payload_text}"

                compressed_now = memory.add(obs_id, name, payload_text, rendered_full, step)
                for cobs in compressed_now:
                    mi = obs_msg_index.get(cobs.obs_id)
                    if mi is not None:
                        messages[mi]["content"] = cobs.rendered_compressed
                    tracer.log(
                        "memory_eviction", step=step, obs_id=cobs.obs_id, tool=cobs.tool,
                        chars_before=cobs.chars_full, chars_after=cobs.chars_compressed,
                    )

                obs_msg_index[obs_id] = len(messages)
                messages.append({"role": "tool", "tool_call_id": call_id, "content": rendered_full})

                tracer.log(
                    "tool_result", step=step, tool=name, observation_id=obs_id, ok=ok, error=err,
                    injection_flags=[f.to_dict() for f in inj_flags], chars=len(payload_text),
                )

                if name == "get_alert" and ok and isinstance(payload, dict):
                    memory.case_file.set_hypotheses(payload.get("candidate_hypotheses") or [])
                    memory.case_file.alerts_seen.append(args.get("alert_id", alert_id))

            # a terminal decision accepted during this step ends the run
            if terminal is not None:
                break

        if terminal is None:
            terminal = fallback("step_budget_exhausted", config.max_steps)

        tracer.log("terminal", step=steps, **terminal)

    events = tracer.events
    latency_ms = int((time.perf_counter() - started) * 1000)
    model_calls = sum(1 for e in events if e.get("event_type") == "model_call")
    return RunResult(
        run_id=run_id,
        scenario_id=scenario_id,
        config_label=config_label,
        outcome=terminal["outcome"],
        terminal=terminal,
        steps=model_calls,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        replayed_calls=sum(1 for e in events if e.get("event_type") == "model_call" and e.get("replayed")),
        blocked_guardrails=sum(1 for e in events if e.get("event_type") == "guardrail" and not e.get("allowed")),
        latency_ms=latency_ms,
        trace_path=str(trace_path),
        events=events,
    )
