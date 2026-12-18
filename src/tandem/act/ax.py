"""Accessibility helpers: read the element under a point, query elements, press.

- Linux: AT-SPI2 via `pyatspi` (plus Hyprland active window metadata).
- macOS: ApplicationServices AXUIElement.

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
def _describe_atspi(node) -> AXElement:
    import pyatspi

    role = ""
    title = ""
    desc = ""
    val = ""
    x = y = w = h = 0.0
    try:
        role = node.getRoleName() or ""
    except Exception:
        pass
    try:
        title = node.name or ""
    except Exception:
        pass
    try:
        desc = node.description or ""
    except Exception:
        pass
    try:
        # Never read password fields!
        if "password" not in role.lower():
            text_iface = node.queryText()
            if text_iface and text_iface.characterCount > 0:
                val = text_iface.getText(0, min(80, text_iface.characterCount))
    except Exception:
        pass
    try:
        comp = node.queryComponent()
        ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
        x, y, w, h = float(ext.x), float(ext.y), float(ext.width), float(ext.height)
    except Exception:
        pass
    return AXElement(role=role, title=title, description=desc, value=val, x=x, y=y, w=w, h=h, ref=node)


def _element_chain_linux(gx: float, gy: float, depth: int = 4) -> list[AXElement]:
    try:
        import pyatspi
    except Exception:
        return []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception:
        return []
    ix, iy = int(round(gx)), int(round(gy))
    found = None
    for app in desktop:
        if app is None:
            continue
        try:
            for win in app:
                if win is None:
                    continue
                try:
                    comp = win.queryComponent()
                    ext = comp.getExtents(pyatspi.DESKTOP_COORDS)
                    if not (ext.x <= ix < ext.x + ext.width and ext.y <= iy < ext.y + ext.height):
                        continue
                    cur = win
                    for _ in range(16):
                        try:
                            child = cur.queryComponent().getAccessibleAtPoint(ix, iy, pyatspi.DESKTOP_COORDS)
                        except Exception:
                            break
                        if child is None or child == cur:
                            break
                        cur = child
                    found = cur
                    break
                except Exception:
                    continue
        except Exception:
            continue
        if found is not None:
            break
    if found is None:
        return []
    chain = [_describe_atspi(found)]
    cur = found
    for _ in range(depth):
        try:
            parent = cur.parent
        except Exception:
            break
        if parent is None:
            break
        d = _describe_atspi(parent)
        if d.role in {"application", "desktop frame"}:
            break
        chain.append(d)
        cur = parent
    return chain


def query_actionable_elements(target_app: str | None = None, max_elements: int = 120) -> list[dict]:
    """Return actionable UI elements (buttons, links, inputs, menu items) via AT-SPI2."""
    if sys.platform == "darwin":
        return []
    try:
        import pyatspi
    except Exception:
        return []
    try:
        desktop = pyatspi.Registry.getDesktop(0)
    except Exception:
        return []
    wanted_roles = {
        "push button", "toggle button", "check box", "radio button", "menu item",
        "text", "entry", "combo box", "link", "page tab", "list item", "tree item",
        "spin button", "slider",
    }
    results: list[dict] = []

    def walk(node, depth: int = 0) -> None:
        if len(results) >= max_elements or depth > 10 or node is None:
            return
        try:
            role = (node.getRoleName() or "").lower()
            if role in wanted_roles:
                d = _describe_atspi(node)
                if d.w > 2 and d.h > 2 and (d.title or d.description or d.value):
                    results.append(
                        {
                            "role": d.role,
                            "title": d.title or d.description or d.value,
                            "x": d.x,
                            "y": d.y,
                            "w": d.w,
                            "h": d.h,
                        }
                    )
            for child in node:
                if len(results) >= max_elements:
                    break
                walk(child, depth + 1)
        except Exception:
            return

    for app in desktop:
        if app is None:
            continue
        try:
            aname = (app.name or "").lower()
            if target_app and target_app.lower() not in aname:
                continue
            for win in app:
                walk(win, 0)
                if len(results) >= max_elements:
                    return results
        except Exception:
            continue
    return results


# ------------------------------------------------------------------ public API
def element_chain(gx: float, gy: float, depth: int = 4) -> list[AXElement]:
    """The element at a global point plus up to `depth` ancestors."""
    if sys.platform != "darwin":
        return _element_chain_linux(gx, gy, depth)
    try:
        import ApplicationServices as AS
    except Exception:
        return []
    try:
        system = AS.AXUIElementCreateSystemWide()
        err, elem = AS.AXUIElementCopyElementAtPosition(system, gx, gy, None)
    except Exception:
        return []
    if err != 0 or elem is None:
        return []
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
    if sys.platform != "darwin":
        try:
            act = element.ref.queryAction()
            if act and act.nActions > 0:
                return bool(act.doAction(0))
        except Exception:
            return False
        return False
    try:
        import ApplicationServices as AS

        return AS.AXUIElementPerformAction(element.ref, "AXPress") == 0
    except Exception:
        return False


def is_trusted() -> bool:
    if sys.platform != "darwin":
        try:
            import pyatspi

            return pyatspi.Registry.getDesktop(0) is not None
        except Exception:
            return False
    try:
        import ApplicationServices as AS

        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return False


def active_window() -> str | None:
    """Return a concise 'App — Title' label for the focused window, or None.

    Ignores Tandem's own floating HUD/overlay windows and always fails soft.
    """
    if sys.platform == "darwin":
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
