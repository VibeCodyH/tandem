"""Google Gemini Decisions API (`gemini-decision-2`) decider backend.

One low-latency, zero-output-token request per shared observation. Uses the
Gemini Developer API (`https://generativelanguage.googleapis.com/v1beta/decisions`)
with `GEMINI_API_KEY` or `GOOGLE_API_KEY`.
"""
from __future__ import annotations

import base64
import json
import os
from time import perf_counter
from typing import Sequence

import httpx

from ..providers._http import client
from ..types import Frame
from .base import Answer, Question
from .structured import levels, number, validate

DEFAULT_MODEL = "gemini-decision-2"
DEFAULT_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
_BLOCKED_CODES = {"safety", "prohibited_content", "blocklist", "image_safety", "content_blocked"}


class DecisionBlockedError(RuntimeError):
    """Raised when Gemini Decision 2 refuses content under its safety rules."""


def _question_spec(q: Question) -> dict:
    if q.kind == "predicate":
        return {"type": "noul", "instructions": q.instructions}
    if q.kind == "choice":
        return {
            "type": "choice",
            "instructions": q.instructions,
            "criteria": {opt: opt for opt in (q.options or [])},
        }
    return {
        "type": "score",
        "instructions": q.instructions,
        "criteria": levels(q),
    }


def _parse_answers(questions: list[Question], raw_answers: dict, backend: str, start: float) -> list[Answer]:
    if not isinstance(raw_answers, dict):
        raise ValueError("Malformed Gemini Decisions response: missing answers object")
    elapsed = (perf_counter() - start) * 1000
    out: list[Answer] = []
    for q in questions:
        row = raw_answers.get(q.name)
        if not isinstance(row, dict):
            raise ValueError(f"Missing Gemini Decision answer for {q.name!r}")
        a = Answer(q.name, q.kind, backend=backend, latency_ms=elapsed)
        if q.kind == "predicate":
            if row.get("type") not in (None, "noul"):
                raise ValueError(f"Unexpected answer type {row.get('type')!r} for predicate {q.name!r}")
            a.probability = number(row["noul"])
            if row.get("confidence") is not None:
                a.confidence = number(row["confidence"])
        elif q.kind == "choice":
            if row.get("type") not in (None, "choice"):
                raise ValueError(f"Unexpected answer type {row.get('type')!r} for choice {q.name!r}")
            choice_val = row.get("choice")
            if choice_val not in (q.options or []):
                raise ValueError(f"Unknown choice {choice_val!r} for {q.name!r}")
            a.choice = choice_val
            if row.get("confidence") is not None:
                a.confidence = number(row["confidence"])
            probs = row.get("probabilities")
            if isinstance(probs, dict):
                a.probabilities = {str(k): number(v) for k, v in probs.items()}
        else:
            if row.get("type") not in (None, "score"):
                raise ValueError(f"Unexpected answer type {row.get('type')!r} for score {q.name!r}")
            a.score = number(row["score"], (q.levels or 5) - 1)
            if row.get("confidence") is not None:
                a.confidence = number(row["confidence"])
        out.append(a)
    return out


class GeminiDecisions:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
    ):
        self.model = model or DEFAULT_MODEL
        self.name = f"gemini-decision:{self.model}"
        self.api_key = api_key
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")

    def _build_body(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[Frame] = (),
        state: dict | None = None,
    ) -> dict:
        parts: list[dict] = []
        if text:
            parts.append({"type": "text", "text": text})
        if state is not None:
            parts.append({"type": "text", "text": json.dumps(state, ensure_ascii=False, default=str)})
        for frame in images:
            if frame.jpeg:
                parts.append(
                    {
                        "type": "image",
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(frame.jpeg).decode("ascii"),
                        "resolution": "low",
                    }
                )
        if not parts:
            parts.append({"type": "text", "text": ""})
        return {
            "model": self.model,
            "input": parts,
            "questions": {q.name: _question_spec(q) for q in questions},
        }

    async def decide(
        self,
        questions: list[Question],
        *,
        text: str = "",
        images: Sequence[Frame] = (),
        state: dict | None = None,
    ) -> list[Answer]:
        if not questions:
            return []
        validate(questions)
        key = self.api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("No Gemini API key (set GEMINI_API_KEY or GOOGLE_API_KEY)")
        start = perf_counter()
        body = self._build_body(questions, text=text, images=images, state=state)
        response = await client(self.base_url).post(
            f"{self.base_url}/decisions",
            json=body,
            headers={"x-goog-api-key": key},
            timeout=httpx.Timeout(10.0, connect=5.0),
        )
        if response.status_code == 400:
            try:
                err_code = str((response.json().get("error") or {}).get("code") or "").lower()
            except Exception:
                err_code = ""
            if err_code in _BLOCKED_CODES:
                raise DecisionBlockedError(f"Gemini Decision 2 refused content ({err_code})")
        response.raise_for_status()
        data = response.json()
        return _parse_answers(questions, data.get("answers"), self.name, start)


def create(model: str, config) -> GeminiDecisions:
    return GeminiDecisions(
        model=model or DEFAULT_MODEL,
        api_key=config.api_key("gemini"),
        base_url=config.base_url("gemini") or DEFAULT_BASE_URL,
    )
