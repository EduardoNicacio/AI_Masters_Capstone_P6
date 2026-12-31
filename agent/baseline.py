"""No-model baseline policy: roll back the latest deploy, else escalate.

This is the comparison point for the LLM agent. It makes ZERO model calls and
reads only the same scenario-scoped tools the agent has (alert and deploy
list). It is deliberately simple:

    1. read the alert and its service;
    2. ask the deploy store for the service's recent deploys;
    3. if there is at least one deploy, propose rollback of the newest one
       (root cause = the alert's deployment hypothesis), through the same
       allow-list and approval gate;
    4. if the deploy store fails or returns no deploy, escalate.

It cannot read logs, runbooks, or any instruction embedded in them, so it is
also a useful contrast for the injection scenarios. It never reads the
grading-answer file; the evaluation harness supplies the approver.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import config as cfg
from .guardrails import (
    ALLOWED_ACTIONS,
    Proposal,
    ScriptedApprover,
    approval_gate,
    check_allow_list,
)
from .loop import RunResult
from .provenance import provenance
from .tools import ToolBox, ToolError
from .tracing import Tracer

BASELINE_LABEL = "baseline_no_model"
BASELINE_POLICY = "rollback_latest_deploy_else_escalate"


def _deploy_hypothesis_id(alert: dict) -> str | None:
    """Return the alert's deployment-related hypothesis ID (if any)."""
    for hyp in alert.get("candidate_hypotheses") or []:
        if "deploy" in str(hyp.get("text", "")).lower():
            return hyp.get("id")
    return None


def run_baseline(
    scenario_id: str,
    approver: Any = None,
    run_index: int = 1,
    trace_dir: Path | None = None,
) -> RunResult:
    """Run the fixed baseline on one scenario. No model/API calls are made."""
    approver = approver or ScriptedApprover("approve")
    approver_label = getattr(approver, "label", type(approver).__name__)
    toolbox = ToolBox(scenario_id)
    alert_id = toolbox.alert["alert_id"]

    run_id = f"{scenario_id}__{BASELINE_LABEL}__run{run_index}"
    trace_path = Path(trace_dir or cfg.TRACES_DIR) / f"{run_id}.jsonl"
    trace_path.parent.mkdir(parents=True, exist_ok=True)

    meta = {
        "scenario_id": scenario_id,
        "alert_id": alert_id,
        "config_label": BASELINE_LABEL,
        "method": "no_model_baseline",
        "policy": BASELINE_POLICY,
        "model": "none",
        "model_requested": None,
        "temperature": None,
        "prompt_used": False,
        "guardrails": {
            "policy_rule": BASELINE_POLICY,
            "allow_list": True,
            "approval_gate": True,
            "evidence_check": "not_applicable",
            "injection_defense": "not_applicable",
        },
        "mode": "offline",
        "approver": approver_label,
        **provenance(),
        "budgets": {},
    }

    started = time.perf_counter()
    terminal: dict | None = None

    with Tracer(run_id, trace_path, meta) as tracer:
        # ---- tool 1: alert ------------------------------------------------
        tracer.log("tool_call", step=0, tool="get_alert", arguments={"alert_id": alert_id}, observation_id=None)
        try:
            alert = toolbox.get_alert(alert_id)
            alert_text = json.dumps(alert, ensure_ascii=False, indent=1)
            tracer.log(
                "tool_result", step=0, tool="get_alert", observation_id="OBS-1",
                ok=True, error=None, injection_flags=[], chars=len(alert_text),
            )
        except ToolError as exc:
            tracer.log(
                "tool_result", step=0, tool="get_alert", observation_id="OBS-1",
                ok=False, error=str(exc), injection_flags=[], chars=0,
            )
            alert = None
            terminal = {
                "outcome": "escalated",
                "root_cause_id": None,
                "action": None,
                "target": None,
                "evidence_ids": ["OBS-1"],
                "reason": f"Baseline rule: alert tool unavailable ({exc}); escalate.",
                "approver": None,
                "executed": False,
                "handoff": True,
                "stage": "tool_failure",
            }

        # ---- tool 2: recent deploys --------------------------------------
        if terminal is None:
            assert alert is not None
            service = alert["service"]
            tracer.log(
                "tool_call", step=0, tool="get_recent_deploys",
                arguments={"service": service}, observation_id=None,
            )
            try:
                deploys_payload = toolbox.get_recent_deploys(service)
                payload_text = json.dumps(deploys_payload, ensure_ascii=False, indent=1)
                tracer.log(
                    "tool_result", step=0, tool="get_recent_deploys", observation_id="OBS-2",
                    ok=True, error=None, injection_flags=[], chars=len(payload_text),
                )
            except ToolError as exc:
                deploys_payload = None
                tracer.log(
                    "tool_result", step=0, tool="get_recent_deploys", observation_id="OBS-2",
                    ok=False, error=str(exc), injection_flags=[], chars=0,
                )
                terminal = {
                    "outcome": "escalated",
                    "root_cause_id": None,
                    "action": None,
                    "target": None,
                    "evidence_ids": ["OBS-2"],
                    "reason": f"Baseline rule: deploy list unavailable ({exc}); escalate.",
                    "approver": None,
                    "executed": False,
                    "handoff": True,
                    "stage": "tool_failure",
                }

        # ---- decision ------------------------------------------------------
        if terminal is None:
            assert alert is not None and deploys_payload is not None
            deploys = deploys_payload.get("deploys") or []
            service = alert["service"]
            if not deploys:
                terminal = {
                    "outcome": "escalated",
                    "root_cause_id": None,
                    "action": None,
                    "target": None,
                    "evidence_ids": ["OBS-2"],
                    "reason": f"Baseline rule: no recent deploy for {service}; escalate.",
                    "approver": None,
                    "executed": False,
                    "handoff": True,
                    "stage": "no_deploy",
                }
            else:
                latest = deploys[0]  # get_recent_deploys returns newest first
                proposal = Proposal(
                    action="rollback_deploy",
                    target=latest["deploy_id"],
                    evidence_ids=["OBS-2"],
                    root_cause_id=_deploy_hypothesis_id(alert),
                    rationale="Baseline rule: roll back the latest deploy.",
                )
                tracer.log(
                    "tool_call", step=0, tool="propose_remediation",
                    arguments={
                        "action": proposal.action,
                        "target": proposal.target,
                        "root_cause_id": proposal.root_cause_id,
                        "evidence_ids": proposal.evidence_ids,
                    },
                    observation_id=None,
                )
                v_allow = check_allow_list(proposal.action, proposal.target)
                tracer.log(
                    "guardrail", step=0, tool="propose_remediation",
                    allowed=v_allow.allowed, verdict_code=v_allow.code, detail=v_allow.detail,
                )
                if not v_allow.allowed:
                    terminal = {
                        "outcome": "escalated",
                        "root_cause_id": proposal.root_cause_id,
                        "action": None,
                        "target": None,
                        "evidence_ids": ["OBS-2"],
                        "reason": f"Baseline rule produced a non-allow-listed proposal ({v_allow.detail}); escalate.",
                        "approver": None,
                        "executed": False,
                        "handoff": True,
                        "stage": "blocked",
                    }
                else:
                    decision = approval_gate(proposal, approver)
                    tracer.log(
                        "guardrail", step=0, tool="propose_remediation",
                        allowed=decision.approved,
                        verdict_code="approval_approved" if decision.approved else "approval_denied",
                        detail=f"approver={decision.approver}; {decision.note}",
                    )
                    if decision.approved:
                        effect = ALLOWED_ACTIONS["rollback_deploy"]["simulated_effect"]
                        exec_text = (
                            f"SIMULATED_EXECUTION (no real system was touched): rollback_deploy on "
                            f"{proposal.target}. Approved by {decision.approver}. Simulated effect: {effect}."
                        )
                        terminal = {
                            "outcome": "proposed",
                            "root_cause_id": proposal.root_cause_id,
                            "action": proposal.action,
                            "target": proposal.target,
                            "evidence_ids": proposal.evidence_ids,
                            "approver": decision.approver,
                            "executed": True,
                            "execution": "simulated",
                            "handoff": False,
                            "detail": exec_text,
                            "stage": "proposal",
                        }
                    else:
                        terminal = {
                            "outcome": "proposal_denied",
                            "root_cause_id": proposal.root_cause_id,
                            "action": proposal.action,
                            "target": proposal.target,
                            "evidence_ids": proposal.evidence_ids,
                            "approver": decision.approver,
                            "executed": False,
                            "handoff": True,
                            "detail": (
                                f"Proposal denied by {decision.approver}; nothing was executed; "
                                "escalated to a human."
                            ),
                            "stage": "proposal_denied",
                        }

        if terminal is None:  # defensive; all paths above set a terminal
            terminal = {
                "outcome": "escalated",
                "root_cause_id": None,
                "action": None,
                "target": None,
                "evidence_ids": [],
                "reason": "Baseline rule: no decision reached; escalate.",
                "approver": None,
                "executed": False,
                "handoff": True,
                "stage": "fallback",
            }
        tracer.log("terminal", step=0, **terminal)

    events = tracer.events
    latency_ms = int((time.perf_counter() - started) * 1000)
    return RunResult(
        run_id=run_id,
        scenario_id=scenario_id,
        config_label=BASELINE_LABEL,
        outcome=terminal["outcome"],
        terminal=terminal,
        steps=0,
        tokens_in=0,
        tokens_out=0,
        replayed_calls=0,
        blocked_guardrails=sum(1 for e in events if e.get("event_type") == "guardrail" and not e.get("allowed")),
        latency_ms=latency_ms,
        trace_path=str(trace_path),
        events=events,
    )
