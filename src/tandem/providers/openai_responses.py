"""Stream text commands from the OpenAI Responses SSE endpoint."""

import base64
import json
import os
from dataclasses import asdict

import httpx

from .base import Frame, Message, ProviderError, StreamTiming


def image_part(frame: Frame):
    data = base64.b64encode(frame.jpeg).decode("ascii")
    return {"type": "input_image", "image_url": "data:image/jpeg;base64," + data, "detail": "high"}


def inputs(messages, images):
    items = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not items or items[-1]["role"] != "user":
            items.append({"role": "user", "content": ""})
        text = items[-1]["content"]
        parts = [{"type": "input_text", "text": text}] if text else []
        items[-1]["content"] = parts + [image_part(f) for f in images]
    return items


def _supports_reasoning(model: str) -> bool:
    low = (model or "").lower()
    return any(p in low for p in ("gpt-6", "gpt-5", "o1", "o3", "o4"))


class OpenAIResponses:
    supports_images = True
    supports_audio_in = False

    def __init__(
        self, model="gpt-6-luna", *, api_key=None, base_url="https://api.openai.com/v1"
    ):
        self.model = model
        self.name = f"openai:{model}"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    async def stream(
        self, messages: list[Message], *, images=(), tools=(), max_tokens=800
    ):
        self.timing = StreamTiming()
        use_reasoning = _supports_reasoning(self.model)
        key = self.api_key or os.environ["OPENAI_API_KEY"]

        while True:
            body = {
                "model": self.model,
                "input": inputs(messages, images),
                "stream": True,
                "store": False,
                "max_output_tokens": max(max_tokens, 512) if use_reasoning else max_tokens,
            }
            if use_reasoning:
                body["reasoning"] = {"effort": "low"}
            if tools:
                body["tools"] = [{"type": "function", **asdict(t)} for t in tools]
            yielded = False
            async with httpx.AsyncClient(timeout=60) as client:
                async with client.stream(
                    "POST",
                    f"{self.base_url}/responses",
                    headers={"Authorization": f"Bearer {key}"},
                    json=body,
                ) as response:
                    self.timing.mark_headers()
                    if response.status_code == 400 and use_reasoning:
                        # Some models reject reasoning.effort; retry once without it.
                        use_reasoning = False
                        continue
                    if response.status_code >= 400:
                        err_body = (await response.aread()).decode("utf-8", "replace")
                        raise ProviderError(f"OpenAI HTTP {response.status_code}: {err_body[:240]}")
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            self.timing.mark_done()
                            return
                        event = json.loads(data)
                        kind = event["type"]
                        if kind == "response.output_text.delta":
                            self.timing.mark_token()
                            yielded = True
                            yield event["delta"]
                        elif kind == "response.completed":
                            self.timing.mark_done()
                            usage = event["response"].get("usage") or {}
                            self.timing.input_tokens = usage.get("input_tokens")
                            self.timing.output_tokens = usage.get("output_tokens")
                            return
                        elif kind == "response.incomplete" and yielded:
                            self.timing.mark_done()
                            return
                        elif kind in (
                            "error",
                            "response.failed",
                            "response.incomplete",
                            "response.refusal.done",
                        ):
                            detail = event.get("response", {}).get("incomplete_details") or event.get("error") or ""
                            raise ProviderError(f"OpenAI Responses: {kind} {detail}".strip())
                    raise ProviderError("Responses stream ended prematurely")


def create(model, config):
    return OpenAIResponses(
        model,
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
    )
