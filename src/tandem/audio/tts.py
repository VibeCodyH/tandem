"""Streaming local neural TTS (sherpa-onnx Kokoro / Piper) & Windows SAPI fallback.

Features:
- Splits replies into short sentences (`chunk_sentences`) for low first-audio
  latency and instant chunk-level barge-in cancellation.
- Runs sherpa-onnx in a warm subprocess (`tts_worker.py`) using Tandem's
  `voice-venv`, keeping core Tandem lightweight with zero mandatory C++ deps.
- Streams synthesized mono PCM16LE chunks to the audio output while tapping each
  played slice into an optional callback (`on_playback_pcm`) so `EchoCanceller`
  can cancel Tandem's own voice on Linux, macOS, and Windows.
- Provides a safe native Windows `System.Speech` PowerShell command (passing
  spoken text via env var — never shell-interpolated) when no neural model is
  installed yet.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from typing import Callable

from .stt import ParakeetLocalTranscription

DEFAULT_TTS_MODEL = "vits-piper-en_US-lessac-medium"
DEFAULT_TTS_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/"
    f"{DEFAULT_TTS_MODEL}.tar.bz2"
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")
_CLAUSE_SPLIT = re.compile(r"(?<=[,;:])\s+")


def chunk_sentences(text: str, *, max_chars: int = 160) -> list[str]:
    """Split `text` into short speakable chunks for low-latency streaming & fast barge-in."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return []
    raw_parts = _SENTENCE_SPLIT.split(cleaned)
    out: list[str] = []
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= max_chars:
            out.append(part)
            continue
        buf = ""
        for clause in _CLAUSE_SPLIT.split(part):
            clause = clause.strip()
            if not clause:
                continue
            if buf and len(buf) + 1 + len(clause) > max_chars:
                out.append(buf)
                buf = clause
            else:
                buf = f"{buf} {clause}".strip() if buf else clause
        if buf:
            out.append(buf)
    return out


def windows_tts_command(text: str) -> tuple[list[str], dict[str, str]]:
    """Safe native Windows `System.Speech` invocation (text passed via env, never interpolated)."""
    ps = shutil.which("powershell") or shutil.which("pwsh") or "powershell"
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.Rate = 1; "
        "$s.Speak($env:TANDEM_TTS_TEXT)"
    )
    env = dict(os.environ)
    env["TANDEM_TTS_TEXT"] = text
    return [ps, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script], env


def _play_cmd_linux(rate: int) -> list[str] | None:
    if shutil.which("pw-play"):
        return ["pw-play", "--format", "s16", "--rate", str(rate), "--channels", "1", "--raw", "-"]
    if shutil.which("paplay"):
        return ["paplay", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw", "-"]
    return None


def play_pcm_interruptible(
    pcm: bytes,
    rate: int,
    stop_event: threading.Event,
    *,
    on_chunk: Callable[[bytes, int], None] | None = None,
    chunk_ms: int = 40,
) -> bool:
    """Play mono PCM16LE synchronously with chunk-level barge-in and optional AEC tap.

    Returns True if playback finished uninterrupted, False if cut short or unavailable.
    """
    if not pcm or stop_event.is_set():
        return False
    step = max(2, (rate * chunk_ms // 1000) * 2)

    # 1. Linux PipeWire / PulseAudio / ALSA direct PCM pipe
    if sys.platform == "linux":
        cmd = _play_cmd_linux(rate)
        if cmd is not None:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                assert proc.stdin is not None
                for i in range(0, len(pcm), step):
                    if stop_event.is_set():
                        proc.terminate()
                        return False
                    piece = pcm[i : i + step]
                    if on_chunk is not None:
                        on_chunk(piece, rate)
                    proc.stdin.write(piece)
                    proc.stdin.flush()
                proc.stdin.close()
                while proc.poll() is None:
                    if stop_event.is_set():
                        proc.terminate()
                        return False
                    stop_event.wait(0.02)
                return not stop_event.is_set()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
                return False
            finally:
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    # 2. Cross-platform `sounddevice` streaming (macOS / Windows / Linux fallback)
    try:
        import sounddevice as sd  # type: ignore[import-not-found]

        with sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16") as stream:
            for i in range(0, len(pcm), step):
                if stop_event.is_set():
                    stream.abort()
                    return False
                piece = pcm[i : i + step]
                if on_chunk is not None:
                    on_chunk(piece, rate)
                stream.write(piece)
        return not stop_event.is_set()
    except Exception:
        pass

    # 3. macOS `afplay` temp WAV fallback (zero extra packages)
    if sys.platform == "darwin" and shutil.which("afplay"):
        tmp_path: str | None = None
        proc = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tmp_path = tf.name
            with wave.open(tmp_path, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                wf.writeframes(pcm)
            if on_chunk is not None:
                on_chunk(pcm, rate)
            proc = subprocess.Popen(["afplay", tmp_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            while proc.poll() is None:
                if stop_event.is_set():
                    proc.terminate()
                    return False
                stop_event.wait(0.02)
            return not stop_event.is_set()
        except Exception:
            return False
        finally:
            if proc is not None:
                try:
                    proc.wait(timeout=0.4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    # 4. Windows built-in `winsound` fallback (zero extra packages)
    if sys.platform == "win32":
        try:
            import io
            import winsound  # type: ignore[import-not-found]

            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(rate)
                wf.writeframes(pcm)
            if on_chunk is not None:
                on_chunk(pcm, rate)
            dur_s = len(pcm) / float(max(1, rate * 2))
            winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY | winsound.SND_ASYNC)
            deadline = time.monotonic() + dur_s + 0.05
            while time.monotonic() < deadline:
                if stop_event.is_set():
                    winsound.PlaySound(None, winsound.SND_PURGE)
                    return False
                stop_event.wait(0.02)
            return not stop_event.is_set()
        except Exception:
            return False

    return False


class LocalNeuralTTS:
    """Warm subprocess local neural TTS via sherpa-onnx (Kokoro or Piper VITS)."""

    LOAD_TIMEOUT_S = 30.0
    SYNTH_TIMEOUT_S = 15.0

    def __init__(self, model_dir: Path | str | None = None, *, speed: float = 1.0, sid: int = 0) -> None:
        self._explicit_dir = Path(model_dir) if model_dir is not None else None
        self.speed = float(speed)
        self.sid = int(sid)
        self.sample_rate = 22050
        self.engine = ""
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    @classmethod
    def model_candidates(cls) -> list[Path]:
        out: list[Path] = []
        env = os.environ.get("TANDEM_TTS_MODEL")
        if env:
            out.append(Path(env))
        models_root = Path.home() / ".local" / "share" / "tandem" / "models"
        if models_root.is_dir():
            for d in sorted(models_root.iterdir()):
                if d.is_dir() and (d.name.startswith(("kokoro-", "vits-piper-")) or (d / "voices.bin").is_file()):
                    out.append(d)
        return out

    @classmethod
    def _valid_model_dir(cls, d: Path) -> bool:
        if not d.is_dir() or not (d / "tokens.txt").is_file():
            return False
        return (d / "model.onnx").is_file() or any(d.glob("*.onnx"))

    @classmethod
    def find_model(cls) -> Path | None:
        for d in cls.model_candidates():
            if cls._valid_model_dir(d):
                return d
        return None

    @classmethod
    def is_available(cls) -> bool:
        return ParakeetLocalTranscription.find_python() is not None and cls.find_model() is not None

    def _start(self) -> subprocess.Popen:
        py = ParakeetLocalTranscription.find_python()
        model_dir = self._explicit_dir or self.find_model()
        if py is None or model_dir is None or not self._valid_model_dir(model_dir):
            raise RuntimeError("no local neural TTS model installed (run: tandem tts-setup)")
        threads = max(1, min(4, (os.cpu_count() or 4) // 2))
        proc = subprocess.Popen(
            [py, str(Path(__file__).with_name("tts_worker.py")), str(model_dir), str(threads)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline()
        hello = json.loads(line.decode("utf-8")) if line else {"error": "TTS worker exited while loading"}
        if not hello.get("ready"):
            self._kill(proc)
            raise RuntimeError(f"local TTS failed to load: {hello.get('error')}")
        self.sample_rate = int(hello.get("sample_rate") or 22050)
        self.engine = str(hello.get("engine") or "")
        return proc

    @staticmethod
    def _kill(proc: subprocess.Popen | None) -> None:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def _ensure(self) -> subprocess.Popen:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = self._start()
        return self._proc

    def synthesize(self, text: str, *, speed: float | None = None, sid: int | None = None) -> tuple[bytes, int]:
        """Synthesize `text` to `(mono PCM16LE bytes, sample_rate)`."""
        clean = (text or "").strip()
        if not clean:
            return b"", self.sample_rate
        with self._lock:
            for attempt in (1, 2):
                proc = self._ensure()
                self._next_id += 1
                req = {
                    "id": self._next_id,
                    "text": clean,
                    "sid": self.sid if sid is None else int(sid),
                    "speed": self.speed if speed is None else float(speed),
                }
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write((json.dumps(req) + "\n").encode("utf-8"))
                    proc.stdin.flush()
                    hdr_line = proc.stdout.readline()
                    if not hdr_line:
                        raise ConnectionError("TTS worker closed stdout")
                    hdr = json.loads(hdr_line.decode("utf-8"))
                    if hdr.get("error"):
                        raise RuntimeError(str(hdr["error"]))
                    n_bytes = int(hdr.get("bytes", 0))
                    rate = int(hdr.get("rate") or self.sample_rate)
                    pcm = proc.stdout.read(n_bytes) if n_bytes > 0 else b""
                    if len(pcm) != n_bytes:
                        raise ConnectionError("truncated PCM from TTS worker")
                    return pcm, rate
                except (ConnectionError, OSError):
                    self._kill(self._proc)
                    self._proc = None
                    if attempt == 2:
                        raise RuntimeError("local TTS worker stopped responding") from None
        raise AssertionError("unreachable")

    def close(self) -> None:
        with self._lock:
            self._kill(self._proc)
            self._proc = None
