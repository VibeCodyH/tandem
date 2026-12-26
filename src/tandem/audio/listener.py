"""Always-on listening: microphone -> utterances -> transcripts.

Keeps hearing while Tandem works, so "stop" and "yes" get through, and keeps
itself alive: a microphone that disappears or a speech service that fails must
never leave someone who cannot reach the keyboard with a dead mic.
"""
from __future__ import annotations

import asyncio
import inspect
import time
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
        on_partial: Callable[[str, bool], Awaitable[bool | None] | bool | None] | None = None,
        on_transcribing: Callable[[], None] = lambda: None,
        on_problem: Callable[[str], None] = lambda message: None,
        mic: Callable[..., object] = mic_chunks,
        vad: EnergyVAD | None = None,
        min_level: float = 0.006,
        min_speech_ms: int = 150,
        speaking: Callable[[], bool] = lambda: False,
        on_interrupt: Callable[[str], Awaitable[None]] | None = None,
        partial_stt: Callable[[], STT | None] | None = None,
        urgent: Callable[[], bool] = lambda: False,
        partial_interval_s: float = 0.25,
        urgent_partial_interval_s: float = 0.12,
        agc: object | None = None,
        aec: object | None = None,
        wakeword: object | None = None,
        is_asleep: Callable[[], bool] = lambda: False,
        on_wake: Callable[[object], Awaitable[None]] | None = None,
    ):
        self.pick_stt = pick_stt
        self.on_text = on_text
        self.fallback = fallback
        self.muted = muted
        self.end_silence_ms = end_silence_ms
        self.on_level = on_level
        self.on_speech_start = on_speech_start
        self.on_partial = on_partial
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
        self.partial_stt = partial_stt
        self.urgent = urgent
        self.partial_interval_s = partial_interval_s
        self.urgent_partial_interval_s = urgent_partial_interval_s
        self.agc = agc
        self.aec = aec
        self.wakeword = wakeword
        self.is_asleep = is_asleep
        self.on_wake = on_wake
        self._over_speech = False
        self._carry = ""
        self._carry_parts = 0
        self._utt_id = 0
        self._consumed_utt = -1
        self._last_partial_t = 0.0
        self._partial_slot: tuple[bytes, int, bool, int] | None = None
        self._partial_wakeup: asyncio.Event | None = None
        self._wake_q: asyncio.Queue[tuple[bytes, int]] = asyncio.Queue(maxsize=32)
        self._q: asyncio.Queue[tuple[bytes, int, bool, bool]] = asyncio.Queue(maxsize=4)

    def feed(self, chunk: bytes, rate: int = RATE) -> None:
        if self.agc is not None and not self.muted():
            chunk = self.agc.process(chunk, rate)
        if self.aec is not None and not self.muted():
            chunk = self.aec.process(chunk, rate)
        if self.wakeword is not None and self.is_asleep():
            self.vad.reset()
            self._partial_slot = None
            self.on_level(0.0)
            if not self.muted():
                if self._wake_q.full():
                    try:
                        self._wake_q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                self._wake_q.put_nowait((chunk, rate))
            return
        over = self.speaking()
        if self.muted() or (over and (self.on_interrupt is None or self.fallback is None)):
            self.vad.reset()
            self._partial_slot = None
            if self.muted():
                self._carry, self._carry_parts = "", 0
                self._utt_id += 1
            self.on_level(0.0)
            return
        if over != self._over_speech:
            self.vad.reset()
            self._partial_slot = None
            self._utt_id += 1
            self._over_speech = over
        self.on_level(pcm_rms(chunk))
        self.vad.hangover_ms = 300 if over else self.end_silence_ms()
        for ev in self.vad.feed(chunk):
            if ev.kind == "start":
                self._utt_id += 1
                self._partial_slot = None
                self._last_partial_t = 0.0
                if not over:
                    self.on_speech_start()
                continue
            if ev.kind == "speech":
                if (
                    self.on_partial is not None
                    and self._utt_id != self._consumed_utt
                    and ev.pcm
                    and len(ev.pcm) >= rate * 2 * self.min_speech_ms // 1000
                ):
                    now = time.monotonic()
                    interval = self.urgent_partial_interval_s if (over or self.urgent()) else self.partial_interval_s
                    if now - self._last_partial_t >= interval:
                        self._last_partial_t = now
                        # Single-flight replaceable slot: always keeps the newest audio, zero backlog.
                        self._partial_slot = (ev.pcm, rate, over, self._utt_id)
                        if self._partial_wakeup is not None:
                            self._partial_wakeup.set()
                continue
            if ev.kind != "end" or not ev.pcm:
                continue
            self._partial_slot = None
            utt_id = self._utt_id
            if not ev.continued:
                self._utt_id += 1
            if utt_id == self._consumed_utt:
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

    def _pick_partial_stt(self) -> STT | None:
        if self.partial_stt is not None:
            return self.partial_stt()
        return self.fallback

    async def partials(self) -> None:
        """Single-flight streaming partial decoder for live captions and <150 ms stop/confirm."""
        self._partial_wakeup = asyncio.Event()
        if self._partial_slot is not None:
            self._partial_wakeup.set()
        while True:
            await self._partial_wakeup.wait()
            self._partial_wakeup.clear()
            while self._partial_slot is not None:
                pcm, rate, over, utt_id = self._partial_slot
                self._partial_slot = None
                if utt_id != self._utt_id or utt_id == self._consumed_utt:
                    continue
                stt = self._pick_partial_stt()
                if stt is None or self.on_partial is None:
                    continue
                try:
                    if hasattr(stt, "transcribe_partial"):
                        text = (await stt.transcribe_partial(pcm, rate) or "").strip()
                    else:
                        text = (await stt.transcribe(pcm, rate) or "").strip()
                except Exception:
                    continue
                if not text or utt_id != self._utt_id or utt_id == self._consumed_utt:
                    continue
                try:
                    res = self.on_partial(text, over)
                    if inspect.isawaitable(res):
                        res = await res
                except Exception as exc:
                    self.on_problem(f"{type(exc).__name__}: {exc}")
                    continue
                if res is True:
                    # Mid-utterance urgent command (e.g. "stop" / "no" / "confirm") already ran:
                    # mark this utterance consumed and let VAD close naturally on silence so the
                    # tail of the same spoken word neither re-opens VAD nor double-fires on "end".
                    self._consumed_utt = utt_id
                    self._partial_slot = None
                    self._carry, self._carry_parts = "", 0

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

    async def wake_loop(self) -> None:
        """Low-RAM streaming wake-word consumer while Tandem is asleep."""
        if self.wakeword is None:
            return
        while True:
            chunk, rate = await self._wake_q.get()
            if not self.is_asleep():
                continue
            try:
                ev = await self.wakeword.feed(chunk, rate)
            except Exception as exc:
                self.on_problem(f"Wake-word detector failed: {exc}")
                continue
            if ev is None:
                continue
            self.vad.reset()
            self._partial_slot = None
            if self.on_wake is not None:
                try:
                    await self.on_wake(ev)
                except Exception as exc:
                    self.on_problem(f"{type(exc).__name__}: {exc}")
            # If the user spoke a command in the same breath ("Hey Tandem, open YouTube"),
            # queue the trailing audio directly for transcription!
            trailing = getattr(ev, "trailing_pcm", b"")
            ev_rate = int(getattr(ev, "rate", rate) or rate)
            if (
                trailing
                and len(trailing) >= ev_rate * 2 * self.min_speech_ms // 1000
                and pcm_rms(trailing) >= self.min_level
            ):
                if self._q.full():
                    self._q.get_nowait()
                self._q.put_nowait((trailing, ev_rate, False, False))

    async def run(self, *, retry_s: float = 0.5, max_retry_s: float = 10.0) -> None:
        """Listen until cancelled, reopening the microphone whenever it goes away."""
        worker = asyncio.create_task(self.transcripts())
        partial_worker = asyncio.create_task(self.partials()) if self.on_partial is not None else None
        wake_worker = asyncio.create_task(self.wake_loop()) if self.wakeword is not None else None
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
                self._partial_slot = None
                self.on_level(0.0)
                self.on_problem(f"{reason}; reconnecting")
                await asyncio.sleep(delay)
                delay = min(delay * 2, max_retry_s)
        finally:
            worker.cancel()
            tasks = [worker]
            if partial_worker is not None:
                partial_worker.cancel()
                tasks.append(partial_worker)
            if wake_worker is not None:
                wake_worker.cancel()
                tasks.append(wake_worker)
            await asyncio.gather(*tasks, return_exceptions=True)
