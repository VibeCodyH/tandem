"""Read and verify controls of the active window on Windows via UI Automation.

Returns the exact same `Reading` and `Target` types as `atspi.py` (Linux) and
`ax_darwin.py` (macOS), so `#7 button "Save"` grounding, click aiming, offline
voice numbers, and pre-click refinding work identically on Windows 10/11 across
Win32, UWP, WinUI 3, WPF, Electron, Chrome, Edge, and Firefox.

Privacy rule: text-field values are never placed in `Target.name`; password
fields (`CurrentIsPassword`) never have their text read.
"""
from __future__ import annotations

from collections import deque
import time
from typing import Any

from ..capture.displays import WindowInfo, active_window_info, display_at, ensure_win32_dpi_awareness, list_displays

MAX_TARGETS = 200
MAX_NODES = 1600
MAX_DEPTH = 24
MIN_SIZE = 4.0

# UI Automation ControlType IDs -> Tandem normalized role names
UIA_ROLE_MAP: dict[int, str] = {
    50000: "button",               # UIA_ButtonControlTypeId
    50002: "check box",            # UIA_CheckBoxControlTypeId
    50003: "combo box",            # UIA_ComboBoxControlTypeId
    50004: "entry",                # UIA_EditControlTypeId
    50005: "link",                 # UIA_HyperlinkControlTypeId
    50007: "list item",            # UIA_ListItemControlTypeId
    50009: "menu",                 # UIA_MenuControlTypeId
    50011: "menu item",            # UIA_MenuItemControlTypeId
    50013: "radio button",         # UIA_RadioButtonControlTypeId
    50015: "slider",               # UIA_SliderControlTypeId
    50016: "spin button",          # UIA_SpinnerControlTypeId
    50019: "page tab",             # UIA_TabItemControlTypeId
    50024: "tree item",            # UIA_TreeItemControlTypeId
    50031: "button",               # UIA_SplitButtonControlTypeId
    50035: "table column header",  # UIA_HeaderItemControlTypeId
}

UIA_FIELD_IDS = frozenset({50003, 50004})  # ComboBox, Edit
UIA_TICK_ROLES = frozenset({"check box", "radio button", "switch"})
UIA_SKIP_IDS = frozenset({50014, 50006})  # ScrollBar, Image

# UIA Pattern IDs
UIA_INVOKE_PATTERN = 10000
UIA_VALUE_PATTERN = 10002
UIA_SELECTION_ITEM_PATTERN = 10010
UIA_TOGGLE_PATTERN = 10015
UIA_SCROLL_ITEM_PATTERN = 10017


def _clean_text(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    return " ".join(val.split())[:80]


def _prop(elem: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(elem, name)
    except Exception:
        return default


def _rect(elem: Any) -> tuple[float, float, float, float] | None:
    r = _prop(elem, "CurrentBoundingRectangle")
    if r is None:
        return None
    try:
        if isinstance(r, (tuple, list)) and len(r) == 4:
            left, top, right, bottom = (float(v) for v in r)
        else:
            left, top, right, bottom = float(r.left), float(r.top), float(r.right), float(r.bottom)
        w, h = right - left, bottom - top
        return (left, top, w, h) if w > 0 and h > 0 else None
    except Exception:
        return None


def _clip(rect: tuple[float, float, float, float], win: WindowInfo) -> tuple[float, float, float, float] | None:
    x, y, w, h = rect
    x0 = max(x, win.x)
    y0 = max(y, win.y)
    x1 = min(x + w, win.x + win.w)
    y1 = min(y + h, win.y + win.h)
    if x1 - x0 < MIN_SIZE or y1 - y0 < MIN_SIZE:
        return None
    return x0, y0, x1 - x0, y1 - y0


def _on_screen(targets: list[Any]) -> list[Any]:
    displays = list_displays()
    if not displays:
        return targets
    return [t for t in targets if display_at(*t.center, displays) is not None]


def _get_pattern(elem: Any, pattern_id: int) -> Any:
    try:
        return elem.GetCurrentPattern(pattern_id)
    except Exception:
        return None


def _role_for(elem: Any) -> str | None:
    cid = _prop(elem, "CurrentControlType")
    if cid is None:
        return None
    if cid == 50004 and bool(_prop(elem, "CurrentIsPassword", False)):
        return "password text"
    return UIA_ROLE_MAP.get(int(cid))


def _label(elem: Any) -> str:
    for attr in ("CurrentName", "CurrentHelpText"):
        text = _clean_text(_prop(elem, attr))
        if text:
            return text
    return ""


def _ticked(elem: Any, role: str) -> bool | None:
    if role not in UIA_TICK_ROLES:
        return None
    pat = _get_pattern(elem, UIA_TOGGLE_PATTERN)
    if pat is not None:
        state = _prop(pat, "CurrentToggleState")
        if state is not None:
            return int(state) == 1
    sel = _get_pattern(elem, UIA_SELECTION_ITEM_PATTERN)
    if sel is not None:
        selected = _prop(sel, "CurrentIsSelected")
        if selected is not None:
            return bool(selected)
    return False


def _read_only_and_empty(elem: Any, cid: int, focused: bool) -> tuple[bool, bool]:
    if cid not in UIA_FIELD_IDS:
        return False, False
    is_pw = bool(_prop(elem, "CurrentIsPassword", False))
    pat = _get_pattern(elem, UIA_VALUE_PATTERN)
    read_only = bool(_prop(pat, "CurrentIsReadOnly", False)) if pat is not None else False
    empty = False
    if focused and not is_pw and pat is not None:
        val = _prop(pat, "CurrentValue")
        empty = val is None or val == ""
    return read_only, empty


def _make_uia():
    import comtypes
    import comtypes.client

    try:
        comtypes.CoInitialize()
    except Exception:
        pass
    uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
    uia = comtypes.client.CreateObject(
        "{ff48dba4-60ef-4201-aa87-54103eef594e}",
        interface=uia_mod.IUIAutomation,
    )
    return uia


def _iter_children(walker: Any, elem: Any):
    try:
        child = walker.GetFirstChildElement(elem)
    except Exception:
        return
    count = 0
    while child is not None and count < 256:
        yield child
        count += 1
        try:
            child = walker.GetNextSiblingElement(child)
        except Exception:
            break


def _collect_from_root(walker: Any, root: Any, win: WindowInfo, deadline: float, TargetCls: Any) -> list[Any]:
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    targets: list[Any] = []
    seen_rects: set[tuple[str, str, int, int]] = set()
    visited = 0

    while queue and visited < MAX_NODES and len(targets) < MAX_TARGETS and time.monotonic() < deadline:
        elem, depth = queue.popleft()
        visited += 1
        cid = _prop(elem, "CurrentControlType")
        if cid in UIA_SKIP_IDS:
            continue
        if bool(_prop(elem, "CurrentIsOffscreen", False)):
            continue

        role = _role_for(elem)
        enabled = _prop(elem, "CurrentIsEnabled", True)
        if role is not None and enabled is not False:
            rect = _rect(elem)
            clipped = _clip(rect, win) if rect is not None else None
            if clipped is not None:
                name = _label(elem)
                is_field = cid in UIA_FIELD_IDS
                if name or is_field:
                    x, y, w, h = clipped
                    dedup = (role, name, round(x / 4), round(y / 4))
                    if dedup not in seen_rects:
                        seen_rects.add(dedup)
                        focused = bool(_prop(elem, "CurrentHasKeyboardFocus", False))
                        read_only, empty = _read_only_and_empty(elem, int(cid), focused)
                        targets.append(
                            TargetCls(
                                role=role,
                                name=name,
                                x=x,
                                y=y,
                                w=w,
                                h=h,
                                ref=elem,
                                read_only=read_only,
                                ticked=_ticked(elem, role),
                                focused=focused,
                                empty=empty,
                            )
                        )

        if depth < MAX_DEPTH:
            for child in _iter_children(walker, elem):
                queue.append((child, depth + 1))

    return targets


def _root_for_window(uia: Any, win: WindowInfo) -> Any:
    import ctypes

    hwnd = ctypes.WinDLL("user32").GetForegroundWindow()
    if hwnd:
        try:
            return uia.ElementFromHandle(hwnd)
        except Exception:
            pass
    return None


def read_window(
    win: WindowInfo | None = None,
    *,
    budget_s: float = 1.2,
    _uia: Any = None,
    _root: Any = None,
) -> Any:
    """Read actionable controls of the active Windows window. Never raises."""
    from .atspi import Reading, Target

    ensure_win32_dpi_awareness()
    win = win or active_window_info()
    if win is None:
        return Reading(problem="I cannot tell which window is active")
    try:
        uia = _uia if _uia is not None else _make_uia()
    except Exception:
        return Reading(window=win, problem="Windows UI Automation is unavailable (install comtypes)")

    deadline = time.monotonic() + budget_s
    try:
        root = _root if _root is not None else _root_for_window(uia, win)
        if root is None:
            return Reading(window=win, problem="this app does not describe its controls")
        walker = uia.ControlViewWalker
        targets = _collect_from_root(walker, root, win, deadline, Target)
    except Exception as exc:
        return Reading(window=win, problem=f"Windows UI Automation read failed: {exc}")

    targets = _on_screen(targets)
    return Reading(targets, win, "" if targets else "this app does not describe its controls")


def still_there(target: Any, win: WindowInfo) -> Any:
    """Re-verify a Windows UIA control right before clicking; return updated Target or None."""
    from .atspi import Target

    elem = target.ref
    if elem is None:
        return None
    try:
        if _prop(elem, "CurrentIsEnabled", True) is False or bool(_prop(elem, "CurrentIsOffscreen", False)):
            return None
        if _label(elem) != target.name:
            return None
        rect = _rect(elem)
        if rect is None:
            return None
        clipped = _clip(rect, win)
        if clipped is None:
            return None
        x, y, w, h = clipped
        ticked = _ticked(elem, target.role) if target.ticked is not None else None
        now = Target(target.role, target.name, x, y, w, h, elem, target.read_only, ticked=ticked)
        return now if _on_screen([now]) else None
    except Exception:
        return None


def element_chain(gx: float, gy: float, depth: int = 4) -> list[Any]:
    """The UIA element under global (gx, gy) plus up to `depth` ancestors."""
    from .ax import AXElement

    try:
        from ctypes import wintypes

        ensure_win32_dpi_awareness()
        uia = _make_uia()
        elem = uia.ElementFromPoint(wintypes.POINT(round(gx), round(gy)))
        if elem is None:
            return []
        walker = uia.ControlViewWalker
        out: list[AXElement] = []
        cur = elem
        for _ in range(depth + 1):
            if cur is None:
                break
            r = _rect(cur) or (0.0, 0.0, 0.0, 0.0)
            out.append(
                AXElement(
                    role=_role_for(cur) or str(_prop(cur, "CurrentLocalizedControlType") or ""),
                    title=_label(cur),
                    x=r[0],
                    y=r[1],
                    w=r[2],
                    h=r[3],
                    ref=cur,
                )
            )
            try:
                cur = walker.GetParentElement(cur)
            except Exception:
                break
        return out
    except Exception:
        return []


def press(element: Any) -> bool:
    """Invoke, toggle, or select a UIA element directly without moving the pointer."""
    elem = getattr(element, "ref", None)
    if elem is None:
        return False
    for pid, method in (
        (UIA_INVOKE_PATTERN, "Invoke"),
        (UIA_TOGGLE_PATTERN, "Toggle"),
        (UIA_SELECTION_ITEM_PATTERN, "Select"),
    ):
        pat = _get_pattern(elem, pid)
        if pat is not None:
            try:
                getattr(pat, method)()
                return True
            except Exception:
                pass
    return False


def focus(element: Any) -> bool:
    """Give keyboard focus to a UIA element without moving the pointer."""
    elem = getattr(element, "ref", None)
    if elem is None:
        return False
    try:
        elem.SetFocus()
        return True
    except Exception:
        return False


def set_value(element: Any, text: str) -> bool:
    """Set ValuePattern on a writable, non-password Windows UIA field."""
    elem = getattr(element, "ref", None)
    role = str(getattr(element, "role", "") or "").lower()
    if elem is None or role == "password text" or getattr(element, "read_only", False):
        return False
    if bool(_prop(elem, "CurrentIsPassword", False)):
        return False
    pat = _get_pattern(elem, UIA_VALUE_PATTERN)
    if pat is None or bool(_prop(pat, "CurrentIsReadOnly", False)):
        return False
    try:
        pat.SetValue(text)
        return True
    except Exception:
        return False


def scroll_to(element: Any) -> bool:
    """Scroll a Windows UIA element into view without moving the pointer."""
    elem = getattr(element, "ref", None)
    if elem is None:
        return False
    pat = _get_pattern(elem, UIA_SCROLL_ITEM_PATTERN)
    if pat is None:
        return False
    try:
        pat.ScrollIntoView()
        return True
    except Exception:
        return False


_supervised_worker: Any = None


def read_window_supervised(win: WindowInfo | None = None, *, budget_s: float = 0.6) -> Any:
    """Read Windows UIA controls in a Job-Object-supervised child process (`1.1 s` watchdog)."""
    from .atspi import Reading
    from .uia_worker import SupervisedUIAWorker

    global _supervised_worker
    win = win or active_window_info()
    if win is None:
        return Reading(problem="I cannot tell which window is active")
    if _supervised_worker is None:
        _supervised_worker = SupervisedUIAWorker()
    targets = _on_screen(_supervised_worker.read_window(win, budget_s=budget_s))
    return Reading(targets, win, "" if targets else "this app does not describe its controls")


def is_available() -> bool:
    try:
        return _make_uia() is not None
    except Exception:
        return False
