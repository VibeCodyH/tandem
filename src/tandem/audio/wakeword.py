"""Ultra-low-RAM (~5 MB) wake-word detector & single-breath command splitter.

Enables hands-free wake-from-sleep ("Hey Tandem, open YouTube") at <15 MB RAM:
- Uses `sherpa-onnx` `KeywordSpotter` in a warm subprocess (`wake_worker.py`)
  so the 1 GB Parakeet model can unload during sleep and cloud-STT users can
  sleep without streaming room audio to the cloud.
- Keeps a rolling audio buffer and slices cleanly at the keyword end timestamp
  (`slice_after_wake`) so a user can say the wake word and command in one
  continuous breath without pausing.
- Also provides pure-Python `split_single_breath_wake(transcript)` so single-
  breath wake commands work immediately even with Parakeet wake-up!
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re

from .stt import ParakeetLocalTranscription

DEFAULT_WAKE_MODEL = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
DEFAULT_WAKE_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/kws-models/"
    f"{DEFAULT_WAKE_MODEL}.tar.bz2"
)
DEFAULT_WAKE_KEYWORDS = ["HEY TANDEM", "WAKE UP TANDEM", "TANDEM WAKE UP"]

# Wake phrases anchored strictly to the START of an utterance so mid-sentence
# TV/room chatter ("...after the break wake up to...") never wakes Tandem.
_WAKE_PREFIX = re.compile(
    r"^(?:(?:hey|ok|okay)\s+tandem|tandem\s+wake\s+up|wake\s+up\s+tandem|"
    r"tandem\s+wake|wake\s+up|start\s+listening)\b[\s,.:!?]*(.*)$",
    re.I,
)


def split_single_breath_wake(transcript: str) -> tuple[bool, str]:
    """Split a wake utterance into `(woke, trailing_command)`.

    Examples:
      - "wake up" -> (True, "")
      - "Hey Tandem, open YouTube" -> (True, "open YouTube")
      - "wake up tandem scroll down" -> (True, "scroll down")
      - "and coming up after the break wake up to" -> (False, "")
    """
    raw = (transcript or "").strip()
    if not raw:
        return False, ""
    m = _WAKE_PREFIX.match(raw)
    if not m:
        return False, ""
    rest = m.group(1).strip()
    # "wake up" alone wakes; "wake up to ..." is likely room news chatter unless addressed as Tandem.
    prefix_low = raw[: m.start(1)].lower()
    if rest and "tandem" not in prefix_low:
        # Require explicit "Tandem" address for single-breath chained commands so
        # accidental phrases like "wake up early tomorrow" stay ignored while asleep.
        return False, ""
    return True, rest


def slice_after_wake(
    buffer_pcm: bytes,
    rate: int,
    wake_end_s: float,
    *,
    keep_lead_s: float = 0.04,
) -> bytes:
    """Slice mono PCM16LE audio right after the wake keyword end timestamp."""
    if not buffer_pcm or rate <= 0:
        return b""
    cut_s = max(0.0, float(wake_end_s) - max(0.0, float(keep_lead_s)))
    cut_bytes = int(round(cut_s * rate)) * 2
    if cut_bytes >= len(buffer_pcm):
        return b""
    return buffer_pcm[cut_bytes:]


@dataclass
class WakeEvent:
    keyword: str
    end_s: float
    trailing_pcm: bytes = b""
    rate: int = 16000


class WakeWordDetector:
    """Low-RAM streaming wake-word detector backed by sherpa-onnx KeywordSpotter."""

    LOAD_TIMEOUT_S = 20.0
    REPLY_TIMEOUT_S = 5.0

    def __init__(
        self,
        model_dir: Path | str | None = None,
        *,
        keywords: list[str] | None = None,
        rate: int = 16000,
        buffer_s: float = 3.0,
    ) -> None:
        self._explicit_dir = Path(model_dir) if model_dir is not None else None
        self.keywords = list(keywords or DEFAULT_WAKE_KEYWORDS)
        self.rate = rate
        self._max_buf_bytes = int(max(1.0, buffer_s) * rate) * 2
        self._buf = bytearray()
        self._buf_offset_s = 0.0
        self._proc: asyncio.subprocess.Process | None = None
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._next_id = 0

    @classmethod
    def model_candidates(cls) -> list[Path]:
        out: list[Path] = []
        env = os.environ.get("TANDEM_WAKE_MODEL")
        if env:
            out.append(Path(env))
        models_root = Path.home() / ".local" / "share" / "tandem" / "models"
        if models_root.is_dir():
            for d in sorted(models_root.iterdir()):
                if d.is_dir() and "kws" in d.name.lower():
                    out.append(d)
        return out

    @classmethod
    def _valid_model_dir(cls, d: Path) -> bool:
        if not d.is_dir() or not (d / "tokens.txt").is_file():
            return False
        return bool(list(d.glob("encoder*.onnx")) and list(d.glob("decoder*.onnx")) and list(d.glob("joiner*.onnx")))

    @classmethod
    def find_model(cls) -> Path | None:
        for d in cls.model_candidates():
            if cls._valid_model_dir(d):
                return d
        return None

    @classmethod
    def is_available(cls) -> bool:
        return ParakeetLocalTranscription.find_python() is not None and cls.find_model() is not None

    def _loop_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._kill(self._proc)
            self._proc, self._loop, self._lock = None, loop, asyncio.Lock()
        return self._lock

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process | None) -> None:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def _start(self) -> asyncio.subprocess.Process:
        py = ParakeetLocalTranscription.find_python()
        model_dir = self._explicit_dir or self.find_model()
        if py is None or model_dir is None or not self._valid_model_dir(model_dir):
            raise RuntimeError("no wake-word model installed (run: tandem wake-setup)")
        proc = await asyncio.create_subprocess_exec(
            py,
            str(Path(__file__).with_name("wake_worker.py")),
            str(model_dir),
            "1",
            json.dumps(self.keywords),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            assert proc.stdout is not None
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=self.LOAD_TIMEOUT_S)
            hello = json.loads(line) if line else {"error": "wake worker exited while loading"}
            if not hello.get("ready"):
                raise RuntimeError(f"wake-word model failed to load: {hello.get('error')}")
        except BaseException:
            self._kill(proc)
            raise
        return proc

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            self._proc = await self._start()
        return self._proc

    async def warm(self) -> None:
        async with self._loop_lock():
            await self._ensure()

    async def reset(self) -> None:
        self._buf.clear()
        self._buf_offset_s = 0.0
        if self._proc is None or self._proc.returncode is not None:
            return
        async with self._loop_lock():
            if self._proc is None or self._proc.returncode is not None:
                return
            self._next_id += 1
            try:
                assert self._proc.stdin is not None and self._proc.stdout is not None
                self._proc.stdin.write((json.dumps({"id": self._next_id, "reset": True}) + "\n").encode("utf-8"))
                await self._proc.stdin.drain()
                await asyncio.wait_for(self._proc.stdout.readline(), timeout=self.REPLY_TIMEOUT_S)
            except Exception:
                self._kill(self._proc)
                self._proc = None

    async def feed(self, pcm: bytes, rate: int | None = None) -> WakeEvent | None:
        """Feed a mono PCM16LE chunk; returns `WakeEvent` when a wake phrase triggers."""
        if not pcm:
            return None
        sr = rate or self.rate
        self._buf.extend(pcm)
        if len(self._buf) > self._max_buf_bytes:
            drop = len(self._buf) - self._max_buf_bytes
            del self._buf[:drop]
            self._buf_offset_s += drop / float(max(1, sr * 2))

        async with self._loop_lock():
            proc = await self._ensure()
            self._next_id += 1
            req = {"id": self._next_id, "rate": sr, "bytes": len(pcm)}
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write((json.dumps(req) + "\n").encode("utf-8") + pcm)
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=self.REPLY_TIMEOUT_S)
                if not line:
                    raise ConnectionError("wake worker died")
            except (ConnectionError, TimeoutError):
                self._kill(self._proc)
                self._proc = None
                return None
            resp = json.loads(line.decode("utf-8"))
            kw = str(resp.get("keyword") or "").strip()
            if not kw:
                return None
            end_s = float(resp.get("end_s") or 0.0)
            rel_end_s = max(0.0, end_s - self._buf_offset_s)
            trailing = slice_after_wake(bytes(self._buf), sr, rel_end_s)
            self._buf.clear()
            self._buf_offset_s = 0.0
            return WakeEvent(keyword=kw, end_s=end_s, trailing_pcm=trailing, rate=sr)

    def close(self) -> None:
        self._kill(self._proc)
        self._proc = None
        self._buf.clear()
        self._buf_offset_s = 0.0
