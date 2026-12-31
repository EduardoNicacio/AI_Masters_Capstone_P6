"""LLM client wrapper with a sanitized response cache and replay support.

Modes:
  live   - always call the API, record the sanitized request/response in the cache
  replay - never call the API; every request must hit the cache or CacheMissError is raised
  auto   - cache hit -> replay (labelled replayed=True); miss -> live call

The cache never contains credentials: payloads are scrubbed before writing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import config as cfg

CACHE_SCHEMA_VERSION = 2

_KEY_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9_\-\.=]{16,}"),
    re.compile(r"voc-?[A-Za-z0-9_\-]{24,}"),
]


class LLMError(RuntimeError):
    """Raised when a live model call fails after the allowed retry."""


class CacheMissError(RuntimeError):
    """Raised in replay mode when a request has no cached response."""


@dataclass
class LLMResult:
    message: dict                    # normalised assistant message
    usage: dict                      # prompt_tokens, completion_tokens, total_tokens
    latency_s: float                 # measured for live calls, recorded for replays
    replayed: bool = False
    model_returned: str | None = None
    finish_reason: str | None = None
    retries: int = 0
    cached_at: str | None = None


def sanitize(obj: Any) -> Any:
    """Recursively scrub anything that looks like a credential."""
    env_key = os.environ.get("OPENAI_API_KEY", "").strip()

    def _scrub_str(s: str) -> str:
        if env_key and env_key in s:
            s = s.replace(env_key, "[REDACTED_KEY]")
        for pat in _KEY_PATTERNS:
            s = pat.sub("[REDACTED_KEY]", s)
        return s

    if isinstance(obj, str):
        return _scrub_str(obj)
    if isinstance(obj, dict):
        return {_scrub_str(str(k)): sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize(v) for v in obj]
    return obj


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalise_assistant_message(raw: dict) -> dict:
    """Keep only the fields the agent loop understands."""
    msg: dict = {"role": "assistant", "content": raw.get("content") or None}
    calls = raw.get("tool_calls") or []
    norm_calls = []
    for c in calls:
        fn = c.get("function") or {}
        norm_calls.append(
            {
                "id": c.get("id"),
                "type": "function",
                "function": {"name": fn.get("name"), "arguments": fn.get("arguments")},
            }
        )
    msg["tool_calls"] = norm_calls
    if raw.get("refusal"):
        msg["refusal"] = raw["refusal"]
    return msg


class LLMClient:
    def __init__(
        self,
        model: str | None = None,
        mode: str | None = None,
        cache_dir: Path | None = None,
        temperature: float = 0.0,
        timeout_s: float | None = None,
        max_call_tokens: int | None = None,
        cache_config: str | None = None,
        cache_repeat: int | None = None,
        cache_namespace: str | None = None,
    ) -> None:
        self.model = model or cfg.get_model()
        self.mode = (mode or os.environ.get("AGENT_MODE") or "auto").lower()
        if self.mode not in ("live", "replay", "auto"):
            raise cfg.ConfigError(f"Unknown mode {self.mode!r}; use live, replay or auto")
        self.cache_dir = Path(cache_dir or cfg.CACHE_DIR)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.temperature = temperature
        self.timeout_s = timeout_s or 60.0
        self.max_call_tokens = max_call_tokens
        # Cache-key context: an explicit config label, repeat index and suite
        # namespace keep every run's cache entries separate, even when
        # temperature=0 and the messages are identical.
        self.cache_config = cache_config
        self.cache_repeat = cache_repeat
        self.cache_namespace = cache_namespace
        self._sdk = None

    def cache_context(self) -> dict:
        return {
            "config": self.cache_config,
            "repeat": self.cache_repeat,
            "namespace": self.cache_namespace,
        }

    # ---- cache helpers ----------------------------------------------------
    def request_key(self, messages: list[dict], tools: list[dict] | None) -> str:
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "messages": messages,
            "tools": tools or [],
            "config": self.cache_config,
            "repeat": self.cache_repeat,
            "namespace": self.cache_namespace,
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _cache_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def _read_cache(self, key: str) -> dict | None:
        p = self._cache_path(key)
        if not p.exists():
            return None
        with p.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def _write_cache(self, key: str, entry: dict) -> None:
        p = self._cache_path(key)
        with p.open("w", encoding="utf-8") as fh:
            json.dump(sanitize(entry), fh, ensure_ascii=False, indent=1, sort_keys=True)

    # ---- live call ---------------------------------------------------------
    def _get_sdk(self):
        if self._sdk is None:
            from openai import OpenAI

            self._sdk = OpenAI(
                api_key=cfg.get_api_key(),
                base_url=cfg.get_base_url(),
                timeout=self.timeout_s,
                max_retries=0,  # retry policy is explicit below and logged
            )
        return self._sdk

    def _live_call(self, messages: list[dict], tools: list[dict] | None) -> tuple[dict, int]:
        sdk = self._get_sdk()
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        retries = 0
        while True:
            try:
                resp = sdk.chat.completions.create(**kwargs)
                data = resp.model_dump()
                return data, retries
            except Exception as exc:  # noqa: BLE001 - classified just below
                name = type(exc).__name__
                status = getattr(exc, "status_code", None)
                transient = (
                    status in (429, 500, 502, 503, 504)
                    or "Timeout" in name
                    or "Connection" in name
                )
                if transient and retries < 1:
                    retries += 1
                    time.sleep(2.0)
                    continue
                # Never include request headers or keys in the raised message.
                raise LLMError(f"Model call failed ({name}, status={status})") from None

    # ---- public API --------------------------------------------------------
    def chat(self, messages: list[dict], tools: list[dict] | None = None) -> LLMResult:
        if self.mode == "replay" and not cfg.has_api_key():
            pass  # replay needs no key at all
        key = self.request_key(messages, tools)
        entry = self._read_cache(key)

        if self.mode == "replay":
            if entry is None:
                raise CacheMissError(
                    f"Replay mode: no cached response for request {key[:12]}… "
                    f"(model={self.model}). Refusing to call the API; "
                    "run in live/auto mode to populate the cache."
                )
            return self._result_from_entry(entry, replayed=True)

        if self.mode == "auto" and entry is not None:
            return self._result_from_entry(entry, replayed=True)

        t0 = time.perf_counter()
        data, retries = self._live_call(messages, tools)
        latency = time.perf_counter() - t0

        choice = (data.get("choices") or [{}])[0]
        raw_msg = choice.get("message") or {}
        usage_raw = data.get("usage") or {}
        usage = {
            "prompt_tokens": int(usage_raw.get("prompt_tokens") or 0),
            "completion_tokens": int(usage_raw.get("completion_tokens") or 0),
            "total_tokens": int(usage_raw.get("total_tokens") or 0),
        }
        result = LLMResult(
            message=normalise_assistant_message(raw_msg),
            usage=usage,
            latency_s=latency,
            replayed=False,
            model_returned=data.get("model"),
            finish_reason=choice.get("finish_reason"),
            retries=retries,
        )
        if self.mode in ("live", "auto"):
            self._write_cache(
                key,
                {
                    "schema_version": CACHE_SCHEMA_VERSION,
                    "key": key,
                    "cache_context": self.cache_context(),
                    "model_requested": self.model,
                    "model_returned": result.model_returned,
                    "temperature": self.temperature,
                    "request": {"messages": messages, "tools": tools or []},
                    "response": {
                        "message": result.message,
                        "usage": usage,
                        "finish_reason": result.finish_reason,
                    },
                    "meta": {
                        "latency_s": round(latency, 4),
                        "recorded_at": _now_iso(),
                        "retries": retries,
                    },
                },
            )
        return result

    def _result_from_entry(self, entry: dict, replayed: bool) -> LLMResult:
        rsp = entry["response"]
        meta = entry.get("meta") or {}
        return LLMResult(
            message=rsp["message"],
            usage=rsp["usage"],
            latency_s=float(meta.get("latency_s") or 0.0),
            replayed=replayed,
            model_returned=entry.get("model_returned"),
            finish_reason=rsp.get("finish_reason"),
            retries=0,
            cached_at=meta.get("recorded_at"),
        )
