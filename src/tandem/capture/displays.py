"""Display enumeration and cursor position (Linux Wayland/Hyprland/Sway/X11 & macOS Quartz)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys

from dataclasses import dataclass

from ..types import DisplayGeometry


@dataclass
class WindowInfo:
    """A window as the compositor sees it, in global pointer units."""

    pid: int
    title: str
    app: str
    x: float
    y: float
    w: float
    h: float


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
    if err or not count:
        err, ids, count = Q.CGGetOnlineDisplayList(16, None, None)
    main = Q.CGMainDisplayID()
    dids = list(ids)[:count] if (not err and count) else ([main] if main else [])
    if not dids:
        return []
    out = []
    for did in dids:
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


def _active_window_darwin() -> WindowInfo | None:
    """Focused macOS window via NSWorkspace + AXUIElement (fallback CGWindowList)."""
    try:
        from AppKit import NSWorkspace
    except Exception:
        return None
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return None
    pid = int(app.processIdentifier())
    app_name = str(app.localizedName() or "").strip()
    if app_name.lower() == "tandem":
        return None

    # 1. Try AXFocusedWindow / AXMainWindow (accurate title + bounds).
    try:
        import ApplicationServices as AS

        app_elem = AS.AXUIElementCreateApplication(pid)
        for key in ("AXFocusedWindow", "AXMainWindow"):
            err, w = AS.AXUIElementCopyAttributeValue(app_elem, key, None)
            if err != 0 or w is None:
                continue
            _, title = AS.AXUIElementCopyAttributeValue(w, "AXTitle", None)
            _, pos = AS.AXUIElementCopyAttributeValue(w, "AXPosition", None)
            _, size = AS.AXUIElementCopyAttributeValue(w, "AXSize", None)
            if pos is not None and size is not None:
                ok_p, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
                ok_s, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
                if ok_p and ok_s and s.width > 0 and s.height > 0:
                    return WindowInfo(
                        pid=pid,
                        title=str(title or app_name).strip(),
                        app=app_name,
                        x=float(p.x),
                        y=float(p.y),
                        w=float(s.width),
                        h=float(s.height),
                    )
    except Exception:
        pass

    # 2. Fallback: Quartz window list (works even before Accessibility is granted).
    try:
        import Quartz as Q  # noqa: N813

        opts = Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements
        for info in Q.CGWindowListCopyWindowInfo(opts, Q.kCGNullWindowID) or []:
            if int(info.get("kCGWindowOwnerPID", -1)) != pid or int(info.get("kCGWindowLayer", 1)) != 0:
                continue
            b = info.get("kCGWindowBounds") or {}
            w, h = float(b.get("Width", 0)), float(b.get("Height", 0))
            if w <= 0 or h <= 0:
                continue
            title = str(info.get("kCGWindowName") or app_name).strip()
            return WindowInfo(
                pid=pid,
                title=title,
                app=app_name,
                x=float(b.get("X", 0)),
                y=float(b.get("Y", 0)),
                w=w,
                h=h,
            )
    except Exception:
        pass
    return None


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
    # 2. X11 xdotool. Under Wayland it only knows where the pointer last crossed
    #    an XWayland window.
    if os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY") and shutil.which("xdotool"):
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


OWN_TITLES = {"Tandem", "Tandem Overlay", "Tandem Settings", "Tandem Help"}


def parse_hyprland_window(raw: str) -> WindowInfo | None:
    c = json.loads(raw)
    if not isinstance(c, dict) or not c.get("size"):
        return None
    return WindowInfo(
        int(c.get("pid") or 0), str(c.get("title") or ""), str(c.get("class") or c.get("initialClass") or ""),
        float(c["at"][0]), float(c["at"][1]), float(c["size"][0]), float(c["size"][1]),
    )


def parse_sway_tree(raw: str) -> WindowInfo | None:
    """The focused window. Its `rect` starts below the title bar once `window_rect` is added."""
    stack = [json.loads(raw)]
    while stack:
        n = stack.pop()
        if n.get("focused") and n.get("pid"):
            r, inner = n["rect"], n.get("window_rect") or {}
            app = n.get("app_id") or (n.get("window_properties") or {}).get("class") or ""
            return WindowInfo(
                int(n["pid"]), str(n.get("name") or ""), str(app),
                float(r["x"] + inner.get("x", 0)), float(r["y"] + inner.get("y", 0)),
                float(inner.get("width") or r["width"]), float(inner.get("height") or r["height"]),
            )
        stack.extend(n.get("nodes", []) + n.get("floating_nodes", []))
    return None


def _x11_window() -> WindowInfo | None:
    wid = (_run_text(["xdotool", "getactivewindow"]) or "").strip()
    if not wid:
        return None
    geo = dict(line.split("=", 1) for line in (_run_text(["xdotool", "getwindowgeometry", "--shell", wid]) or "").splitlines() if "=" in line)
    if not {"X", "Y", "WIDTH", "HEIGHT"} <= geo.keys():
        return None
    pid = (_run_text(["xdotool", "getwindowpid", wid]) or "").strip()
    title = (_run_text(["xdotool", "getwindowname", wid]) or "").rstrip("\n")
    return WindowInfo(
        int(pid) if pid.isdigit() else 0, title, "",
        float(geo["X"]), float(geo["Y"]), float(geo["WIDTH"]), float(geo["HEIGHT"]),
    )


def active_window_info() -> WindowInfo | None:
    """The focused window that is not Tandem's own, or None."""
    win = None
    try:
        if sys.platform == "darwin":
            win = _active_window_darwin()
        elif os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
            win = parse_hyprland_window(_run_text(["hyprctl", "-j", "activewindow"], 0.5) or "null")
        elif os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
            win = parse_sway_tree(_run_text(["swaymsg", "-t", "get_tree"], 0.5) or "{}")
        elif os.environ.get("DISPLAY") and shutil.which("xdotool"):
            win = _x11_window()
    except Exception:
        return None
    return None if win is None or win.title in OWN_TITLES or win.w <= 0 else win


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
    """If Tandem's own window has focus, give it back to the previous one (Hyprland).

    When it does not, this must do nothing: "last" would then be some other app,
    and the next command would land there."""
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        win = parse_hyprland_window(_run_text(["hyprctl", "-j", "activewindow"], 0.5) or "null")
        if win is None or win.title not in OWN_TITLES:
            return
        r = _run_text(["hyprctl", "dispatch", "hl.dsp.focus({ last = true })"])
        if not r or r.strip() != "ok":
            _run_text(["hyprctl", "dispatch", "focuscurrentorlast"])


def active_window_display(displays: list[DisplayGeometry] | None = None) -> DisplayGeometry | None:
    """Return the display containing the currently focused non-Tandem window."""
    if sys.platform == "darwin":
        win = active_window_info()
        if win is None:
            return None
        return display_at(win.x + win.w / 2, win.y + win.h / 2, displays or list_displays())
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
