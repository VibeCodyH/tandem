"""Energy VAD with adaptive noise floor and hangover. Pure Python."""
from __future__ import annotations

import array
from collections import deque
import math
from dataclasses import dataclass, field


def rms_dbfs(pcm: bytes) -> float:
    s = array.array("h")
    s.frombytes(pcm[: len(pcm) // 2 * 2])
    if not s:
        return -120.0
    acc = sum(x * x for x in s) / len(s)
    if acc <= 0:
        return -120.0
    return 20 * math.log10(math.sqrt(acc) / 32768.0)


@dataclass
class VADEvent:
    kind: str  # start | speech | end
    pcm: bytes = b""  # whole utterance so far (speech) or final (end)
    t: float = 0.0  # seconds since stream start
    silent_ms: int = 0  # how much of the end of `pcm` is silence


@dataclass
class EnergyVAD:
    rate: int = 16000
    margin_db: float = 12.0  # above the noise floor
    min_db: float = -45.0  # absolute floor for speech
    start_ms: int = 90  # speech needed to open
    hangover_ms: int = 500  # silence needed to close
    max_utterance_s: float = 20.0
    noise_db: float = -60.0
    _voiced_ms: int = 0
    _silent_ms: int = 0
    _active: bool = False
    _buf: bytearray = field(default_factory=bytearray)
    _pre: list[bytes] = field(default_factory=list)
    _t: float = 0.0
    _recent: deque = field(default_factory=lambda: deque(maxlen=100))  # last ~3 s of levels

    def _track_noise(self, db: float, voiced: bool) -> None:
        """Follow the room. Speech always has gaps, so if even the quietest part
        of the last few seconds is loud, that is a fan or music, not a voice.
        Without this a noise that starts suddenly counts as speech forever."""
        self._recent.append(db)
        if not voiced and not self._active:
            self.noise_db = 0.95 * self.noise_db + 0.05 * db
        elif len(self._recent) == self._recent.maxlen:
            quiet = sorted(self._recent)[len(self._recent) // 10]
            if quiet > self.noise_db:
                self.noise_db = quiet

    def feed(self, pcm: bytes) -> list[VADEvent]:
        ms = int(len(pcm) / 2 / self.rate * 1000)
        self._t += ms / 1000
        db = rms_dbfs(pcm)
        voiced = db > max(self.min_db, self.noise_db + self.margin_db)
        self._track_noise(db, voiced)
        out: list[VADEvent] = []
        if not self._active:
            self._pre = (self._pre + [pcm])[-12:]
            self._voiced_ms = self._voiced_ms + ms if voiced else 0
            if self._voiced_ms >= self.start_ms:
                self._active = True
                self._silent_ms = 0
                self._buf = bytearray(b"".join(self._pre))
                out.append(VADEvent("start", t=self._t))
            return out
        self._buf.extend(pcm)
        self._silent_ms = 0 if voiced else self._silent_ms + ms
        out.append(VADEvent("speech", bytes(self._buf), self._t))
        if self._silent_ms >= self.hangover_ms or len(self._buf) / 2 / self.rate >= self.max_utterance_s:
            out.append(VADEvent("end", bytes(self._buf), self._t, self._silent_ms))
            self._active = False
            self._voiced_ms = 0
            self._buf = bytearray()
            self._pre = []
        return out

    def reset(self) -> None:
        """Drop any in-progress utterance/pre-roll after a command or TTS mute window."""
        self._active = False
        self._voiced_ms = 0
        self._silent_ms = 0
        self._buf = bytearray()
        self._pre = []

    def flush(self) -> list[VADEvent]:
        if self._active and self._buf:
            self._active = False
            pcm, self._buf = bytes(self._buf), bytearray()
            return [VADEvent("end", pcm, self._t)]
        return []
