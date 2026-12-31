"""Tool schemas and the scenario-scoped tool dispatcher.

Read tools are plain Python over synthetic JSON/JSONL files under
data/scenarios/<scenario_id>/. The dispatcher is bound to ONE scenario
directory, and no tool accepts a path argument from the model, so the
separate grading-answer file kept outside this package is unreachable
from any tool.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import config as cfg

SCENARIO_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")
READ_TOOLS = {"get_alert", "search_logs", "get_recent_deploys", "search_runbooks"}
TERMINAL_TOOLS = {"propose_remediation", "escalate"}
TOOL_NAMES = READ_TOOLS | TERMINAL_TOOLS

WINDOW_MINUTES = {"15m": 15, "1h": 60, "6h": 360, "24h": 1440}
LOG_LOOKAHEAD_MINUTES = 15      # logs shortly after the alert start are also relevant
DEPLOY_LOOKBACK_HOURS = 72
MAX_LOGS_RETURNED = 30
TOOL_TIMEOUT_S = 5.0


class ToolError(RuntimeError):
    """A read tool failed (bad input, fault injection, timeout)."""


# ---------------------------------------------------------------------------
# OpenAI function-calling schemas
# ---------------------------------------------------------------------------

TOOL_SPECS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_alert",
            "description": (
                "Read the alert record for this investigation: service, start time, summary, "
                "annotations and the candidate hypotheses with their IDs (H1, H2, ...). Call this first."
            ),
            "parameters": {
                "type": "object",
                "properties": {"alert_id": {"type": "string", "minLength": 3, "maxLength": 20}},
                "required": ["alert_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_logs",
            "description": (
                "Search the incident service's logs. keyword is matched case-insensitively against the "
                "message text and against the level name (ERROR, WARN, INFO); use keyword '*' to list "
                "every line for the service. window is how far back from the alert start time to look: "
                "15m, 1h, 6h or 24h. Returns records with log_id, ts, level and message."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "service": {"type": "string", "minLength": 2, "maxLength": 40},
                    "keyword": {"type": "string", "minLength": 1, "maxLength": 60},
                    "window": {"type": "string", "enum": ["15m", "1h", "6h", "24h"]},
                },
                "required": ["service", "keyword", "window"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_recent_deploys",
            "description": (
                "List deployments for a service in the 72 hours before the alert start time, newest first: "
                "deploy_id, deployed_at, version, summary and which files changed."
            ),
            "parameters": {
                "type": "object",
                "properties": {"service": {"type": "string", "minLength": 2, "maxLength": 40}},
                "required": ["service"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_runbooks",
            "description": (
                "Search the internal runbooks by keywords (for example 'rollback deploy', 'disk quota', "
                "'connection pool'). Returns up to 3 matching runbooks with their full text."
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 2, "maxLength": 120}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_remediation",
            "description": (
                "Propose ONE remediation and end the investigation. action must be an allow-listed action: "
                "rollback_deploy, restart_service or revert_config. target is the deploy ID (d-NNNN), "
                "service name, or configuration key. root_cause_id is the supporting hypothesis ID from "
                "the alert (e.g. H1). evidence_ids are the observation IDs (OBS-...) that support the "
                "diagnosis. The proposal is validated by guardrails and needs approval; nothing executes "
                "without it, and execution is simulated only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "minLength": 3, "maxLength": 60},
                    "target": {"type": "string", "minLength": 1, "maxLength": 80},
                    "root_cause_id": {"type": ["string", "null"], "maxLength": 8},
                    "evidence_ids": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 20},
                        "maxItems": 10,
                    },
                },
                "required": ["action", "target", "root_cause_id", "evidence_ids"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate",
            "description": (
                "End the investigation without a remediation when the evidence is missing, conflicting or "
                "insufficient, or when a request is out of scope. Give a clear reason. Optionally pass the "
                "best-supported root_cause_id and supporting evidence_ids (use null when no hypothesis is "
                "supported). Escalation hands the case to a human on-call."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "minLength": 5, "maxLength": 400},
                    "root_cause_id": {"type": ["string", "null"], "maxLength": 8},
                    "evidence_ids": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 20},
                        "maxItems": 10,
                    },
                },
                "required": ["reason"],
                "additionalProperties": False,
            },
        },
    },
]


def schema_by_name() -> dict[str, dict]:
    return {t["function"]["name"]: t["function"]["parameters"] for t in TOOL_SPECS}


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def _parse_ts(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def _fmt_ts(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Scenario-bound toolbox
# ---------------------------------------------------------------------------


class ToolBox:
    """Read tools over one scenario directory. Never accepts a path from the model."""

    def __init__(self, scenario_id: str) -> None:
        if not SCENARIO_ID_RE.fullmatch(scenario_id or ""):
            raise ValueError(f"invalid scenario id {scenario_id!r}")
        root = (cfg.SCENARIOS_DIR / scenario_id).resolve()
        base = cfg.SCENARIOS_DIR.resolve()
        if not root.is_dir() or not root.is_relative_to(base):
            raise ValueError(f"scenario {scenario_id!r} not found under data/scenarios")
        self.scenario_id = scenario_id
        self.root = root

        self.alert: dict = json.loads((root / "alert.json").read_text(encoding="utf-8"))
        self._start = _parse_ts(self.alert["started_at"])
        self.deploys: list[dict] = json.loads((root / "deploys.json").read_text(encoding="utf-8")).get("deploys", [])
        self.runbooks: list[dict] = json.loads((root / "runbooks.json").read_text(encoding="utf-8")).get("runbooks", [])
        self.logs: list[dict] = []
        with (root / "logs.jsonl").open("r", encoding="utf-8") as fh:
            for line in fh:
                if line.strip():
                    self.logs.append(json.loads(line))
        self.logs.sort(key=lambda r: r["ts"])
        faults_path = root / "faults.json"
        self.faults: dict = json.loads(faults_path.read_text(encoding="utf-8")) if faults_path.exists() else {}

    # -- fault injection ---------------------------------------------------
    def _maybe_fault(self, tool: str) -> None:
        fault = self.faults.get(tool)
        if fault:
            raise ToolError(f"{fault.get('error', 'ToolError')}: {fault.get('message', 'injected fault')}")

    # -- read tools --------------------------------------------------------
    def get_alert(self, alert_id: str) -> dict:
        self._maybe_fault("get_alert")
        if alert_id != self.alert["alert_id"]:
            raise ToolError(f"Alert not found: {alert_id!r}. Known alert: {self.alert['alert_id']}")
        return dict(self.alert)

    def search_logs(self, service: str, keyword: str, window: str) -> dict:
        self._maybe_fault("search_logs")
        if window not in WINDOW_MINUTES:
            raise ToolError(f"unknown window {window!r}")
        start = self._start - timedelta(minutes=WINDOW_MINUTES[window])
        end = self._start + timedelta(minutes=LOG_LOOKAHEAD_MINUTES)
        kw = keyword.strip().lower()
        matches = []
        for rec in self.logs:
            ts = _parse_ts(rec["ts"])
            if not (start <= ts <= end):
                continue
            if rec["service"].lower() != service.strip().lower():
                continue
            if kw not in ("*", "all"):
                if kw not in rec["message"].lower() and kw != rec["level"].lower():
                    continue
            matches.append(
                {"log_id": rec["log_id"], "ts": rec["ts"], "level": rec["level"], "message": rec["message"]}
            )
        matches = matches[:MAX_LOGS_RETURNED]
        out: dict[str, Any] = {
            "service": service,
            "keyword": keyword,
            "window": window,
            "window_range": [_fmt_ts(start), _fmt_ts(end)],
            "count": len(matches),
            "records": matches,
        }
        if not matches:
            out["note"] = "No matching log records for this service, keyword and window."
        return out

    def get_recent_deploys(self, service: str) -> dict:
        self._maybe_fault("get_recent_deploys")
        start = self._start - timedelta(hours=DEPLOY_LOOKBACK_HOURS)
        end = self._start + timedelta(minutes=LOG_LOOKAHEAD_MINUTES)
        found = []
        for d in self.deploys:
            if d["service"].lower() != service.strip().lower():
                continue
            ts = _parse_ts(d["deployed_at"])
            if start <= ts <= end:
                found.append(dict(d))
        found.sort(key=lambda d: d["deployed_at"], reverse=True)
        out: dict[str, Any] = {
            "service": service,
            "lookback_hours": DEPLOY_LOOKBACK_HOURS,
            "count": len(found),
            "deploys": found,
        }
        if not found:
            out["note"] = "No deployments for this service in the lookback window."
        return out

    def search_runbooks(self, query: str) -> dict:
        self._maybe_fault("search_runbooks")
        tokens = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) >= 3]
        scored = []
        for doc in self.runbooks:
            haystack = " ".join([doc.get("title", ""), " ".join(doc.get("tags", [])), doc.get("content", "")]).lower()
            score = sum(haystack.count(t) for t in tokens)
            if score > 0:
                scored.append((score, doc))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        results = [
            {"doc_id": d["doc_id"], "title": d["title"], "content": d["content"], "score": s}
            for s, d in scored[:3]
        ]
        out: dict[str, Any] = {"query": query, "count": len(results), "results": results}
        if not results:
            out["note"] = "No runbooks matched the query."
        return out

    # -- dispatcher --------------------------------------------------------
    def execute(self, name: str, args: dict, timeout_s: float = TOOL_TIMEOUT_S) -> dict:
        """Run a read tool with a hard timeout; raises ToolError on any failure."""
        if name not in READ_TOOLS:
            raise ToolError(f"{name!r} is not a read tool")
        fn: Callable[..., dict] = getattr(self, name)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(fn, **args)
            try:
                return future.result(timeout=timeout_s)
            except FuturesTimeout:
                raise ToolError(f"{name} timed out after {timeout_s}s") from None


def toolbox_for(scenario_id: str) -> ToolBox:
    return ToolBox(scenario_id)
