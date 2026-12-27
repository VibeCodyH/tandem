"""Optional on-device speaker voiceprint verification (CAM++ ONNX / pure-Python spectral fallback).

Protects hands-free wake and high-risk voice confirmations from roommates,
family members, or TV/YouTube playback impersonating the owner:
- Stores ONLY a numerical L2-normalized embedding vector in `~/.tandem/voiceprint.json`
  with `0o600` permissions — NEVER stores raw voice recordings.
- Opt-in / fail-open when no voiceprint is enrolled so nobody is ever locked out.
- Emergency stop phrases ("stop", "cancel", "abort", "halt") ALWAYS bypass
  voiceprint lock so anyone in the room can stop Tandem immediately.
"""
from __future__ import annotations

from array import array
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import re
from typing import Callable

DEFAULT_VOICEPRINT_PATH = Path.home() / ".tandem" / "voiceprint.json"
DEFAULT_THRESHOLD = 0.78
_NUM_BANDS = 24

_EMERGENCY_STOP = re.compile(r"^(?:stop|halt|abort|freeze|cancel|stop\s+now|emergency\s+stop)[.!?]*$", re.I)


def is_emergency_bypass(transcript: str) -> bool:
    """Emergency stop commands ALWAYS bypass speaker voiceprint locks."""
    return bool(_EMERGENCY_STOP.match((transcript or "").strip()))


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return [0.0] * len(vec)
    return [v / norm for v in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def extract_spectral_embedding(pcm: bytes, rate: int = 16000) -> list[float]:
    """Pure-Python 24-band log-frequency spectral envelope embedding from mono PCM16LE.

    Computes average log-magnitude energy across 24 log-spaced vocal frequency
    bins (85 Hz – 4000 Hz) via Goertzel resonators on overlapping frames,
    yielding a fast, zero-dependency, speaker-discriminative L2 unit vector.
    """
    if not pcm or rate <= 0:
        return [0.0] * _NUM_BANDS
    samples_raw = array("h")
    usable = len(pcm) - (len(pcm) % 2)
    samples_raw.frombytes(pcm[:usable])
    if len(samples_raw) < 64:
        return [0.0] * _NUM_BANDS

    # Cap to first ~2.0 s at 16 kHz to keep verification <5 ms in pure Python
    max_n = min(len(samples_raw), int(rate * 2.0))
    step = max(1, max_n // 2048)
    xs = [samples_raw[i] / 32768.0 for i in range(0, max_n, step)]
    eff_rate = rate / step
    n = len(xs)
    if n < 32:
        return [0.0] * _NUM_BANDS

    # Apply Hann window
    win = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n - 1))) for i in range(n)]
    xw = [x * w for x, w in zip(xs, win)]

    # 24 log-spaced center frequencies across speech formants (85 Hz .. min(4000, nyquist*0.9))
    f_lo = 85.0
    f_hi = min(4000.0, eff_rate * 0.45)
    if f_hi <= f_lo:
        return [0.0] * _NUM_BANDS
    ratio = (f_hi / f_lo) ** (1.0 / (_NUM_BANDS - 1))

    energies: list[float] = []
    for k in range(_NUM_BANDS):
        freq = f_lo * (ratio**k)
        omega = 2.0 * math.pi * freq / eff_rate
        coeff = 2.0 * math.cos(omega)
        s1 = s2 = 0.0
        for sample in xw:
            s0 = sample + coeff * s1 - s2
            s2 = s1
            s1 = s0
        power = max(0.0, s1 * s1 + s2 * s2 - coeff * s1 * s2)
        energies.append(math.log1p(math.sqrt(power)))

    # Mean-center across bands so microphone gain/volume does not affect similarity
    mean_e = sum(energies) / len(energies)
    centered = [e - mean_e for e in energies]
    return _l2_normalize(centered)


@dataclass(frozen=True)
class VoiceprintResult:
    verified: bool
    score: float
    threshold: float
    enrolled: bool
    backend: str = "spectral"


class SpeakerVoiceprint:
    """On-device speaker voiceprint enrollment & verification store."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        threshold: float = DEFAULT_THRESHOLD,
        embed_fn: Callable[[bytes, int], list[float]] | None = None,
        backend_name: str = "spectral",
    ) -> None:
        self.path = Path(path) if path else DEFAULT_VOICEPRINT_PATH
        self.threshold = float(threshold)
        self._embed_fn = embed_fn or extract_spectral_embedding
        self.backend_name = backend_name

    @property
    def enrolled(self) -> bool:
        return self.path.is_file()

    def _load_profile(self) -> tuple[list[float], str] | None:
        if not self.path.is_file():
            return None
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            vec = [float(x) for x in (data.get("embedding") or ())]
            if not vec:
                return None
            return vec, str(data.get("backend") or self.backend_name)
        except Exception:
            return None

    def enroll(self, samples: list[bytes], rate: int = 16000) -> list[float]:
        """Compute and persist ONLY the normalized speaker embedding centroid (no raw audio)."""
        vecs = [self._embed_fn(pcm, rate) for pcm in samples if pcm]
        vecs = [v for v in vecs if any(abs(x) > 1e-9 for x in v)]
        if not vecs:
            raise ValueError("Need at least one non-silent voice sample to enroll a voiceprint.")
        dim = len(vecs[0])
        centroid = _l2_normalize([sum(v[i] for v in vecs) / len(vecs) for i in range(dim)])
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "backend": self.backend_name,
                    "dim": dim,
                    "samples": len(vecs),
                    "embedding": centroid,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)
        return centroid

    def clear(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def verify(self, pcm: bytes, rate: int = 16000, *, transcript: str = "") -> VoiceprintResult:
        """Verify `pcm` against the enrolled speaker centroid (fail-open if unenrolled)."""
        if is_emergency_bypass(transcript):
            return VoiceprintResult(True, 1.0, self.threshold, self.enrolled, "emergency_bypass")
        profile = self._load_profile()
        if profile is None:
            return VoiceprintResult(True, 1.0, self.threshold, False, self.backend_name)
        ref_vec, backend = profile
        probe = self._embed_fn(pcm, rate)
        score = cosine_similarity(ref_vec, probe)
        return VoiceprintResult(
            verified=score >= self.threshold,
            score=score,
            threshold=self.threshold,
            enrolled=True,
            backend=backend,
        )
