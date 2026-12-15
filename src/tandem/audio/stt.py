"""Pluggable speech-to-text. Specs:

  auto                picks the first configured provider with an API key
  openai:<model>      OpenAI /v1/audio/transcriptions (e.g. gpt-4o-mini-transcribe)
  gemini:<model>      Google Gemini audio transcription (e.g. gemini-2.5-flash)
  mistral:<model>     Mistral /v1/audio/transcriptions (e.g. voxtral-mini-latest)
  groq:<model>        Groq / OpenAI-compatible transcription endpoint
  openai-compatible:<model>  local Whisper / Faster-Whisper / Speaches server
  fake:<text>         returns fixed text (tests)
"""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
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
    """Zero-API-key offline STT using locally installed Parakeet TDT 0.6B (sherpa-onnx)."""

    _VENV_PY = Path.home() / ".local/share/parakeet-dictate/venv/bin/python"
    _MODEL_DIR = Path.home() / ".paseo/models/local-speech/sherpa-onnx-nemo-parakeet-tdt-0.6b-v2-int8"

    def __init__(self, model: str = "local"):
        self.model = model or "local"
        self.name = f"parakeet:{self.model}"
        self.last_ms = 0.0

    @classmethod
    def is_available(cls) -> bool:
        return cls._VENV_PY.is_file() and (cls._MODEL_DIR / "encoder.int8.onnx").is_file()

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        import asyncio
        import tempfile

        if not self.is_available():
            raise RuntimeError(
                f"Local Parakeet model not found at {self._MODEL_DIR} (venv: {self._VENV_PY})"
            )
        t0 = time.perf_counter()
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
            tf.write(pcm_to_wav(pcm, rate))
            wav_path = tf.name
        script = (
            "import sys, wave, numpy as np, sherpa_onnx; "
            "md, wp = sys.argv[1], sys.argv[2]; "
            "r = sherpa_onnx.OfflineRecognizer.from_transducer("
            "encoder=f'{md}/encoder.int8.onnx', decoder=f'{md}/decoder.int8.onnx', "
            "joiner=f'{md}/joiner.int8.onnx', tokens=f'{md}/tokens.txt', "
            "num_threads=4, model_type='nemo_transducer', provider='cpu'); "
            "w = wave.open(wp, 'rb'); sr = w.getframerate(); "
            "x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0; "
            "s = r.create_stream(); s.accept_waveform(sr, x); r.decode_stream(s); "
            "print(s.result.text.strip())"
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                str(self._VENV_PY), "-c", script, str(self._MODEL_DIR), wav_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=20.0)
            self.last_ms = (time.perf_counter() - t0) * 1000
            if proc.returncode != 0:
                raise RuntimeError(f"Parakeet STT failed: {err.decode(errors='replace')[:200]}")
            return out.decode("utf-8", errors="replace").strip()
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass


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
    if spec.strip().lower() == "auto":
        spec = resolve_auto_stt(config)
    vendor, model = split_spec(spec)
    if vendor == "fake":
        return FakeSTT(model)
    if vendor == "parakeet":
        return ParakeetLocalTranscription(model or "local")
    if vendor in {"gemini", "google"}:
        return GeminiTranscription(model or "gemini-2.5-flash", config.api_key("gemini"), config.base_url("gemini"))
    if vendor in {"openai", "groq", "mistral", "openai-compatible"}:
        return OpenAITranscription(model, config.api_key(vendor), config.base_url(vendor), vendor)
    raise ValueError(f"unknown STT {spec!r}")
