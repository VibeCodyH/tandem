"""Shared value types used across providers, deciders, capture and the brain.

Kept dependency-free so every module (and every provider adapter) can import it.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class Message:
    """One chat message. `content` is plain text; the newest images travel separately.

    The rest is for models that act through tool calls and are shown the task so
    far: the screenshot an earlier message came with, the calls the model made
    ({"id", "name", "arguments"}) and, in a "tool" message, which call it answers.
    """

    role: Literal["system", "user", "assistant", "tool"]
    content: str
    images: tuple["Frame", ...] = ()
    calls: tuple[dict[str, str], ...] = ()
    call_id: str = ""


@dataclass
class DisplayGeometry:
    """Where a captured display sits in global screen space.

    Origin at the top-left of the primary display, Y grows downward, units are
    logical points/pixels matching the compositor's pointer coordinate space.
    """

    display_id: int
    x: float
    y: float
    width_pt: float
    height_pt: float
    scale: float = 2.0  # backing pixels per logical point (Retina/HiDPI = 2)
    is_main: bool = True
    name: str = ""  # Linux output name (e.g. "DP-3", "HDMI-A-1")


@dataclass
class Frame:
    """One captured, downscaled, JPEG-encoded screen frame."""

    jpeg: bytes
    width: int  # screenshot pixel space the model sees (<= 1280 long edge)
    height: int
    t: float  # session clock seconds at capture
    seq: int = 0
    display: DisplayGeometry | None = None
    changed: bool = True  # passed the change gate
    diff: float = 0.0  # change score vs previous kept frame (0..255)
    label: str = ""  # e.g. "screen 1 of 2 (cursor here)"
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def mime(self) -> str:
        return "image/jpeg"

    def b64(self) -> str:
        return base64.b64encode(self.jpeg).decode("ascii")

    def data_url(self) -> str:
        return f"data:image/jpeg;base64,{self.b64()}"


@dataclass
class ToolSpec:
    """Optional function/tool description. The MVP drives models with the
    line-command grammar, so most adapters ignore tools."""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)
