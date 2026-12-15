"""Audio sources yielding mono PCM16 chunks: WAV files (real-time paced or fast)
and the live microphone (PipeWire `pw-record`, PulseAudio `parec`, ALSA `arecord`,
or `sounddevice`). Also includes lightweight PCM playback and optional TTS."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import subprocess
import sys
import wave
from pathlib import Path
from typing import AsyncIterator

CHUNK_MS = 30


def read_wav(path: str | Path) -> tuple[bytes, int]:
    """Return (mono PCM16LE bytes, sample_rate)."""
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit PCM WAV is supported")
        rate = w.getframerate()
        ch = w.getnchannels()
        data = w.readframes(w.getnframes())
    if ch == 1:
        return data, rate
    samples = array.array("h")
    samples.frombytes(data)
    mono = array.array("h", (sum(samples[i : i + ch]) // ch for i in range(0, len(samples), ch)))
    return mono.tobytes(), rate


def write_wav(path: str | Path, pcm: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    """Linear resampling of mono PCM16, good enough for speech."""
    if src == dst:
        return pcm
    s = array.array("h")
    s.frombytes(pcm)
    n = int(len(s) * dst / src)
    out = array.array("h", [0] * n)
    for i in range(n):
        pos = i * src / dst
        j = int(pos)
        frac = pos - j
        a = s[j] if j < len(s) else 0
        b = s[j + 1] if j + 1 < len(s) else a
        out[i] = int(a + (b - a) * frac)
    return out.tobytes()


def pcm_rms(pcm: bytes) -> float:
    """Return normalized RMS level in [0.0, 1.0] for mono PCM16LE."""
    if len(pcm) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    return min(1.0, math.sqrt(mean_sq) / 16000.0)


async def wav_chunks(path: str | Path, realtime: bool = True, chunk_ms: int = CHUNK_MS) -> AsyncIterator[tuple[bytes, int]]:
    pcm, rate = read_wav(path)
    step = rate * chunk_ms // 1000 * 2
    for i in range(0, len(pcm), step):
        if realtime:
            await asyncio.sleep(chunk_ms / 1000)
        yield pcm[i : i + step], rate


def _linux_mic_cmd(rate: int, device: str | None = None) -> list[str] | None:
    if shutil.which("pw-record"):
        cmd = ["pw-record", "--format", "s16", "--rate", str(rate), "--channels", "1", "--raw"]
        if device:
            cmd.extend(["--target", device])
        cmd.append("-")
        return cmd
    if shutil.which("parec"):
        cmd = ["parec", "--format=s16le", f"--rate={rate}", "--channels=1", "--raw"]
        if device:
            cmd.extend(["--device", device])
        return cmd
    if shutil.which("arecord"):
        cmd = ["arecord", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw"]
        if device:
            cmd.extend(["-D", device])
        cmd.append("-")
        return cmd
    return None


async def mic_chunks(
    rate: int = 16000,
    chunk_ms: int = CHUNK_MS,
    device: str | None = None,
) -> AsyncIterator[tuple[bytes, int]]:
    """Live microphone stream yielding (mono PCM16LE bytes, sample_rate).

    On Linux uses PipeWire `pw-record` (or `parec`/`arecord`) with zero extra
    Python dependencies; falls back to `sounddevice`.
    """
    chunk_bytes = rate * chunk_ms // 1000 * 2
    if sys.platform != "darwin":
        cmd = _linux_mic_cmd(rate, device=device)
        if cmd is not None:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                assert proc.stdout is not None
                buf = bytearray()
                while True:
                    data = await proc.stdout.read(chunk_bytes)
                    if not data:
                        break
                    buf.extend(data)
                    while len(buf) >= chunk_bytes:
                        yield bytes(buf[:chunk_bytes]), rate
                        del buf[:chunk_bytes]
            finally:
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            return

    try:
        import sounddevice as sd
    except ImportError as exc:  # pragma: no cover - optional
        raise RuntimeError(
            "live mic needs PipeWire (pw-record) on Linux or the voice extra: pip install 'freefall[voice]'"
        ) from exc
    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue()

    def cb(indata, frames, t, status):  # pragma: no cover - needs hardware
        loop.call_soon_threadsafe(q.put_nowait, bytes(indata))

    blocksize = rate * chunk_ms // 1000
    with sd.RawInputStream(samplerate=rate, channels=1, dtype="int16", blocksize=blocksize, callback=cb):
        while True:
            yield await q.get(), rate


def list_linux_audio_sources() -> list[tuple[str, str]]:
    """Return [(source_id, description)] of non-monitor PipeWire/PulseAudio microphones."""
    if not shutil.which("pactl"):
        return []
    try:
        r = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=2.0, check=False)
        if r.returncode != 0:
            return []
        out = []
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and not parts[1].endswith(".monitor"):
                out.append((parts[1], parts[1]))
        return out
    except Exception:
        return []


async def play_pcm(pcm: bytes, rate: int = 24000) -> None:
    """Play mono PCM16LE bytes asynchronously via PipeWire/PulseAudio/ALSA."""
    if not pcm:
        return
    cmd = None
    if shutil.which("pw-play"):
        cmd = ["pw-play", "--format", "s16", "--rate", str(rate), "--channels", "1", "--raw", "-"]
    elif shutil.which("paplay"):
        cmd = ["paplay", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1"]
    elif shutil.which("aplay"):
        cmd = ["aplay", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw", "-"]
    if not cmd:
        return
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await proc.communicate(pcm)
    except Exception:
        if proc.returncode is None:
            proc.kill()


def speak_text(text: str) -> None:
    """Best-effort non-blocking local TTS for short agent replies."""
    clean = (text or "").strip()
    if not clean:
        return
    if shutil.which("spd-say"):
        subprocess.Popen(["spd-say", clean], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif shutil.which("espeak-ng"):
        subprocess.Popen(["espeak-ng", "-s", "175", clean], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
