"""Token-forecasted memory compaction with pinned spoken utterances.

Keeps long hands-free sessions bounded within small local context windows
(e.g. Tandem-4B R2 at `-c 16384`) without thrashing the KV prefix cache every
turn, and without ever losing the user's original goal, spoken corrections,
or key facts noted by the model earlier in the task.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Awaitable, Callable

from ..types import Message

# Strip prompt-injection / chat-template / fake-tool tags from compacted handovers.
_INJECTED_TAG_RE = re.compile(
    r"</?(?:think|tool_call|tool_response|system|assistant|user|im_start|im_end)[^>]*>",
    re.I,
)
_MAX_HANDOVER_CHARS = 3200
_MAX_PINNED_UTTERANCES = 6


def sanitize_handover(text: str, max_chars: int = _MAX_HANDOVER_CHARS) -> str:
    """Strip fake role/tool/thinking tags and bound length for handover safety."""
    cleaned = _INJECTED_TAG_RE.sub("", text or "")
    lines = []
    for raw in cleaned.splitlines():
        line = raw.strip()
        if not line:
            continue
        # Prevent injected top-level role headers
        if re.match(r"^(?:system|assistant|user)\s*:", line, re.I):
            line = "- " + line
        lines.append(line)
    out = "\n".join(lines).strip()
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip() + "…"
    return out


@dataclass
class TokenForecast:
    """Tracks per-turn prompt token growth and decides when to compact.

    Uses recent growth + peak growth so compaction triggers cleanly *before*
    overflowing the context window, while enforcing `min_turns` and `cooldown`
    so the KV prefix stays hot between compactions.
    """

    compact_at_tokens: int = 10500  # ~65% of a 16K local context window
    min_turns: int = 5
    keep_recent: int = 2
    cooldown_turns: int = 3
    _history: list[int] = field(default_factory=list)
    _deltas: list[int] = field(default_factory=list)
    _last_compact_turn: int = -999

    def observe(self, input_tokens: int | None) -> None:
        if input_tokens is None or input_tokens <= 0:
            return
        if self._history:
            delta = input_tokens - self._history[-1]
            if delta > 0:
                self._deltas.append(delta)
                if len(self._deltas) > 12:
                    del self._deltas[:-12]
        self._history.append(input_tokens)
        if len(self._history) > 16:
            del self._history[:-16]

    def predicted_next_tokens(self) -> int:
        if not self._history:
            return 0
        latest = self._history[-1]
        if not self._deltas:
            return latest
        ordered = sorted(self._deltas)
        p90 = ordered[min(len(ordered) - 1, int(0.9 * len(ordered)))]
        avg = sum(self._deltas[-4:]) / len(self._deltas[-4:])
        return int(round(latest + max(avg, p90)))

    def should_compact(self, *, turn: int, talk_len: int) -> bool:
        if self.compact_at_tokens <= 0:
            return False
        if talk_len < self.min_turns or talk_len <= self.keep_recent + 1:
            return False
        if turn - self._last_compact_turn < self.cooldown_turns:
            return False
        if not self._history:
            return False
        return self.predicted_next_tokens() >= self.compact_at_tokens

    def mark_compacted(self, turn: int) -> None:
        self._last_compact_turn = turn
        self._history.clear()


@dataclass
class CompactionResult:
    talk: list[list[Message]]
    handover: str
    dropped_turns: int
    pinned_count: int


def _summarize_turn_factually(turn_msgs: list[Message]) -> list[str]:
    """Extract compact factual actions, outcomes, and assistant notes from one turn."""
    facts: list[str] = []
    for m in turn_msgs:
        if m.role == "assistant" and m.content.strip():
            note = " ".join(m.content.split())[:180]
            if note and note != "Understood. Continuing from the handover note.":
                facts.append(f"Noted: {note}")
        elif m.role == "tool" and m.content.strip():
            res = " ".join(m.content.split())[:140]
            if res:
                facts.append(res)
    return facts


def build_handover(
    *,
    task: str,
    dropped_turns: list[list[Message]],
    pinned_utterances: list[str],
    notes: list[str] | None = None,
    prior_handover: str = "",
) -> str:
    """Build a bounded, factual, injection-safe handover summary (zero LLM cost)."""
    sections: list[str] = [f"Task: {task}"]

    pinned = [u.strip() for u in pinned_utterances if u and u.strip()][-_MAX_PINNED_UTTERANCES:]
    if pinned:
        sections.append("Pinned user requests/corrections:\n" + "\n".join(f"- {u[:180]}" for u in pinned))

    clean_notes = [n.strip() for n in (notes or []) if n and n.strip()][-6:]
    if clean_notes:
        sections.append("Saved notes:\n" + "\n".join(f"- {n[:180]}" for n in clean_notes))

    # Carry forward key action bullets without duplicating repeated identical steps
    step_lines: list[str] = []
    if prior_handover:
        for line in prior_handover.splitlines():
            if line.startswith("- ") and not line.startswith("- ("):
                step_lines.append(line)
    for t in dropped_turns:
        for fact in _summarize_turn_factually(t):
            bullet = f"- {fact}"
            if not step_lines or step_lines[-1] != bullet:
                step_lines.append(bullet)
    if step_lines:
        kept = step_lines[-16:]
        omitted = len(step_lines) - len(kept)
        header = f"Earlier progress ({omitted} older steps omitted):" if omitted > 0 else "Earlier progress:"
        sections.append(header + "\n" + "\n".join(kept))

    sections.append("Continue from the newest screenshot. Do not repeat completed steps.")
    return sanitize_handover("\n\n".join(sections))


async def compact_talk(
    talk: list[list[Message]],
    *,
    task: str,
    keep_recent: int = 2,
    pinned_utterances: list[str] = (),
    notes: list[str] | None = None,
    prior_handover: str = "",
    summarizer: Callable[[str], Awaitable[str]] | None = None,
) -> CompactionResult:
    """Compact older turns of `_talk` into a single handover turn + `keep_recent` tail turns.

    The compacted turn 0 uses `[user(handover), assistant("Understood...")]` so
    strict OpenAI / Anthropic / llama.cpp chat templates never see consecutive
    `user` messages.
    """
    keep = max(1, min(keep_recent, len(talk) - 1))
    dropped = talk[:-keep]
    tail = talk[-keep:]

    handover = build_handover(
        task=task,
        dropped_turns=dropped,
        pinned_utterances=list(pinned_utterances),
        notes=notes,
        prior_handover=prior_handover,
    )
    if summarizer is not None:
        try:
            custom = await summarizer(handover)
            if custom and custom.strip():
                pinned_block = [u.strip() for u in pinned_utterances if u and u.strip()][-_MAX_PINNED_UTTERANCES:]
                combined = f"Task: {task}\n\n{custom.strip()}"
                if pinned_block:
                    combined += "\n\nPinned user requests/corrections:\n" + "\n".join(f"- {u[:180]}" for u in pinned_block)
                handover = sanitize_handover(combined)
        except Exception:
            pass

    anchor_turn = [
        Message("user", handover),
        Message("assistant", "Understood. Continuing from the handover note."),
    ]
    pinned_count = min(_MAX_PINNED_UTTERANCES, sum(1 for u in pinned_utterances if u and u.strip()))
    return CompactionResult(
        talk=[anchor_turn, *tail],
        handover=handover,
        dropped_turns=len(dropped),
        pinned_count=pinned_count,
    )
