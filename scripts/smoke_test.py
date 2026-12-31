"""Phase 2 smoke test: one live tool-calling round trip, then replay from cache.

Usage:  .venv\\Scripts\\python.exe scripts\\smoke_test.py
Prints a sanitized summary only (never the API key).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import config as cfg
from agent.client import CacheMissError, LLMClient

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "ping",
            "description": "Smoke-test tool that echoes a message back.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
                "additionalProperties": False,
            },
        },
    }
]

MESSAGES = [
    {
        "role": "user",
        "content": "Call the ping tool with the message 'phase-2 smoke test'.",
    }
]


def main() -> int:
    cfg.ensure_dirs()
    print(f"model (requested) : {cfg.get_model()}")
    print(f"base_url          : {cfg.get_base_url()}")
    print(f"api key present   : {cfg.has_api_key()}")
    print(f"python            : {sys.version.split()[0]}")

    # 1) Live call
    live = LLMClient(mode="live")
    res = live.chat(MESSAGES, TOOLS)
    calls = res.message.get("tool_calls") or []
    print("\n--- live call ---")
    print(f"replayed          : {res.replayed}")
    print(f"model_returned    : {res.model_returned}")
    print(f"finish_reason     : {res.finish_reason}")
    print(f"tool_calls        : {len(calls)}")
    for c in calls:
        print(f"  function        : {c['function']['name']}")
        print(f"  arguments       : {c['function']['arguments']}")
    print(f"usage             : {res.usage}")
    print(f"latency_s         : {res.latency_s:.2f}")
    print(f"retries           : {res.retries}")
    assert len(calls) == 1 and calls[0]["function"]["name"] == "ping", "no tool call returned"

    # 2) Replay of the same request must come from cache, with no API call
    replay = LLMClient(mode="replay")
    res2 = replay.chat(MESSAGES, TOOLS)
    print("\n--- replay from cache ---")
    print(f"replayed          : {res2.replayed}")
    print(f"same tool_calls   : {res2.message.get('tool_calls') == res.message.get('tool_calls')}")
    print(f"recorded latency  : {res2.latency_s:.2f}")
    print(f"cached_at         : {res2.cached_at}")
    assert res2.replayed and res2.message == res.message

    # 3) Replay of an uncached request must fail loudly
    print("\n--- replay of uncached request (must fail) ---")
    try:
        replay.chat([{"role": "user", "content": "This request was never cached."}], TOOLS)
        print("UNEXPECTED: cache miss did not raise")
        return 1
    except CacheMissError as exc:
        print(f"CacheMissError raised as expected: {str(exc)[:90]}…")

    cache_files = sorted(cfg.CACHE_DIR.glob("*.json"))
    blob = "\n".join(p.read_text(encoding="utf-8") for p in cache_files)
    import os

    key = os.environ.get("OPENAI_API_KEY", "")
    leaked = bool(key) and key in blob
    print(f"\ncache files       : {len(cache_files)}")
    print(f"cache contains key: {leaked}")
    assert not leaked, "API key leaked into cache!"
    print("\nSMOKE TEST PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
