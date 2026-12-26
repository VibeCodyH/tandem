"""Live model discovery across all configured providers (OpenAI, Gemini,
OpenRouter, Anthropic, Mistral, Groq, Ollama/LM Studio, and Codex CLI)."""
from __future__ import annotations

import asyncio
import re

import httpx

from ..config import Config
from .claude_cli import claude_cli_available
from .codex import codex_available
from .gemini_cli import gemini_cli_available

# Curated 2026 frontier presets (shown immediately before or alongside live API fetch)
CURATED_PLANNER_MODELS: list[str] = [
    "openai:gpt-6.3-astra",
    "openai:gpt-6.2",
    "openai:gpt-6-luna",
    "openai:gpt-5.4",
    "openai:gpt-5.2",
    "openai:gpt-5",
    "openai:gpt-4.1",
    "codex:gpt-6.3-astra",
    "codex:default",
    "claude-cli:sonnet",
    "claude-cli:opus",
    "claude-cli:haiku",
    "gemini-cli:default",
    "gemini:gemini-4-neon",
    "gemini:gemini-4-neon-fast",
    "gemini:gemini-3.5-flash-lite",
    "gemini:gemini-3.1-flash-lite",
    "gemini-computer-use:gemini-3.5-flash-lite",
    "anthropic:claude-opus-5-5",
    "anthropic:claude-sonnet-5-5",
    "anthropic:claude-haiku-5-5",
    "openrouter:google/gemini-4-neon",
    "openrouter:openai/gpt-6.3-astra",
    "openrouter:anthropic/claude-opus-5.5",
    "openrouter:anthropic/claude-sonnet-5.5",
    "openrouter:anthropic/claude-haiku-5.5",
    "openai-compatible:tandem-holo31-4b-r2",
    "openai-compatible:tandem-holo31-4b-r2-q4km",
    "ollama:qwen3-vl:4b",
    "fake:demo",
]

CURATED_LIVE_MODELS: list[str] = [
    "gemini-live:gemini-4-live",
    "openai-realtime:gpt-realtime-2.1",
    "openai-realtime:gpt-realtime-2.1-mini",
    "openai-realtime:gpt-realtime",
]

_NON_VISION_OPENAI_RE = re.compile(
    r"(whisper|tts|dall-e|embedding|moderation|babbage|davinci|transcribe|audio|realtime|sora|image-1|omni-moderation)",
    re.I,
)


def _rank_openai(mid: str) -> tuple[int, str]:
    low = mid.lower()
    if "gpt-6" in low:
        return (0, mid)
    if "gpt-5.4" in low or "gpt-5.3" in low or "gpt-5.2" in low:
        return (1, mid)
    if "gpt-5" in low:
        return (2, mid)
    if "computer-use" in low:
        return (3, mid)
    if "gpt-4.1" in low and "mini" not in low and "nano" not in low:
        return (4, mid)
    if "o4" in low or "o3" in low:
        return (5, mid)
    if "gpt-4o" in low and "mini" not in low:
        return (6, mid)
    if "gpt-4.1" in low:
        return (7, mid)
    return (9, mid)


async def _fetch_openai(cfg: Config) -> tuple[list[str], list[str]]:
    key = cfg.api_key("openai")
    if not key:
        return [], []
    base = cfg.base_url("openai") or "https://api.openai.com/v1"
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.get(f"{base}/models", headers={"Authorization": f"Bearer {key}"})
        if r.status_code != 200:
            return [], []
        ids = [m["id"] for m in r.json().get("data", []) if isinstance(m, dict) and m.get("id")]
    live = sorted({f"openai-realtime:{m}" for m in ids if "realtime" in m.lower()}, reverse=True)
    planner_ids = [
        m
        for m in ids
        if not _NON_VISION_OPENAI_RE.search(m)
        and any(p in m.lower() for p in ("gpt-6", "gpt-5", "gpt-4.1", "gpt-4o", "o3", "o4", "computer-use", "chatgpt"))
    ]
    planner_ids.sort(key=_rank_openai)
    return [f"openai:{m}" for m in planner_ids[:40]], live[:10]


async def _fetch_gemini(cfg: Config) -> tuple[list[str], list[str]]:
    key = cfg.api_key("gemini")
    if not key:
        return [], []
    base = cfg.base_url("gemini") or "https://generativelanguage.googleapis.com/v1beta"
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.get(f"{base}/models", params={"key": key, "pageSize": 100})
        if r.status_code != 200:
            return [], []
        models = r.json().get("models", [])
    planner: list[str] = []
    live: list[str] = []
    for m in models:
        name = str(m.get("name", "")).removeprefix("models/")
        if not name or "gemini" not in name.lower():
            continue
        if any(x in name.lower() for x in ("embedding", "aqa", "imagen", "veo", "tts")):
            continue
        methods = set(m.get("supportedGenerationMethods") or [])
        if "bidiGenerateContent" in methods or "live" in name.lower():
            live.append(f"gemini-live:{name}")
        if "generateContent" in methods:
            planner.append(f"gemini:{name}")
    planner.sort(reverse=True)
    live.sort(reverse=True)
    return planner[:35], live[:10]


async def _fetch_anthropic(cfg: Config) -> list[str]:
    key = cfg.api_key("anthropic")
    if not key:
        return []
    base = cfg.base_url("anthropic") or "https://api.anthropic.com/v1"
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.get(f"{base}/models", headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
        if r.status_code != 200:
            return []
        ids = [m["id"] for m in r.json().get("data", []) if isinstance(m, dict) and m.get("id")]
    return [f"anthropic:{m}" for m in ids[:25]]


async def _fetch_openrouter(cfg: Config) -> list[str]:
    if not cfg.api_key("openrouter"):
        return []
    base = cfg.base_url("openrouter") or "https://openrouter.ai/api/v1"
    async with httpx.AsyncClient(timeout=8.0) as c:
        r = await c.get(f"{base}/models")
        if r.status_code != 200:
            return []
        data = r.json().get("data", [])
    preferred_prefixes = ("google/gemini-", "anthropic/claude-", "openai/gpt-", "qwen/qwen")
    vision = []
    for m in data:
        mid = m.get("id") or ""
        arch = m.get("architecture") or {}
        in_mods = arch.get("input_modalities") or []
        if "image" not in in_mods and "image" not in str(arch.get("modality", "")):
            continue
        if mid.startswith(preferred_prefixes):
            vision.append(f"openrouter:{mid}")
    return vision[:40]


async def _fetch_local(cfg: Config) -> list[str]:
    out: list[str] = []
    seen_urls: set[str] = set()
    async with httpx.AsyncClient(timeout=2.0) as c:
        for vendor in ("openai-compatible", "ollama", "lmstudio", "vllm"):
            base = cfg.base_url(vendor)
            if not base or base in seen_urls:
                continue
            seen_urls.add(base)
            key = cfg.api_key(vendor)
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            try:
                r = await c.get(f"{base}/models", headers=headers)
                if r.status_code == 200:
                    for m in r.json().get("data", []):
                        if isinstance(m, dict) and m.get("id"):
                            out.append(f"{vendor}:{m['id']}")
            except Exception:
                pass
    return out


async def discover_models(cfg: Config) -> dict[str, list[str]]:
    """Query all configured providers concurrently and return planner & live model lists."""
    res = await asyncio.gather(
        _fetch_openai(cfg),
        _fetch_gemini(cfg),
        _fetch_anthropic(cfg),
        _fetch_openrouter(cfg),
        _fetch_local(cfg),
        return_exceptions=True,
    )
    planner: list[str] = []
    live: list[str] = []

    if codex_available():
        planner.extend(["codex:gpt-6.3-astra", "codex:default"])
    if claude_cli_available():
        planner.extend(["claude-cli:sonnet", "claude-cli:opus", "claude-cli:haiku"])
    if gemini_cli_available():
        planner.extend(["gemini-cli:default"])

    if not isinstance(res[0], Exception):
        p, lv = res[0]
        planner.extend(p)
        live.extend(lv)
    if not isinstance(res[1], Exception):
        p, lv = res[1]
        planner.extend(p)
        live.extend(lv)
    if not isinstance(res[2], Exception):
        planner.extend(res[2])
    if not isinstance(res[3], Exception):
        planner.extend(res[3])
    if not isinstance(res[4], Exception):
        planner.extend(res[4])

    # Deduplicate while preserving order, then append curated presets as fallback
    seen_p: set[str] = set()
    final_p: list[str] = []
    for m in planner + CURATED_PLANNER_MODELS:
        if m not in seen_p:
            seen_p.add(m)
            final_p.append(m)

    seen_l: set[str] = set()
    final_l: list[str] = []
    for m in live + CURATED_LIVE_MODELS:
        if m not in seen_l:
            seen_l.add(m)
            final_l.append(m)

    return {"planner": final_p, "live": final_l}
