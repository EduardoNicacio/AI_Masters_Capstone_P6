"""Bounded working memory and structured case file.

Working memory keeps the last N observations in full. Older observations are
compressed deterministically by code (no model call): the head and tail are
kept and the middle is replaced by a marker, so the model's context stays
bounded while observation IDs remain citable. Every compression is logged in
``evictions`` and written to the trace by the loop.

The case file is structured state maintained by code: candidate hypotheses,
the observation index, decisions, and the final cited evidence. There is no
long-term memory across cases.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

HEAD_CHARS = 170
TAIL_CHARS = 80


def compress_observation(payload: str, head: int = HEAD_CHARS, tail: int = TAIL_CHARS) -> str:
    """Deterministic extractive compression: first chars + marker + last chars."""
    compact = " ".join(payload.split())
    if len(compact) <= head + tail + 30:
        # Too short to shrink meaningfully: keep everything, just normalise whitespace.
        return compact
    omitted = len(compact) - head - tail
    return (
        compact[:head]
        + f" [... {omitted} chars omitted by memory compression ...] "
        + compact[-tail:]
    )


@dataclass
class Observation:
    obs_id: str
    tool: str
    step: int
    payload: str              # full raw tool payload (kept in code for auditing)
    rendered_full: str        # full text as shown to the model
    compressed: bool = False
    rendered_compressed: str = ""
    chars_full: int = 0
    chars_compressed: int = 0

    def shown_text(self) -> str:
        return self.rendered_compressed if self.compressed else self.rendered_full


@dataclass
class CaseFile:
    hypotheses: list[dict] = field(default_factory=list)
    evidence_cited: list[str] = field(default_factory=list)
    decisions: list[dict] = field(default_factory=list)
    alerts_seen: list[str] = field(default_factory=list)

    def set_hypotheses(self, hypotheses: list[dict]) -> None:
        self.hypotheses = [dict(h) for h in hypotheses]

    def hypothesis_ids(self) -> list[str]:
        return [h.get("id") for h in self.hypotheses if h.get("id")]

    def record_decision(self, step: int, kind: str, detail: str, evidence_ids: list[str] | None = None) -> None:
        if evidence_ids:
            for e in evidence_ids:
                if e not in self.evidence_cited:
                    self.evidence_cited.append(e)
        self.decisions.append({"step": step, "kind": kind, "detail": detail})

    def to_dict(self) -> dict:
        return {
            "hypotheses": self.hypotheses,
            "evidence_cited": self.evidence_cited,
            "decisions": self.decisions,
            "alerts_seen": self.alerts_seen,
        }


class WorkingMemory:
    """Last ``last_n`` observations in full; older ones compressed by code."""

    def __init__(self, last_n: int = 8) -> None:
        self.last_n = last_n
        self.observations: list[Observation] = []
        self.by_id: dict[str, Observation] = {}
        self.evictions: list[dict] = []
        self.case_file = CaseFile()

    # -- writing -----------------------------------------------------------
    def add(
        self,
        obs_id: str,
        tool: str,
        payload: str,
        rendered_full: str,
        step: int,
    ) -> list[Observation]:
        """Add an observation; return any older observations that just got compressed."""
        obs = Observation(
            obs_id=obs_id,
            tool=tool,
            step=step,
            payload=payload,
            rendered_full=rendered_full,
            chars_full=len(rendered_full),
        )
        self.observations.append(obs)
        self.by_id[obs_id] = obs

        compressed_now: list[Observation] = []
        full = [o for o in self.observations if not o.compressed]
        while len(full) > self.last_n:
            oldest = full.pop(0)
            compressed = compress_observation(oldest.payload)
            oldest.compressed = True
            oldest.rendered_compressed = (
                f"[older observation compressed by memory] {oldest.obs_id} ({oldest.tool}): {compressed}"
            )
            oldest.chars_compressed = len(oldest.rendered_compressed)
            self.evictions.append(
                {
                    "obs_id": oldest.obs_id,
                    "tool": oldest.tool,
                    "step": oldest.step,
                    "chars_before": oldest.chars_full,
                    "chars_after": oldest.chars_compressed,
                }
            )
            compressed_now.append(oldest)
        return compressed_now

    # -- reading -----------------------------------------------------------
    def known_ids(self) -> set[str]:
        return set(self.by_id)

    def full_count(self) -> int:
        return sum(1 for o in self.observations if not o.compressed)

    def transcript(self) -> list[dict]:
        """Compact view of what the model currently holds in working memory."""
        return [
            {
                "obs_id": o.obs_id,
                "tool": o.tool,
                "step": o.step,
                "compressed": o.compressed,
                "chars_shown": len(o.shown_text()),
            }
            for o in self.observations
        ]
