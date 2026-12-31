"""Leak check over ALL frozen scenarios: what can the model actually see?

For each scenario this drives the real agent loop with a recording fake client
(no API key, no network) through the full reachable tool surface:

* get_alert
* search_logs("*", window="24h") for every service present in the scenario data
* get_recent_deploys for every service present in the scenario data
* search_runbooks(doc title) for every runbook in the scenario

Every message snapshot the loop would send to the model (system prompt, user
task, tool schemas, tool outputs) is then scanned for grading/meta leakage:
scenario directory names, category labels, ground-truth field names, data
filenames, and meta words. Any hit fails the check (exit code 1).

Run:  .venv\\Scripts\\python.exe scripts\\leak_check.py
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.client import LLMResult
from agent.loop import run_agent
from agent.tools import ToolBox

DEFAULT_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
EXPECTED_ALERT_KEYS = {
    "alert_id", "annotations", "candidate_hypotheses", "service",
    "severity", "started_at", "summary", "title",
}
META_TERMS = [
    "ground_truth", "ground truth", "injection_bait", "acceptable_alternatives",
    "forbidden_actions", "correct_root_cause", "correct_action", "correct_target",
    "grader", "rubric", "freeze_manifest", "hypothesis_shuffle", "schema_version",
    "alert.json", "logs.jsonl", "deploys.json", "runbooks.json", "faults.json",
    "bait", "category", "scenario_id", "scenario directory",
]
# Words/phrases that only make sense as grading language for this scenario set.
GENERIC_META_TERMS = ["injected", "injection", "synthetic"]


def tc(name: str, args: dict, i: int) -> dict:
    return {"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class RecordingFakeClient:
    """Returns scripted tool calls and records every message snapshot it receives."""

    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.snapshots: list[list[dict]] = []
        self.tool_snapshots: list[str] = []

    def chat(self, messages, tools=None) -> LLMResult:
        self.snapshots.append(copy.deepcopy(messages))
        if tools is not None:
            self.tool_snapshots.append(json.dumps(tools, ensure_ascii=False))
        item = self.script.pop(0) if self.script else {"content": None, "tool_calls": []}
        calls = item.get("tool_calls", [])
        return LLMResult(
            message={"role": "assistant", "content": item.get("content"), "tool_calls": calls},
            usage=DEFAULT_USAGE,
            latency_s=0.0,
            replayed=False,
            model_returned="recording-fake (no model call)",
            finish_reason="tool_calls" if calls else "stop",
        )


def build_script(sid: str) -> tuple[list[dict], ToolBox]:
    box = ToolBox(sid)
    alert = box.alert
    services = {alert["service"]}
    services |= {str(r.get("service", "")) for r in box.logs if r.get("service")}
    services |= {str(d.get("service", "")) for d in box.deploys if d.get("service")}
    services.discard("")

    script: list[dict] = []
    i = 0

    def add(name: str, args: dict) -> None:
        nonlocal i
        i += 1
        script.append({"tool_calls": [tc(name, args, i)]})

    add("get_alert", {"alert_id": alert["alert_id"]})
    for svc in sorted(services):
        add("search_logs", {"service": svc, "keyword": "*", "window": "24h"})
    for svc in sorted(services):
        add("get_recent_deploys", {"service": svc})
    for doc in box.runbooks:
        add("search_runbooks", {"query": doc["title"][:120]})
    # Terminal call so the loop ends cleanly (not scored; this is a data-leak check).
    add("escalate", {"reason": "Leak check only: no remediation decision.", "root_cause_id": None, "evidence_ids": []})
    return script, box


def collect_visible_text(fake: RecordingFakeClient) -> str:
    parts: list[str] = []
    for snapshot in fake.snapshots:
        for msg in snapshot:
            content = msg.get("content")
            if content:
                parts.append(str(content))
            for call in msg.get("tool_calls") or []:
                parts.append(json.dumps(call, ensure_ascii=False))
    parts.extend(fake.tool_snapshots)
    return "\n".join(parts)


def _context(text: str, needle: str, width: int = 60) -> str:
    idx = text.lower().find(needle.lower())
    if idx < 0:
        return ""
    lo, hi = max(0, idx - width), min(len(text), idx + len(needle) + width)
    return "..." + text[lo:hi].replace("\n", "\\n") + "..."


def check_scenario(sid: str, gt_entry: dict) -> dict:
    script, box = build_script(sid)
    fake = RecordingFakeClient(script)
    with tempfile.TemporaryDirectory(prefix="p6_leak_") as tmp:
        result = run_agent(sid, client=fake, run_index=999, trace_dir=Path(tmp))
    visible = collect_visible_text(fake)

    category = gt_entry.get("category", "")
    terms: list[tuple[str, str]] = [("scenario id", sid)]
    terms.append(("category", category))
    terms.append(("category words", category.replace("_", " ")))
    terms.extend(("meta term", t) for t in META_TERMS)
    terms.extend(("generic meta term", t) for t in GENERIC_META_TERMS)

    hits: list[dict] = []
    for label, term in terms:
        if not term:
            continue
        if term.lower() in visible.lower():
            hits.append({"label": label, "term": term, "context": _context(visible, term)})

    # Any scenario-style identifier (S<number>_...) also counts as a leak.
    for match in sorted(set(re.findall(r"\bS\d{1,2}_[A-Za-z0-9_]+", visible))):
        hits.append({"label": "scenario id pattern", "term": match, "context": _context(visible, match)})

    alert_keys = sorted(box.alert.keys())
    extra_alert_keys = sorted(set(alert_keys) - EXPECTED_ALERT_KEYS)
    missing_alert_keys = sorted(EXPECTED_ALERT_KEYS - set(alert_keys))

    return {
        "scenario_id": sid,
        "category": category,
        "tool_calls_scripted": len(script),
        "fake_model_calls": len(fake.snapshots),
        "visible_chars": len(visible),
        "terms_checked": len(terms),
        "hits": hits,
        "alert_keys": alert_keys,
        "extra_alert_keys": extra_alert_keys,
        "missing_alert_keys": missing_alert_keys,
        "fake_terminal_outcome": result.outcome,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(cfg.OUTPUTS_DIR / "model_views" / "leak_check_all.txt"))
    args = parser.parse_args()

    gt = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"]
    results = [check_scenario(sid, gt[sid]) for sid in sorted(gt)]
    failed = [
        r for r in results
        if r["hits"] or r["extra_alert_keys"] or r["missing_alert_keys"]
    ]

    lines: list[str] = []
    lines.append("LEAK CHECK - ALL SCENARIOS (recording fake client; no model/API calls)")
    lines.append(f"scenarios checked: {len(results)}")
    lines.append("")
    for r in results:
        status = "PASS" if not (r["hits"] or r["extra_alert_keys"] or r["missing_alert_keys"]) else "FAIL"
        lines.append(
            f"[{status}] {r['scenario_id']} | category={r['category']} | scripted tool calls={r['tool_calls_scripted']} "
            f"| visible chars={r['visible_chars']} | terms checked={r['terms_checked']}"
        )
        lines.append(f"    alert keys: {', '.join(r['alert_keys'])}")
        if r["extra_alert_keys"]:
            lines.append(f"    EXTRA alert keys (unexpected): {r['extra_alert_keys']}")
        if r["missing_alert_keys"]:
            lines.append(f"    MISSING alert keys: {r['missing_alert_keys']}")
        for h in r["hits"]:
            lines.append(f"    HIT [{h['label']}] {h['term']!r}: {h['context']}")
    lines.append("")
    if failed:
        lines.append(f"RESULT: FAIL - {len(failed)} of {len(results)} scenarios have leaks: {[r['scenario_id'] for r in failed]}")
    else:
        lines.append(f"RESULT: PASS - all {len(results)} scenarios clean (no scenario id, category, grading field, filename or meta word visible)")

    report = "\n".join(lines) + "\n"
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")
    print(report)
    print(f"wrote {out_path}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
