"""OpenAI-compatible Chat Completions streaming: Ollama, LM Studio, vLLM, any
server that speaks /v1/chat/completions. OpenRouter subclasses this."""
from __future__ import annotations

import re
from typing import AsyncIterator, Sequence

from ..commands import model_space
from ..toolcalls import CallReader, model_wants_tools
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec


# Holo4's makers ask for 0.8: with less, it repeats a click that did nothing.
# They also ask for tool_choice "required", but then llama.cpp does not let a
# model stop without a call, and it writes blank text to the token limit.
TOOL_CALL_SETTINGS = {"temperature": 0.8, "parallel_tool_calls": True}
# llama.cpp puts an empty <think></think> before every earlier turn of a Qwen3.6
# model. Holo4 then answers 7 of 27 turns with a call; without them, 27 of 27.
LOCAL_SETTINGS = {"chat_template_kwargs": {"preserve_thinking": False}}
LOCAL_SERVERS = {"openai-compatible", "ollama", "lmstudio", "vllm"}  # hosted ones may refuse the field
THOUGHT = re.compile(r"<think>.*?(?:</think>|\Z)|\A.*?</think>", re.S)


def _parts(images: Sequence[Frame], text: str) -> list[dict]:
    parts: list[dict] = [{"type": "image_url", "image_url": {"url": f.data_url(), "detail": "high"}} for f in images]
    return parts + ([{"type": "text", "text": text}] if text else [])


def _as_sent(m: Message) -> dict:
    out: dict = {"role": m.role, "content": _parts(m.images, m.content) if m.images else m.content}
    if m.calls:
        out["tool_calls"] = [{"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                             for c in m.calls]
    if m.role == "tool":
        out["tool_call_id"] = m.call_id
    return out


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    out = [_as_sent(m) for m in messages]
    if images:
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": ""})
        out[-1]["content"] = _parts(images, out[-1]["content"])
    return {
        "model": model,
        "messages": out,
        "stream": True,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream_options": {"include_usage": True},
    }


class OpenAICompatibleProvider:
    supports_images = True
    supports_audio_in = False
    can_call_tools = True
    vendor = "openai-compatible"

    def __init__(self, model: str, api_key: str | None, base_url: str, vendor: str | None = None):
        if vendor:
            self.vendor = vendor
        self.model = model
        self.name = f"{self.vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()
        self.last_calls: list[dict[str, str]] = []  # the tool calls of the latest answer
        self.last_said = ""  # and what the model wrote next to them
        self.had_bad_json = False
        # One endpoint, many vendors' models: Gemini models (e.g. OpenRouter's
        # google/gemini-*) point on a 0-1000 grid, the rest in pixels.
        self.coordinate_space = model_space(model)
        self.wants_tools = model_wants_tools(model)

    def headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        return build_payload(self.model, messages, images, max_tokens)

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError(f"no base URL for {self.vendor}")
        self.timing, self.last_calls, self.last_said, self.had_bad_json = StreamTiming(), [], "", False
        payload = self.payload(messages, images, max_tokens)
        if tools:
            payload["tools"] = [{"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}} for t in tools]
            payload |= TOOL_CALL_SETTINGS
            if self.vendor in LOCAL_SERVERS:
                payload |= LOCAL_SETTINGS
        calls, prose = CallReader(), []
        async for ev in sse_json(
            f"{self.base_url}/chat/completions",
            headers=self.headers(),
            payload=payload,
            timing=self.timing,
            base_url=self.base_url,
        ):
            if "error" in ev:
                err = ev["error"]
                msg = err.get("message", "") if isinstance(err, dict) else str(err)
                raise ProviderError(f"{self.vendor} error: {msg[:200]}")
            for choice in ev.get("choices") or []:
                delta = choice.get("delta") or {}
                text = delta.get("content")
                if text or delta.get("tool_calls"):
                    self.timing.mark_token()
                if text and tools:
                    prose.append(text)  # commands, if no call follows
                elif text:
                    yield text
                for line in calls.feed(delta.get("tool_calls") or []):
                    self.last_calls = calls.made
                    yield line
            usage = ev.get("usage")
            if usage:
                self.timing.input_tokens = usage.get("prompt_tokens")
                self.timing.output_tokens = usage.get("completion_tokens")
                details = usage.get("prompt_tokens_details") or {}
                cached = details.get("cached_tokens")
                if cached is None:
                    cached = usage.get("cache_read_input_tokens")
                if cached is not None:
                    self.timing.cached_tokens = int(cached)
            timings = ev.get("timings")
            if isinstance(timings, dict) and timings.get("cache_n") is not None:
                self.timing.cached_tokens = int(timings["cache_n"])
        for line in calls.flush():
            self.last_calls = calls.made
            yield line
        self.had_bad_json = bool(calls.bad_json)
        if prose:
            said = THOUGHT.sub("", "".join(prose))
            self.last_said = said.strip()
            if not calls.seen:
                yield said
        self.timing.mark_done()


def create(model: str, config, vendor: str = "openai-compatible") -> OpenAICompatibleProvider:
    key_vendor = vendor if vendor in config.key_envs else "openai-compatible"
    return OpenAICompatibleProvider(model, config.api_key(key_vendor), config.base_url(vendor), vendor=vendor)
