"""Display enumeration and cursor position (Linux Wayland/Hyprland/Sway/X11 & macOS Quartz)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

from ..types import DisplayGeometry


def _run_text(cmd: list[str], timeout: float = 2.0) -> str | None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return r.stdout if r.returncode == 0 else None
    except Exception:
        return None


# ----------------------------------------------------------------------- macOS
def _list_displays_darwin() -> list[DisplayGeometry]:
    import Quartz as Q  # noqa: N813

    err, ids, count = Q.CGGetActiveDisplayList(16, None, None)
    if err:
        return []
    main = Q.CGMainDisplayID()
    out = []
    for did in list(ids)[:count]:
        b = Q.CGDisplayBounds(did)
        mode = Q.CGDisplayCopyDisplayMode(did)
        scale = 1.0
        if mode is not None and Q.CGDisplayModeGetWidth(mode):
            scale = Q.CGDisplayModeGetPixelWidth(mode) / Q.CGDisplayModeGetWidth(mode)
        out.append(
            DisplayGeometry(
                display_id=int(did),
                x=float(b.origin.x),
                y=float(b.origin.y),
                width_pt=float(b.size.width),
                height_pt=float(b.size.height),
                scale=float(scale),
                is_main=int(did) == int(main),
            )
        )
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


def _cursor_position_darwin() -> tuple[float, float]:
    import Quartz as Q  # noqa: N813

    p = Q.CGEventGetLocation(Q.CGEventCreate(None))
    return float(p.x), float(p.y)


# ----------------------------------------------------------------------- Linux
def parse_hyprland_monitors(raw: str) -> list[DisplayGeometry]:
    data = json.loads(raw)
    out: list[DisplayGeometry] = []
    for idx, m in enumerate(data):
        if m.get("disabled"):
            continue
        scale = float(m.get("scale") or 1.0)
        transform = int(m.get("transform") or 0)
        w = float(m["width"])
        h = float(m["height"])
        if transform % 2 == 1:
            w, h = h, w
        out.append(
            DisplayGeometry(
                display_id=int(m.get("id", idx)),
                x=float(m.get("x", 0)),
                y=float(m.get("y", 0)),
                width_pt=round(w / scale, 2),
                height_pt=round(h / scale, 2),
                scale=scale,
                is_main=bool(m.get("focused", False)),
                name=str(m.get("name", "")),
            )
        )
    if out and not any(d.is_main for d in out):
        out[0].is_main = True
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


def parse_sway_outputs(raw: str) -> list[DisplayGeometry]:
    data = json.loads(raw)
    out: list[DisplayGeometry] = []
    for idx, o in enumerate(data):
        if not o.get("active", True):
            continue
        rect = o.get("rect") or {}
        scale = float(o.get("scale") or 1.0)
        out.append(
            DisplayGeometry(
                display_id=idx,
                x=float(rect.get("x", 0)),
                y=float(rect.get("y", 0)),
                width_pt=float(rect.get("width", 1920)),
                height_pt=float(rect.get("height", 1080)),
                scale=scale,
                is_main=bool(o.get("focused", idx == 0)),
                name=str(o.get("name", "")),
            )
        )
    if out and not any(d.is_main for d in out):
        out[0].is_main = True
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


def parse_wlr_randr(raw: str) -> list[DisplayGeometry]:
    data = json.loads(raw)
    out: list[DisplayGeometry] = []
    for idx, o in enumerate(data):
        if not o.get("enabled", True):
            continue
        pos = o.get("position") or {}
        scale = float(o.get("scale") or 1.0)
        modes = o.get("modes") or []
        cur = next((m for m in modes if m.get("current")), modes[0] if modes else {})
        w = float(cur.get("width", 1920))
        h = float(cur.get("height", 1080))
        if str(o.get("transform", "")) in {"90", "270", "flipped-90", "flipped-270"}:
            w, h = h, w
        out.append(
            DisplayGeometry(
                display_id=idx,
                x=float(pos.get("x", 0)),
                y=float(pos.get("y", 0)),
                width_pt=round(w / scale, 2),
                height_pt=round(h / scale, 2),
                scale=scale,
                is_main=idx == 0,
                name=str(o.get("name", "")),
            )
        )
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


_XRANDR_RE = re.compile(
    r"^(\S+)\s+connected\s+(primary\s+)?(\d+)x(\d+)\+(-?\d+)\+(-?\d+)",
    re.MULTILINE,
)


def parse_xrandr(raw: str) -> list[DisplayGeometry]:
    out: list[DisplayGeometry] = []
    for idx, m in enumerate(_XRANDR_RE.finditer(raw)):
        name, primary, w, h, x, y = m.groups()
        out.append(
            DisplayGeometry(
                display_id=idx,
                x=float(x),
                y=float(y),
                width_pt=float(w),
                height_pt=float(h),
                scale=1.0,
                is_main=bool(primary),
                name=name,
            )
        )
    if out and not any(d.is_main for d in out):
        out[0].is_main = True
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


def _list_displays_linux() -> list[DisplayGeometry]:
    # 1. Hyprland
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        raw = _run_text(["hyprctl", "-j", "monitors"])
        if raw:
            try:
                ds = parse_hyprland_monitors(raw)
                if ds:
                    return ds
            except Exception:
                pass
    # 2. Sway
    if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
        raw = _run_text(["swaymsg", "-t", "get_outputs"])
        if raw:
            try:
                ds = parse_sway_outputs(raw)
                if ds:
                    return ds
            except Exception:
                pass
    # 3. Generic wlroots Wayland
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wlr-randr"):
        raw = _run_text(["wlr-randr", "--json"])
        if raw:
            try:
                ds = parse_wlr_randr(raw)
                if ds:
                    return ds
            except Exception:
                pass
    # 4. X11 xrandr
    if os.environ.get("DISPLAY") and shutil.which("xrandr"):
        raw = _run_text(["xrandr", "--query"])
        if raw:
            ds = parse_xrandr(raw)
            if ds:
                return ds
    # 5. mss fallback (X11)
    try:
        import mss

        with mss.mss() as sct:
            mons = sct.monitors[1:] or sct.monitors
            return [
                DisplayGeometry(
                    display_id=i,
                    x=float(m["left"]),
                    y=float(m["top"]),
                    width_pt=float(m["width"]),
                    height_pt=float(m["height"]),
                    scale=1.0,
                    is_main=i == 0,
                )
                for i, m in enumerate(mons)
            ]
    except Exception:
        return []


def _cursor_position_linux() -> tuple[float, float]:
    # 1. Hyprland
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        raw = _run_text(["hyprctl", "-j", "cursorpos"])
        if raw:
            try:
                d = json.loads(raw)
                return float(d["x"]), float(d["y"])
            except Exception:
                pass
    # 2. X11 xdotool
    if os.environ.get("DISPLAY") and shutil.which("xdotool"):
        raw = _run_text(["xdotool", "getmouselocation", "--shell"])
        if raw:
            vals: dict[str, float] = {}
            for line in raw.splitlines():
                k, _, v = line.partition("=")
                if k in ("X", "Y"):
                    try:
                        vals[k] = float(v)
                    except ValueError:
                        pass
            if "X" in vals and "Y" in vals:
                return vals["X"], vals["Y"]
    return 0.0, 0.0


# ------------------------------------------------------------------ public API
def list_displays() -> list[DisplayGeometry]:
    if sys.platform == "darwin":
        return _list_displays_darwin()
    return _list_displays_linux()


def cursor_position() -> tuple[float, float]:
    if sys.platform == "darwin":
        return _cursor_position_darwin()
    return _cursor_position_linux()


def display_at(x: float, y: float, displays: list[DisplayGeometry] | None = None) -> DisplayGeometry | None:
    for d in displays or list_displays():
        if d.x <= x < d.x + d.width_pt and d.y <= y < d.y + d.height_pt:
            return d
    return None


def is_tandem_window_floating() -> bool:
    """True if the Tandem bar is floating (safe to hide/show without retiling)."""
    if not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")):
        return True
    raw = _run_text(["hyprctl", "-j", "clients"])
    if not raw:
        return False
    try:
        for c in json.loads(raw):
            if str(c.get("class", "")).lower() == "tandem" or str(c.get("title", "")) == "Tandem":
                return bool(c.get("floating", False))
    except Exception:
        return False
    return False


def get_tandem_window_pos() -> tuple[int, int] | None:
    """Read the Tandem window's exact global (x, y) position from Hyprland."""
    if not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")):
        return None
    raw = _run_text(["hyprctl", "-j", "clients"])
    if not raw:
        return None
    try:
        for c in json.loads(raw):
            if str(c.get("title", "")) == "Tandem":
                at = c.get("at")
                if isinstance(at, list) and len(at) == 2:
                    return int(at[0]), int(at[1])
    except Exception:
        return None
    return None


def move_tandem_window(x: int, y: int) -> bool:
    """Move the floating Tandem window to exact global (x, y) coordinates on Hyprland."""
    if not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")):
        return False
    ix, iy = int(round(x)), int(round(y))
    r = _run_text(
        ["hyprctl", "dispatch", f"hl.dsp.window.move({{ exact = true, x = {ix}, y = {iy}, window = 'title:^Tandem$' }})"]
    )
    if r and r.strip() == "ok":
        return True
    r2 = _run_text(["hyprctl", "dispatch", f"movewindowpixel exact {ix} {iy},title:^Tandem$"])
    return bool(r2 and r2.strip() == "ok")


def focus_last_window() -> None:
    """Return focus to the previous non-Tandem window on Hyprland."""
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        r = _run_text(["hyprctl", "dispatch", "hl.dsp.focus({ last = true })"])
        if not r or r.strip() != "ok":
            _run_text(["hyprctl", "dispatch", "focuscurrentorlast"])


def active_window_display(displays: list[DisplayGeometry] | None = None) -> DisplayGeometry | None:
    """Return the display containing the currently focused non-Tandem window (Hyprland)."""
    if not (os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl")):
        return None
    raw = _run_text(["hyprctl", "-j", "activewindow"])
    if not raw:
        return None
    try:
        win = json.loads(raw)
        if not isinstance(win, dict) or not win:
            return None
        if str(win.get("class", "")).lower() == "tandem":
            return None
        mon_id = win.get("monitor")
        if mon_id is None:
            return None
        for d in displays or list_displays():
            if d.display_id == int(mon_id):
                return d
    except Exception:
        return None
    return None


def combined_display(displays: list[DisplayGeometry] | None = None) -> DisplayGeometry:
    """Virtual bounding box spanning all active displays (for multi-monitor capture)."""
    ds = displays or list_displays()
    if not ds:
        raise RuntimeError("no active display: check your display server (Hyprland/Wayland/X11) and retry")
    if len(ds) == 1:
        return ds[0]
    min_x = min(d.x for d in ds)
    min_y = min(d.y for d in ds)
    max_x = max(d.x + d.width_pt for d in ds)
    max_y = max(d.y + d.height_pt for d in ds)
    return DisplayGeometry(
        display_id=-1,
        x=min_x,
        y=min_y,
        width_pt=max_x - min_x,
        height_pt=max_y - min_y,
        scale=1.0,
        is_main=True,
        name="ALL",
    )


def pick_display(index: int = 0) -> DisplayGeometry:
    """index -1 = all displays combined; 0 = active window/cursor display; 1..N = Nth display."""
    displays = list_displays()
    if not displays:
        raise RuntimeError("no active display: check your display server (Hyprland/Wayland/X11) and retry")
    if index < 0:
        return combined_display(displays)
    if index > 0:
        return displays[min(index, len(displays)) - 1]
    win_d = active_window_display(displays)
    if win_d is not None:
        return win_d
    x, y = cursor_position()
    return display_at(x, y, displays) or displays[0]
