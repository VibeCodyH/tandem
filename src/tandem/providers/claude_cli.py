"""Claude Code CLI provider (`claude-cli:sonnet`, `claude-cli:opus`, `claude-cli:haiku`).

Uses your standard Claude Pro/Max subscription signed in via `claude login`
(strips ANTHROPIC_API_KEY so it never switches to API billing). Sends
screenshots directly as base64 image blocks over `stream-json` with `--tools ""`
and `--setting-sources ""` for sub-second startup.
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

_STRIP_KEYS = ("ANTHROPIC_API_KEY", "CLAUDE_API_KEY")


def claude_cli_available() -> bool:
    return bool(shutil.which("claude") and (Path.home() / ".claude" / ".credentials.json").is_file())


class ClaudeCLIProvider:
    supports_images = True
    supports_audio_in = False

    def __init__(self, model: str = "sonnet") -> None:
        self.model = (model or "sonnet").strip()
        self.name = f"claude-cli:{self.model}"
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        exe = shutil.which("claude")
        if not exe:
            raise ProviderError("claude CLI not found in PATH (install Claude Code and run `claude login`)")
        self.timing = StreamTiming()

        system_text = "\n\n".join(m.content for m in messages if m.role == "system")
        prompt_parts: list[str] = []
        for m in messages:
            if m.role == "system":
                continue
            if m.role == "assistant":
                prompt_parts.append(f"[PREVIOUS RESPONSE]\n{m.content}")
            else:
                prompt_parts.append(m.content)
        user_text = "\n\n".join(prompt_parts)

        content: list[dict] = []
        for frame in images:
            content.append(
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": frame.mime, "data": frame.b64()},
                }
            )
        if user_text:
            content.append({"type": "text", "text": user_text})

        cmd = [
            exe,
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--no-session-persistence",
            "--setting-sources",
            "",
        ]
        if system_text:
            cmd.extend(["--system-prompt", system_text])
        if self.model and self.model.lower() != "default":
            cmd.extend(["--model", self.model])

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
        payload = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
        proc.stdin.write(payload.encode("utf-8"))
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
            if etype == "assistant":
                blocks = (ev.get("message") or {}).get("content") or []
                for b in blocks:
                    if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                        self.timing.mark_token()
                        emitted = True
                        # Blocks arrive whole, and the next one starts a new line.
                        yield str(b["text"]).rstrip("\n") + "\n"
            elif etype == "result":
                if ev.get("is_error"):
                    raise ProviderError(f"Claude CLI error: {str(ev.get('result') or 'failed')[:240]}")
                usage = ev.get("usage") or {}
                self.timing.input_tokens = usage.get("input_tokens")
                self.timing.output_tokens = usage.get("output_tokens")
                if not emitted and ev.get("result"):
                    self.timing.mark_token()
                    emitted = True
                    yield str(ev["result"])

        rc = await proc.wait()
        if rc != 0 and not emitted:
            err = (await proc.stderr.read()).decode("utf-8", "replace").strip() if proc.stderr else ""
            raise ProviderError(f"Claude CLI exited {rc}: {err[:240] or 'check `claude login`'}")
        self.timing.mark_done()


def create(model: str, config) -> ClaudeCLIProvider:
    return ClaudeCLIProvider(model or "sonnet")
