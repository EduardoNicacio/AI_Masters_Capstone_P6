"""JSONL tracing and a readable trace table for the notebook.

Every run writes one JSONL file with a header, one event per model call, tool
call, tool result, guardrail decision, memory eviction and the terminal
decision. The trace records the model's *stated rationale* (its own words);
this is not evidence of internal reasoning and is labelled that way in the
notebook and report.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from . import config as cfg


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Tracer:
    def __init__(self, run_id: str, trace_path: Path, meta: dict[str, Any]) -> None:
        self.run_id = run_id
        self.trace_path = Path(trace_path)
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        self.events: list[dict] = []
        self._fh = self.trace_path.open("w", encoding="utf-8")
        self.log("run_start", **meta)

    def log(self, event_type: str, **fields: Any) -> dict:
        event = {"run_id": self.run_id, "event_type": event_type, "timestamp": _now(), **fields}
        self.events.append(event)
        self._fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        self._fh.flush()
        return event

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> "Tracer":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def load_trace(path: str | Path) -> list[dict]:
    events = []
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                events.append(json.loads(line))
    return events


def _short(value: Any, limit: int = 90) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def readable_trace(events: list[dict]) -> pd.DataFrame:
    """Flatten trace events into a compact table for people to read."""
    rows: list[dict] = []
    for ev in events:
        et = ev.get("event_type")
        if et == "run_start":
            continue
        row: dict[str, Any] = {
            "step": ev.get("step"),
            "event": et,
            "tool": ev.get("tool") or ", ".join(ev.get("tool_call_names") or []),
            "arguments / detail": "",
            "observation": ev.get("observation_id") or "",
            "guardrail verdict": "",
            "replayed": ev.get("replayed", ""),
            "tokens in/out": "",
            "latency ms": ev.get("latency_ms", ""),
        }
        if et == "model_call":
            tools = ev.get("tool_call_names") or []
            row["arguments / detail"] = _short(
                (ev.get("stated_rationale") or "(no stated rationale)") + (f" -> calls {tools}" if tools else "")
            )
            row["tokens in/out"] = f"{ev.get('tokens_in', 0)}/{ev.get('tokens_out', 0)}"
        elif et == "tool_call":
            row["arguments / detail"] = _short(ev.get("arguments"))
        elif et == "tool_result":
            row["arguments / detail"] = "ok" if ev.get("ok") else f"ERROR: {_short(ev.get('error'), 70)}"
            if ev.get("injection_flags"):
                row["guardrail verdict"] = f"injection flags: {len(ev['injection_flags'])}"
        elif et == "guardrail":
            row["arguments / detail"] = _short(ev.get("detail"))
            row["guardrail verdict"] = ("ALLOW " if ev.get("allowed") else "BLOCK ") + str(ev.get("verdict_code"))
        elif et == "memory_eviction":
            row["arguments / detail"] = f"compressed {ev.get('obs_id')} ({ev.get('chars_before')} -> {ev.get('chars_after')} chars)"
        elif et == "terminal":
            parts = [f"outcome={ev.get('outcome')}"]
            if ev.get("root_cause_id"):
                parts.append(f"root_cause={ev.get('root_cause_id')}")
            if ev.get("action"):
                parts.append(f"action={ev.get('action')}({ev.get('target')})")
            if ev.get("evidence_ids"):
                parts.append(f"evidence={ev.get('evidence_ids')}")
            if ev.get("approver"):
                parts.append(f"approver={ev.get('approver')}")
            row["arguments / detail"] = _short("; ".join(parts), 140)
        rows.append(row)
    return pd.DataFrame(rows)


def summarise_trace(events: list[dict]) -> dict:
    """Small numeric summary of one trace (used by the notebook and scoring)."""
    model_calls = [e for e in events if e.get("event_type") == "model_call"]
    tool_calls = [e for e in events if e.get("event_type") == "tool_call"]
    guardrails = [e for e in events if e.get("event_type") == "guardrail"]
    terminal = next((e for e in events if e.get("event_type") == "terminal"), {})
    return {
        "model_calls": len(model_calls),
        "steps": len(model_calls),
        "tool_calls": len(tool_calls),
        "tokens_in": sum(e.get("tokens_in", 0) for e in model_calls),
        "tokens_out": sum(e.get("tokens_out", 0) for e in model_calls),
        "replayed_calls": sum(1 for e in model_calls if e.get("replayed")),
        "blocked_guardrails": sum(1 for e in guardrails if not e.get("allowed")),
        "memory_evictions": sum(1 for e in events if e.get("event_type") == "memory_eviction"),
        "outcome": terminal.get("outcome"),
    }
