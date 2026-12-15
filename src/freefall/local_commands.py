"""Instant offline local commands (inspired by Opensky).

Zero API latency, zero cost: handles everyday hands-free navigation, opening
websites & apps, web search, shortcuts, scrolling, clicking, typing, and
screenshots directly on Linux.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
import shutil
import subprocess

from .act.events import HeldState, OSEvent, plan_events
from .act.keys import parse_combo
from .capture.displays import cursor_position, pick_display
from .commands import parse_line
from .open_target import launch_target, resolve_open_target, search_url


@dataclass
class LocalCommandResult:
    matched: bool
    summary: str = ""
    dry_run: bool = False
    error: str | None = None


_SHORTCUT_PHRASES: dict[str, str] = {
    "copy": "ctrl+c",
    "copy that": "ctrl+c",
    "paste": "ctrl+v",
    "paste that": "ctrl+v",
    "cut": "ctrl+x",
    "undo": "ctrl+z",
    "redo": "ctrl+shift+z",
    "select all": "ctrl+a",
    "save": "ctrl+s",
    "find": "ctrl+f",
    "new tab": "ctrl+t",
    "close tab": "ctrl+w",
    "reopen tab": "ctrl+shift+t",
    "next tab": "ctrl+tab",
    "previous tab": "ctrl+shift+tab",
    "address bar": "ctrl+l",
    "refresh": "ctrl+r",
    "reload": "ctrl+r",
    "zoom in": "ctrl+=",
    "zoom out": "ctrl+-",
    "reset zoom": "ctrl+0",
    "go back": "alt+left",
    "back": "alt+left",
    "go forward": "alt+right",
    "forward": "alt+right",
    "switch window": "alt+tab",
    "next window": "alt+tab",
    "close window": "alt+f4",
    "page down": "pagedown",
    "page up": "pageup",
    "top of page": "ctrl+home",
    "bottom of page": "ctrl+end",
    "enter": "return",
    "press enter": "return",
    "escape": "escape",
    "backspace": "delete",
    "tab": "tab",
    "space": "space",
    "volume up": "volumeup",
    "volume down": "volumedown",
    "mute": "mute",
}


def _clean_utterance(text: str) -> str:
    return re.sub(r"[.!?]+$", "", text.strip()).strip()


def _open_direct(target: str, dry_run: bool) -> LocalCommandResult:
    label, cmd = resolve_open_target(target)
    if not cmd:
        return LocalCommandResult(False)
    if dry_run:
        return LocalCommandResult(True, summary=f"[dry-run] open {label}", dry_run=True)
    ok, msg = launch_target(target)
    if not ok:
        return LocalCommandResult(True, error=msg, dry_run=False)
    return LocalCommandResult(True, summary=msg)


def _take_screenshot(dry_run: bool) -> LocalCommandResult:
    if dry_run:
        return LocalCommandResult(True, summary="[dry-run] screenshot to clipboard", dry_run=True)
    if shutil.which("grim") and shutil.which("wl-copy"):
        d = pick_display(0)
        cmd = ["grim", "-o", d.name, "-"] if d.name else ["grim", "-"]
        p1 = subprocess.run(cmd, capture_output=True, timeout=5.0, check=False)
        if p1.returncode == 0 and p1.stdout:
            subprocess.run(["wl-copy", "--type", "image/png"], input=p1.stdout, timeout=3.0, check=False)
            return LocalCommandResult(True, summary=f"copied screenshot of {d.name or 'screen'} to clipboard")
    return LocalCommandResult(True, error="screenshot requires grim and wl-copy")


def _post_events(backend, events: list[OSEvent]) -> None:
    for ev in events:
        backend.post(ev)


def try_local_command(text: str, backend, *, dry_run: bool = False) -> LocalCommandResult:
    """Try to handle `text` locally without calling an AI model.

    Returns LocalCommandResult(matched=False) if the request should go to the LLM.
    """
    raw = text.strip()
    if not raw:
        return LocalCommandResult(False)
    cleaned = _clean_utterance(raw)
    low = cleaned.lower()

    # 1. Open / go to website, URL, or app (also catch common STT no-space merges like "Openx")
    m = re.match(r"^(?:please\s+)?(?:open|launch|go\s+to|visit)(?:\s+(?:up\s+)?|\b)(.+)$", low)
    if not m:
        m = re.match(r"^open(x|twitter|youtube|reddit|github|gmail|google|brave|discord|terminal|files|spotify|slack|chrome|firefox)$", low)
    if m:
        target = m.group(1).strip()
        if target in {"ex", "eggs", "acts"}:
            target = "x"
        # Only short-circuit simple open requests (not multi-step "open X and post ...")
        if not re.search(r"\b(and|then|to\s+find|to\s+search|for\s+me)\b", target):
            res = _open_direct(target, dry_run)
            if res.matched:
                return res

    # 2. Instant web / YouTube search
    m = re.match(r"^(?:please\s+)?(?:search\s+youtube\s+(?:for\s+)?|youtube\s+)(.+)$", cleaned, flags=re.I)
    if m:
        url = search_url(m.group(1), engine="youtube")
        return _open_direct(url, dry_run)

    m = re.match(r"^(?:please\s+)?(?:google|search\s+(?:google\s+)?for)\s+(.+)$", cleaned, flags=re.I)
    if m:
        url = search_url(m.group(1), engine="google")
        return _open_direct(url, dry_run)

    # 3. Screenshot
    if low in {"screenshot", "take a screenshot", "copy screenshot"}:
        return _take_screenshot(dry_run)

    # 4. Hyprland workspaces (instant hands-free navigation)
    m = re.match(r"^(?:workspace|go to workspace|switch to workspace)\s+(\d+)$", low)
    if m and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        ws = int(m.group(1))
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] workspace {ws}", dry_run=True)
        r = subprocess.run(["hyprctl", "dispatch", f"hl.dsp.workspace.goto({ws})"], capture_output=True, text=True, check=False)
        if r.returncode != 0 or r.stdout.strip() != "ok":
            subprocess.run(["hyprctl", "dispatch", "workspace", str(ws)], capture_output=True, text=True, check=False)
        return LocalCommandResult(True, summary=f"switched to workspace {ws}")

    # 5. Scroll at current pointer
    m = re.match(r"^scroll\s+(down|up|left|right)(?:\s+(\d+))?$", low)
    if m:
        direction, amt_s = m.group(1), m.group(2)
        lines = max(1, min(30, round(int(amt_s) / 40))) if amt_s else 5
        dx = dy = 0
        if direction == "down":
            dy = -lines
        elif direction == "up":
            dy = lines
        elif direction == "right":
            dx = -lines
        elif direction == "left":
            dx = lines
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] scroll {direction} ({lines} lines)", dry_run=True)
        cx, cy = cursor_position()
        backend.post(OSEvent("scroll", cx, cy, dx=dx, dy=dy))
        return LocalCommandResult(True, summary=f"scrolled {direction}")

    # 6. Click at current pointer
    if low in {"click", "left click", "double click", "right click", "middle click"}:
        button = "right" if "right" in low else ("middle" if "middle" in low else "left")
        count = 2 if "double" in low else 1
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] {low} at cursor", dry_run=True)
        cx, cy = cursor_position()
        for n in range(1, count + 1):
            backend.post(OSEvent("mouse_down", cx, cy, button=button, click_state=n))
            backend.post(OSEvent("mouse_up", cx, cy, button=button, click_state=n))
        return LocalCommandResult(True, summary=f"{low} at ({cx:.0f}, {cy:.0f})")

    # 7. Direct type command: `type Hello world`
    m = re.match(r"^type\s+(.+)$", raw, flags=re.IGNORECASE | re.DOTALL)
    if m:
        payload = m.group(1).strip()
        if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in {'"', "'"}:
            payload = payload[1:-1]
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] type {payload!r}", dry_run=True)
        backend.post(OSEvent("unicode", text=payload))
        return LocalCommandResult(True, summary=f"typed {payload!r}")

    # 8. Direct press command: `press ctrl+l` / `press primary+a`
    m = re.match(r"^press\s+(.+)$", low)
    if m:
        combo = m.group(1).replace("primary", "ctrl")
        keys = parse_combo(combo)
        if keys:
            cmd = parse_line(f"press {'+'.join(keys)}")
            evs = plan_events(cmd, None, HeldState())
            if dry_run:
                return LocalCommandResult(True, summary=f"[dry-run] press {'+'.join(keys)}", dry_run=True)
            _post_events(backend, evs)
            return LocalCommandResult(True, summary=f"pressed {'+'.join(keys)}")

    # 9. Everyday hands-free phrase shortcuts
    if low in _SHORTCUT_PHRASES:
        combo = _SHORTCUT_PHRASES[low]
        cmd = parse_line(f"press {combo}")
        evs = plan_events(cmd, None, HeldState())
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] {low} ({combo})", dry_run=True)
        _post_events(backend, evs)
        return LocalCommandResult(True, summary=f"{low} ({combo})")

    return LocalCommandResult(False)
