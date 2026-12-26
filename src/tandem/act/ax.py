"""Accessibility helpers: read the element under a point, query elements, press.

- Linux: AT-SPI2, see `atspi.py`.
- macOS: ApplicationServices AXUIElement, see `ax_darwin.py`.
- Windows: UI Automation, see `uia_win32.py`.

All calls fail soft (return [] / False) so the agent keeps working from pixels
when accessibility is unavailable for an application.
"""
from __future__ import annotations

from dataclasses import dataclass
import sys


@dataclass
class AXElement:
    role: str = ""
    title: str = ""
    description: str = ""
    value: str = ""
    x: float = 0.0
    y: float = 0.0
    w: float = 0.0
    h: float = 0.0
    ref: object = None

    def label(self) -> str:
        name = self.title or self.description or self.value
        name = (name or "").replace("\n", " ")[:60]
        return f"{self.role.removeprefix('AX') or 'element'} {name!r}".strip()


# ----------------------------------------------------------------------- macOS
def _attr(AS, elem, name):
    try:
        err, val = AS.AXUIElementCopyAttributeValue(elem, name, None)
    except Exception:
        return None
    return val if err == 0 else None


def _describe_darwin(AS, elem) -> AXElement:
    out = AXElement(ref=elem)
    for field, attr in (("role", "AXRole"), ("title", "AXTitle"), ("description", "AXDescription"), ("value", "AXValue")):
        v = _attr(AS, elem, attr)
        if isinstance(v, (str, int, float)):
            setattr(out, field, str(v))
    pos = _attr(AS, elem, "AXPosition")
    size = _attr(AS, elem, "AXSize")
    try:
        if pos is not None:
            ok, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
            if ok:
                out.x, out.y = float(p.x), float(p.y)
        if size is not None:
            ok, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
            if ok:
                out.w, out.h = float(s.width), float(s.height)
    except Exception:
        pass
    return out


# ----------------------------------------------------------------------- Linux
def _from_target(t) -> AXElement:
    return AXElement(role=t.role, title=t.name, x=t.x, y=t.y, w=t.w, h=t.h, ref=t.ref)


def query_actionable_elements(max_elements: int = 120) -> list[dict]:
    """What can be clicked in the active window (Linux AT-SPI2 & macOS AXUIElement)."""
    from .atspi import read_window

    named = [t for t in read_window().targets if t.name]
    return [{"role": t.role, "title": t.name, "x": t.x, "y": t.y, "w": t.w, "h": t.h} for t in named[:max_elements]]


# ------------------------------------------------------------------ public API
def element_chain(gx: float, gy: float, depth: int = 4) -> list[AXElement]:
    """The element at a global point plus up to `depth` ancestors."""
    if sys.platform == "win32":
        from .uia_win32 import element_chain as _chain_win32

        return _chain_win32(gx, gy, depth)
    if sys.platform != "darwin":
        from .atspi import nodes_at

        return [_from_target(t) for t in nodes_at(gx, gy, depth)]
    try:
        import ApplicationServices as AS
    except Exception:
        return []
    try:
        system = AS.AXUIElementCreateSystemWide()
        if hasattr(AS, "AXUIElementSetMessagingTimeout"):
            try:
                AS.AXUIElementSetMessagingTimeout(system, 0.2)
            except Exception:
                pass
        err, elem = AS.AXUIElementCopyElementAtPosition(system, gx, gy, None)
    except Exception:
        return []
    if err != 0 or elem is None:
        return []
    if hasattr(AS, "AXUIElementSetMessagingTimeout"):
        try:
            AS.AXUIElementSetMessagingTimeout(elem, 0.2)
        except Exception:
            pass
    chain = [_describe_darwin(AS, elem)]
    cur = elem
    for _ in range(depth):
        cur = _attr(AS, cur, "AXParent")
        if cur is None:
            break
        d = _describe_darwin(AS, cur)
        if d.role in {"AXApplication"}:
            break
        chain.append(d)
    return chain


def press(element: AXElement) -> bool:
    """Press/click the element via Accessibility (live mode only). True on success."""
    if sys.platform == "win32":
        from .uia_win32 import press as _press_win32

        return _press_win32(element)
    if sys.platform != "darwin":
        try:
            return element.ref.get_n_actions() > 0 and bool(element.ref.do_action(0))
        except Exception:
            return False
    try:
        import ApplicationServices as AS

        return AS.AXUIElementPerformAction(element.ref, "AXPress") == 0
    except Exception:
        return False


def is_trusted() -> bool:
    if sys.platform == "win32":
        from .uia_win32 import is_available as _uia_available

        return _uia_available()
    if sys.platform != "darwin":
        from .atspi import is_available

        return is_available()
    try:
        import ApplicationServices as AS

        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return False


def active_window() -> str | None:
    """Return a concise 'App — Title' label for the focused window, or None.

    Ignores Tandem's own floating HUD/overlay windows and always fails soft.
    """
    if sys.platform in ("darwin", "win32"):
        try:
            from ..capture.displays import active_window_info

            win = active_window_info()
            if win is not None:
                if win.app and win.title and win.title != win.app:
                    return f"{win.app} — {win.title[:80]}"
                return (win.app or win.title[:80]) or None
        except Exception:
            pass
        if sys.platform == "win32":
            return None
        try:
            from AppKit import NSWorkspace

            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            name = str(app.localizedName() or "").strip() if app else ""
            if name and name.lower() != "tandem":
                return name
        except Exception:
            pass
        return None

    import json
    import os
    import shutil
    import subprocess

    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"):
        try:
            r = subprocess.run(
                ["hyprctl", "activewindow", "-j"],
                capture_output=True,
                text=True,
                timeout=0.4,
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip().startswith("{"):
                data = json.loads(r.stdout)
                title = str(data.get("title") or "").strip()
                cls = str(data.get("class") or data.get("initialClass") or "").strip()
                if title in {"Tandem", "Tandem Overlay"}:
                    return None
                if cls and title:
                    return f"{cls} — {title[:80]}"
                return (cls or title[:80]) or None
        except Exception:
            pass

    if os.environ.get("DISPLAY") and shutil.which("xdotool"):
        try:
            r = subprocess.run(
                ["xdotool", "getactivewindow", "getwindowname"],
                capture_output=True,
                text=True,
                timeout=0.4,
                check=False,
            )
            title = (r.stdout or "").strip()
            if r.returncode == 0 and title and title not in {"Tandem", "Tandem Overlay"}:
                return title[:90]
        except Exception:
            pass
    return None
