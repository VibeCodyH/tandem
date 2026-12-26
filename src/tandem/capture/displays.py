"""Display enumeration and cursor position (Linux Wayland/Hyprland/Sway/X11, macOS Quartz, Windows Win32)."""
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
_last_darwin_window: tuple[int, str, tuple[float, float, float, float]] | None = None
_last_win32_hwnd: int = 0
AX_MESSAGING_TIMEOUT_S = 0.2


def _set_ax_timeout(AS, elem, timeout_s: float = AX_MESSAGING_TIMEOUT_S) -> None:
    if elem is not None and hasattr(AS, "AXUIElementSetMessagingTimeout"):
        try:
            AS.AXUIElementSetMessagingTimeout(elem, float(timeout_s))
        except Exception:
            pass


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
    global _last_darwin_window
    try:
        import ApplicationServices as AS

        app_elem = AS.AXUIElementCreateApplication(pid)
        _set_ax_timeout(AS, app_elem)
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
                    t = str(title or app_name).strip()
                    _last_darwin_window = (pid, t, (float(p.x), float(p.y), float(s.width), float(s.height)))
                    return WindowInfo(
                        pid=pid,
                        title=t,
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
            x, y = float(b.get("X", 0)), float(b.get("Y", 0))
            _last_darwin_window = (pid, title, (x, y, w, h))
            return WindowInfo(
                pid=pid,
                title=title,
                app=app_name,
                x=x,
                y=y,
                w=w,
                h=h,
            )
    except Exception:
        pass
    return None


# ------------------------------------------------------------------- Windows
_win32_dpi_ready = False


def ensure_win32_dpi_awareness() -> None:
    """Opt into Per-Monitor V2 DPI awareness so Win32 coords match mss pixels 1:1."""
    global _win32_dpi_ready
    if _win32_dpi_ready or sys.platform != "win32":
        return
    _win32_dpi_ready = True
    try:
        import ctypes

        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u32.SetProcessDpiAwarenessContext.restype = ctypes.c_bool
        if u32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        import ctypes

        ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
    except Exception:
        pass


def _list_displays_win32() -> list[DisplayGeometry]:
    import ctypes
    from ctypes import wintypes

    ensure_win32_dpi_awareness()
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    shcore = None
    try:
        shcore = ctypes.WinDLL("shcore", use_last_error=True)
    except Exception:
        pass

    class _MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    out: list[DisplayGeometry] = []
    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
    )

    def cb(hmon, _hdc, _rect, _data):
        info = _MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
        if not u32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True
        r = info.rcMonitor
        scale = 1.0
        if shcore is not None:
            try:
                dx, dy = wintypes.UINT(), wintypes.UINT()
                if shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0 and dx.value:
                    scale = round(dx.value / 96.0, 2)
            except Exception:
                pass
        out.append(
            DisplayGeometry(
                display_id=len(out) + 1,
                x=float(r.left),
                y=float(r.top),
                width_pt=float(r.right - r.left),
                height_pt=float(r.bottom - r.top),
                scale=scale,
                is_main=bool(info.dwFlags & 1),  # MONITORINFOF_PRIMARY
                name=info.szDevice.rstrip("\x00"),
            )
        )
        return True

    u32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
    out.sort(key=lambda d: (not d.is_main, d.x, d.y))
    return out


def _cursor_position_win32() -> tuple[float, float]:
    import ctypes
    from ctypes import wintypes

    ensure_win32_dpi_awareness()
    pt = wintypes.POINT()
    ctypes.WinDLL("user32").GetCursorPos(ctypes.byref(pt))
    return float(pt.x), float(pt.y)


def _win32_process_name(pid: int) -> str:
    import ctypes
    from ctypes import wintypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.splitext(os.path.basename(buf.value))[0]
    except Exception:
        pass
    finally:
        k32.CloseHandle(h)
    return ""


def _active_window_win32() -> WindowInfo | None:
    import ctypes
    from ctypes import wintypes

    ensure_win32_dpi_awareness()
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowThreadProcessId.restype = wintypes.DWORD
    u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u32.GetWindowTextLengthW.restype = ctypes.c_int
    u32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    u32.GetWindowTextW.restype = ctypes.c_int
    u32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    u32.GetWindowRect.restype = wintypes.BOOL
    hwnd = u32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wintypes.DWORD(0)
    u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value or pid.value == os.getpid():
        return None

    length = u32.GetWindowTextLengthW(hwnd)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        u32.GetWindowTextW(hwnd, buf, len(buf))
        title = buf.value.strip()
    if title in OWN_TITLES:
        return None

    rect = wintypes.RECT()
    got_rect = False
    try:
        # DWMWA_EXTENDED_FRAME_BOUNDS (9) excludes invisible drop-shadow borders on Win10/11.
        dwm = ctypes.WinDLL("dwmapi")
        if dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
            got_rect = True
    except Exception:
        pass
    if not got_rect and not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None
    w = float(rect.right - rect.left)
    h = float(rect.bottom - rect.top)
    if w <= 0 or h <= 0:
        return None
    global _last_win32_hwnd
    _last_win32_hwnd = int(hwnd)
    app = _win32_process_name(int(pid.value))
    return WindowInfo(
        pid=int(pid.value),
        title=title or app,
        app=app,
        x=float(rect.left),
        y=float(rect.top),
        w=w,
        h=h,
    )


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
    if sys.platform == "win32":
        return _list_displays_win32()
    return _list_displays_linux()


def cursor_position() -> tuple[float, float]:
    if sys.platform == "darwin":
        return _cursor_position_darwin()
    if sys.platform == "win32":
        return _cursor_position_win32()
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
        elif sys.platform == "win32":
            win = _active_window_win32()
        elif os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
            win = parse_hyprland_window(_run_text(["hyprctl", "-j", "activewindow"], 0.5) or "null")
        elif os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
            win = parse_sway_tree(_run_text(["swaymsg", "-t", "get_tree"], 0.5) or "{}")
        elif os.environ.get("DISPLAY") and shutil.which("xdotool"):
            win = _x11_window()
    except Exception:
        return None
    return None if win is None or win.title in OWN_TITLES or win.w <= 0 else win


def _visible_windows_darwin() -> list[WindowInfo]:
    try:
        import Quartz as Q  # noqa: N813

        opts = Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements
        out: list[WindowInfo] = []
        own_pid = os.getpid()
        for info in Q.CGWindowListCopyWindowInfo(opts, Q.kCGNullWindowID) or []:
            if int(info.get("kCGWindowLayer", 1)) != 0:
                continue
            pid = int(info.get("kCGWindowOwnerPID", 0))
            if pid == own_pid:
                continue
            app = str(info.get("kCGWindowOwnerName") or "").strip()
            title = str(info.get("kCGWindowName") or "").strip()
            if app.lower() == "tandem" or title in OWN_TITLES:
                continue
            b = info.get("kCGWindowBounds") or {}
            w, h = float(b.get("Width", 0)), float(b.get("Height", 0))
            if w <= 0 or h <= 0:
                continue
            out.append(WindowInfo(pid, title or app, app, float(b.get("X", 0)), float(b.get("Y", 0)), w, h))
        return out
    except Exception:
        return []


def _visible_windows_win32() -> list[WindowInfo]:
    import ctypes
    from ctypes import wintypes

    ensure_win32_dpi_awareness()
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    dwm = None
    try:
        dwm = ctypes.WinDLL("dwmapi")
    except Exception:
        pass
    out: list[WindowInfo] = []
    own_pid = os.getpid()
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _lparam):
        if not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
            return True
        if dwm is not None:
            cloaked = wintypes.DWORD(0)
            try:
                # DWMWA_CLOAKED = 14 (skip virtual-desktop / suspended UWP windows)
                if dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                    return True
            except Exception:
                pass
        pid = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value or int(pid.value) == own_pid:
            return True
        length = u32.GetWindowTextLengthW(hwnd)
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            u32.GetWindowTextW(hwnd, buf, len(buf))
            title = buf.value.strip()
        if not title or title in OWN_TITLES:
            return True
        rect = wintypes.RECT()
        got = False
        if dwm is not None:
            try:
                if dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
                    got = True
            except Exception:
                pass
        if not got and not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w, h = float(rect.right - rect.left), float(rect.bottom - rect.top)
        if w <= 0 or h <= 0:
            return True
        app = _win32_process_name(int(pid.value))
        out.append(WindowInfo(int(pid.value), title, app, float(rect.left), float(rect.top), w, h))
        return True

    try:
        u32.EnumWindows(WNDENUMPROC(cb), 0)
    except Exception:
        return []
    return out


def parse_hyprland_visible_windows(clients_raw: str, monitors_raw: str | None = None) -> list[WindowInfo]:
    """Parse mapped, non-hidden Hyprland windows currently on active workspaces."""
    active_ws: set[int] = set()
    if monitors_raw:
        try:
            for m in json.loads(monitors_raw):
                ws = (m.get("activeWorkspace") or {}).get("id")
                if ws is not None:
                    active_ws.add(int(ws))
        except Exception:
            pass
    out: list[WindowInfo] = []
    for c in json.loads(clients_raw):
        if not isinstance(c, dict) or not c.get("mapped", True) or c.get("hidden", False):
            continue
        ws = (c.get("workspace") or {}).get("id")
        if active_ws and ws is not None and int(ws) not in active_ws:
            continue
        size = c.get("size") or []
        at = c.get("at") or []
        if len(size) != 2 or len(at) != 2 or float(size[0]) <= 0 or float(size[1]) <= 0:
            continue
        title = str(c.get("title") or "")
        app = str(c.get("class") or c.get("initialClass") or "")
        if title in OWN_TITLES or app.lower() == "tandem":
            continue
        out.append(WindowInfo(int(c.get("pid") or 0), title, app, float(at[0]), float(at[1]), float(size[0]), float(size[1])))
    return out


def parse_sway_visible_windows(tree_raw: str) -> list[WindowInfo]:
    """Parse visible non-Tandem windows from `swaymsg -t get_tree`."""
    out: list[WindowInfo] = []
    stack = [json.loads(tree_raw)]
    while stack:
        n = stack.pop()
        if n.get("visible") and n.get("pid"):
            r, inner = n.get("rect") or {}, n.get("window_rect") or {}
            w = float(inner.get("width") or r.get("width", 0))
            h = float(inner.get("height") or r.get("height", 0))
            title = str(n.get("name") or "")
            app = str(n.get("app_id") or (n.get("window_properties") or {}).get("class") or "")
            if w > 0 and h > 0 and title not in OWN_TITLES and app.lower() != "tandem":
                out.append(WindowInfo(
                    int(n["pid"]), title, app,
                    float(r.get("x", 0) + inner.get("x", 0)), float(r.get("y", 0) + inner.get("y", 0)), w, h,
                ))
        stack.extend(n.get("nodes", []) + n.get("floating_nodes", []))
    return out


def visible_windows() -> list[WindowInfo]:
    """All currently visible non-Tandem windows on screen (fail-soft [])."""
    try:
        if sys.platform == "darwin":
            return _visible_windows_darwin()
        if sys.platform == "win32":
            return _visible_windows_win32()
        if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
            clients = _run_text(["hyprctl", "-j", "clients"], 0.4)
            if clients:
                monitors = _run_text(["hyprctl", "-j", "monitors"], 0.4)
                return parse_hyprland_visible_windows(clients, monitors)
        if os.environ.get("SWAYSOCK") and shutil.which("swaymsg"):
            tree = _run_text(["swaymsg", "-t", "get_tree"], 0.4)
            if tree:
                return parse_sway_visible_windows(tree)
    except Exception:
        return []
    return []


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


def _focus_last_window_win32() -> bool:
    import ctypes
    from ctypes import wintypes

    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetForegroundWindow.argtypes = []
    u32.GetForegroundWindow.restype = wintypes.HWND
    u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowThreadProcessId.restype = wintypes.DWORD
    u32.IsWindow.argtypes = [wintypes.HWND]
    u32.IsWindow.restype = wintypes.BOOL
    u32.IsWindowVisible.argtypes = [wintypes.HWND]
    u32.IsWindowVisible.restype = wintypes.BOOL
    u32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetWindow.restype = wintypes.HWND
    u32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    u32.GetWindowTextLengthW.restype = ctypes.c_int
    u32.SetForegroundWindow.argtypes = [wintypes.HWND]
    u32.SetForegroundWindow.restype = wintypes.BOOL
    cur = u32.GetForegroundWindow()
    if not cur:
        return False
    cur_pid = wintypes.DWORD(0)
    u32.GetWindowThreadProcessId(cur, ctypes.byref(cur_pid))
    if int(cur_pid.value) != os.getpid():
        return False  # Tandem does not hold focus — leave the user's window alone

    target = _last_win32_hwnd
    if target and (not u32.IsWindow(target) or not u32.IsWindowVisible(target)):
        target = 0
    if not target:
        # Walk z-order behind Tandem to find the topmost visible non-Tandem window.
        GW_HWNDNEXT = 2
        cand = u32.GetWindow(cur, GW_HWNDNEXT)
        while cand:
            if u32.IsWindowVisible(cand):
                pid = wintypes.DWORD(0)
                u32.GetWindowThreadProcessId(cand, ctypes.byref(pid))
                if int(pid.value) and int(pid.value) != os.getpid() and u32.GetWindowTextLengthW(cand) > 0:
                    target = int(cand)
                    break
            cand = u32.GetWindow(cand, GW_HWNDNEXT)
    if not target:
        return False
    return bool(u32.SetForegroundWindow(target))


def _focus_last_window_darwin() -> bool:
    try:
        from AppKit import NSRunningApplication, NSWorkspace
    except Exception:
        return False
    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    if front is None:
        return False
    front_name = str(front.localizedName() or "").strip().lower()
    if int(front.processIdentifier()) != os.getpid() and front_name != "tandem":
        return False  # Tandem does not hold focus — leave the user's window alone
    if _last_darwin_window is None:
        return False
    pid, title, bounds = _last_darwin_window
    ok = False
    try:
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is not None:
            # NSApplicationActivateIgnoringOtherApps = 1 << 1
            ok = bool(app.activateWithOptions_(2))
    except Exception:
        pass
    try:
        import ApplicationServices as AS

        app_elem = AS.AXUIElementCreateApplication(pid)
        _set_ax_timeout(AS, app_elem)
        err, windows = AS.AXUIElementCopyAttributeValue(app_elem, "AXWindows", None)
        if err == 0 and windows:
            chosen = None
            bx, by, bw, bh = bounds
            for w in windows:
                _, wt = AS.AXUIElementCopyAttributeValue(w, "AXTitle", None)
                if title and str(wt or "").strip() == title:
                    chosen = w
                    break
                _, pos = AS.AXUIElementCopyAttributeValue(w, "AXPosition", None)
                _, size = AS.AXUIElementCopyAttributeValue(w, "AXSize", None)
                if pos is not None and size is not None:
                    ok_p, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
                    ok_s, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
                    if ok_p and ok_s and abs(p.x - bx) <= 4 and abs(p.y - by) <= 4 and abs(s.width - bw) <= 4:
                        chosen = w
                        break
            if chosen is not None:
                AS.AXUIElementPerformAction(chosen, "AXRaise")
        AS.AXUIElementSetAttributeValue(app_elem, "AXFrontmost", True)
        ok = True
    except Exception:
        pass
    return ok


def focus_last_window() -> None:
    """If Tandem's own window has focus, give it back to the previous one.

    When it does not, this must do nothing: "last" would then be some other app,
    and the next command would land there."""
    if sys.platform == "win32":
        try:
            _focus_last_window_win32()
        except Exception:
            pass
        return
    if sys.platform == "darwin":
        try:
            _focus_last_window_darwin()
        except Exception:
            pass
        return
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        win = parse_hyprland_window(_run_text(["hyprctl", "-j", "activewindow"], 0.5) or "null")
        if win is None or win.title not in OWN_TITLES:
            return
        r = _run_text(["hyprctl", "dispatch", "hl.dsp.focus({ last = true })"])
        if not r or r.strip() != "ok":
            _run_text(["hyprctl", "dispatch", "focuscurrentorlast"])


def active_window_display(displays: list[DisplayGeometry] | None = None) -> DisplayGeometry | None:
    """Return the display containing the currently focused non-Tandem window."""
    if sys.platform in ("darwin", "win32"):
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
