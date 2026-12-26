"""Read the controls of the active window on macOS through AXUIElement.

Returns the exact same `Reading` and `Target` types as `atspi.py` on Linux,
so numbered controls (`#7 button "Save"`), click aiming (`aim.py`), offline
voice numbers (`pointing.py`), and pre-click refinding (`still_there`) work
identically on macOS.

Privacy rule: text-field `AXValue` is never exposed as a label (only
`AXTitle` / `AXDescription` / `AXPlaceholderValue`), and `empty` is checked
only as a boolean for the currently focused field.
"""
from __future__ import annotations

from collections import deque
import time
from typing import Any

from ..capture.displays import WindowInfo, active_window_info, display_at, list_displays

MAX_TARGETS = 200
MAX_NODES = 1600
MAX_DEPTH = 24
MIN_SIZE = 4.0
AX_MESSAGING_TIMEOUT_S = 0.2


def _set_ax_timeout(AS: Any, elem: Any, timeout_s: float = AX_MESSAGING_TIMEOUT_S) -> None:
    if elem is not None and hasattr(AS, "AXUIElementSetMessagingTimeout"):
        try:
            AS.AXUIElementSetMessagingTimeout(elem, float(timeout_s))
        except Exception:
            pass

# Map Apple AXRole (and optional AXSubrole overrides) to Tandem's normalized
# role names (matching AT-SPI names used by Controls.FIELD_ROLES / CONTENT_ROLES).
AX_ROLE_MAP: dict[str, str] = {
    "AXButton": "button",
    "AXMenuButton": "button",
    "AXPopUpButton": "combo box",
    "AXCheckBox": "check box",
    "AXRadioButton": "radio button",
    "AXSwitch": "switch",
    "AXLink": "link",
    "AXTextField": "entry",
    "AXSearchField": "entry",
    "AXTextArea": "text",
    "AXComboBox": "combo box",
    "AXSecureTextField": "password text",
    "AXSlider": "slider",
    "AXIncrementor": "spin button",
    "AXMenu": "menu",
    "AXMenuItem": "menu item",
    "AXMenuBarItem": "menu item",
    "AXTab": "page tab",
    "AXTabButton": "page tab",
    "AXListItem": "list item",
    "AXOutlineRow": "tree item",
    "AXHeader": "table column header",
}

AX_SUBROLE_MAP: dict[str, str] = {
    "AXSwitch": "switch",
    "AXToggle": "switch",
    "AXTabButton": "page tab",
    "AXSearchField": "entry",
    "AXSecureTextField": "password text",
    "AXCloseButton": "button",
    "AXMinimizeButton": "button",
    "AXZoomButton": "button",
    "AXFullScreenButton": "button",
}

TEXT_AX_ROLES = {"AXTextField", "AXSearchField", "AXTextArea", "AXComboBox", "AXSecureTextField"}
TICK_NORM_ROLES = {"check box", "radio button", "switch"}
READ_ONLY_AX_ROLES = {"AXPopUpButton"}
SKIP_CONTAINERS = {"AXScrollBar", "AXGrowArea", "AXImage"}


def _attr(AS: Any, elem: Any, name: str) -> Any:
    try:
        err, val = AS.AXUIElementCopyAttributeValue(elem, name, None)
    except Exception:
        return None
    return val if err == 0 else None


def _is_settable(AS: Any, elem: Any, name: str) -> bool | None:
    try:
        err, ok = AS.AXUIElementIsAttributeSettable(elem, name, None)
    except Exception:
        return None
    return bool(ok) if err == 0 else None


def _frame(AS: Any, elem: Any) -> tuple[float, float, float, float] | None:
    pos = _attr(AS, elem, "AXPosition")
    size = _attr(AS, elem, "AXSize")
    if pos is None or size is None:
        return None
    try:
        ok_p, p = AS.AXValueGetValue(pos, AS.kAXValueCGPointType, None)
        ok_s, s = AS.AXValueGetValue(size, AS.kAXValueCGSizeType, None)
        if ok_p and ok_s:
            return float(p.x), float(p.y), float(s.width), float(s.height)
    except Exception:
        pass
    return None


def _clean_text(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    return " ".join(val.split())[:80]


def _child_text(AS: Any, elem: Any) -> str:
    """Short label from immediate AXStaticText children (common in Chrome/Electron links & buttons)."""
    children = _attr(AS, elem, "AXChildren")
    if not children:
        return ""
    parts: list[str] = []
    for child in list(children)[:6]:
        role = _attr(AS, child, "AXRole")
        if role == "AXStaticText":
            t = _clean_text(_attr(AS, child, "AXValue")) or _clean_text(_attr(AS, child, "AXTitle"))
            if t:
                parts.append(t)
    return " ".join(parts)[:80]


def _label(AS: Any, elem: Any, ax_role: str) -> str:
    for key in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp"):
        text = _clean_text(_attr(AS, elem, key))
        if text:
            return text
    # Never read AXValue on text fields or password fields (privacy shield).
    if ax_role not in TEXT_AX_ROLES:
        text = _clean_text(_attr(AS, elem, "AXValue"))
        if text:
            return text
    if ax_role in {"AXButton", "AXLink", "AXMenuItem", "AXTab", "AXTabButton", "AXRadioButton", "AXCheckBox"}:
        return _child_text(AS, elem)
    return ""


def _norm_role(ax_role: str, ax_subrole: str) -> str | None:
    if ax_subrole in AX_SUBROLE_MAP:
        return AX_SUBROLE_MAP[ax_subrole]
    return AX_ROLE_MAP.get(ax_role)


def _ticked(AS: Any, elem: Any, role: str) -> bool | None:
    if role not in TICK_NORM_ROLES:
        return None
    val = _attr(AS, elem, "AXValue")
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    return False


def _is_empty_field(AS: Any, elem: Any, ax_role: str) -> bool:
    if ax_role == "AXSecureTextField":
        # Avoid reading secret characters; check length if available, else False.
        n = _attr(AS, elem, "AXNumberOfCharacters")
        return n == 0 if isinstance(n, int) else False
    val = _attr(AS, elem, "AXValue")
    return val is None or val == ""


def _on_screen(targets: list[Any]) -> list[Any]:
    displays = list_displays()
    if not displays:
        return targets
    return [t for t in targets if display_at(*t.center, displays) is not None]


def _clip(rect: tuple[float, float, float, float], win: WindowInfo) -> tuple[float, float, float, float] | None:
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        return None
    x0 = max(x, win.x)
    y0 = max(y, win.y)
    x1 = min(x + w, win.x + win.w)
    y1 = min(y + h, win.y + win.h)
    if x1 - x0 < MIN_SIZE or y1 - y0 < MIN_SIZE:
        return None
    return x0, y0, x1 - x0, y1 - y0


def _wake_chromium(AS: Any, app_elem: Any) -> None:
    """Chromium/Electron apps on macOS expose web DOM controls once enabled."""
    for flag in ("AXManualAccessibility", "AXEnhancedUserInterface"):
        try:
            AS.AXUIElementSetAttributeValue(app_elem, flag, True)
        except Exception:
            pass


def _find_window_elem(AS: Any, win: WindowInfo) -> Any:
    app_elem = AS.AXUIElementCreateApplication(win.pid)
    if app_elem is None:
        return None
    _set_ax_timeout(AS, app_elem)
    _wake_chromium(AS, app_elem)
    for key in ("AXFocusedWindow", "AXMainWindow"):
        w = _attr(AS, app_elem, key)
        if w is not None:
            return w
    windows = _attr(AS, app_elem, "AXWindows")
    if windows:
        if win.title:
            for w in windows:
                if _clean_text(_attr(AS, w, "AXTitle")) == win.title:
                    return w
        return windows[0]
    return None


def _collect_from_root(AS: Any, root: Any, win: WindowInfo, deadline: float, TargetCls: Any) -> list[Any]:
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    targets: list[Any] = []
    seen_rects: set[tuple[str, str, int, int]] = set()
    visited = 0

    while queue and visited < MAX_NODES and len(targets) < MAX_TARGETS and time.monotonic() < deadline:
        elem, depth = queue.popleft()
        visited += 1
        ax_role = _attr(AS, elem, "AXRole") or ""
        if ax_role in SKIP_CONTAINERS:
            continue
        if _attr(AS, elem, "AXHidden") is True:
            continue

        ax_subrole = _attr(AS, elem, "AXSubrole") or ""
        norm = _norm_role(ax_role, ax_subrole)
        enabled = _attr(AS, elem, "AXEnabled")
        is_usable = enabled is not False

        if norm is not None and is_usable:
            rect = _frame(AS, elem)
            clipped = _clip(rect, win) if rect is not None else None
            if clipped is not None:
                name = _label(AS, elem, ax_role)
                is_field = ax_role in TEXT_AX_ROLES
                if name or is_field:
                    x, y, w, h = clipped
                    dedup_key = (norm, name, round(x / 4), round(y / 4))
                    if dedup_key not in seen_rects:
                        seen_rects.add(dedup_key)
                        read_only = ax_role in READ_ONLY_AX_ROLES or (
                            is_field and _is_settable(AS, elem, "AXValue") is False
                        )
                        focused = bool(_attr(AS, elem, "AXFocused"))
                        empty = _is_empty_field(AS, elem, ax_role) if (focused and is_field) else False
                        targets.append(
                            TargetCls(
                                role=norm,
                                name=name,
                                x=x,
                                y=y,
                                w=w,
                                h=h,
                                ref=elem,
                                read_only=read_only,
                                ticked=_ticked(AS, elem, norm),
                                focused=focused,
                                empty=empty,
                            )
                        )

        if depth < MAX_DEPTH:
            children = _attr(AS, elem, "AXVisibleChildren")
            if children is None:
                children = _attr(AS, elem, "AXChildren")
            if children:
                for child in children:
                    if child is not None:
                        queue.append((child, depth + 1))

    return targets


def read_window(win: WindowInfo | None = None, *, budget_s: float = 1.2, _as_mod: Any = None) -> Any:
    """Read actionable controls of the active macOS window. Never raises."""
    from .atspi import Reading, Target

    win = win or active_window_info()
    if win is None:
        return Reading(problem="I cannot tell which window is active")
    try:
        AS = _as_mod
        if AS is None:
            import ApplicationServices as AS  # type: ignore[no-redef]
    except Exception:
        return Reading(window=win, problem="macOS accessibility bindings are unavailable")

    try:
        if hasattr(AS, "AXIsProcessTrusted") and not AS.AXIsProcessTrusted():
            return Reading(
                window=win,
                problem="macOS Accessibility permission is off. Grant it in System Settings → Privacy & Security → Accessibility (`tandem doctor` shows how)",
            )
    except Exception:
        pass

    deadline = time.monotonic() + budget_s
    try:
        root = _find_window_elem(AS, win)
        if root is None:
            return Reading(window=win, problem="this app does not describe its controls")
        targets = _collect_from_root(AS, root, win, deadline, Target)
        # Brief retry if Chromium/Electron just received AXManualAccessibility.
        if not targets and time.monotonic() + 0.15 < deadline:
            time.sleep(0.1)
            targets = _collect_from_root(AS, root, win, deadline, Target)
    except Exception as exc:
        return Reading(window=win, problem=f"macOS accessibility read failed: {exc}")

    targets = _on_screen(targets)
    return Reading(targets, win, "" if targets else "this app does not describe its controls")


def still_there(target: Any, win: WindowInfo, *, _as_mod: Any = None) -> Any:
    """Re-verify a macOS AX control right before clicking; return updated Target or None."""
    from .atspi import Target

    elem = target.ref
    if elem is None:
        return None
    try:
        AS = _as_mod
        if AS is None:
            import ApplicationServices as AS  # type: ignore[no-redef]
        _set_ax_timeout(AS, elem)
        if _attr(AS, elem, "AXEnabled") is False or _attr(AS, elem, "AXHidden") is True:
            return None
        ax_role = _attr(AS, elem, "AXRole") or ""
        if _label(AS, elem, ax_role) != target.name:
            return None
        rect = _frame(AS, elem)
        if rect is None:
            return None
        clipped = _clip(rect, win)
        if clipped is None:
            return None
        x, y, w, h = clipped
        ticked = _ticked(AS, elem, target.role) if target.ticked is not None else None
        now = Target(target.role, target.name, x, y, w, h, elem, target.read_only, ticked=ticked)
        return now if _on_screen([now]) else None
    except Exception:
        return None


def press(element: Any, *, _as_mod: Any = None) -> bool:
    """Press/activate a macOS AXUIElement directly without moving the pointer."""
    elem = getattr(element, "ref", None)
    if elem is None:
        return False
    try:
        AS = _as_mod
        if AS is None:
            import ApplicationServices as AS  # type: ignore[no-redef]
        _set_ax_timeout(AS, elem)
        return AS.AXUIElementPerformAction(elem, "AXPress") == 0
    except Exception:
        return False


def focus(element: Any, *, _as_mod: Any = None) -> bool:
    """Give keyboard focus to a macOS AXUIElement without moving the pointer."""
    elem = getattr(element, "ref", None)
    if elem is None:
        return False
    try:
        AS = _as_mod
        if AS is None:
            import ApplicationServices as AS  # type: ignore[no-redef]
        _set_ax_timeout(AS, elem)
        return AS.AXUIElementSetAttributeValue(elem, "AXFocused", True) == 0
    except Exception:
        return False


def set_value(element: Any, text: str, *, _as_mod: Any = None) -> bool:
    """Set AXValue on a writable, non-password macOS text control."""
    elem = getattr(element, "ref", None)
    role = str(getattr(element, "role", "") or "").lower()
    if elem is None or role in {"password text", "axsecuretextfield"} or getattr(element, "read_only", False):
        return False
    try:
        AS = _as_mod
        if AS is None:
            import ApplicationServices as AS  # type: ignore[no-redef]
        _set_ax_timeout(AS, elem)
        if _attr(AS, elem, "AXRole") == "AXSecureTextField" or _attr(AS, elem, "AXSubrole") == "AXSecureTextField":
            return False
        if _is_settable(AS, elem, "AXValue") is False:
            return False
        return AS.AXUIElementSetAttributeValue(elem, "AXValue", text) == 0
    except Exception:
        return False


def scroll_to(element: Any, *, _as_mod: Any = None) -> bool:
    """Scroll a macOS AXUIElement into view without moving the pointer."""
    elem = getattr(element, "ref", None)
    if elem is None:
        return False
    try:
        AS = _as_mod
        if AS is None:
            import ApplicationServices as AS  # type: ignore[no-redef]
        _set_ax_timeout(AS, elem)
        return AS.AXUIElementPerformAction(elem, "AXScrollToVisible") == 0
    except Exception:
        return False
