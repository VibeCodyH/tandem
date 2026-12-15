"""Instant offline local commands (inspired by Opensky).

Zero API latency, zero cost: handles everyday hands-free navigation, shortcuts,
scrolling, clicking, typing, app launching, and screenshots directly on Linux.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess

from .act.events import HeldState, OSEvent, plan_events
from .act.keys import parse_combo
from .capture.displays import cursor_position, pick_display
from .commands import parse_line


@dataclass
class LocalCommandResult:
    matched: bool
    summary: str = ""
    dry_run: bool = False
    error: str | None = None


_APP_LAUNCHERS: dict[str, list[list[str]]] = {
    "browser": [["xdg-open", "https://www.google.com"], ["firefox"], ["chromium"], ["google-chrome"]],
    "firefox": [["firefox"]],
    "chrome": [["google-chrome"], ["chromium"]],
    "chromium": [["chromium"], ["google-chrome"]],
    "files": [["xdg-open", str(Path.home())], ["dolphin"], ["nautilus"], ["thunar"]],
    "terminal": [["ghostty"], ["kitty"], ["alacritty"], ["wezterm"], ["konsole"], ["gnome-terminal"]],
    "calculator": [["kcalc"], ["gnome-calculator"], ["qalculate-gtk"]],
    "settings": [["systemsettings"], ["gnome-control-center"]],
    "notes": [["obsidian"], ["kate"], ["gnome-text-editor"]],
    "editor": [["code"], ["kate"], ["gnome-text-editor"]],
    "music": [["spotify"]],
    "spotify": [["spotify"]],
    "slack": [["slack"]],
    "discord": [["discord"], ["vesktop"]],
}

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


def _launch_app(name: str, dry_run: bool) -> LocalCommandResult:
    key = name.strip().lower()
    candidates = _APP_LAUNCHERS.get(key)
    if not candidates:
        if shutil.which(key):
            candidates = [[key]]
        else:
            return LocalCommandResult(False)
    chosen = next((c for c in candidates if shutil.which(c[0])), None)
    if chosen is None:
        return LocalCommandResult(True, error=f"no installed launcher found for {key!r}", dry_run=dry_run)
    if dry_run:
        return LocalCommandResult(True, summary=f"[dry-run] open {key} ({' '.join(chosen)})", dry_run=True)
    subprocess.Popen(chosen, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return LocalCommandResult(True, summary=f"opened {key}")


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

    # 1. Open app
    m = re.match(r"^(?:open|launch)\s+([a-z0-9._-]+)$", low)
    if m:
        return _launch_app(m.group(1), dry_run)

    # 2. Screenshot
    if low in {"screenshot", "take a screenshot", "copy screenshot"}:
        return _take_screenshot(dry_run)

    # 3. Hyprland workspaces (instant hands-free navigation)
    m = re.match(r"^(?:workspace|go to workspace|switch to workspace)\s+(\d+)$", low)
    if m and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        ws = int(m.group(1))
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] workspace {ws}", dry_run=True)
        r = subprocess.run(["hyprctl", "dispatch", f"hl.dsp.workspace.goto({ws})"], capture_output=True, text=True, check=False)
        if r.returncode != 0 or r.stdout.strip() != "ok":
            subprocess.run(["hyprctl", "dispatch", "workspace", str(ws)], capture_output=True, text=True, check=False)
        return LocalCommandResult(True, summary=f"switched to workspace {ws}")

    # 4. Scroll at current pointer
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

    # 5. Click at current pointer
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

    # 6. Direct type command: `type Hello world`
    m = re.match(r"^type\s+(.+)$", raw, flags=re.IGNORECASE | re.DOTALL)
    if m:
        payload = m.group(1).strip()
        if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in {'"', "'"}:
            payload = payload[1:-1]
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] type {payload!r}", dry_run=True)
        backend.post(OSEvent("unicode", text=payload))
        return LocalCommandResult(True, summary=f"typed {payload!r}")

    # 7. Direct press command: `press ctrl+l` / `press primary+a`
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

    # 8. Everyday hands-free phrase shortcuts
    if low in _SHORTCUT_PHRASES:
        combo = _SHORTCUT_PHRASES[low]
        cmd = parse_line(f"press {combo}")
        evs = plan_events(cmd, None, HeldState())
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] {low} ({combo})", dry_run=True)
        _post_events(backend, evs)
        return LocalCommandResult(True, summary=f"{low} ({combo})")

    return LocalCommandResult(False)
