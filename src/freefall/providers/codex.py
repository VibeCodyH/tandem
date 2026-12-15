"""Codex CLI provider (`codex:<model>` or `codex:default`).

Uses your existing ChatGPT subscription signed in via `codex login` (no API
key required; API key env vars are stripped so Codex never switches to API
billing). Passes the screenshot via `codex exec -i <frame.jpg>`.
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

_STRIP_KEYS = (
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
)


def codex_available() -> bool:
    return bool(shutil.which("codex") and (Path.home() / ".codex" / "auth.json").is_file())


class CodexProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str = "default") -> None:
        self.model = (model or "default").strip()
        self.name = f"codex:{self.model}"
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        exe = shutil.which("codex")
        if not exe:
            raise ProviderError("codex CLI not found in PATH (install @openai/codex and run `codex login`)")
        self.timing = StreamTiming()

        prompt_parts: list[str] = []
        for m in messages:
            if m.role == "system":
                prompt_parts.append(f"[SYSTEM INSTRUCTIONS]\n{m.content}")
            elif m.role == "assistant":
                prompt_parts.append(f"[PREVIOUS RESPONSE]\n{m.content}")
            else:
                prompt_parts.append(m.content)
        prompt = "\n\n".join(prompt_parts)

        tmp_files: list[str] = []
        try:
            cmd = [
                exe,
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "-s",
                "read-only",
                "-c",
                'web_search="disabled"',
                "-c",
                'model_reasoning_effort="low"',
                "-c",
                "features.shell_tool=false",
                "-c",
                "features.apps=false",
                "--json",
            ]
            if self.model and self.model.lower() != "default":
                cmd.extend(["-m", self.model])
            for frame in images:
                fd, path = tempfile.mkstemp(prefix="freefall-codex-", suffix=".jpg")
                os.close(fd)
                Path(path).write_bytes(frame.jpeg)
                tmp_files.append(path)
                cmd.extend(["-i", path])
            cmd.append("-")

            env = {k: v for k, v in os.environ.items() if k not in _STRIP_KEYS}
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=tempfile.gettempdir(),
                env=env,
            )
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            self.timing.mark_headers()

            emitted = False
            while True:
                raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=90.0)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = ev.get("type")
                if etype == "item.completed":
                    item = ev.get("item") or {}
                    if item.get("type") == "agent_message" and item.get("text"):
                        self.timing.mark_token()
                        emitted = True
                        yield str(item["text"])
                elif etype == "turn.completed":
                    usage = ev.get("usage") or {}
                    self.timing.input_tokens = usage.get("input_tokens")
                    self.timing.output_tokens = usage.get("output_tokens")
                elif etype in ("error", "turn.failed"):
                    msg = ev.get("message") or (ev.get("error") or {}).get("message") or str(ev)
                    raise ProviderError(f"Codex error: {msg[:240]}")

            rc = await proc.wait()
            if rc != 0 and not emitted:
                err = (await proc.stderr.read()).decode("utf-8", "replace").strip() if proc.stderr else ""
                raise ProviderError(f"Codex exited {rc}: {err[:240] or 'check `codex login`'}")
            self.timing.mark_done()
        finally:
            for p in tmp_files:
                try:
                    os.unlink(p)
                except OSError:
                    pass


def create(model: str, config) -> CodexProvider:
    return CodexProvider(model or "default")
