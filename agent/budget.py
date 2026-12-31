"""Hard session-level token budget shared across runs in one evaluation session.

The per-run budget in ``AgentConfig.max_total_tokens`` stops a single run.
This module adds a session cap: one ``SessionTokenBudget`` is shared by every
run in the session (for Phase 4, both live runs). Before each model call the
wrapper estimates the prompt cost from the message characters plus a
completion allowance; if ``spent + estimate > limit`` the call is refused and
``SessionBudgetExceeded`` is raised. After each call the actual token usage
reported by the API is booked. So no call is ever started when its
conservative upper-bound cost would cross the cap.
"""

from __future__ import annotations

import math
from typing import Any


class SessionBudgetExceeded(RuntimeError):
    """Raised before a model call that would exceed the hard session budget."""


def estimate_prompt_tokens(messages: list[dict]) -> int:
    """Conservative upper-bound estimate of prompt tokens from message text."""
    chars = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            chars += len(content)
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            chars += len(str(fn.get("name") or "")) + len(str(fn.get("arguments") or ""))
    # ~3 characters per token is deliberately pessimistic for English/JSON text.
    return math.ceil(chars / 3)


class SessionTokenBudget:
    def __init__(
        self,
        limit_tokens: int,
        completion_allowance_tokens: int = 1000,
        spent_tokens: int = 0,
    ) -> None:
        if limit_tokens <= 0:
            raise ValueError("limit_tokens must be positive")
        if spent_tokens < 0 or spent_tokens > limit_tokens:
            raise ValueError("spent_tokens must be between 0 and limit_tokens")
        self.limit_tokens = int(limit_tokens)
        self.completion_allowance_tokens = int(completion_allowance_tokens)
        self.spent_tokens = int(spent_tokens)
        self.calls = 0
        self.last_estimate = 0

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.limit_tokens - self.spent_tokens)

    def estimate_call_tokens(self, messages: list[dict]) -> int:
        return estimate_prompt_tokens(messages) + self.completion_allowance_tokens

    def check_before_call(self, messages: list[dict]) -> int:
        estimate = self.estimate_call_tokens(messages)
        self.last_estimate = estimate
        if self.spent_tokens + estimate > self.limit_tokens:
            raise SessionBudgetExceeded(
                f"session token budget {self.limit_tokens} would be exceeded: "
                f"spent {self.spent_tokens} + estimated next call {estimate} "
                f"> limit {self.limit_tokens}. Call refused."
            )
        return estimate

    def record_usage(self, usage: dict) -> int:
        used = int(usage.get("total_tokens") or 0)
        if not used:
            used = int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)
        self.spent_tokens += used
        self.calls += 1
        return used

    def to_dict(self) -> dict:
        return {
            "limit_tokens": self.limit_tokens,
            "spent_tokens": self.spent_tokens,
            "remaining_tokens": self.remaining_tokens,
            "calls": self.calls,
            "completion_allowance_tokens": self.completion_allowance_tokens,
        }


class BudgetedClient:
    """Wraps an LLMClient so every call is checked against a SessionTokenBudget."""

    def __init__(self, inner: Any, budget: SessionTokenBudget) -> None:
        self.inner = inner
        self.budget = budget
        self.model = getattr(inner, "model", None)
        self.mode = getattr(inner, "mode", None)

    def chat(self, messages: list[dict], tools: list[dict] | None = None):
        self.budget.check_before_call(messages)
        result = self.inner.chat(messages, tools)
        self.budget.record_usage(result.usage)
        return result
