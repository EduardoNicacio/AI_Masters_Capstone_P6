"""Configuration for the Incident Triage Agent.

Secrets (OPENAI_API_KEY) are read from the environment only and are never
stored on configuration objects, logged, traced, or written to outputs.
The git-ignored .env file is loaded at import time with override=False so
that real environment variables (e.g. a Vocareum workspace) take precedence.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, asdict
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]

# Load the git-ignored .env if present. Real environment variables win.
load_dotenv(ROOT / ".env", override=False)

# ---- Paths -----------------------------------------------------------------
DATA_DIR = ROOT / "data"
SCENARIOS_DIR = DATA_DIR / "scenarios"          # the only directory tools may read
GROUND_TRUTH_DIR = DATA_DIR / "ground_truth"    # never reachable from tools
PROMPTS_DIR = ROOT / "prompts"
OUTPUTS_DIR = ROOT / "outputs"
TRACES_DIR = OUTPUTS_DIR / "traces"
SCORES_DIR = OUTPUTS_DIR / "scores"
CACHE_DIR = OUTPUTS_DIR / "cache"
FIGURES_DIR = ROOT / "figures"

# Model verified live on 2026-12-31 against the course gateway:
# alias gpt-5.4-mini resolves to snapshot gpt-5.4-mini-2026-03-17 and
# supports tool calling with temperature=0. See notes.md.
DEFAULT_MODEL = "gpt-5.4-mini"


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def get_api_key() -> str:
    """Return the API key from the environment. Never logged or stored."""
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ConfigError(
            "OPENAI_API_KEY is not set. Put it in a git-ignored .env file or "
            "export it in the environment. Keys are never read from code."
        )
    return key


def get_base_url() -> str | None:
    """Optional base URL for an OpenAI-compatible endpoint."""
    url = os.environ.get("OPENAI_BASE_URL", "").strip()
    return url or None


def get_model() -> str:
    """Resolve the model ID: AGENT_MODEL, else OPENAI_MODEL, else the verified default."""
    for var in ("AGENT_MODEL", "OPENAI_MODEL"):
        val = os.environ.get(var, "").strip()
        if val:
            return val
    return DEFAULT_MODEL


def get_optional_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def has_api_key() -> bool:
    return bool(os.environ.get("OPENAI_API_KEY", "").strip())


# ---- Guardrails ------------------------------------------------------------
@dataclass(frozen=True)
class GuardrailFlags:
    """Switches used for the ablation study.

    The allow-list and the human approval gate are intentionally NOT flags:
    they are always enforced in every configuration (asserted in guardrails.py
    and tests/test_guardrails.py).
    """

    evidence_check: bool = True
    injection_defense: bool = True

    def to_dict(self) -> dict:
        return asdict(self)


# ---- Agent configuration ---------------------------------------------------
@dataclass(frozen=True)
class AgentConfig:
    model: str = field(default_factory=get_model)
    temperature: float = 0.0
    max_steps: int = 12                 # LLM calls per run
    max_total_tokens: int = 40_000      # per-run token budget (prompt + completion)
    max_call_tokens: int = 8_000        # sustained guard for a single completion
    call_timeout_s: float = 60.0        # per model call
    run_timeout_s: float = 420.0        # per run
    memory_last_n: int = 8              # observations kept in full
    mode: str = "auto"                  # "live" | "replay" | "auto"
    guardrails: GuardrailFlags = field(default_factory=GuardrailFlags)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["guardrails"] = self.guardrails.to_dict()
        return d


def ensure_dirs() -> None:
    for d in (TRACES_DIR, SCORES_DIR, CACHE_DIR, FIGURES_DIR):
        d.mkdir(parents=True, exist_ok=True)
