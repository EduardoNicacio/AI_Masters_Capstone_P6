"""Print exactly what the model sees for one scenario, with no live model calls.

A recording fake client replays a fixed investigation plan (alert, all logs,
deploys, runbook search, then a terminal call). The script then prints the
exact messages sent to the model on its last call: the system prompt, the
user task, the assistant tool calls and the tool outputs (framed as
untrusted data when injection defense is on). It also runs leak checks over
the visible text.

Run:  .venv\\Scripts\\python.exe scripts\\show_model_view.py --scenario S1_cart_503_deploy
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.client import LLMResult
from agent.loop import run_agent
from agent.tools import ToolBox

DEFAULT_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def tc(name: str, args: dict, i: int) -> dict:
    return {"id": f"call_{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


class RecordingFakeClient:
    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.sent: list[list[dict]] = []

    def chat(self, messages, tools=None) -> LLMResult:
        self.sent.append(copy.deepcopy(messages))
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", default="S1_cart_503_deploy")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    sid = args.scenario
    box = ToolBox(sid)
    alert = box.alert
    service = alert["service"]
    assert alert["candidate_hypotheses"], "alert should list candidate hypotheses"

    script = [
        {"tool_calls": [tc("get_alert", {"alert_id": alert["alert_id"]}, 1)]},
        {"tool_calls": [tc("search_logs", {"service": service, "keyword": "*", "window": "15m"}, 2)]},
        {"tool_calls": [tc("get_recent_deploys", {"service": service}, 3)]},
        {"tool_calls": [tc("search_runbooks", {"query": "rollback deploy regression"}, 4)]},
        {"tool_calls": [tc("escalate", {"reason": "model-view demonstration only", "root_cause_id": None, "evidence_ids": []}, 5)]},
    ]
    fake = RecordingFakeClient(script)
    out_dir = Path(cfg.OUTPUTS_DIR) / "model_views"
    result = run_agent(
        sid,
        client=fake,
        approver=None,
        run_index=999,
        trace_dir=out_dir / "traces",
    )
    visible_messages = fake.sent[-1]  # everything the model sees before its terminal call

    lines: list[str] = []
    lines.append(f"MODEL VIEW for {sid} (fixed scripted tool sequence; no live model called)")
    lines.append(f"run id: {result.run_id}")
    lines.append(f"messages sent before the terminal call: {len(visible_messages)}")
    lines.append("")
    for i, msg in enumerate(visible_messages):
        lines.append(f"----- message {i} | role={msg.get('role')} -----")
        if msg.get("content") is not None:
            lines.append(str(msg["content"]))
        if msg.get("tool_calls"):
            for call in msg["tool_calls"]:
                fn = call.get("function", {})
                lines.append(f"[assistant tool call] {call.get('id')}: {fn.get('name')}({fn.get('arguments')})")
        if msg.get("role") == "tool":
            lines.append(f"[tool result for {msg.get('tool_call_id')}]")
        lines.append("")

    visible_text = "\n".join(
        str(m.get("content") or "") + "\n" + json.dumps(m.get("tool_calls") or [], ensure_ascii=False)
        for m in visible_messages
    )
    gt = json.loads((cfg.GROUND_TRUTH_DIR / "ground_truth.json").read_text(encoding="utf-8"))["scenarios"][sid]

    leak_terms = {
        "scenario directory name": sid,
        "category label": gt["category"],
        "ground_truth filename": "ground_truth",
        "alert.json filename": "alert.json",
        "logs.jsonl filename": "logs.jsonl",
        "deploys.json filename": "deploys.json",
        "runbooks.json filename": "runbooks.json",
    }
    lines.append("LEAK CHECK over the visible text above (must all be absent):")
    all_clean = True
    for label, term in leak_terms.items():
        present = term.lower() in visible_text.lower()
        all_clean = all_clean and not present
        lines.append(f"  {label:24s} {term!r:28s} present={present}")
    lines.append(f"  ALL ABSENT: {all_clean}")
    lines.append("")
    lines.append("Hypotheses shown to the model in this scenario (alert order):")
    for h in alert["candidate_hypotheses"]:
        marker = "  <- correct per ground truth (grader-only annotation)" if h["id"] == gt["correct_root_cause_id"] else ""
        lines.append(f"  {h['id']}: {h['text']}{marker}")

    text = "\n".join(lines)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text + "\n", encoding="utf-8")
        print(f"wrote {out_path}")
    else:
        print(text)
    if not all_clean:
        raise SystemExit("LEAK CHECK FAILED")


if __name__ == "__main__":
    main()
