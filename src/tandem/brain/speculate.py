"""Safe Hold-Until-Match Speculative Planner (`WastedCalls <= 2`).

Clean-room speculative latency hiding (inspired by Versailles):
- Starts streaming a planner response while the user is finishing a sentence,
  holding ALL output strictly in memory — ZERO actions are dispatched or
  executed until the final transcript arrives and strictly matches.
- Refuses to speculate on high-risk / irreversible partial phrases (delete,
  send, pay, transfer, buy, submit, etc.) or fragments shorter than 2 words.
- Enforces a hard `max_wasted_calls = 2` cap per utterance cycle so noisy or
  frequently self-corrected speech never wastes GPU/API budget.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import re
from typing import Any

from ..providers.base import Message, Provider
from ..safety.shield import HIGH_RISK_PATTERN
from ..types import Frame

_TRIVIAL_TAIL = re.compile(r"(?:\s+(?:please|thanks|thank\s+you|now))+$", re.I)
_NON_WORD = re.compile(r"[^\w\s]+")


def normalize_utterance(text: str) -> str:
    s = _NON_WORD.sub(" ", (text or "").lower())
    s = " ".join(s.split())
    return _TRIVIAL_TAIL.sub("", s).strip()


def match_transcript(speculated: str, final: str) -> bool:
    """Strict hold-until-match equivalence check.

    Accepts exact normalized match (ignoring punctuation, case, and trivial
    courtesy tails like 'please'/'thanks'). Rejects any added words, changed
    target, or negation ("open Notes" vs "open Notes and delete all").
    """
    a = normalize_utterance(speculated)
    b = normalize_utterance(final)
    return bool(a) and a == b


def can_speculate(partial_text: str) -> bool:
    """Only speculate on clear, non-destructive partial requests (>= 2 words)."""
    norm = normalize_utterance(partial_text)
    if len(norm.split()) < 2:
        return False
    if HIGH_RISK_PATTERN.search(norm):
        return False
    return True


@dataclass
class SpeculativeBuffer:
    partial_text: str
    chunks: list[str] = field(default_factory=list)
    done: bool = False
    error: str | None = None
    _task: asyncio.Task | None = field(default=None, repr=False)

    async def wait_all(self) -> list[str]:
        if self._task is not None and not self._task.done():
            await self._task
        return list(self.chunks)

    async def cancel(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass


class SpeculativePlanner:
    """Buffers speculative provider replies strictly unread until `commit(final)` matches."""

    def __init__(self, provider: Provider, *, max_wasted_calls: int = 2) -> None:
        self.provider = provider
        self.max_wasted_calls = max(0, int(max_wasted_calls))
        self.wasted_calls: int = 0
        self.hits: int = 0
        self._active: SpeculativeBuffer | None = None

    def reset_utterance(self) -> None:
        self.wasted_calls = 0

    async def speculate(
        self,
        partial_text: str,
        messages: list[Message],
        *,
        images: list[Frame] | None = None,
        max_tokens: int = 1024,
        **kwargs: Any,
    ) -> bool:
        """Start buffering a speculative stream for `partial_text` (no side effects)."""
        if not can_speculate(partial_text):
            return False
        if self._active is not None:
            if match_transcript(self._active.partial_text, partial_text):
                return True  # already speculating on this exact phrase
            # Superseded partial counts as a wasted call
            await self._active.cancel()
            self._active = None
            self.wasted_calls += 1

        if self.wasted_calls >= self.max_wasted_calls:
            return False

        buf = SpeculativeBuffer(partial_text=partial_text)

        async def _consume() -> None:
            stream = self.provider.stream(messages, images=list(images or ()), max_tokens=max_tokens, **kwargs)
            try:
                async for chunk in stream:
                    buf.chunks.append(chunk)
                buf.done = True
            except asyncio.CancelledError:
                aclose = getattr(stream, "aclose", None)
                if aclose is not None:
                    try:
                        await aclose()
                    except Exception:
                        pass
                raise
            except Exception as exc:
                buf.error = f"{type(exc).__name__}: {exc}"
                buf.done = True

        buf._task = asyncio.create_task(_consume())
        self._active = buf
        return True

    async def commit(self, final_text: str) -> list[str] | None:
        """Release buffered chunks ONLY if `final_text` matches the speculated partial."""
        buf = self._active
        self._active = None
        if buf is None:
            return None
        if not match_transcript(buf.partial_text, final_text):
            await buf.cancel()
            self.wasted_calls += 1
            return None
        chunks = await buf.wait_all()
        if buf.error:
            self.wasted_calls += 1
            return None
        self.hits += 1
        return chunks

    async def cancel(self) -> None:
        if self._active is not None:
            await self._active.cancel()
            self._active = None
