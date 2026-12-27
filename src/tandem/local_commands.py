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
import sys

from .act.events import HeldState, OSEvent, plan_events
from .act.keys import MODIFIERS, parse_combo
from .capture.displays import cursor_position, pick_display
from .commands import parse_line
from .handsfree import MAX_REPEAT, clean, parse_times
from .open_target import launch_target, resolve_open_target, search_url


@dataclass
class LocalCommandResult:
    matched: bool
    summary: str = ""
    dry_run: bool = False
    error: str | None = None
    typed: str = ""  # text put into the focused field, so "scratch that" can take it back


def shortcut_phrases(platform: str | None = None) -> dict[str, str]:
    """Return OS-aware everyday shortcut phrases (`cmd+*` on macOS, `ctrl+`/`alt+` elsewhere)."""
    plat = sys.platform if platform is None else platform
    mac = plat == "darwin"
    mod = "cmd" if mac else "ctrl"
    return {
        "copy": f"{mod}+c",
        "copy that": f"{mod}+c",
        "paste": f"{mod}+v",
        "paste that": f"{mod}+v",
        "cut": f"{mod}+x",
        "cut that": f"{mod}+x",
        "undo": f"{mod}+z",
        "undo that": f"{mod}+z",
        "redo": f"{mod}+shift+z",
        "redo that": f"{mod}+shift+z",
        "select all": f"{mod}+a",
        "save": f"{mod}+s",
        "find": f"{mod}+f",
        "new tab": f"{mod}+t",
        "close tab": f"{mod}+w",
        "reopen tab": f"{mod}+shift+t",
        "next tab": "ctrl+tab",
        "previous tab": "ctrl+shift+tab",
        "address bar": f"{mod}+l",
        "refresh": f"{mod}+r",
        "reload": f"{mod}+r",
        "zoom in": f"{mod}+=",
        "zoom out": f"{mod}+-",
        "reset zoom": f"{mod}+0",
        "go back": "cmd+[" if mac else "alt+left",
        "back": "cmd+[" if mac else "alt+left",
        "go forward": "cmd+]" if mac else "alt+right",
        "forward": "cmd+]" if mac else "alt+right",
        "switch window": "cmd+tab" if mac else "alt+tab",
        "next window": "cmd+tab" if mac else "alt+tab",
        "close window": "cmd+w" if mac else "alt+f4",
        "page down": "pagedown",
        "page up": "pageup",
        "top of page": "cmd+up" if mac else "ctrl+home",
        "bottom of page": "cmd+down" if mac else "ctrl+end",
        "enter": "return",
        "press enter": "return",
        "escape": "escape",
        "backspace": "delete",
        "delete that": "delete",
        "tab": "tab",
        "space": "space",
        "volume up": "volumeup",
        "volume down": "volumedown",
        "mute": "mute",
    }


_SHORTCUT_PHRASES: dict[str, str] = shortcut_phrases()


def _clean_utterance(text: str) -> str:
    return re.sub(r"[.!?]+$", "", text.strip()).strip()


_SPOKEN_KEYS = {
    "page up": "pageup", "page down": "pagedown", "up arrow": "up", "down arrow": "down", "left arrow": "left",
    "right arrow": "right", "arrow up": "up", "arrow down": "down", "arrow left": "left", "arrow right": "right",
    "space bar": "space", "back space": "backspace", "caps lock": "capslock", "forward delete": "del",
    "question mark": "shift+/", "full stop": ".", "dash": "-", "hyphen": "-", "windows": "super",
    "volume up": "volumeup", "volume down": "volumedown", "delete": "del",
}


def spoken_combo(said: str, *, platform: str | None = None) -> tuple[list[str], int] | None:
    """"control shift t", "ctrl + c", "enter three times" -> (keys, times); None if any word is not a key."""
    plat = sys.platform if platform is None else platform
    primary = "cmd" if plat == "darwin" else "ctrl"
    t = clean(said).replace("primary", primary)
    times = 1
    m = re.match(r"^(.+?) (\S+ times|twice|once)$", t)
    n = parse_times(m.group(2)) if m else None
    if n:
        t, times = m.group(1), max(1, min(MAX_REPEAT, n))
    for words, key in _SPOKEN_KEYS.items():
        t = re.sub(rf"\b{words}\b", key, t)
    t = re.sub(r"\bf (\d{1,2})\b", r"f\1", t)
    parts = [w for w in re.split(r"\s+(?:plus\s+)?|\+", t) if w and w not in {"key", "the", "letter", "and"}]
    keys = parse_combo("+".join(parts)) if parts else None
    # One modifier alone, or "a b c", is not something people press.
    if not keys or sum(k not in MODIFIERS for k in keys) != 1:
        return None
    return keys, times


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


def split_chained_commands(text: str) -> list[str]:
    """Split unquoted `and` / `then` connectors into chained command segments.

    Never splits inside single or double quotes, and leaves single commands
    (or `type ...` dictations) untouched.
    """
    raw = (text or "").strip()
    if not raw or re.match(r"^type\s+", raw, re.I):
        return [raw] if raw else []
    parts: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
            i += 1
            continue
        m = re.match(r"\s+(?:and\s+then|and|then)\s+", raw[i:], re.I)
        if m:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
            i += m.end()
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def try_local_command(
    text: str,
    backend,
    *,
    dry_run: bool = False,
    platform: str | None = None,
    _allow_chain: bool = True,
) -> LocalCommandResult:
    """Try to handle `text` locally without calling an AI model.

    Returns LocalCommandResult(matched=False) if the request should go to the LLM.
    """
    raw = text.strip()
    if not raw:
        return LocalCommandResult(False)
    cleaned = _clean_utterance(raw)
    low = cleaned.lower()
    shortcuts = shortcut_phrases(platform)

    # 0. Safe chained local commands ("select all and copy", "copy then next tab then paste").
    # All-or-nothing: only runs when every segment resolves as a valid local command.
    if _allow_chain:
        segments = split_chained_commands(cleaned)
        if 2 <= len(segments) <= 6:
            previews = [
                try_local_command(seg, backend, dry_run=True, platform=platform, _allow_chain=False)
                for seg in segments
            ]
            if all(p.matched and not p.error for p in previews):
                if dry_run:
                    return LocalCommandResult(
                        True,
                        summary=" -> ".join(p.summary for p in previews),
                        dry_run=True,
                    )
                summaries: list[str] = []
                last_typed = ""
                for seg in segments:
                    res = try_local_command(seg, backend, dry_run=False, platform=platform, _allow_chain=False)
                    if res.error:
                        return LocalCommandResult(True, summary=" -> ".join(summaries), error=res.error)
                    summaries.append(res.summary)
                    if res.typed:
                        last_typed = res.typed
                return LocalCommandResult(True, summary=" -> ".join(summaries), typed=last_typed)

    # "scroll down three times", "page down twice"
    m = re.match(r"^(.+?) (twice|\S+ times)$", low)
    times = parse_times(m.group(2)) if m and not low.startswith(("type ", "press ")) else None
    if times and (low.startswith("scroll ") or m.group(1) in shortcuts or m.group(1).endswith("click")):
        res = LocalCommandResult(False)
        for _ in range(min(times, MAX_REPEAT)):
            res = try_local_command(m.group(1), backend, dry_run=dry_run, platform=platform)
            if not res.matched or res.error or dry_run:
                break
        if res.matched and not res.error:
            res.summary += f" {times} times"
        return res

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
    m = re.match(r"^(?:please\s+)?(?:search\s+youtube\s+(?:for\s+)?|youtube\s+search\s+(?:for\s+)?)(.+)$", cleaned, flags=re.I)
    if m:
        url = search_url(m.group(1), engine="youtube")
        return _open_direct(url, dry_run)

    m = re.match(r"^(?:please\s+)?(?:google|search\s+(?:google\s+)?for)\s+(.+)$", cleaned, flags=re.I)
    if m and m.group(1).lower() not in {"it", "that", "this"}:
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
        backend.post(OSEvent("scroll", dx=dx, dy=dy))
        return LocalCommandResult(True, summary=f"scrolled {direction}")

    # 6. Click at current pointer
    if low in {"click", "left click", "double click", "right click", "middle click"}:
        button = "right" if "right" in low else ("middle" if "middle" in low else "left")
        count = 2 if "double" in low else 1
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] {low} at cursor", dry_run=True)
        # No position: the pointer is already there, and not every desktop can say where that is.
        for n in range(1, count + 1):
            backend.post(OSEvent("mouse_down", button=button, click_state=n))
            backend.post(OSEvent("mouse_up", button=button, click_state=n))
        return LocalCommandResult(True, summary=f"{low} where the pointer is")

    # 7. Direct type command: `type Hello world`
    m = re.match(r"^type\s+(.+)$", raw, flags=re.IGNORECASE | re.DOTALL)
    if m:
        payload = m.group(1).strip()
        if len(payload) >= 2 and payload[0] == payload[-1] and payload[0] in {'"', "'"}:
            payload = payload[1:-1]
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] type {len(payload)} characters", dry_run=True)
        backend.post(OSEvent("unicode", text=payload))
        return LocalCommandResult(True, summary=f"typed {len(payload)} characters", typed=payload)

    # 8. Direct press command: `press ctrl+l` / `press primary+a`
    m = re.match(r"^press\s+(.+)$", low)
    if m:
        spoken = spoken_combo(m.group(1), platform=platform)
        if spoken:
            keys, times = spoken
            cmd = parse_line(f"press {'+'.join(keys)}")
            evs = plan_events(cmd, None, HeldState())
            name = "+".join(keys) + (f" {times} times" if times > 1 else "")
            if dry_run:
                return LocalCommandResult(True, summary=f"[dry-run] press {name}", dry_run=True)
            for _ in range(times):
                _post_events(backend, evs)
            return LocalCommandResult(True, summary=f"pressed {name}")

    # 9. Everyday hands-free phrase shortcuts
    if low in shortcuts:
        combo = shortcuts[low]
        cmd = parse_line(f"press {combo}")
        evs = plan_events(cmd, None, HeldState())
        if dry_run:
            return LocalCommandResult(True, summary=f"[dry-run] {low} ({combo})", dry_run=True)
        _post_events(backend, evs)
        return LocalCommandResult(True, summary=f"{low} ({combo})")

    return LocalCommandResult(False)
