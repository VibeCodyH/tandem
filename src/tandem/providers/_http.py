"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""
from __future__ import annotations

import ipaddress
import json
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

import httpx

from .base import ProviderError, StreamTiming

CLOUD_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
LOCAL_TIMEOUT = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0)
DEFAULT_TIMEOUT = CLOUD_TIMEOUT
USER_AGENT = "tandem/0.1"

_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_clients: dict[str, httpx.AsyncClient] = {}


def is_local_endpoint(url: str) -> bool:
    """True for localhost, loopback, private LAN, link-local, or Tailscale endpoints."""
    if not url:
        return False
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in {"localhost", "0.0.0.0"} or host.endswith((".localhost", ".local", ".lan", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private or ip.is_link_local or (isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_NET)
    except ValueError:
        return False


def timeout_for(url: str) -> httpx.Timeout:
    """Longer read timeout (180 s) for local/LAN GPU servers vs 30 s for cloud APIs."""
    return LOCAL_TIMEOUT if is_local_endpoint(url) else CLOUD_TIMEOUT


def client(base_url: str = "") -> httpx.AsyncClient:
    """One pooled client per base URL so TLS sessions are reused across turns."""
    c = _clients.get(base_url)
    if c is None or c.is_closed:
        c = httpx.AsyncClient(timeout=timeout_for(base_url), headers={"user-agent": USER_AGENT})
        _clients[base_url] = c
    return c


async def aclose_all() -> None:
    for c in list(_clients.values()):
        await c.aclose()
    _clients.clear()


def _safe_error_text(body: bytes, limit: int = 400) -> str:
    """Error message only. Drops account ids and other echoed fields."""
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("type") or err.get("status") or err)
        elif isinstance(err, list) and err and isinstance(err[0], dict):
            text = str(err[0].get("error", {}).get("message", err[0]))
        else:
            text = str(err)
    except (ValueError, AttributeError):
        pass
    return text[:limit]


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives."""
    c = client(base_url or url)
    async with c.stream("POST", url, headers=headers, json=payload, timeout=timeout_for(url)) as resp:
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            body = await resp.aread()
            raise ProviderError(f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(body)}")
        async for line in resp.aiter_lines():
            if not line or line.startswith(":"):
                continue
            if line.startswith("data:"):
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    yield json.loads(data)
                except json.JSONDecodeError:
                    continue


async def post_json(
    url: str, *, headers: dict[str, str], payload: dict[str, Any], base_url: str = "", timeout: float | None = None
) -> dict[str, Any]:
    c = client(base_url or url)
    resp = await c.post(url, headers=headers, json=payload, timeout=timeout or timeout_for(url))
    if resp.status_code >= 400:
        raise ProviderError(f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(resp.content)}")
    return resp.json()
