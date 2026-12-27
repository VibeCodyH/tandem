"""Pluggable speech-to-text. Specs:

  auto                picks the first configured provider with an API key
  openai:<model>      OpenAI /v1/audio/transcriptions (e.g. gpt-4o-mini-transcribe)
  gemini:<model>      Google Gemini audio transcription (e.g. gemini-2.5-flash)
  mistral:<model>     Mistral /v1/audio/transcriptions (e.g. voxtral-mini-latest)
  groq:<model>        Groq / OpenAI-compatible transcription endpoint
  openai-compatible:<model>  local Whisper / Faster-Whisper / Speaches server
  parakeet:local      offline Parakeet model in a warm worker process
  fake:<text>         returns fixed text (tests)
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import time
import wave
from typing import Protocol

import httpx

from ..config import Config, split_spec
from ..providers._http import client


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


class OpenAITranscription:
    def __init__(self, model: str, api_key: str | None, base_url: str, vendor: str = "openai"):
        self.model = model
        self.name = f"{vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key and self.name.split(":")[0] not in {"openai-compatible", "ollama", "lmstudio", "vllm"}:
            raise RuntimeError(f"no API key for STT {self.name}")
        t0 = time.perf_counter()
        headers = {"authorization": f"Bearer {self._key}"} if self._key else {}
        form_data: dict[str, str] = {"model": self.model, "response_format": "json"}
        lang = os.environ.get("TANDEM_STT_LANGUAGE", "en").strip()
        if lang and lang.lower() != "auto":
            form_data["language"] = lang
        resp = await client(self.base_url).post(
            f"{self.base_url}/audio/transcriptions",
            headers=headers,
            data=form_data,
            files={"file": ("audio.wav", pcm_to_wav(pcm, rate), "audio/wav")},
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {resp.text[:200]}")
        return (resp.json().get("text") or "").strip()


class GeminiTranscription:
    """Transcribe speech with any Gemini model using only GEMINI_API_KEY."""

    def __init__(self, model: str, api_key: str | None, base_url: str):
        self.model = model or "gemini-2.5-flash"
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.last_ms = 0.0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key:
            raise RuntimeError(f"no API key for STT {self.name}")
        wav_b64 = base64.b64encode(pcm_to_wav(pcm, rate)).decode("ascii")
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self._key},
            json={
                "contents": [
                    {
                        "role": "user",
                        "parts": [
                            {"text": "Transcribe this spoken audio verbatim. Return ONLY the transcript text, nothing else. If there is no speech, return an empty string."},
                            {"inline_data": {"mime_type": "audio/wav", "data": wav_b64}},
                        ],
                    }
                ],
                "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
            },
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code >= 400:
            raise RuntimeError(f"Gemini STT HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        return "".join(p.get("text", "") for p in parts).strip()


class FakeSTT:
    def __init__(self, text: str = ""):
        self.text = text
        self.name = "fake"
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        words = self.text.split()
        secs = len(pcm) / 2 / rate
        n = max(1, min(len(words), int(secs * 3)))
        return " ".join(words[:n])


class ParakeetLocalTranscription:
    """Offline STT with Parakeet TDT 0.6B (sherpa-onnx). No key, no network.

    One worker process loads the model once and stays up. Loading it for every
    utterance cost 2 to 3 seconds per spoken word.
    """

    MODEL_NAME = "sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"
    LOAD_TIMEOUT_S = 60.0
    REPLY_TIMEOUT_S = 20.0

    _shared: dict[str, "ParakeetLocalTranscription"] = {}

    def __init__(self, model: str = "local"):
        self.model = model or "local"
        self.name = f"parakeet:{self.model}"
        self.last_ms = 0.0
        self._proc: asyncio.subprocess.Process | None = None
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._next_id = 0

    @classmethod
    def shared(cls, model: str = "local") -> "ParakeetLocalTranscription":
        """One worker per app: the model takes about 1 GB of RAM."""
        return cls._shared.setdefault(model, cls(model))

    @classmethod
    def python_candidates(cls) -> list[Path]:
        env = os.environ.get("TANDEM_PARAKEET_PYTHON")
        win_py = Path.home() / ".local/share/tandem/voice-venv/Scripts/python.exe"
        unix_py = Path.home() / ".local/share/tandem/voice-venv/bin/python"
        return ([Path(env)] if env else []) + [
            win_py if sys.platform == "win32" else unix_py,
            unix_py,
            win_py,
            Path.home() / ".local/share/parakeet-dictate/venv/bin/python",
        ]

    @classmethod
    def model_candidates(cls) -> list[Path]:
        env = os.environ.get("TANDEM_PARAKEET_MODEL")
        return ([Path(env)] if env else []) + [
            Path.home() / ".local/share/tandem/models" / cls.MODEL_NAME,
            Path.home() / ".paseo/models/local-speech" / cls.MODEL_NAME,
        ]

    @classmethod
    def find_python(cls) -> str | None:
        for p in cls.python_candidates():
            if p.is_file():
                return str(p)
        if importlib.util.find_spec("sherpa_onnx") and importlib.util.find_spec("numpy"):
            return sys.executable
        return None

    @classmethod
    def find_model(cls) -> Path | None:
        return next((d for d in cls.model_candidates() if (d / "encoder.int8.onnx").is_file()), None)

    @classmethod
    def is_available(cls) -> bool:
        return cls.find_python() is not None and cls.find_model() is not None

    async def _start(self) -> asyncio.subprocess.Process:
        py, model_dir = self.find_python(), self.find_model()
        if py is None or model_dir is None:
            raise RuntimeError("no local speech model installed (run: tandem voice-setup)")
        threads = max(2, min(4, (os.cpu_count() or 4) // 2))
        proc = await asyncio.create_subprocess_exec(
            py, str(Path(__file__).with_name("parakeet_worker.py")), str(model_dir), str(threads),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=self.LOAD_TIMEOUT_S)
            hello = json.loads(line) if line else {"error": "speech worker exited while loading"}
            if not hello.get("ready"):
                raise RuntimeError(f"local speech model failed to load: {hello.get('error')}")
        except BaseException:
            self._kill(proc)
            raise
        return proc

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process | None) -> None:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc is None or self._proc.returncode is not None:
            self._proc = await self._start()
        return self._proc

    def _loop_lock(self) -> asyncio.Lock:
        """The worker's pipes belong to one event loop; start over on a new one."""
        loop = asyncio.get_running_loop()
        if self._lock is None or self._loop is not loop:
            self._kill(self._proc)
            self._proc, self._loop, self._lock = None, loop, asyncio.Lock()
        return self._lock

    async def warm(self) -> None:
        """Load the model before the first utterance needs it."""
        async with self._loop_lock():
            await self._ensure()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        text = await self._ask(pcm, rate)
        # Now and then it hears nothing, or only "Mm.", in a clear single word.
        # Starting a little later got all of those right in tests.
        lead = rate * 120 // 1000 * 2
        if text.lower().strip(" .") in {"", "mm", "mm-hmm", "mhm", "hmm"} and len(pcm) > 4 * lead:
            text = await self._ask(pcm[lead:], rate) or text
        return text

    async def transcribe_partial(self, pcm: bytes, rate: int, *, max_seconds: float = 6.0) -> str:
        """Fast single-pass partial decode on the local CPU worker (skips final retry)."""
        max_bytes = int(max(0.5, max_seconds) * rate) * 2
        if len(pcm) > max_bytes:
            pcm = pcm[-max_bytes:]
        return await self._ask(pcm, rate, timeout_s=2.0)

    async def _ask(self, pcm: bytes, rate: int, *, timeout_s: float | None = None) -> str:
        reply_timeout = self.REPLY_TIMEOUT_S if timeout_s is None else timeout_s
        async with self._loop_lock():
            for attempt in (1, 2):
                proc = await self._ensure()
                t0 = time.perf_counter()
                self._next_id += 1
                req = {"id": self._next_id, "rate": rate, "bytes": len(pcm)}
                try:
                    proc.stdin.write(json.dumps(req).encode() + b"\n" + pcm)
                    await proc.stdin.drain()
                    line = await asyncio.wait_for(proc.stdout.readline(), timeout=reply_timeout)
                    if not line:
                        raise ConnectionError("speech worker died")
                except (ConnectionError, TimeoutError):
                    self._drop()
                    if attempt == 2:
                        raise RuntimeError("local speech model stopped responding") from None
                    continue
                except BaseException:
                    # Cancelled with a reply still on its way: the next caller must not read it.
                    self._drop()
                    raise
                self.last_ms = (time.perf_counter() - t0) * 1000
                resp = json.loads(line)
                if resp.get("error"):
                    raise RuntimeError(f"Parakeet STT failed: {str(resp['error'])[:200]}")
                return str(resp.get("text") or "").strip()
        raise AssertionError("unreachable")

    def _drop(self) -> None:
        self._kill(self._proc)
        self._proc = None

    def close(self) -> None:
        self._drop()


def resolve_auto_stt(config: Config) -> str:
    """Pick the best STT spec for whichever API key is currently configured."""
    if config.api_key("openai"):
        return "openai:gpt-4o-transcribe"
    if config.api_key("gemini"):
        return "gemini:gemini-2.5-flash"
    if config.api_key("mistral"):
        return "mistral:voxtral-mini-latest"
    if config.api_key("groq"):
        return "groq:whisper-large-v3-turbo"
    if ParakeetLocalTranscription.is_available():
        return "parakeet:local"
    return "openai:gpt-4o-transcribe"


def make_stt(spec: str, config: Config) -> STT:
    raw = spec.strip()
    # Composite Dual-STT Rescue syntax: "parakeet:local+openai:gpt-4o-mini-transcribe"
    if "+" in raw:
        left, right = (p.strip() for p in raw.split("+", 1))
        if (":" in left or left.lower() == "auto") and (":" in right or right.lower() == "auto"):
            from .rescue import DualSTTRescue

            return DualSTTRescue(make_stt(left, config), make_stt(right, config))
    if raw.lower() == "auto":
        raw = resolve_auto_stt(config)
    vendor, model = split_spec(raw)
    if vendor == "fake":
        return FakeSTT(model)
    if vendor == "parakeet":
        return ParakeetLocalTranscription.shared(model or "local")
    if vendor in {"gemini", "google"}:
        return GeminiTranscription(model or "gemini-2.5-flash", config.api_key("gemini"), config.base_url("gemini"))
    if vendor in {"openai", "groq", "mistral", "openai-compatible"}:
        return OpenAITranscription(model, config.api_key(vendor), config.base_url(vendor), vendor)
    raise ValueError(f"unknown STT {spec!r}")
