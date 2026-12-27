"""Pure-Python AT-SPI2 reader over D-Bus via `jeepney` (zero PyGObject dependency).

When `python3-gobject` / `gir1.2-atspi-2.0` is absent (e.g. `uvx` or minimal
Linux installs), Tandem falls back cleanly to this pure-Python D-Bus client
that speaks directly to `org.a11y.Bus` (`GetAddress`) and walks
`org.a11y.atspi.Accessible` + `Component` + `Action`.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time
from typing import Any, Callable

from ..capture.displays import WindowInfo

# Standard AT-SPI2 role enum integers (subset matching Tandem's interactive controls)
ATSPI_ROLE_IDS: dict[int, str] = {
    7: "check box",
    8: "check menu item",
    11: "combo box",
    16: "entry",
    27: "list item",
    32: "menu",
    34: "menu item",
    36: "page tab",
    39: "password text",
    42: "push button",
    43: "radio button",
    44: "radio menu item",
    50: "slider",
    51: "spin button",
    60: "text",
    61: "toggle button",
    64: "tree item",
    71: "link",
    89: "table column header",
    114: "switch",
}

# Standard AT-SPI2 StateType bit positions in the (uint32, uint32) state bitmask
STATE_CHECKED = 4
STATE_FOCUSED = 11
STATE_SENSITIVE = 22
STATE_SHOWING = 24
STATE_READ_ONLY = 43

MAX_NODES = 1200
MAX_TARGETS = 200


@dataclass(frozen=True)
class AccessibleRef:
    bus_name: str
    path: str


def state_has(bitmask: tuple[int, int] | list[int], state_bit: int) -> bool:
    """Check whether AT-SPI2 state bit `state_bit` is set in the 2x32-bit state set."""
    if not bitmask or len(bitmask) < 2:
        return False
    word = state_bit // 32
    bit = state_bit % 32
    if word >= len(bitmask):
        return False
    return bool(int(bitmask[word]) & (1 << bit))


def is_available() -> bool:
    try:
        import jeepney  # noqa: F401

        return True
    except Exception:
        return False


def get_a11y_bus_address() -> str | None:
    """Query `org.a11y.Bus.GetAddress` on the session bus via `jeepney`."""
    try:
        from jeepney import DBusAddress, new_method_call  # type: ignore[import-not-found]
        from jeepney.io.blocking import open_dbus_connection  # type: ignore[import-not-found]

        addr = DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Bus")
        with open_dbus_connection(bus="SESSION") as conn:
            reply = conn.send_and_get_reply(new_method_call(addr, "GetAddress"), timeout=1.5)
            body = getattr(reply, "body", None)
            return str(body[0]) if body and body[0] else None
    except Exception:
        return None


def walk_tree(
    *,
    root: AccessibleRef,
    win: WindowInfo,
    fetch_node: Callable[[AccessibleRef], dict[str, Any] | None],
    TargetCls: Any,
    budget_s: float = 0.6,
) -> list[Any]:
    """Breadth-first pure-Python walk over an AT-SPI2 window subtree.

    `fetch_node(ref)` returns a dict with keys:
      role_id (int), name (str), states ((int, int)), extents ((x, y, w, h)),
      children (list[AccessibleRef])
    """
    deadline = time.monotonic() + max(0.05, float(budget_s))
    queue: deque[AccessibleRef] = deque([root])
    visited = 0
    out: list[Any] = []
    seen_rects: set[tuple[str, str, int, int]] = set()

    while queue and visited < MAX_NODES and len(out) < MAX_TARGETS and time.monotonic() < deadline:
        ref = queue.popleft()
        visited += 1
        info = fetch_node(ref)
        if not info:
            continue
        states = info.get("states") or (0, 0)
        if not state_has(states, STATE_SHOWING):
            continue
        role_id = int(info.get("role_id", -1))
        role = ATSPI_ROLE_IDS.get(role_id)
        usable = state_has(states, STATE_SENSITIVE) or (
            state_has(states, STATE_READ_ONLY) and state_has(states, STATE_FOCUSED)
        )
        if role is not None and usable:
            ext = info.get("extents")
            if ext and len(ext) == 4:
                ex, ey, ew, eh = (float(v) for v in ext)
                if ew >= 4 and eh >= 4:
                    gx, gy = win.x + ex, win.y + ey
                    name = " ".join(str(info.get("name") or "").split())[:80]
                    is_field = role in {"entry", "text", "password text", "combo box", "spin button"}
                    if name or is_field:
                        key = (role, name, round(gx / 4), round(gy / 4))
                        if key not in seen_rects:
                            seen_rects.add(key)
                            ticked = (
                                state_has(states, STATE_CHECKED)
                                if role in {"check box", "radio button", "switch", "check menu item", "radio menu item"}
                                else None
                            )
                            out.append(
                                TargetCls(
                                    role=role,
                                    name=name,
                                    x=gx,
                                    y=gy,
                                    w=ew,
                                    h=eh,
                                    ref=ref,
                                    read_only=state_has(states, STATE_READ_ONLY),
                                    ticked=ticked,
                                    focused=state_has(states, STATE_FOCUSED),
                                )
                            )
        for child in info.get("children") or ():
            queue.append(child)
    return out


def read_window_jeepney(win: WindowInfo, *, budget_s: float = 0.6) -> list[Any]:
    """Read controls of `win` directly over the AT-SPI2 D-Bus socket using `jeepney`."""
    from .atspi import Target

    if not is_available():
        return []
    bus_addr = get_a11y_bus_address()
    if not bus_addr:
        return []
    try:
        from jeepney import DBusAddress, new_method_call  # type: ignore[import-not-found]
        from jeepney.io.blocking import open_dbus_connection  # type: ignore[import-not-found]

        with open_dbus_connection(bus=bus_addr) as conn:
            def _call(bus: str, path: str, iface: str, method: str, sig: str = "", body: tuple = ()):
                addr = DBusAddress(path, bus_name=bus, interface=iface)
                msg = new_method_call(addr, method, sig, body) if sig else new_method_call(addr, method)
                rep = conn.send_and_get_reply(msg, timeout=0.25)
                return getattr(rep, "body", None)

            def _get_prop(bus: str, path: str, iface: str, prop: str):
                b = _call(bus, path, "org.freedesktop.DBus.Properties", "Get", "ss", (iface, prop))
                return b[0][1] if b and b[0] else None

            # Enumerate applications under the AT-SPI registry desktop root
            apps = _call("org.a11y.atspi.Registry", "/org/a11y/atspi/accessible/root", "org.a11y.atspi.Accessible", "GetChildren")
            if not apps or not apps[0]:
                return []

            best_frame: AccessibleRef | None = None
            for bus_name, path in apps[0]:
                try:
                    pid_body = _call(bus_name, path, "org.a11y.atspi.Application", "GetId")
                    _ = pid_body  # optional
                    frames = _call(bus_name, path, "org.a11y.atspi.Accessible", "GetChildren")
                    for fb, fp in (frames[0] if frames and frames[0] else ()):
                        name = str(_get_prop(fb, fp, "org.a11y.atspi.Accessible", "Name") or "")
                        if win.title and (name == win.title or win.title.startswith(name) or name.startswith(win.title)):
                            best_frame = AccessibleRef(fb, fp)
                            break
                    if best_frame is not None:
                        break
                except Exception:
                    continue

            if best_frame is None:
                return []

            def fetch(ref: AccessibleRef) -> dict[str, Any] | None:
                try:
                    role_b = _call(ref.bus_name, ref.path, "org.a11y.atspi.Accessible", "GetRole")
                    state_b = _call(ref.bus_name, ref.path, "org.a11y.atspi.Accessible", "GetState")
                    name = _get_prop(ref.bus_name, ref.path, "org.a11y.atspi.Accessible", "Name") or ""
                    ext_b = _call(ref.bus_name, ref.path, "org.a11y.atspi.Component", "GetExtents", "u", (1,))
                    ch_b = _call(ref.bus_name, ref.path, "org.a11y.atspi.Accessible", "GetChildren")
                    children = [AccessibleRef(cb, cp) for cb, cp in (ch_b[0] if ch_b and ch_b[0] else ())]
                    return {
                        "role_id": int(role_b[0]) if role_b else -1,
                        "name": str(name),
                        "states": tuple(state_b[0]) if state_b and state_b[0] else (0, 0),
                        "extents": tuple(ext_b[0]) if ext_b and ext_b[0] else None,
                        "children": children,
                    }
                except Exception:
                    return None

            return walk_tree(root=best_frame, win=win, fetch_node=fetch, TargetCls=Target, budget_s=budget_s)
    except Exception:
        return []
