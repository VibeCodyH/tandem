"""Google Gemini CLI provider (`gemini-cli:default`, `gemini-cli:<model>`).

Uses your standard Google account / Google AI Pro subscription signed in via
`@google/gemini-cli` (`gemini` CLI OAuth; strips GEMINI_API_KEY/GOOGLE_API_KEY
so it uses your Google account instead of API billing).
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile
from typing import AsyncIterator, Sequence

from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec

_STRIP_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def gemini_cli_available() -> bool:
    return bool(shutil.which("gemini") and (Path.home() / ".gemini").is_dir())


class GeminiCLIProvider:
    supports_images = True
    supports_audio_in = False
    coordinate_space = "norm1000"

    def __init__(self, model: str = "default") -> None:
        self.model = (model or "default").strip()
        self.name = f"gemini-cli:{self.model}"
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        exe = shutil.which("gemini")
        if not exe:
            raise ProviderError("gemini CLI not found in PATH (install `@google/gemini-cli` and sign in with Google)")
        self.timing = StreamTiming()

        tmp_files: list[str] = []
        try:
            refs: list[str] = []
            for frame in images:
                fd, path = tempfile.mkstemp(prefix="tandem-gemini-", suffix=".jpg")
                os.close(fd)
                Path(path).write_bytes(frame.jpeg)
                tmp_files.append(path)
                refs.append(f"@{path}")

            parts: list[str] = []
            for m in messages:
                if m.role == "system":
                    parts.append(f"[SYSTEM INSTRUCTIONS]\n{m.content}")
                elif m.role == "assistant":
                    parts.append(f"[PREVIOUS RESPONSE]\n{m.content}")
                else:
                    parts.append(m.content)
            if refs:
                parts.append("Attached screenshot(s): " + " ".join(refs))
            prompt = "\n\n".join(parts)

            cmd = [exe, "-p", prompt, "--output-format", "json"]
            if self.model and self.model.lower() != "default":
                cmd.extend(["-m", self.model])

            env = {k: v for k, v in os.environ.items() if k not in _STRIP_KEYS}
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=tempfile.gettempdir(),
                env=env,
            )
            self.timing.mark_headers()
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=90.0)
            out = out_b.decode("utf-8", "replace").strip()
            if proc.returncode != 0 and not out:
                err = err_b.decode("utf-8", "replace").strip()
                raise ProviderError(f"Gemini CLI exited {proc.returncode}: {err[:240]}")

            text = out
            try:
                data = json.loads(out)
                if isinstance(data, dict) and data.get("response"):
                    text = str(data["response"])
            except json.JSONDecodeError:
                pass
            if text:
                self.timing.mark_token()
                yield text
            self.timing.mark_done()
        finally:
            for p in tmp_files:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def create(model: str, config) -> GeminiCLIProvider:
    return GeminiCLIProvider(model or "default")
