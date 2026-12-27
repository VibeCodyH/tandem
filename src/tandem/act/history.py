"""Reversible local action undo stack (`ActionHistory`) & 2-minute HMAC `Continue` checkpoint.

Clean-room reliability & recovery helpers (inspired by voxclick & ZeroDrag):
- `ActionHistory`: remembers reversible local actions (typed text, scrolls,
  checkbox toggles, reversible shortcut pairs like zoom in/out & next/prev tab)
  so saying "undo that" / "scratch that" accurately reverses the last action.
- `CheckpointLedger`: stores an HMAC-SHA256-authenticated single-use recovery
  checkpoint (valid for 120 seconds) when a task pauses, is interrupted, or
  times out, letting the user say "continue" to resume from the exact completed
  step ledger without restarting or trusting unauthenticated files.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import sys
import time
from typing import Any, Callable

from .events import HeldState, OSEvent, plan_events
from .keys import parse_combo
from ..commands import parse_line

CHECKPOINT_TTL_S = 120.0
DEFAULT_CHECKPOINT_DIR = Path.home() / ".tandem"


# ------------------------------------------------------------ Reversible Undo
@dataclass(frozen=True)
class ReversibleAction:
    kind: str  # type | scroll | shortcut | toggle
    summary: str
    data: dict[str, Any] = field(default_factory=dict)


def _inverse_shortcut(phrase: str, *, platform: str | None = None) -> tuple[str, str] | None:
    plat = sys.platform if platform is None else platform
    mod = "cmd" if plat == "darwin" else "ctrl"
    pairs: dict[str, tuple[str, str]] = {
        "zoom in": (f"{mod}+-", "zoomed back out"),
        "zoom out": (f"{mod}+=", "zoomed back in"),
        "next tab": ("ctrl+shift+tab", "switched back to previous tab"),
        "previous tab": ("ctrl+tab", "switched back to next tab"),
        "go back": ("cmd+]" if plat == "darwin" else "alt+right", "went forward"),
        "back": ("cmd+]" if plat == "darwin" else "alt+right", "went forward"),
        "go forward": ("cmd+[" if plat == "darwin" else "alt+left", "went back"),
        "forward": ("cmd+[" if plat == "darwin" else "alt+left", "went back"),
        "mute": ("mute", "toggled mute back"),
        "volume up": ("volumedown", "turned volume back down"),
        "volume down": ("volumeup", "turned volume back up"),
        "page down": ("pageup", "paged back up"),
        "page up": ("pagedown", "paged back down"),
    }
    return pairs.get(phrase.strip().lower())


class ActionHistory:
    """Bounded stack of reversible local actions."""

    def __init__(self, *, max_items: int = 32, platform: str | None = None) -> None:
        self._max_items = max(1, int(max_items))
        self._platform = platform
        self._stack: list[ReversibleAction] = []

    def __len__(self) -> int:
        return len(self._stack)

    def push(self, action: ReversibleAction) -> None:
        self._stack.append(action)
        if len(self._stack) > self._max_items:
            self._stack.pop(0)

    def record_type(self, text: str) -> None:
        if text:
            self.push(ReversibleAction("type", f"typed {len(text)} chars", {"count": len(text)}))

    def record_scroll(self, dx: int, dy: int) -> None:
        if dx or dy:
            self.push(ReversibleAction("scroll", f"scroll ({dx},{dy})", {"dx": int(dx), "dy": int(dy)}))

    def record_shortcut(self, phrase: str) -> bool:
        if _inverse_shortcut(phrase, platform=self._platform) is None:
            return False
        self.push(ReversibleAction("shortcut", phrase, {"phrase": phrase}))
        return True

    def record_toggle(self, x: float, y: float, label: str = "") -> None:
        self.push(ReversibleAction("toggle", label or "toggle", {"x": float(x), "y": float(y), "label": label}))

    def clear(self) -> None:
        self._stack.clear()

    def pop_undo(self) -> tuple[list[OSEvent], str] | None:
        """Pop the latest reversible action and return `(inverse_events, summary)`."""
        if not self._stack:
            return None
        act = self._stack.pop()
        if act.kind == "type":
            n = max(1, int(act.data.get("count", 0)))
            evs: list[OSEvent] = []
            bs_cmd = parse_line("press delete")
            for _ in range(n):
                evs.extend(plan_events(bs_cmd, None, HeldState()))
            return evs, f"undid typing ({n} characters)"
        if act.kind == "scroll":
            dx, dy = -int(act.data.get("dx", 0)), -int(act.data.get("dy", 0))
            return [OSEvent("scroll", dx=dx, dy=dy)], "scrolled back"
        if act.kind == "shortcut":
            inv = _inverse_shortcut(str(act.data.get("phrase", "")), platform=self._platform)
            if inv is None:
                return None
            combo, desc = inv
            keys = parse_combo(combo)
            if not keys:
                return None
            cmd = parse_line(f"press {'+'.join(keys)}")
            return plan_events(cmd, None, HeldState()), desc
        if act.kind == "toggle":
            x, y = float(act.data["x"]), float(act.data["y"])
            evs = [
                OSEvent("mouse_move", x, y),
                OSEvent("mouse_down", x, y, button="left", click_state=1),
                OSEvent("mouse_up", x, y, button="left", click_state=1),
            ]
            lbl = act.data.get("label") or "checkbox"
            return evs, f"toggled {lbl} back"
        return None


# --------------------------------------- 2-Minute HMAC Continue Checkpoint
@dataclass(frozen=True)
class Checkpoint:
    task: str
    window: str
    completed_steps: tuple[str, ...]
    remaining_hint: str
    created_at: float

    def resume_prompt(self) -> str:
        done_str = "; ".join(self.completed_steps[-8:]) if self.completed_steps else "none"
        tail = f" Remaining: {self.remaining_hint}" if self.remaining_hint else ""
        return f"Continue task: {self.task} (already completed: {done_str}).{tail}"


class CheckpointLedger:
    """Single-use, 2-minute TTL, HMAC-SHA256-authenticated recovery checkpoint."""

    def __init__(
        self,
        directory: Path | str | None = None,
        *,
        ttl_s: float = CHECKPOINT_TTL_S,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        self.dir = Path(directory) if directory else DEFAULT_CHECKPOINT_DIR
        self.path = self.dir / "checkpoint.json"
        self.key_path = self.dir / "checkpoint.key"
        self.ttl_s = float(ttl_s)
        self.now_fn = now_fn

    def _key(self) -> bytes:
        self.dir.mkdir(parents=True, exist_ok=True)
        if self.key_path.is_file():
            return bytes.fromhex(self.key_path.read_text(encoding="utf-8").strip())
        raw = secrets.token_bytes(32)
        self.key_path.write_text(raw.hex(), encoding="utf-8")
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass
        return raw

    def _sign(self, payload: dict[str, Any]) -> str:
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hmac.new(self._key(), body, hashlib.sha256).hexdigest()

    def save(
        self,
        *,
        task: str,
        window: str = "",
        completed_steps: list[str] | tuple[str, ...] = (),
        remaining_hint: str = "",
    ) -> Checkpoint:
        cp = Checkpoint(
            task=task,
            window=window,
            completed_steps=tuple(str(s) for s in completed_steps[-20:]),
            remaining_hint=remaining_hint,
            created_at=float(self.now_fn()),
        )
        payload = {
            "task": cp.task,
            "window": cp.window,
            "completed_steps": list(cp.completed_steps),
            "remaining_hint": cp.remaining_hint,
            "created_at": cp.created_at,
        }
        envelope = {"payload": payload, "hmac": self._sign(payload)}
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        return cp

    def peek(self) -> Checkpoint | None:
        if not self.path.is_file():
            return None
        try:
            envelope = json.loads(self.path.read_text(encoding="utf-8"))
            payload = envelope.get("payload")
            sig = str(envelope.get("hmac") or "")
            if not isinstance(payload, dict) or not sig:
                return None
            if not hmac.compare_digest(self._sign(payload), sig):
                return None
            created_at = float(payload.get("created_at", 0.0))
            age = float(self.now_fn()) - created_at
            if age < 0 or age > self.ttl_s:
                return None
            return Checkpoint(
                task=str(payload.get("task", "")),
                window=str(payload.get("window", "")),
                completed_steps=tuple(str(s) for s in (payload.get("completed_steps") or ())),
                remaining_hint=str(payload.get("remaining_hint", "")),
                created_at=created_at,
            )
        except Exception:
            return None

    def consume(self) -> Checkpoint | None:
        cp = self.peek()
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass
        return cp
