"""Always-on listening: microphone -> utterances -> transcripts.

Keeps hearing while Tandem works, so "stop" and "yes" get through, and keeps
itself alive: a microphone that disappears or a speech service that fails must
never leave someone who cannot reach the keyboard with a dead mic.
"""
from __future__ import annotations

import asyncio
from typing import Awaitable, Callable

from .sources import mic_chunks, pcm_rms
from .stt import STT
from .vad import EnergyVAD, join_text

RATE = 16000
CHUNK_MS = 30
# Silence left on the end of an utterance. With the whole pause that ended it,
# the offline model returned nothing for a third of single words such as
# "seven"; with this much it got all 128 test clips right.
TAIL_MS = 60


class Listener:
    def __init__(
        self,
        pick_stt: Callable[[], STT],
        on_text: Callable[[str], Awaitable[None]],
        *,
        fallback: STT | None = None,
        muted: Callable[[], bool] = lambda: False,
        end_silence_ms: Callable[[], int] = lambda: 900,
        on_level: Callable[[float], None] = lambda level: None,
        on_speech_start: Callable[[], None] = lambda: None,
        on_transcribing: Callable[[], None] = lambda: None,
        on_problem: Callable[[str], None] = lambda message: None,
        mic: Callable[..., object] = mic_chunks,
        vad: EnergyVAD | None = None,
        min_level: float = 0.006,
        min_speech_ms: int = 150,
        speaking: Callable[[], bool] = lambda: False,
        on_interrupt: Callable[[str], Awaitable[None]] | None = None,
    ):
        self.pick_stt = pick_stt
        self.on_text = on_text
        self.fallback = fallback
        self.muted = muted
        self.end_silence_ms = end_silence_ms
        self.on_level = on_level
        self.on_speech_start = on_speech_start
        self.on_transcribing = on_transcribing
        self.on_problem = on_problem
        self.mic = mic
        self.vad = vad or EnergyVAD(rate=RATE, margin_db=10.0, min_db=-46.0, start_ms=90, noise_db=-52.0)
        self.min_level = min_level
        self.min_speech_ms = min_speech_ms
        # While Tandem talks, its own voice is in the microphone. Then only
        # `on_interrupt` gets the words, and only from the offline model.
        self.speaking = speaking
        self.on_interrupt = on_interrupt
        self._over_speech = False
        self._carry = ""
        self._carry_parts = 0
        self._q: asyncio.Queue[tuple[bytes, int, bool, bool]] = asyncio.Queue(maxsize=4)

    def feed(self, chunk: bytes, rate: int = RATE) -> None:
        over = self.speaking()
        if self.muted() or (over and (self.on_interrupt is None or self.fallback is None)):
            self.vad.reset()
            if self.muted():
                self._carry, self._carry_parts = "", 0
            self.on_level(0.0)
            return
        if over != self._over_speech:
            self.vad.reset()
            self._over_speech = over
        self.on_level(pcm_rms(chunk))
        self.vad.hangover_ms = 300 if over else self.end_silence_ms()
        for ev in self.vad.feed(chunk):
            if ev.kind == "start":
                if not over:
                    self.on_speech_start()
                continue
            if ev.kind != "end" or not ev.pcm:
                continue
            tail = max(0, ev.silent_ms - TAIL_MS) * rate // 1000 * 2
            pcm = ev.pcm[: len(ev.pcm) - tail]
            # Clicks and pops, not words. Judged without the pause that followed,
            # or a quiet "stop" would be lost to anyone who needs a long pause.
            if len(pcm) < rate * 2 * self.min_speech_ms // 1000 or pcm_rms(pcm) < self.min_level:
                continue
            if self._q.full():
                self._q.get_nowait()  # the newest words matter most
            self._q.put_nowait((pcm, rate, over, ev.continued))

    async def _transcribe(self, pcm: bytes, rate: int) -> str | None:
        stt = self.pick_stt()
        try:
            return await stt.transcribe(pcm, rate)
        except Exception as exc:
            if self.fallback is None or self.fallback is stt:
                self.on_problem(f"I could not understand that: {exc}")
                return None
            self.on_problem(f"{stt.name} failed ({exc}); using the offline model")
        try:
            return await self.fallback.transcribe(pcm, rate)
        except Exception as exc:
            self.on_problem(f"I could not understand that: {exc}")
            return None

    async def transcripts(self) -> None:
        """Turn queued utterances into `on_text` calls, in order, until cancelled."""
        while True:
            item = await self._q.get()
            pcm, rate, over = item[0], item[1], item[2]
            continued = item[3] if len(item) > 3 else False
            if over:
                self._carry, self._carry_parts = "", 0
                try:
                    await self.on_interrupt((await self.fallback.transcribe(pcm, rate)).strip())
                except Exception as exc:
                    self.on_problem(f"{type(exc).__name__}: {exc}")
                continue
            self.on_transcribing()
            text = (await self._transcribe(pcm, rate) or "").strip()
            merged = join_text(self._carry, text) if self._carry else text
            if continued and self._carry_parts < 4:
                self._carry = merged
                self._carry_parts += 1
                continue
            self._carry, self._carry_parts = "", 0
            try:
                await self.on_text(merged)
            except Exception as exc:
                self.on_problem(f"{type(exc).__name__}: {exc}")

    async def run(self, *, retry_s: float = 0.5, max_retry_s: float = 10.0) -> None:
        """Listen until cancelled, reopening the microphone whenever it goes away."""
        worker = asyncio.create_task(self.transcripts())
        delay = retry_s
        try:
            while True:
                reason = "the microphone stopped"
                try:
                    async for chunk, rate in self.mic(rate=RATE, chunk_ms=CHUNK_MS):
                        delay = retry_s
                        self.feed(chunk, rate)
                except Exception as exc:
                    reason = f"microphone error: {exc}"
                self.vad.reset()
                self.on_level(0.0)
                self.on_problem(f"{reason}; reconnecting")
                await asyncio.sleep(delay)
                delay = min(delay * 2, max_retry_s)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
