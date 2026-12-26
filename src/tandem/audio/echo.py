"""Software acoustic echo canceller (partitioned-block FDAF + two-filter shadow copy).

Cancels Tandem's own spoken TTS / Live-mode output from the microphone signal
across Linux, macOS, and Windows with zero external audio daemons or C++ build
dependencies:
- Overlap-save partitioned-block frequency-domain adaptive filter (PBFDAF):
  block size 256 samples (16 ms at 16 kHz), FFT size 512, 12 partitions (~192 ms
  room impulse tail).
- Two-filter architecture (main + shadow): the shadow filter adapts fast via
  normalized frequency-domain NLMS and is copied into the main filter only when
  it outperforms the main filter during active far-end playback — keeping the
  main filter rock-solid during user double-talk ("stop" / "confirm" / "no")
  and instantly recovering if the shadow diverges.
- Uses NumPy FFT when installed (~0.2 ms/block) with a pure-Python radix-2 FFT
  fallback so every platform and CI environment works out of the box.
"""
from __future__ import annotations

import array
import cmath
from collections import deque
import math
import threading

from .sources import resample

try:
    import numpy as _np  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional fast-path
    _np = None


# ------------------------------------------- pure-Python radix-2 FFT fallback
_TWIDDLE_CACHE: dict[int, tuple[list[complex], list[complex]]] = {}


def _twiddles(n: int) -> tuple[list[complex], list[complex]]:
    cached = _TWIDDLE_CACHE.get(n)
    if cached is not None:
        return cached
    fwd = [cmath.exp(-2j * math.pi * k / n) for k in range(n // 2)]
    inv = [cmath.exp(2j * math.pi * k / n) for k in range(n // 2)]
    _TWIDDLE_CACHE[n] = (fwd, inv)
    return fwd, inv


def _fft_py(vec: list[complex], *, inverse: bool = False) -> list[complex]:
    n = len(vec)
    a = list(vec)
    # Bit-reversal permutation
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    fwd, inv = _twiddles(n)
    tw = inv if inverse else fwd
    length = 2
    while length <= n:
        half = length >> 1
        step = n // length
        for i in range(0, n, length):
            for k in range(half):
                u = a[i + k]
                v = a[i + k + half] * tw[k * step]
                a[i + k] = u + v
                a[i + k + half] = u - v
        length <<= 1
    if inverse:
        scale = 1.0 / n
        return [x * scale for x in a]
    return a


def _rfft_py(real_samples: list[float]) -> list[complex]:
    full = _fft_py([complex(v, 0.0) for v in real_samples], inverse=False)
    return full[: len(real_samples) // 2 + 1]


def _irfft_py(bins: list[complex], n: int) -> list[float]:
    full = list(bins) + [bins[k].conjugate() for k in range(len(bins) - 2, 0, -1)]
    out = _fft_py(full, inverse=True)
    return [v.real for v in out[:n]]


class EchoCanceller:
    """Full-duplex partitioned-block FDAF acoustic echo canceller (16 kHz mono PCM16LE)."""

    def __init__(
        self,
        *,
        rate: int = 16000,
        block_size: int = 256,
        partitions: int = 12,
        mu: float = 0.45,
        eps: float = 1e-6,
        power_smooth: float = 0.85,
        ref_energy_floor: float = 1e-6,
        max_ref_s: float = 2.0,
    ) -> None:
        if block_size & (block_size - 1) != 0 or block_size < 32:
            raise ValueError("block_size must be a power of two >= 32")
        self.rate = rate
        self.block_size = block_size
        self.fft_size = block_size * 2
        self.n_bins = block_size + 1
        self.partitions = max(1, int(partitions))
        self.mu = float(mu)
        self.eps = float(eps)
        self.power_smooth = float(power_smooth)
        self.ref_energy_floor = float(ref_energy_floor)
        self._max_ref_samples = int(max(0.5, max_ref_s) * rate)
        self._lock = threading.Lock()

        self._ref_queue: deque[float] = deque()
        self._mic_in: list[float] = []
        self._mic_out: list[float] = []
        self._ref_prev = [0.0] * block_size
        self._active_blocks = 0
        self._use_numpy = _np is not None

        if self._use_numpy:
            np = _np
            self._X_np = np.zeros((self.partitions, self.n_bins), dtype=np.complex64)
            self._W_main_np = np.zeros((self.partitions, self.n_bins), dtype=np.complex64)
            self._W_shadow_np = np.zeros((self.partitions, self.n_bins), dtype=np.complex64)
            self._power_np = np.full(self.n_bins, self.eps, dtype=np.float32)
            self._ref_prev_np = np.zeros(block_size, dtype=np.float32)
        else:
            self._X_py = [[0j] * self.n_bins for _ in range(self.partitions)]
            self._W_main_py = [[0j] * self.n_bins for _ in range(self.partitions)]
            self._W_shadow_py = [[0j] * self.n_bins for _ in range(self.partitions)]
            self._power_py = [self.eps] * self.n_bins

    @property
    def active(self) -> bool:
        """True while far-end reference audio (or its reverb tail) is being cancelled."""
        with self._lock:
            return len(self._ref_queue) > 0 or self._active_blocks > 0

    def reset(self) -> None:
        """Clear filter weights and buffered audio."""
        with self._lock:
            self._ref_queue.clear()
            self._mic_in.clear()
            self._mic_out.clear()
            self._active_blocks = 0
            if self._use_numpy:
                self._X_np.fill(0)
                self._W_main_np.fill(0)
                self._W_shadow_np.fill(0)
                self._power_np.fill(self.eps)
                self._ref_prev_np.fill(0)
            else:
                self._ref_prev = [0.0] * self.block_size
                self._X_py = [[0j] * self.n_bins for _ in range(self.partitions)]
                self._W_main_py = [[0j] * self.n_bins for _ in range(self.partitions)]
                self._W_shadow_py = [[0j] * self.n_bins for _ in range(self.partitions)]
                self._power_py = [self.eps] * self.n_bins

    def clear_reference(self) -> None:
        """Drop queued playback reference audio after barge-in/hush while keeping learned room weights."""
        with self._lock:
            self._ref_queue.clear()

    def feed_reference(self, pcm: bytes, rate: int | None = None) -> None:
        """Feed outgoing TTS / Live-mode mono PCM16LE playback audio into the reference buffer."""
        if not pcm:
            return
        sr = rate or self.rate
        if sr != self.rate:
            pcm = resample(pcm, sr, self.rate)
        n_bytes = len(pcm) - (len(pcm) % 2)
        if n_bytes == 0:
            return
        samples = array.array("h")
        samples.frombytes(pcm[:n_bytes])
        inv = 1.0 / 32768.0
        with self._lock:
            self._ref_queue.extend(s * inv for s in samples)
            excess = len(self._ref_queue) - self._max_ref_samples
            for _ in range(max(0, excess)):
                self._ref_queue.popleft()

    def _pop_ref_block(self) -> tuple[list[float], bool]:
        b = self.block_size
        if not self._ref_queue:
            return [0.0] * b, False
        take = min(b, len(self._ref_queue))
        block = [self._ref_queue.popleft() for _ in range(take)]
        if take < b:
            block.extend([0.0] * (b - take))
        return block, True

    def _process_block_numpy(self, mic_block: list[float], ref_block: list[float], has_ref: bool) -> list[float]:
        np = _np
        b = self.block_size
        n = self.fft_size
        d = np.asarray(mic_block, dtype=np.float32)
        x_cur = np.asarray(ref_block, dtype=np.float32)

        ref_energy = float(np.dot(x_cur, x_cur)) / b
        if has_ref and ref_energy > self.ref_energy_floor:
            self._active_blocks = self.partitions + 2
        elif self._active_blocks > 0:
            self._active_blocks -= 1

        if self._active_blocks <= 0:
            self._ref_prev_np = x_cur
            return mic_block

        # Overlap-save far-end frame: [prev_block, cur_block]
        x_frame = np.concatenate([self._ref_prev_np, x_cur])
        self._ref_prev_np = x_cur
        X_new = np.fft.rfft(x_frame).astype(np.complex64)

        # Shift partition delay line
        self._X_np[1:] = self._X_np[:-1]
        self._X_np[0] = X_new

        # Main and shadow filter outputs (keep last b samples)
        Y_main = np.sum(self._W_main_np * self._X_np, axis=0)
        y_main = np.fft.irfft(Y_main, n=n)[b:].astype(np.float32)
        e_main = d - y_main

        Y_shadow = np.sum(self._W_shadow_np * self._X_np, axis=0)
        y_shadow = np.fft.irfft(Y_shadow, n=n)[b:].astype(np.float32)
        e_shadow = d - y_shadow

        # Per-bin smoothed far-end power across all partitions
        inst_power = np.sum(np.abs(self._X_np) ** 2, axis=0).astype(np.float32)
        self._power_np = self.power_smooth * self._power_np + (1.0 - self.power_smooth) * inst_power

        # Update shadow filter via constrained overlap-save PBFDAF NLMS
        e_pad = np.concatenate([np.zeros(b, dtype=np.float32), e_shadow])
        E_shadow = np.fft.rfft(e_pad).astype(np.complex64)
        step = (self.mu / (self._power_np + self.eps)).astype(np.float32)
        grad = np.conj(self._X_np) * (E_shadow * step)[None, :]
        # Enforce linear convolution constraint (zero second half of impulse response)
        g_time = np.fft.irfft(grad, n=n, axis=1)
        g_time[:, b:] = 0.0
        self._W_shadow_np += np.fft.rfft(g_time, n=n, axis=1).astype(np.complex64)

        # Two-filter shadow logic: copy shadow -> main when shadow wins; reset on divergence
        e_mic = float(np.dot(d, d)) + 1e-9
        err_main = float(np.dot(e_main, e_main))
        err_shadow = float(np.dot(e_shadow, e_shadow))

        if err_shadow < 0.85 * err_main and err_shadow < 0.95 * e_mic:
            self._W_main_np[:] = self._W_shadow_np
            out = e_shadow
        elif err_shadow > 2.0 * e_mic and err_shadow > 2.0 * err_main:
            self._W_shadow_np[:] = self._W_main_np
            out = e_main
        else:
            out = e_main if err_main <= err_shadow else e_shadow

        # Never amplify beyond mic energy during far-end convergence hiccups
        out_e = float(np.dot(out, out))
        if out_e > 1.5 * e_mic:
            out = d
        return out.tolist()

    def _process_block_py(self, mic_block: list[float], ref_block: list[float], has_ref: bool) -> list[float]:
        b = self.block_size
        n = self.fft_size
        nb = self.n_bins

        ref_energy = sum(v * v for v in ref_block) / b
        if has_ref and ref_energy > self.ref_energy_floor:
            self._active_blocks = self.partitions + 2
        elif self._active_blocks > 0:
            self._active_blocks -= 1

        if self._active_blocks <= 0:
            self._ref_prev = list(ref_block)
            return mic_block

        x_frame = self._ref_prev + ref_block
        self._ref_prev = list(ref_block)
        X_new = _rfft_py(x_frame)

        self._X_py = [X_new] + self._X_py[:-1]

        Y_main = [0j] * nb
        Y_shadow = [0j] * nb
        inst_power = [0.0] * nb
        for p in range(self.partitions):
            Xp = self._X_py[p]
            Wm = self._W_main_py[p]
            Ws = self._W_shadow_py[p]
            for k in range(nb):
                xk = Xp[k]
                Y_main[k] += Wm[k] * xk
                Y_shadow[k] += Ws[k] * xk
                inst_power[k] += xk.real * xk.real + xk.imag * xk.imag

        y_main = _irfft_py(Y_main, n)[b:]
        y_shadow = _irfft_py(Y_shadow, n)[b:]
        e_main = [mic_block[i] - y_main[i] for i in range(b)]
        e_shadow = [mic_block[i] - y_shadow[i] for i in range(b)]

        ps = self.power_smooth
        for k in range(nb):
            self._power_py[k] = ps * self._power_py[k] + (1.0 - ps) * inst_power[k]

        E_shadow = _rfft_py([0.0] * b + e_shadow)
        scaled_E = [E_shadow[k] * (self.mu / (self._power_py[k] + self.eps)) for k in range(nb)]
        for p in range(self.partitions):
            Xp = self._X_py[p]
            grad = [Xp[k].conjugate() * scaled_E[k] for k in range(nb)]
            g_time = _irfft_py(grad, n)[:b] + [0.0] * b
            dW = _rfft_py(g_time)
            Ws = self._W_shadow_py[p]
            for k in range(nb):
                Ws[k] += dW[k]

        e_mic = sum(v * v for v in mic_block) + 1e-9
        err_main = sum(v * v for v in e_main)
        err_shadow = sum(v * v for v in e_shadow)

        if err_shadow < 0.85 * err_main and err_shadow < 0.95 * e_mic:
            self._W_main_py = [list(row) for row in self._W_shadow_py]
            out = e_shadow
        elif err_shadow > 2.0 * e_mic and err_shadow > 2.0 * err_main:
            self._W_shadow_py = [list(row) for row in self._W_main_py]
            out = e_main
        else:
            out = e_main if err_main <= err_shadow else e_shadow

        if sum(v * v for v in out) > 1.5 * e_mic:
            out = mic_block
        return out

    def process(self, pcm: bytes, rate: int | None = None) -> bytes:
        """Remove far-end echo from a mono PCM16LE microphone chunk.

        Preserves exact chunk length (returns `len(pcm)` bytes) using an internal
        block buffer so 30 ms VAD frames (480 samples) align seamlessly with 256-sample
        FFT blocks.
        """
        n_bytes = len(pcm) - (len(pcm) % 2)
        if n_bytes == 0:
            return pcm
        sr = rate or self.rate
        work_pcm = resample(pcm[:n_bytes], sr, self.rate) if sr != self.rate else pcm[:n_bytes]
        samples = array.array("h")
        samples.frombytes(work_pcm)
        n_want = len(samples)
        inv = 1.0 / 32768.0

        with self._lock:
            # Fast pass-through when completely idle (zero latency, zero coloration)
            if not self._ref_queue and self._active_blocks <= 0 and not self._mic_in and not self._mic_out:
                return pcm

            self._mic_in.extend(s * inv for s in samples)
            while len(self._mic_in) >= self.block_size:
                mic_block = self._mic_in[: self.block_size]
                del self._mic_in[: self.block_size]
                ref_block, has_ref = self._pop_ref_block()
                if self._use_numpy:
                    cleaned = self._process_block_numpy(mic_block, ref_block, has_ref)
                else:
                    cleaned = self._process_block_py(mic_block, ref_block, has_ref)
                self._mic_out.extend(cleaned)

            if len(self._mic_out) >= n_want:
                ready = self._mic_out[:n_want]
                del self._mic_out[:n_want]
            else:
                # Pad initial 1-block startup latency with leading silence
                pad = n_want - len(self._mic_out)
                ready = [0.0] * pad + self._mic_out
                self._mic_out.clear()

        out_arr = array.array("h")
        for v in ready:
            iv = int(round(v * 32767.0))
            if iv > 32767:
                iv = 32767
            elif iv < -32768:
                iv = -32768
            out_arr.append(iv)
        out_bytes = out_arr.tobytes()
        if sr != self.rate:
            out_bytes = resample(out_bytes, self.rate, sr)
        return out_bytes
