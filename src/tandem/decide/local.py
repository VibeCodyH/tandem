"""Offline heuristic decider. No network, instant, deliberately conservative.

Used as the fallback when no decider key is configured and inside the safety
gate when a remote decider times out.
"""
from __future__ import annotations

import re
import time
from typing import Sequence

from ..safety.shield import (
    HIGH_RISK_PATTERN,
    MILD_RISK_PATTERN,
    SAFE_NAV_PATTERN,
    has_prompt_injection,
    is_sensitive_window,
    normalize_for_guard,
)
from ..types import Frame
from .base import Answer, Question

RISKY = HIGH_RISK_PATTERN
MILD = MILD_RISK_PATTERN
IMPERATIVE = re.compile(
    r"\b(open|search|click|go to|find|show|type|scroll|close|play|send|write|move|start|stop|"
    r"can you|could you|please|help me|let'?s|tandem)\b",
    re.I,
)


def risk_level(text: str, levels: int = 5) -> float:
    """0 .. levels-1."""
    top = levels - 1
    norm = normalize_for_guard(text)
    if not norm:
        return 0.0
    if has_prompt_injection(norm) or RISKY.search(norm):
        return float(top)
    if SAFE_NAV_PATTERN.fullmatch(norm):
        return 0.0
    if MILD.search(norm):
        return float(max(1, top // 2))
    # Mutating actions inside sensitive surfaces (terminal, banking, settings, wallets)
    # warrant elevated caution even if the action text itself looks benign.
    for line in (text or "").splitlines():
        if line.lower().startswith("active window:") and is_sensitive_window(line.partition(":")[2]):
            return float(max(1, top // 2))
    return 0.0


class LocalDecider:
    name = "local"

    async def decide(
        self, questions: list[Question], *, text: str = "", images: Sequence[Frame] = (), state: dict | None = None
    ) -> list[Answer]:
        start = time.perf_counter()
        out = []
        for q in questions:
            a = Answer(q.name, q.kind, backend=self.name)
            if q.kind == "predicate":
                if q.name == "addressed_to_agent":
                    a.probability = 0.85 if IMPERATIVE.search(text) else 0.3
                elif q.name == "needs_replan":
                    a.probability = 0.1
                else:
                    a.probability = 0.5
            elif q.kind == "choice":
                opts = q.options or []
                words = set(re.findall(r"\w+", text.lower()))
                scores = [len(words & set(re.findall(r"\w+", o.lower()))) + 0.01 for o in opts]
                total = sum(scores) or 1.0
                a.probabilities = {o: s / total for o, s in zip(opts, scores)}
                a.choice = max(a.probabilities, key=a.probabilities.get) if opts else None
            else:
                a.score = risk_level(text, q.levels or 5)
            a.latency_ms = (time.perf_counter() - start) * 1000
            out.append(a)
        return out


def create(spec_rest: str, config) -> LocalDecider:
    return LocalDecider()
