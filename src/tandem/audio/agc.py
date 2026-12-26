"""Adaptive microphone gain control (AGC), soft limiter, and digital-silence alert.

Designed for hands-free and physically disabled users with soft voices, far-field
desk mics, or wheelchair-mounted mics:
- Boosts quiet speech smoothly up to +24 dB without amplifying room noise/fans.
- Soft-knee tanh limiter prevents coughs/bumps from clipping into garbled ASR.
- Detects pure digital silence (hardware mute switch, wrong mic input, revoked
  OS permission) and notifies the UI once until real room signal returns.

Runs in pure Python stdlib (`array` + `math`) with an automatic NumPy fast-path
when NumPy is installed.
"""
from __future__ import annotations

import array
import math
from typing import Callable

try:
    import numpy as _np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional fast-path
    _np = None


def _db_to_lin(db: float) -> float:
    return 10.0 ** (db / 20.0)


class AdaptiveAGC:
    """Speech-safe boost-only adaptive gain controller with soft limiter & dead-mic detector.

    Never attenuates normal-level speech (`min_gain_db = 0.0`), holds gain steady
    across short inter-word pauses to prevent syllable pumping, boosts quiet/far-field
    voices smoothly up to +24 dB, and soft-limits sudden loud peaks via `tanh`.
    """

    def __init__(
        self,
        *,
        rate: int = 16000,
        target_dbfs: float = -18.0,
        noise_gate_dbfs: float = -54.0,
        min_gain_db: float = 0.0,
        max_gain_db: float = 24.0,
        attack_alpha: float = 0.14,
        release_alpha: float = 0.035,
        hold_s: float = 0.8,
        limiter_knee: float = 0.85,
        silence_alert_s: float = 5.0,
        silence_threshold: float = 1e-4,
        on_silence_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.rate = rate
        self.target_rms = _db_to_lin(target_dbfs)
        self.noise_gate_rms = _db_to_lin(noise_gate_dbfs)
        self.min_gain = _db_to_lin(min_gain_db)
        self.max_gain = _db_to_lin(max_gain_db)
        self.attack_alpha = attack_alpha
        self.release_alpha = release_alpha
        self.hold_s = max(0.0, float(hold_s))
        self.limiter_knee = max(0.5, min(0.98, limiter_knee))
        self.silence_alert_s = max(0.1, float(silence_alert_s))
        self.silence_threshold = silence_threshold
        self.on_silence_change = on_silence_change

        self.gain: float = 1.0
        self._rms_env: float = 0.0
        self._hold_rem_s: float = 0.0
        self._silent_s: float = 0.0
        self.is_digitally_silent: bool = False

    def reset(self) -> None:
        self.gain = 1.0
        self._rms_env = 0.0
        self._hold_rem_s = 0.0
        self._silent_s = 0.0
        if self.is_digitally_silent:
            self.is_digitally_silent = False
            if self.on_silence_change is not None:
                self.on_silence_change(False)

    def _update_silence(self, peak_norm: float, chunk_s: float) -> None:
        if peak_norm <= self.silence_threshold:
            self._silent_s += chunk_s
            if not self.is_digitally_silent and self._silent_s >= self.silence_alert_s:
                self.is_digitally_silent = True
                if self.on_silence_change is not None:
                    self.on_silence_change(True)
        else:
            self._silent_s = 0.0
            if self.is_digitally_silent:
                self.is_digitally_silent = False
                if self.on_silence_change is not None:
                    self.on_silence_change(False)

    def _update_gain(self, rms_norm: float, chunk_s: float) -> float:
        if rms_norm >= self.noise_gate_rms:
            # Track slow speech envelope (fast rise on loud vowels, slow fall on consonants)
            # so a quiet consonant onset never causes mid-word gain pumping.
            env_alpha = 0.35 if rms_norm > self._rms_env else 0.08
            self._rms_env = rms_norm if self._rms_env == 0.0 else (self._rms_env + env_alpha * (rms_norm - self._rms_env))
            self._hold_rem_s = self.hold_s
            desired = max(self.min_gain, min(self.max_gain, self.target_rms / max(self._rms_env, 1e-6)))
            alpha = self.attack_alpha if desired < self.gain else self.release_alpha
            self.gain += alpha * (desired - self.gain)
        else:
            # Hold steady during short inter-word pauses; gently relax to unity during long silence.
            if self._hold_rem_s > 0.0:
                self._hold_rem_s = max(0.0, self._hold_rem_s - chunk_s)
            else:
                self._rms_env *= 0.9
                self.gain += (self.release_alpha * 0.25) * (1.0 - self.gain)
        return self.gain

    def process(self, pcm: bytes, rate: int | None = None) -> bytes:
        """Normalize mono PCM16LE `pcm` via speech-safe AGC + soft limiter."""
        n_bytes = len(pcm) - (len(pcm) % 2)
        if n_bytes == 0:
            return pcm
        sr = rate or self.rate
        n_samples = n_bytes // 2
        chunk_s = n_samples / float(max(1, sr))

        if _np is not None:
            return self._process_numpy(pcm[:n_bytes], chunk_s)
        return self._process_stdlib(pcm[:n_bytes], chunk_s)

    def _process_numpy(self, pcm: bytes, chunk_s: float) -> bytes:
        np = _np
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        peak = float(np.max(np.abs(x)))
        self._update_silence(peak, chunk_s)
        if peak <= self.silence_threshold:
            return pcm
        rms = float(np.sqrt(np.mean(x * x)))
        g = self._update_gain(rms, chunk_s)
        y = x * g
        knee = self.limiter_knee
        headroom = 1.0 - knee
        over = np.abs(y) > knee
        if np.any(over):
            yo = y[over]
            y[over] = np.sign(yo) * (knee + headroom * np.tanh((np.abs(yo) - knee) / headroom))
        out = np.clip(np.rint(y * 32767.0), -32768.0, 32767.0).astype(np.int16)
        return out.tobytes()

    def _process_stdlib(self, pcm: bytes, chunk_s: float) -> bytes:
        samples = array.array("h")
        samples.frombytes(pcm)
        peak_raw = max((abs(s) for s in samples), default=0)
        peak = peak_raw / 32768.0
        self._update_silence(peak, chunk_s)
        if peak <= self.silence_threshold:
            return pcm
        rms = math.sqrt(sum(s * s for s in samples) / len(samples)) / 32768.0
        g = self._update_gain(rms, chunk_s)
        knee = self.limiter_knee
        headroom = 1.0 - knee
        scale = g / 32768.0
        out = array.array("h")
        for s in samples:
            y = s * scale
            ay = abs(y)
            if ay > knee:
                y = math.copysign(knee + headroom * math.tanh((ay - knee) / headroom), y)
            v = int(round(y * 32767.0))
            if v > 32767:
                v = 32767
            elif v < -32768:
                v = -32768
            out.append(v)
        return out.tobytes()
