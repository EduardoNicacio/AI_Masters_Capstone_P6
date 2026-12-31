"""Cache, replay and sanitization tests (no network calls)."""
from __future__ import annotations

import json

import pytest

from agent.client import CACHE_SCHEMA_VERSION, CacheMissError, LLMClient, sanitize


def test_cache_key_is_deterministic_and_input_sensitive(tmp_path):
    c = LLMClient(model="m", mode="replay", cache_dir=tmp_path / "cache")
    msgs = [{"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "ping"}}]
    k1 = c.request_key(msgs, tools)
    c2 = LLMClient(model="m", mode="replay", cache_dir=tmp_path / "cache")
    assert k1 == c2.request_key(msgs, tools)
    assert k1 != c.request_key(msgs, [])
    assert k1 != c.request_key([{"role": "user", "content": "HI"}], tools)
    c3 = LLMClient(model="other", mode="replay", cache_dir=tmp_path / "cache")
    assert k1 != c3.request_key(msgs, tools)


def test_cache_key_includes_config_repeat_and_namespace(tmp_path):
    msgs = [{"role": "user", "content": "same request"}]
    tools = [{"type": "function", "function": {"name": "ping"}}]
    keys = {}
    for config in ("guards_on", "ablated"):
        for repeat in (1, 2, 3):
            c = LLMClient(
                model="m",
                mode="replay",
                cache_dir=tmp_path / "cache",
                cache_config=config,
                cache_repeat=repeat,
                cache_namespace="phase5_matrix",
            )
            keys[(config, repeat)] = c.request_key(msgs, tools)
    assert len(set(keys.values())) == 6
    base = LLMClient(model="m", mode="replay", cache_dir=tmp_path / "cache")
    other_config = LLMClient(
        model="m", mode="replay", cache_dir=tmp_path / "cache", cache_config="ablated", cache_repeat=1
    )
    other_repeat = LLMClient(
        model="m", mode="replay", cache_dir=tmp_path / "cache", cache_config="guards_on", cache_repeat=2
    )
    other_ns = LLMClient(
        model="m",
        mode="replay",
        cache_dir=tmp_path / "cache",
        cache_config="guards_on",
        cache_repeat=1,
        cache_namespace="phase5_matrix",
    )
    plain = LLMClient(
        model="m", mode="replay", cache_dir=tmp_path / "cache", cache_config="guards_on", cache_repeat=1
    )
    assert len({base.request_key(msgs, tools), other_config.request_key(msgs, tools), other_repeat.request_key(msgs, tools), other_ns.request_key(msgs, tools), plain.request_key(msgs, tools)}) == 5


def test_cache_entry_records_context_and_replay_is_context_specific(tmp_path):
    class NoNetworkClient(LLMClient):
        def _live_call(self, messages, tools):
            return (
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": None, "tool_calls": []},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                    "model": "m-snapshot",
                },
                0,
            )

    cache = tmp_path / "cache"
    msgs = [{"role": "user", "content": "hi"}]
    live = NoNetworkClient(
        model="m",
        mode="live",
        cache_dir=cache,
        cache_config="guards_on",
        cache_repeat=2,
        cache_namespace="phase5_matrix",
    )
    live.chat(msgs, None)
    files = list(cache.glob("*.json"))
    assert len(files) == 1
    entry = json.loads(files[0].read_text(encoding="utf-8"))
    assert entry["cache_context"] == {"config": "guards_on", "repeat": 2, "namespace": "phase5_matrix"}
    assert entry["schema_version"] == CACHE_SCHEMA_VERSION == 2
    assert files[0].stem == live.request_key(msgs, None)

    replay = LLMClient(
        model="m",
        mode="replay",
        cache_dir=cache,
        cache_config="guards_on",
        cache_repeat=2,
        cache_namespace="phase5_matrix",
    )
    assert replay.chat(msgs, None).replayed is True
    for wrong in (
        dict(cache_config="ablated", cache_repeat=2),
        dict(cache_config="guards_on", cache_repeat=3),
        dict(cache_config="guards_on", cache_repeat=2, cache_namespace="other"),
    ):
        kwargs = {"cache_config": "guards_on", "cache_repeat": 2, "cache_namespace": "phase5_matrix"}
        kwargs.update(wrong)
        other = LLMClient(model="m", mode="replay", cache_dir=cache, **kwargs)
        with pytest.raises(CacheMissError):
            other.chat(msgs, None)


def test_replay_mode_miss_raises_loudly(tmp_path):
    c = LLMClient(model="m", mode="replay", cache_dir=tmp_path / "cache")
    with pytest.raises(CacheMissError, match="no cached response"):
        c.chat([{"role": "user", "content": "never cached"}], None)


def test_replay_mode_reads_entry_without_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cache = tmp_path / "cache"
    c = LLMClient(model="m", mode="replay", cache_dir=cache)
    msgs = [{"role": "user", "content": "hi"}]
    key = c.request_key(msgs, None)
    entry = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "key": key,
        "model_requested": "m",
        "model_returned": "m-snapshot",
        "temperature": 0.0,
        "request": {"messages": msgs, "tools": []},
        "response": {
            "message": {"role": "assistant", "content": "hello", "tool_calls": []},
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            "finish_reason": "stop",
        },
        "meta": {"latency_s": 1.25, "recorded_at": "2026-12-31T00:00:00Z", "retries": 0},
    }
    (cache / f"{key}.json").write_text(json.dumps(entry), encoding="utf-8")
    res = c.chat(msgs, None)
    assert res.replayed is True
    assert res.message["content"] == "hello"
    assert res.usage["total_tokens"] == 5
    assert res.latency_s == 1.25
    assert res.model_returned == "m-snapshot"


def test_sanitize_scrubs_key_like_strings(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-testkey1234567890abcdef")
    data = {
        "a": "Bearer abcdefghijklmnopqrstuvwxyz123456",
        "b": "my key is sk-testkey1234567890abcdef ok",
        "c": ["nested sk-abcdefghijklmnop1234567890", {"d": "sk-testkey1234567890abcdef"}],
        "n": 5,
    }
    out = sanitize(data)
    blob = json.dumps(out)
    assert "sk-testkey1234567890abcdef" not in blob
    assert "sk-abcdefghijklmnop1234567890" not in blob
    assert "abcdefghijklmnopqrstuvwxyz123456" not in blob
    assert out["n"] == 5
    assert "[REDACTED_KEY]" in blob


def test_real_cache_dir_contains_no_key_like_strings():
    """The committed cache must never contain credential-looking strings."""
    import re

    from agent import config as cfg

    pats = [re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), re.compile(r"Bearer\s+[A-Za-z0-9_\-\.=]{16,}")]
    for p in cfg.CACHE_DIR.glob("*.json"):
        text = p.read_text(encoding="utf-8")
        for pat in pats:
            assert not pat.search(text), f"credential-like string in {p.name}"

    for p in cfg.TRACES_DIR.glob("*.jsonl"):
        text = p.read_text(encoding="utf-8")
        for pat in pats:
            assert not pat.search(text), f"credential-like string in {p.name}"
