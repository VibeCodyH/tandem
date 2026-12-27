"""Read the controls of the active window on Linux through AT-SPI2.

What this has to work around:
- Chromium and Electron publish an empty window until something asks for an
  attribute only assistive tools ask for, then build the tree in the background.
- On Wayland an app does not know where its window is, and GTK 4 does not on X11
  either, so "screen" positions are wrong. Positions here are window-relative
  plus the origin the compositor reports.
- Role names change between at-spi versions ("push button" became "button"), so
  roles are compared by number.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import os
import sys
import threading
import time
import unicodedata

from ..capture.displays import WindowInfo, active_window_info, display_at, list_displays

ROLE_NAMES = (
    "BUTTON", "PUSH_BUTTON", "PUSH_BUTTON_MENU", "TOGGLE_BUTTON", "SPLIT_BUTTON", "SWITCH", "CHECK_BOX", "RADIO_BUTTON",
    "LINK", "ENTRY", "TEXT", "PASSWORD_TEXT", "COMBO_BOX", "SPIN_BUTTON", "SLIDER", "MENU", "MENU_ITEM",
    "CHECK_MENU_ITEM", "RADIO_MENU_ITEM", "PAGE_TAB", "LIST_ITEM", "TREE_ITEM", "TABLE_COLUMN_HEADER",
)
CLICK_ACTIONS = {"click", "press", "activate", "jump", "open", "toggle", "select"}
TEXT_ROLES = ("ENTRY", "TEXT", "PASSWORD_TEXT")
TICK_ROLES = ("CHECK_BOX", "RADIO_BUTTON", "SWITCH", "CHECK_MENU_ITEM", "RADIO_MENU_ITEM")
MAX_TARGETS = 200
TICK_AT = 10  # pixels from the edge: inside the tick at every scale

_lock = threading.Lock()  # libatspi must not be entered from two threads at once


@dataclass
class Target:
    role: str
    name: str
    x: float
    y: float
    w: float
    h: float
    ref: object = field(default=None, repr=False, compare=False)
    read_only: bool = False  # a field you click to choose from, like a date picker
    ticked: bool | None = field(default=None, compare=False)  # None: not something that can be ticked
    focused: bool = field(default=False, compare=False)  # what is typed goes here
    empty: bool = field(default=False, compare=False)  # only looked up for the field that has the keyboard

    @property
    def center(self) -> tuple[float, float]:
        """Where to click. A check box or radio button is often stretched across
        its row, and in Qt only the tick and its label react, so aim at the tick."""
        dx = self.w / 2
        if self.role in ("check box", "radio button") and dx > TICK_AT:
            first = next((unicodedata.bidirectional(c) for c in self.name if c.isalpha()), "L")
            dx = self.w - TICK_AT if first in ("R", "AL") else TICK_AT
        return self.x + dx, self.y + self.h / 2


@dataclass
class Reading:
    targets: list[Target] = field(default_factory=list)
    window: WindowInfo | None = None
    problem: str = ""  # why there is nothing to show, in words for the user


_bus_answers = False


def _atspi():
    import gi

    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi, Gio

    global _bus_answers
    if not _bus_answers:
        # Without its bus, the library does not raise: it ends the whole program.
        Gio.bus_get_sync(Gio.BusType.SESSION).call_sync(
            "org.a11y.Bus", "/org/a11y/bus", "org.a11y.Bus", "GetAddress", None, None, Gio.DBusCallFlags.NONE, 2000)
        _bus_answers = True
    Atspi.set_timeout(300, 1000)
    return Atspi


def _children(node):
    for i in range(node.get_child_count()):
        child = node.get_child_at_index(i)
        if child is not None:
            yield child


def _find_frame(A, win: WindowInfo):
    """The accessible window for a compositor window: same process, then best title and size."""
    own, others = [], []
    for app in _children(A.get_desktop(0)):
        try:
            same = app.get_process_id() == win.pid
            for top in _children(app):
                if not top.get_state_set().contains(A.StateType.SHOWING):
                    continue
                (own if same else others).append(top)
        except Exception:
            continue
    # Sandboxed apps report another process id; then only the exact title will do.
    frames = own or [t for t in others if win.title and (t.get_name() or "") == win.title]
    if not frames:
        return None

    def score(top) -> tuple:
        ext = top.get_extents(A.CoordType.WINDOW)
        # Browsers add their own suffix to one of the two titles, so compare
        # how much of the start agrees instead of asking for equality.
        shared = len(os.path.commonprefix([top.get_name() or "", win.title]))
        return (
            round(shared / max(1, len(win.title)), 1),
            top.get_state_set().contains(A.StateType.ACTIVE),
            -abs(ext.width - win.w) - abs(ext.height - win.h),
        )

    return max(frames, key=score)


def _usable(A, states) -> bool:
    """On screen and not greyed out. Chromium calls a read-only field insensitive,
    though you can still click it, which is how date pickers work."""
    has = states.contains
    return has(A.StateType.SHOWING) and (
        has(A.StateType.SENSITIVE) or (has(A.StateType.READ_ONLY) and has(A.StateType.FOCUSABLE))
    )


def _match(A, frame, roles, interfaces, count, states=("SENSITIVE",)):
    states = A.StateSet.new([A.StateType.SHOWING, *(getattr(A.StateType, s) for s in states)])
    rule = A.MatchRule.new(
        states, A.CollectionMatchType.ALL,
        {}, A.CollectionMatchType.ALL,
        roles, A.CollectionMatchType.ANY,
        interfaces, A.CollectionMatchType.ALL,
        False,
    )
    return A.Collection.get_matches(
        frame.get_collection_iface(), rule, A.CollectionSortOrder.CANONICAL, count, True
    )


def _walk(A, frame, roles, deadline):
    """For apps without the Collection interface. Also what is ticked, and what has the keyboard."""
    stack, found, ticked, focused = [frame], [], set(), set()
    while stack and time.monotonic() < deadline and len(found) < 2 * MAX_TARGETS:
        node = stack.pop()
        try:
            for child in _children(node):
                st = child.get_state_set()
                if not st.contains(A.StateType.SHOWING):
                    continue
                if child.get_role() in roles and _usable(A, st):
                    found.append(child)
                if st.contains(A.StateType.CHECKED):
                    ticked.add(hash(child))
                if st.contains(A.StateType.FOCUSED):
                    focused.add(hash(child))
                stack.append(child)
        except Exception:
            continue
    return found, ticked, focused


def _is_empty(node) -> bool:
    try:
        return node.get_text_iface().get_character_count() == 0
    except Exception:
        return False


def _clickable(node) -> bool:
    try:
        return node.get_n_actions() > 0 and (node.get_action_name(0) or "").lower() in CLICK_ACTIONS
    except Exception:
        return False


def _label(A, node) -> str:
    """Name, description, or the label elsewhere that names it. Never the contents of a field."""
    for read in (node.get_name, node.get_description):
        try:
            text = " ".join((read() or "").split())
        except Exception:
            text = ""
        if text:
            return text[:80]
    try:
        for rel in node.get_relation_set():
            if rel.get_relation_type() == A.RelationType.LABELLED_BY:
                return " ".join((rel.get_target(0).get_name() or "").split())[:80]
    except Exception:
        pass
    return ""


def placement(frame_w: float, frame_h: float, win: WindowInfo) -> tuple[float, float, float]:
    """(scale, dx, dy) from window-relative app units to global pointer units."""
    if frame_w > 0 and frame_h > 0:
        # A frame that counts its shadow is larger by about the same amount both
        # ways. A scaled app is larger or smaller by the same ratio.
        extra_w, extra_h = frame_w - win.w, frame_h - win.h
        if 0 < extra_w <= 110 and 0 < extra_h <= 110 and abs(extra_w - extra_h) <= 16:
            return 1.0, win.x - extra_w / 2, win.y - extra_h / 2
        rx, ry = win.w / frame_w, win.h / frame_h
        if abs(rx - ry) < 0.02 and abs(rx - 1) > 0.02:
            return rx, win.x, win.y
    return 1.0, win.x, win.y


def _place(A, frame, win: WindowInfo) -> tuple[float, float, float]:
    """`placement`, corrected for shadows that are thicker below than above.

    Chromium's is 10 px on top and 32 underneath, so splitting it evenly lands
    a click on the row above. Its page always ends at the window's bottom edge,
    which gives the real top.
    """
    fe = frame.get_extents(A.CoordType.WINDOW)
    scale, ox, oy = placement(fe.width, fe.height, win)
    if oy < win.y and frame.get_collection_iface() is not None:
        try:
            for page in _match(A, frame, [A.Role.DOCUMENT_WEB], [], 1):
                e = page.get_extents(A.CoordType.WINDOW)
                top = e.y + e.height - win.h
                if e.width > 0 and 0 <= top <= fe.height - win.h:
                    oy = win.y - top
        except Exception:
            pass
    return scale, ox, oy


def _collect(A, frame, win: WindowInfo, deadline: float) -> list[Target]:
    roles = [getattr(A.Role, n) for n in ROLE_NAMES if hasattr(A.Role, n)]
    text_roles = {getattr(A.Role, n) for n in TEXT_ROLES if hasattr(A.Role, n)}
    tick_roles = {getattr(A.Role, n) for n in TICK_ROLES if hasattr(A.Role, n)}
    if frame.get_collection_iface() is not None:
        try:
            nodes = list(_match(A, frame, roles, [], 0))
            known = {hash(n) for n in nodes}
            pickers = _match(A, frame, [A.Role.ENTRY], [], 50, ("READ_ONLY", "FOCUSABLE"))
            nodes += [n for n in pickers if hash(n) not in known]
            # Web apps put click handlers on plain boxes.
            for node in _match(A, frame, [], ["Action"], 600):
                if time.monotonic() > deadline:
                    break
                if hash(node) not in known and _clickable(node):
                    nodes.append(node)
            ticked = {hash(n) for n in _match(A, frame, list(tick_roles), [], 0, ("CHECKED",))}
            focused = {hash(n) for n in _match(A, frame, roles, [], 20, ("FOCUSED",))}
        except Exception:
            nodes, ticked, focused = _walk(A, frame, roles, deadline)
    else:
        nodes, ticked, focused = _walk(A, frame, roles, deadline)

    scale, ox, oy = _place(A, frame, win)
    out: list[Target] = []
    for node in nodes:
        if time.monotonic() > deadline:
            break
        try:
            role = node.get_role()
            read_only = False
            if role in text_roles:
                states = node.get_state_set()
                read_only = not states.contains(A.StateType.EDITABLE)
                # Read-only text is content. A read-only input box is a button in disguise.
                if read_only and (role == A.Role.TEXT or not states.contains(A.StateType.FOCUSABLE)):
                    continue
            e = node.get_extents(A.CoordType.WINDOW)
            # Clip to the window: scrolled-away items can claim to be showing.
            x0, y0 = max(ox + e.x * scale, win.x), max(oy + e.y * scale, win.y)
            x1 = min(ox + (e.x + e.width) * scale, win.x + win.w)
            y1 = min(oy + (e.y + e.height) * scale, win.y + win.h)
            if x1 - x0 < 4 or y1 - y0 < 4:
                continue
            has_keyboard = hash(node) in focused
            out.append(Target(
                node.get_role_name() or "", _label(A, node), x0, y0, x1 - x0, y1 - y0, node, read_only,
                ticked=hash(node) in ticked if role in tick_roles else None, focused=has_keyboard,
                empty=has_keyboard and role in text_roles and _is_empty(node),
            ))
        except Exception:
            continue
    return _tidy(out)


def _tidy(targets: list[Target]) -> list[Target]:
    """One target per spot, in reading order."""
    kept: list[Target] = []
    for t in sorted(targets, key=lambda t: (not t.name, t.w * t.h)):
        cx, cy = t.center
        if not any(abs(cx - k.center[0]) < 8 and abs(cy - k.center[1]) < 8 for k in kept):
            kept.append(t)
    kept.sort(key=lambda t: (round(t.center[1] / 16), t.x))
    return kept[:MAX_TARGETS]


def _on_screen(targets: list[Target]) -> list[Target]:
    """Leave out what hangs off the edge of the desktop. The pointer would stop
    at the edge and the click would land on something else."""
    screens = list_displays()
    return [t for t in targets if display_at(*t.center, screens)] if screens else targets


def read_window(win: WindowInfo | None = None, *, budget_s: float = 1.2) -> Reading:
    """Everything that can be clicked in the active window. Never raises."""
    if sys.platform == "darwin":
        from .ax_darwin import read_window as _read_darwin

        return _read_darwin(win, budget_s=budget_s)
    if sys.platform == "win32":
        from .uia_win32 import read_window as _read_win32

        return _read_win32(win, budget_s=budget_s)
    win = win or active_window_info()
    if win is None:
        return Reading(problem="I cannot tell which window is active")
    try:
        A = _atspi()
    except Exception:
        from .atspi_jeepney import is_available as _jeepney_ok, read_window_jeepney

        if _jeepney_ok():
            jeep_targets = _on_screen(read_window_jeepney(win, budget_s=budget_s))
            if jeep_targets:
                return Reading(jeep_targets, win, "")
        return Reading(window=win, problem="this computer's accessibility service is not running. `tandem doctor` can say more")
    deadline = time.monotonic() + budget_s
    with _lock:
        try:
            frame = _find_frame(A, win)
            if frame is None:
                return Reading(window=win, problem="this app does not describe its controls")
            targets = _collect(A, frame, win, deadline)
            if not targets:
                # These two questions are what makes Chromium start describing a page.
                for wake in (frame.get_relation_set, frame.get_attributes):
                    try:
                        wake()
                    except Exception:
                        pass
                last = -1
                while time.monotonic() < deadline:
                    time.sleep(0.08)
                    frame.clear_cache()
                    targets = _collect(A, frame, win, deadline)
                    if targets and len(targets) == last:
                        break  # the page has finished arriving
                    last = len(targets)
        except Exception as exc:
            return Reading(window=win, problem=f"the accessibility service failed: {exc}")
    targets = _on_screen(targets)
    return Reading(targets, win, "" if targets else "this app does not describe its controls")


def nodes_at(gx: float, gy: float, depth: int = 4) -> list[Target]:
    """The control under a global point in the active window, then what contains it."""
    win = active_window_info()
    if win is None or not (win.x <= gx < win.x + win.w and win.y <= gy < win.y + win.h):
        return []
    try:
        A = _atspi()
        with _lock:
            frame = _find_frame(A, win)
            if frame is None:
                return []
            scale, ox, oy = _place(A, frame, win)
            x, y = round((gx - ox) / scale), round((gy - oy) / scale)
            node = frame
            for _ in range(32):
                child = node.get_accessible_at_point(x, y, A.CoordType.WINDOW)
                if child is None or child == node:
                    break
                node = child
            out: list[Target] = []
            while node is not None and node != frame and len(out) <= depth:
                e = node.get_extents(A.CoordType.WINDOW)
                out.append(Target(
                    node.get_role_name() or "", _label(A, node),
                    ox + e.x * scale, oy + e.y * scale, e.width * scale, e.height * scale, node,
                ))
                node = node.get_parent()
            return out
    except Exception:
        return []


def is_available() -> bool:
    try:
        return _atspi().get_desktop(0) is not None
    except Exception:
        return False


def _inside(node, frame) -> bool:
    for _ in range(200):
        if node is None or node == frame:
            break
        node = node.get_parent()
    return node is not None and node == frame


def still_there(target: Target, win: WindowInfo) -> Target | None:
    """Where `target` is now, or None if it went away or became something else."""
    if sys.platform == "darwin":
        from .ax_darwin import still_there as _still_darwin

        return _still_darwin(target, win)
    if sys.platform == "win32":
        from .uia_win32 import still_there as _still_win32

        return _still_win32(target, win)
    try:
        A = _atspi()
        with _lock:
            node = target.ref
            node.clear_cache_single()
            states = node.get_state_set()
            if not _usable(A, states):
                return None
            if _label(A, node) != target.name:
                return None
            frame = _find_frame(A, win)
            if frame is None or not _inside(node, frame):
                return None  # another window is in front now
            scale, ox, oy = _place(A, frame, win)
            e = node.get_extents(A.CoordType.WINDOW)
    except Exception:
        return None
    if e.width <= 0 or e.height <= 0:
        return None
    x0, y0 = max(ox + e.x * scale, win.x), max(oy + e.y * scale, win.y)
    x1, y1 = min(ox + (e.x + e.width) * scale, win.x + win.w), min(oy + (e.y + e.height) * scale, win.y + win.h)
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    ticked = bool(states.contains(A.StateType.CHECKED)) if target.ticked is not None else None
    now = Target(target.role, target.name, x0, y0, x1 - x0, y1 - y0, node, target.read_only, ticked=ticked)
    return now if _on_screen([now]) else None
