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


def _is_password_element(element: object) -> bool:
    role = str(getattr(element, "role", "") or "").lower()
    return role in {"password text", "axsecuretextfield"}


def _linux_press(ref: object) -> bool:
    from .atspi import CLICK_ACTIONS

    try:
        n = int(ref.get_n_actions())
        if n <= 0:
            return False
        chosen = 0
        if hasattr(ref, "get_action_name"):
            for i in range(n):
                if (ref.get_action_name(i) or "").lower() in CLICK_ACTIONS:
                    chosen = i
                    break
        return bool(ref.do_action(chosen))
    except Exception:
        return False


def _linux_focus(ref: object) -> bool:
    try:
        comp = ref.get_component_iface() if hasattr(ref, "get_component_iface") else ref
        return bool(comp is not None and comp.grab_focus())
    except Exception:
        return False


def _linux_set_value(ref: object, text: str) -> bool:
    try:
        if hasattr(ref, "get_role_name") and (ref.get_role_name() or "").lower() == "password text":
            return False
        ed = ref.get_editable_text_iface() if hasattr(ref, "get_editable_text_iface") else ref
        if ed is None or not hasattr(ed, "set_text_contents"):
            return False
        return bool(ed.set_text_contents(text))
    except Exception:
        return False


def _linux_scroll_to(ref: object) -> bool:
    try:
        comp = ref.get_component_iface() if hasattr(ref, "get_component_iface") else ref
        if comp is None or not hasattr(comp, "scroll_to"):
            return False
        scroll_any = 0
        try:
            from .atspi import _atspi

            scroll_any = _atspi().ScrollType.ANYWHERE
        except Exception:
            pass
        return bool(comp.scroll_to(scroll_any))
    except Exception:
        return False


def press(element: object, *, _platform: str | None = None) -> bool:
    """Press/click an AXElement or Target via Accessibility without moving the pointer."""
    if element is None or getattr(element, "ref", None) is None:
        return False
    plat = sys.platform if _platform is None else _platform
    if plat == "win32":
        from .uia_win32 import press as _press_win32

        return _press_win32(element)
    if plat == "darwin":
        from .ax_darwin import press as _press_darwin

        return _press_darwin(element)
    return _linux_press(element.ref)


def focus(element: object, *, _platform: str | None = None) -> bool:
    """Give keyboard focus to an AXElement or Target without moving the pointer."""
    if element is None or getattr(element, "ref", None) is None:
        return False
    plat = sys.platform if _platform is None else _platform
    if plat == "win32":
        from .uia_win32 import focus as _focus_win32

        return _focus_win32(element)
    if plat == "darwin":
        from .ax_darwin import focus as _focus_darwin

        return _focus_darwin(element)
    return _linux_focus(element.ref)


def set_value(element: object, text: str, *, _platform: str | None = None) -> bool:
    """Set the text of a writable, non-password control directly via Accessibility."""
    if element is None or getattr(element, "ref", None) is None:
        return False
    if _is_password_element(element) or getattr(element, "read_only", False):
        return False
    plat = sys.platform if _platform is None else _platform
    if plat == "win32":
        from .uia_win32 import set_value as _set_value_win32

        return _set_value_win32(element, text)
    if plat == "darwin":
        from .ax_darwin import set_value as _set_value_darwin

        return _set_value_darwin(element, text)
    return _linux_set_value(element.ref, text)


def scroll_to(element: object, *, _platform: str | None = None) -> bool:
    """Scroll an AXElement or Target into view via Accessibility."""
    if element is None or getattr(element, "ref", None) is None:
        return False
    plat = sys.platform if _platform is None else _platform
    if plat == "win32":
        from .uia_win32 import scroll_to as _scroll_win32

        return _scroll_win32(element)
    if plat == "darwin":
        from .ax_darwin import scroll_to as _scroll_darwin

        return _scroll_darwin(element)
    return _linux_scroll_to(element.ref)


def focused_selection_info():
    """Return privacy-safe `SelectionInfo` for the currently focused control, or None.

    Never reads or returns raw text characters and always skips password fields.
    """
    from ..brain.verify import SelectionInfo

    if sys.platform == "darwin":
        try:
            import ApplicationServices as AS

            system = AS.AXUIElementCreateSystemWide()
            err, elem = AS.AXUIElementCopyAttributeValue(system, "AXFocusedUIElement", None)
            if err != 0 or elem is None:
                return None
            role = str(_attr(AS, elem, "AXRole") or "")
            subrole = str(_attr(AS, elem, "AXSubrole") or "")
            if role == "AXSecureTextField" or subrole == "AXSecureTextField":
                return SelectionInfo(is_password=True)
            n_chars = _attr(AS, elem, "AXNumberOfCharacters")
            text_len = int(n_chars) if isinstance(n_chars, int) else 0
            sel_len = 0
            rng = _attr(AS, elem, "AXSelectedTextRange")
            if rng is not None:
                try:
                    ok, cf_range = AS.AXValueGetValue(rng, AS.kAXValueCFRangeType, None)
                    if ok and cf_range.length > 0:
                        sel_len = int(cf_range.length)
                except Exception:
                    pass
            return SelectionInfo(
                has_selection=sel_len > 0,
                selection_len=sel_len,
                text_len=text_len,
                is_multiline=(role == "AXTextArea"),
            )
        except Exception:
            return None

    if sys.platform == "win32":
        try:
            from .uia_win32 import _get_pattern, _make_uia, _prop

            uia = _make_uia()
            elem = uia.GetFocusedElement()
            if elem is None:
                return None
            if bool(_prop(elem, "CurrentIsPassword", False)):
                return SelectionInfo(is_password=True)
            cid = _prop(elem, "CurrentControlType")
            is_multiline = False
            text_len = 0
            sel_len = 0
            # UIA_TextPatternId = 10014
            tp = _get_pattern(elem, 10014)
            if tp is not None:
                try:
                    sels = tp.GetSelection()
                    if sels and sels.Length > 0:
                        r = sels.GetElement(0)
                        txt = r.GetText(4096) or ""
                        sel_len = len(txt)
                except Exception:
                    pass
                try:
                    doc = tp.DocumentRange
                    if doc is not None:
                        dt = doc.GetText(4096) or ""
                        text_len = len(dt)
                        is_multiline = "\n" in dt or cid == 50030
                except Exception:
                    pass
            return SelectionInfo(
                has_selection=sel_len > 0,
                selection_len=sel_len,
                text_len=text_len,
                is_multiline=is_multiline,
            )
        except Exception:
            return None

    # Linux AT-SPI2
    try:
        from ..capture.displays import active_window_info
        from .atspi import _atspi, _find_frame, _lock, _match

        win = active_window_info()
        if win is None:
            return None
        A = _atspi()
        with _lock:
            frame = _find_frame(A, win)
            if frame is None or frame.get_collection_iface() is None:
                return None
            focused = _match(A, frame, [], [], 5, ("FOCUSED",))
            if not focused:
                return None
            node = focused[0]
            role = node.get_role()
            if role == A.Role.PASSWORD_TEXT:
                return SelectionInfo(is_password=True)
            ti = node.get_text_iface()
            if ti is None:
                return None
            text_len = int(ti.get_character_count() or 0)
            sel_len = 0
            n_sel = int(ti.get_n_selections() or 0)
            if n_sel > 0:
                rng = ti.get_selection(0)
                if rng is not None and rng.end_offset > rng.start_offset:
                    sel_len = int(rng.end_offset - rng.start_offset)
            states = node.get_state_set()
            is_multiline = bool(states.contains(A.StateType.MULTI_LINE))
            return SelectionInfo(
                has_selection=sel_len > 0,
                selection_len=sel_len,
                text_len=text_len,
                is_multiline=is_multiline,
            )
    except Exception:
        return None


def read_document_texts(win=None, *, max_nodes: int = 3000, budget_s: float = 0.4) -> list[str]:
    """Walk the active window's AX tree (including static/offscreen text, skipping
    passwords) for background prompt-injection scanning. Always fails soft to []."""
    import time

    from ..capture.displays import active_window_info

    win = win or active_window_info()
    if win is None:
        return []
    deadline = time.monotonic() + budget_s
    out: list[str] = []

    if sys.platform == "darwin":
        try:
            import ApplicationServices as AS
            from collections import deque

            from .ax_darwin import _find_window_elem

            root = _find_window_elem(AS, win)
            if root is None:
                return []
            q = deque([root])
            visited = 0
            while q and visited < max_nodes and time.monotonic() < deadline:
                el = q.popleft()
                visited += 1
                role = str(_attr(AS, el, "AXRole") or "")
                if role == "AXSecureTextField":
                    continue
                for attr in ("AXTitle", "AXDescription", "AXValue"):
                    if attr == "AXValue" and role in {"AXTextField", "AXSearchField", "AXComboBox"}:
                        continue
                    v = _attr(AS, el, attr)
                    if isinstance(v, str) and len(v.strip()) >= 12:
                        out.append(v[:400])
                children = _attr(AS, el, "AXChildren")
                if children:
                    q.extend(c for c in children if c is not None)
        except Exception:
            pass
        return out

    if sys.platform == "win32":
        try:
            from collections import deque

            from .uia_win32 import _iter_children, _make_uia, _prop, _root_for_window

            uia = _make_uia()
            root = _root_for_window(uia, win)
            if root is None:
                return []
            walker = uia.ControlViewWalker
            q = deque([root])
            visited = 0
            while q and visited < max_nodes and time.monotonic() < deadline:
                el = q.popleft()
                visited += 1
                if bool(_prop(el, "CurrentIsPassword", False)):
                    continue
                name = _prop(el, "CurrentName")
                if isinstance(name, str) and len(name.strip()) >= 12:
                    out.append(name[:400])
                for child in _iter_children(walker, el):
                    q.append(child)
        except Exception:
            pass
        return out

    # Linux AT-SPI2
    try:
        from .atspi import _atspi, _children, _find_frame, _lock

        A = _atspi()
        with _lock:
            frame = _find_frame(A, win)
            if frame is None:
                return []
            stack = [frame]
            visited = 0
            while stack and visited < max_nodes and time.monotonic() < deadline:
                node = stack.pop()
                visited += 1
                try:
                    if node.get_role() == A.Role.PASSWORD_TEXT:
                        continue
                    for getter in (node.get_name, node.get_description):
                        s = (getter() or "").strip()
                        if len(s) >= 12:
                            out.append(s[:400])
                    if node.get_role() in (A.Role.STATIC, A.Role.PARAGRAPH, A.Role.LABEL, A.Role.DOCUMENT_WEB):
                        ti = node.get_text_iface()
                        if ti is not None:
                            n_ch = min(400, int(ti.get_character_count() or 0))
                            if n_ch >= 12:
                                out.append(ti.get_text(0, n_ch))
                    stack.extend(_children(node))
                except Exception:
                    continue
    except Exception:
        pass
    return out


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
