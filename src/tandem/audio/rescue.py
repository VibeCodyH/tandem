"""Dual-STT 300 ms Rescue for dysarthric, slurred, soft, or heavily accented speech.

Wraps a fast primary STT (e.g. offline Parakeet) and a secondary rescue STT
(e.g. local Whisper / cloud Gemini / OpenAI):
- Zero overhead when the primary STT returns a clean, plausible transcript
  within `parallel_after_ms` (default 300 ms).
- Automatically triggers rescue when primary returns empty text, punctuation-only
  noise, Whisper/ASR artifacts (`[BLANK_AUDIO]`, `(music)`), repetitive word loops,
  raises an error, or stalls past `parallel_after_ms`.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import time
from typing import Any

from .stt import STT

_ARTIFACT_RE = re.compile(r"^(?:\[[^\]]+\]|\([^)]+\)|\s|[.,!?;:\-–—])+$")
_WORD_RE = re.compile(r"[a-zA-Z0-9]+(?:'[a-zA-Z]+)?")


def is_plausible_transcript(text: str) -> bool:
    """Return False for empty, artifact-only, or repetitive hallucination transcripts."""
    cleaned = (text or "").strip()
    if not cleaned or _ARTIFACT_RE.match(cleaned):
        return False
    words = [w.lower() for w in _WORD_RE.findall(cleaned)]
    if not words:
        return False
    # Reject single stray non-word characters (keep real 1-char commands like digits "1"-"9" or "x")
    if len(words) == 1 and len(words[0]) == 1 and not words[0].isdigit() and words[0] not in {"x", "a", "i"}:
        return False
    # Reject repetitive ASR hallucination loops like "the the the the" or "you you you"
    if len(words) >= 3 and len(set(words)) == 1:
        return False
    return True


@dataclass(frozen=True)
class RescueStats:
    used_rescue: bool
    source: str
    latency_ms: float
    primary_text: str = ""
    rescue_text: str = ""


class DualSTTRescue:
    """Primary STT with automatic 300 ms hedged / fallback secondary rescue STT."""

    def __init__(
        self,
        primary: STT,
        secondary: STT,
        *,
        parallel_after_ms: float = 300.0,
        rescue_timeout_s: float = 8.0,
    ) -> None:
        self.primary = primary
        self.secondary = secondary
        self.parallel_after_ms = max(0.0, float(parallel_after_ms))
        self.rescue_timeout_s = max(0.5, float(rescue_timeout_s))
        self.name = f"{primary.name}+{secondary.name}"
        self.last_ms: float = 0.0
        self.last_stats: RescueStats | None = None

    async def _safe_call(self, stt: STT, pcm: bytes, rate: int) -> tuple[str, Exception | None]:
        try:
            text = await asyncio.wait_for(stt.transcribe(pcm, rate), timeout=self.rescue_timeout_s)
            return (text or "").strip(), None
        except Exception as exc:
            return "", exc

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        t0 = time.perf_counter()
        p_task = asyncio.create_task(self._safe_call(self.primary, pcm, rate))
        s_task: asyncio.Task[tuple[str, Exception | None]] | None = None

        try:
            if self.parallel_after_ms > 0:
                done, _ = await asyncio.wait({p_task}, timeout=self.parallel_after_ms / 1000.0)
                if p_task in done:
                    p_text, p_err = p_task.result()
                    if p_err is None and is_plausible_transcript(p_text):
                        ms = (time.perf_counter() - t0) * 1000.0
                        self.last_ms = ms
                        self.last_stats = RescueStats(False, self.primary.name, ms, primary_text=p_text)
                        return p_text
                # Either primary returned empty/garbage/error OR exceeded 300 ms: fire rescue!
                s_task = asyncio.create_task(self._safe_call(self.secondary, pcm, rate))
            else:
                p_text, p_err = await p_task
                if p_err is None and is_plausible_transcript(p_text):
                    ms = (time.perf_counter() - t0) * 1000.0
                    self.last_ms = ms
                    self.last_stats = RescueStats(False, self.primary.name, ms, primary_text=p_text)
                    return p_text
                s_task = asyncio.create_task(self._safe_call(self.secondary, pcm, rate))

            # Both tasks in flight (or p_task already done and s_task running)
            p_text, p_err = await p_task
            if p_err is None and is_plausible_transcript(p_text):
                if s_task is not None and not s_task.done():
                    s_task.cancel()
                    await asyncio.gather(s_task, return_exceptions=True)
                ms = (time.perf_counter() - t0) * 1000.0
                self.last_ms = ms
                self.last_stats = RescueStats(False, self.primary.name, ms, primary_text=p_text)
                return p_text

            assert s_task is not None
            s_text, s_err = await s_task
            ms = (time.perf_counter() - t0) * 1000.0
            self.last_ms = ms
            if s_err is None and is_plausible_transcript(s_text):
                self.last_stats = RescueStats(
                    True, self.secondary.name, ms, primary_text=p_text, rescue_text=s_text
                )
                return s_text
            # Neither produced a plausible transcript; return whichever had non-empty text
            best = s_text or p_text
            self.last_stats = RescueStats(
                bool(s_text),
                self.secondary.name if s_text else self.primary.name,
                ms,
                primary_text=p_text,
                rescue_text=s_text,
            )
            return best
        finally:
            for t in (p_task, s_task):
                if t is not None and not t.done():
                    t.cancel()
                    await asyncio.gather(t, return_exceptions=True)
