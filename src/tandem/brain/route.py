"""Lightweight deterministic pre-router for local 4B models (`act` | `show` | `answer`).

Routes hands-free requests before spending vision tokens:
- `show`: "show me where Save is" / "where is Settings" / "highlight Export"
  -> locates and highlights the control without ever clicking it (Guide mode).
- `answer`: "what does this say" / "read the screen" / "what is the price"
  -> read-only hint to the planner (answer with `say` + `done`, avoid clicks).
- `act`: default execution path.
"""
from __future__ import annotations

from dataclasses import dataclass
import re

_SHOW_ME = re.compile(
    r"^(?:please\s+)?(?:"
    r"show\s+me\s+(?:where\s+)?(?:the\s+)?(?P<t1>.+?)(?:\s+is)?|"
    r"where\s+is\s+(?:the\s+)?(?P<t2>.+?)|"
    r"(?:point\s+to|highlight|locate)\s+(?:the\s+)?(?P<t3>.+?)"
    r")$",
    re.I,
)
_ANSWER_ONLY = re.compile(
    r"^(?:please\s+)?(?:"
    r"what(?:'s|\s+is|\s+are|\s+does)\s+(?:on\s+(?:my|the)\s+screen|this\s+say|that\s+say|the\s+(?:price|total|status|error|message|time|title|score))|"
    r"read\s+(?:the\s+screen|this|that|it|aloud)|"
    r"(?:describe|summarize|summarise)\s+(?:this|that|the\s+screen|the\s+page)"
    r")\b",
    re.I,
)
_ACTION_VERBS = re.compile(r"\b(?:and\s+(?:click|open|type|press|send|save|delete|buy|scroll))\b", re.I)


@dataclass(frozen=True)
class RouteDecision:
    mode: str  # act | show | answer
    target: str = ""


def classify_intent_mode(text: str) -> RouteDecision:
    """Classify a spoken/typed request into `show` (highlight only), `answer` (read-only), or `act`."""
    cleaned = (text or "").strip().rstrip(".!?").strip()
    if not cleaned:
        return RouteDecision("act")
    low = cleaned.lower()
    # Keep Tandem's built-in "show numbers" / "show grid" / "show commands" / "show help" untouched.
    if low in {"show numbers", "show the numbers", "show grid", "show the grid", "show commands", "show help", "show labels"}:
        return RouteDecision("act")
    if not _ACTION_VERBS.search(cleaned):
        m = _SHOW_ME.match(cleaned)
        if m:
            target = (m.group("t1") or m.group("t2") or m.group("t3") or "").strip()
            if target and target.lower() not in {"numbers", "the numbers", "grid", "the grid", "help", "commands"}:
                return RouteDecision("show", target=target)
        if _ANSWER_ONLY.match(cleaned):
            return RouteDecision("answer")
    return RouteDecision("act")
