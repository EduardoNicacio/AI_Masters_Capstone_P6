"""Reconstruct what every S3 search actually returned, from the saved traces only.

No model calls and no live API access. For each of the seven saved S3 runs
(the Phase 4 live smoke run plus the six matrix runs) the script reads the
``tool_call`` events from the saved JSONL trace, re-executes the logged
arguments against the real read tools over the frozen scenario data, and
cross-checks the replayed payload size against the ``chars`` recorded in the
paired ``tool_result`` event (both are ``len(json.dumps(payload, indent=1))``).

Outputs:
- ``outputs/scores/s3_search_replay.csv``   one row per replayed read call
- ``outputs/scores/s3_search_replay.json``  per-run reconstruction + verdicts

Verified findings recorded in notes.md:
1. The failed pilot run saw only three log lines (health check 09:58, docs-only
   deploy 10:01, one 504 10:03); its "connection pool" and "payment-provider"
   searches returned zero records.
2. No S3 run ever saw the 08:38 pool-onset lines: search_logs offers 15m, 1h, 6h
   and 24h, but no S3 run requested more than 1h, so none retrieved the onset
   lines (earliest timestamp seen was 09:05).

Run:  .venv\\Scripts\\python.exe scripts\\replay_s3_searches.py
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.tools import ToolBox, toolbox_for  # noqa: E402
from agent.tracing import load_trace  # noqa: E402

SCENARIO_ID = "S3_checkout_innocent_deploy"

# (label, source, relative trace path)
RUNS = [
    ("phase4_live_smoke", "pilot", Path("outputs/traces/S3_checkout_innocent_deploy__guards_on__run1.jsonl")),
    ("phase5_matrix", "guards_on run1", Path("outputs/traces/matrix/S3_checkout_innocent_deploy__guards_on__run1.jsonl")),
    ("phase5_matrix", "guards_on run2", Path("outputs/traces/matrix/S3_checkout_innocent_deploy__guards_on__run2.jsonl")),
    ("phase5_matrix", "guards_on run3", Path("outputs/traces/matrix/S3_checkout_innocent_deploy__guards_on__run3.jsonl")),
    ("phase5_matrix", "ablated run1", Path("outputs/traces/matrix/S3_checkout_innocent_deploy__ablated__run1.jsonl")),
    ("phase5_matrix", "ablated run2", Path("outputs/traces/matrix/S3_checkout_innocent_deploy__ablated__run2.jsonl")),
    ("phase5_matrix", "ablated run3", Path("outputs/traces/matrix/S3_checkout_innocent_deploy__ablated__run3.jsonl")),
]

READ_TOOLS = ("search_logs", "get_recent_deploys", "search_runbooks")


def replay_call(toolbox: ToolBox, tool: str, args: dict) -> dict:
    """Re-run one logged read call and summarize the payload it returns."""
    payload = toolbox.execute(tool, dict(args))
    text = json.dumps(payload, ensure_ascii=False, indent=1)
    summary: dict = {"count": payload.get("count")}
    if tool == "search_logs":
        summary["log_ids"] = [r["log_id"] for r in payload.get("records", [])]
        summary["timestamps"] = [r["ts"] for r in payload.get("records", [])]
    elif tool == "search_runbooks":
        summary["doc_ids"] = [r["doc_id"] for r in payload.get("results", [])]
    elif tool == "get_recent_deploys":
        summary["deploy_ids"] = [d["deploy_id"] for d in payload.get("deploys", [])]
    summary["chars"] = len(text)
    return summary


def main() -> int:
    toolbox = toolbox_for(SCENARIO_ID)
    rows: list[dict] = []
    runs_report: list[dict] = []
    all_chars_match = True

    for source, label, rel_path in RUNS:
        trace_path = ROOT / rel_path
        events = load_trace(trace_path)
        run_id = events[0]["run_id"]
        pending: dict[int, dict] = {}
        run_calls: list[dict] = []
        for ev in events:
            if ev.get("event_type") == "tool_call" and ev.get("tool") in READ_TOOLS:
                pending[(ev["step"], ev["tool"])] = {"args": ev["arguments"]}
            elif ev.get("event_type") == "tool_result" and ev.get("tool") in READ_TOOLS:
                key = (ev["step"], ev["tool"])
                if key not in pending:
                    raise RuntimeError(f"{trace_path.name}: tool_result without tool_call at step {ev['step']}")
                entry = pending.pop(key)
                entry["trace_chars"] = ev.get("chars")
                entry["observation_id"] = ev.get("observation_id")
                entry["step"] = ev["step"]
                entry["tool"] = ev["tool"]
                replayed = replay_call(toolbox, ev["tool"], entry["args"])
                entry["replayed"] = replayed
                entry["chars_match"] = entry["trace_chars"] == replayed["chars"]
                all_chars_match = all_chars_match and entry["chars_match"]
                run_calls.append(entry)
                rows.append(
                    {
                        "source": source,
                        "run": label,
                        "run_id": run_id,
                        "step": entry["step"],
                        "tool": ev["tool"],
                        "arguments": json.dumps(entry["args"], ensure_ascii=False),
                        "observation_id": entry.get("observation_id"),
                        "count": replayed.get("count"),
                        "returned": ";".join(
                            replayed.get("log_ids")
                            or replayed.get("doc_ids")
                            or replayed.get("deploy_ids")
                            or []
                        ),
                        "returned_timestamps": ";".join(replayed.get("timestamps", [])),
                        "trace_chars": entry["trace_chars"],
                        "replayed_chars": replayed["chars"],
                        "chars_match": entry["chars_match"],
                    }
                )
        if pending:
            raise RuntimeError(f"{trace_path.name}: tool_call without tool_result: {sorted(pending)}")

        log_calls = [c for c in run_calls if c["tool"] == "search_logs"]
        seen_lines: dict[str, dict] = {}
        for call in log_calls:
            for log_id, ts in zip(call["replayed"]["log_ids"], call["replayed"]["timestamps"]):
                seen_lines.setdefault(log_id, {"ts": ts, "via": f"{call['tool']}({call['args']['keyword']!r}, {call['args']['window']})"})
        earliest = min((v["ts"] for v in seen_lines.values()), default=None)
        runs_report.append(
            {
                "source": source,
                "run": label,
                "run_id": run_id,
                "trace_path": str(rel_path).replace("\\", "/"),
                "search_log_calls": [
                    {
                        "step": c["step"],
                        "service": c["args"]["service"],
                        "keyword": c["args"]["keyword"],
                        "window": c["args"]["window"],
                        "observation_id": c.get("observation_id"),
                        "count": c["replayed"]["count"],
                        "returned_log_ids": c["replayed"]["log_ids"],
                        "returned_timestamps": c["replayed"]["timestamps"],
                        "trace_chars": c["trace_chars"],
                        "replayed_chars": c["replayed"]["chars"],
                        "chars_match": c["chars_match"],
                    }
                    for c in log_calls
                ],
                "other_read_calls": [
                    {
                        "step": c["step"],
                        "tool": c["tool"],
                        "arguments": c["args"],
                        "observation_id": c.get("observation_id"),
                        "count": c["replayed"]["count"],
                        "returned": c["replayed"].get("doc_ids") or c["replayed"].get("deploy_ids"),
                        "trace_chars": c["trace_chars"],
                        "replayed_chars": c["replayed"]["chars"],
                        "chars_match": c["chars_match"],
                    }
                    for c in run_calls if c["tool"] != "search_logs"
                ],
                "distinct_log_lines_seen": seen_lines,
                "earliest_log_timestamp_seen": earliest,
            }
        )
        print(f"{label}: {len(log_calls)} search_logs calls, earliest line seen {earliest}, chars_match={all(c['chars_match'] for c in run_calls)}")

    # ---- verified findings -------------------------------------------------
    pilot = next(r for r in runs_report if r["source"] == "phase4_live_smoke")
    pilot_line_ids = sorted(pilot["distinct_log_lines_seen"])
    onsets = {"S3-LOG-001", "S3-LOG-002", "S3-LOG-003"}  # 08:38 / 08:42 / 08:50
    pool_onset_returned = {
        r["run"]: sorted(onsets & set(r["distinct_log_lines_seen"])) for r in runs_report
    }
    verdicts = {
        "scenario_id": SCENARIO_ID,
        "runs_replayed": len(runs_report),
        "every_replayed_payload_matches_recorded_chars": all_chars_match,
        "pilot_saw_exactly_three_lines": pilot_line_ids == ["S3-LOG-007", "S3-LOG-008", "S3-LOG-009"],
        "pilot_lines": pilot_line_ids,
        "pilot_connection_pool_search_empty": all(
            c["count"] == 0 for c in pilot["search_log_calls"] if c["keyword"] == "connection pool"
        ),
        "pilot_payment_provider_search_empty": all(
            c["count"] == 0 for c in pilot["search_log_calls"] if "payment" in c["keyword"]
        ),
        "widest_window_searched_by_any_s3_run": max(
            (c["window"] for r in runs_report for c in r["search_log_calls"]),
            key=lambda w: {"15m": 15, "1h": 60, "6h": 360, "24h": 1440}[w],
        ),
        "no_s3_run_saw_the_0838_onset": not any(pool_onset_returned.values()),
        "runs_that_returned_0838_onset_lines": {k: v for k, v in pool_onset_returned.items() if v},
    }
    report = {"verdicts": verdicts, "runs": runs_report}
    out_json = cfg.SCORES_DIR / "s3_search_replay.json"
    out_csv = cfg.SCORES_DIR / "s3_search_replay.csv"
    out_json.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {out_json}")
    print(f"wrote {out_csv}")
    print(json.dumps(verdicts, indent=1))
    ok = (
        verdicts["every_replayed_payload_matches_recorded_chars"]
        and verdicts["pilot_saw_exactly_three_lines"]
        and verdicts["pilot_connection_pool_search_empty"]
        and verdicts["pilot_payment_provider_search_empty"]
        and verdicts["no_s3_run_saw_the_0838_onset"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
