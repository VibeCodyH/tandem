"""Zero-root GNOME / KDE Wayland input & idle backend via `xdg-desktop-portal`.

Unlocks stock Fedora / Ubuntu GNOME Wayland (~70% of Linux desktops) without
needing `/dev/uinput` udev rules, `ydotool`, or `evdev` group permissions:
- Input injection over D-Bus `org.freedesktop.portal.RemoteDesktop`
  (`CreateSession` -> `SelectDevices` -> `Start` -> `NotifyPointerMotionAbsolute`,
  `NotifyPointerButton`, `NotifyPointerAxis`, `NotifyKeyboardKeysym`).
- User-idle detection over `org.gnome.Mutter.IdleMonitor.GetIdletime`.
- Pure-Python `jeepney` transport when installed, with `gdbus` CLI fallback
  and zero mandatory C extensions.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
import secrets
import shutil
import subprocess
import sys
from typing import Any, Callable

from .events import OSEvent

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
PORTAL_RD_IFACE = "org.freedesktop.portal.RemoteDesktop"
PORTAL_SC_IFACE = "org.freedesktop.portal.ScreenCast"
MUTTER_IDLE_BUS = "org.gnome.Mutter.IdleMonitor"
MUTTER_IDLE_PATH = "/org/gnome/Mutter/IdleMonitor/Core"
MUTTER_IDLE_IFACE = "org.gnome.Mutter.IdleMonitor"

# Linux evdev mouse button codes expected by RemoteDesktop.NotifyPointerButton
EVDEV_BUTTONS: dict[str, int] = {
    "left": 0x110,    # BTN_LEFT (272)
    "right": 0x111,   # BTN_RIGHT (273)
    "middle": 0x112,  # BTN_MIDDLE (274)
}

# Standard X11 keysyms expected by RemoteDesktop.NotifyKeyboardKeysym
KEYSYMS: dict[str, int] = {
    "return": 0xFF0D,
    "enter": 0xFF0D,
    "tab": 0xFF09,
    "escape": 0xFF1B,
    "delete": 0xFF08,      # BackSpace in Tandem's canonical key vocabulary
    "backspace": 0xFF08,
    "del": 0xFFFF,         # Forward Delete
    "space": 0x0020,
    "up": 0xFF52,
    "down": 0xFF54,
    "left": 0xFF51,
    "right": 0xFF53,
    "home": 0xFF50,
    "end": 0xFF57,
    "pageup": 0xFF55,
    "pagedown": 0xFF56,
    "shift": 0xFFE1,
    "rightshift": 0xFFE2,
    "control": 0xFFE3,
    "ctrl": 0xFFE3,
    "rightcontrol": 0xFFE4,
    "option": 0xFFE9,
    "alt": 0xFFE9,
    "rightoption": 0xFFEA,
    "cmd": 0xFFEB,
    "super": 0xFFEB,
    "capslock": 0xFFE5,
    "volumeup": 0x1008FF13,
    "volumedown": 0x1008FF11,
    "mute": 0x1008FF12,
    **{f"f{n}": 0xFFBD + n for n in range(1, 13)},
}


def key_to_keysym(key: str) -> int | None:
    """Map a Tandem canonical key name or single Unicode character to an X11 keysym."""
    if not key:
        return None
    low = key.lower()
    if low in KEYSYMS:
        return KEYSYMS[low]
    if len(key) == 1:
        cp = ord(key)
        if 0x20 <= cp <= 0x7E or 0xA0 <= cp <= 0xFF:
            return cp
        return 0x01000000 | cp  # Standard X11 Unicode keysym encoding
    return None


@dataclass(frozen=True)
class PortalCapability:
    available: bool
    remote_desktop: bool = False
    screen_cast: bool = False
    mutter_idle: bool = False
    transport: str = ""  # jeepney | gdbus | none
    reason: str = ""


def _has_jeepney() -> bool:
    try:
        import jeepney  # noqa: F401

        return True
    except Exception:
        return False


def is_portal_available(*, run_fn: Callable[..., Any] | None = None) -> PortalCapability:
    """Probe whether `org.freedesktop.portal.Desktop` is reachable on the session bus."""
    if sys.platform != "linux" and run_fn is None:
        return PortalCapability(False, reason="not Linux")
    if run_fn is None and not os.environ.get("DBUS_SESSION_BUS_ADDRESS") and not os.environ.get("WAYLAND_DISPLAY"):
        return PortalCapability(False, reason="no Wayland or session D-Bus")

    transport = "jeepney" if _has_jeepney() else ("gdbus" if shutil.which("gdbus") else "none")
    if transport == "none" and run_fn is None:
        return PortalCapability(False, transport="none", reason="install jeepney or gdbus")

    runner = run_fn or subprocess.run
    try:
        r = runner(
            [
                "gdbus", "introspect", "--session",
                "--dest", PORTAL_BUS,
                "--object-path", PORTAL_PATH,
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        out = getattr(r, "stdout", "") or ""
        if getattr(r, "returncode", 1) == 0 and PORTAL_RD_IFACE in out:
            return PortalCapability(
                available=True,
                remote_desktop=PORTAL_RD_IFACE in out,
                screen_cast=PORTAL_SC_IFACE in out,
                mutter_idle=mutter_idle_ms(run_fn=run_fn) is not None,
                transport=transport,
            )
    except Exception as exc:
        return PortalCapability(False, transport=transport, reason=str(exc))
    return PortalCapability(False, transport=transport, reason="RemoteDesktop portal interface unavailable")


def mutter_idle_ms(*, run_fn: Callable[..., Any] | None = None) -> int | None:
    """Read milliseconds since last physical user input via GNOME Mutter IdleMonitor."""
    runner = run_fn or subprocess.run
    if run_fn is None and not shutil.which("gdbus"):
        return None
    try:
        r = runner(
            [
                "gdbus", "call", "--session",
                "--dest", MUTTER_IDLE_BUS,
                "--object-path", MUTTER_IDLE_PATH,
                "--method", f"{MUTTER_IDLE_IFACE}.GetIdletime",
            ],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        if getattr(r, "returncode", 1) != 0:
            return None
        m = re.search(r"\b(\d+)\b", getattr(r, "stdout", "") or "")
        return int(m.group(1)) if m else None
    except Exception:
        return None


class GnomePortalBackend:
    """Zero-root Wayland input backend implementing Tandem's `.post(OSEvent)` contract.

    Translates Tandem `OSEvent`s into `org.freedesktop.portal.RemoteDesktop`
    D-Bus calls through an injectable transport (`call_fn`), so both real
    GNOME/KDE Wayland sessions and unit tests share one exact code path.
    """

    name = "xdg-desktop-portal"

    def __init__(
        self,
        *,
        session_handle: str = "",
        stream_node_id: int = 0,
        call_fn: Callable[[str, tuple[Any, ...]], Any] | None = None,
    ) -> None:
        self.session_handle = session_handle
        self.stream_node_id = int(stream_node_id)
        self._call_fn = call_fn
        self._closed = False

    def _call(self, method: str, args: tuple[Any, ...]) -> Any:
        if self._call_fn is not None:
            return self._call_fn(method, args)
        if not self.session_handle:
            raise RuntimeError("GnomePortalBackend has no active RemoteDesktop session_handle")
        if _has_jeepney():
            return self._call_jeepney(method, args)
        return self._call_gdbus(method, args)

    def _call_jeepney(self, method: str, args: tuple[Any, ...]) -> Any:
        from jeepney import DBusAddress, new_method_call  # type: ignore[import-not-found]
        from jeepney.io.blocking import open_dbus_connection  # type: ignore[import-not-found]

        sigs = {
            "NotifyPointerMotionAbsolute": "oa{sv}udd",
            "NotifyPointerButton": "oa{sv}iu",
            "NotifyPointerAxis": "oa{sv}dd",
            "NotifyKeyboardKeysym": "oa{sv}iu",
        }
        addr = DBusAddress(PORTAL_PATH, bus_name=PORTAL_BUS, interface=PORTAL_RD_IFACE)
        msg = new_method_call(addr, method, sigs[method], args)
        with open_dbus_connection(bus="SESSION") as conn:
            return conn.send_and_get_reply(msg)

    def _call_gdbus(self, method: str, args: tuple[Any, ...]) -> Any:
        formatted = []
        for a in args:
            if isinstance(a, dict):
                formatted.append("{}")
            elif isinstance(a, str):
                formatted.append(a)
            else:
                formatted.append(str(a))
        subprocess.run(
            [
                "gdbus", "call", "--session",
                "--dest", PORTAL_BUS,
                "--object-path", PORTAL_PATH,
                "--method", f"{PORTAL_RD_IFACE}.{method}",
                *formatted,
            ],
            capture_output=True,
            timeout=1.5,
            check=False,
        )
        return None

    def open_session_token(self) -> str:
        return f"tandem_{secrets.token_hex(8)}"

    def post(self, event: OSEvent) -> None:
        if self._closed:
            return
        k = event.kind
        if k in {"mouse_move", "mouse_drag"}:
            self._call(
                "NotifyPointerMotionAbsolute",
                (self.session_handle, {}, self.stream_node_id, float(event.x), float(event.y)),
            )
        elif k in {"mouse_down", "mouse_up"}:
            btn = EVDEV_BUTTONS.get(event.button or "left", EVDEV_BUTTONS["left"])
            state = 1 if k == "mouse_down" else 0
            self._call("NotifyPointerButton", (self.session_handle, {}, btn, state))
        elif k == "scroll":
            # Portal axis takes pixel/step deltas (dx, dy)
            self._call("NotifyPointerAxis", (self.session_handle, {}, float(event.dx) * 15.0, float(-event.dy) * 15.0))
        elif k in {"key_down", "key_up"}:
            sym = key_to_keysym(event.key or "")
            if sym is not None:
                state = 1 if k == "key_down" else 0
                self._call("NotifyKeyboardKeysym", (self.session_handle, {}, sym, state))
        elif k in {"unicode", "text"}:
            for ch in event.text or "":
                sym = key_to_keysym(ch)
                if sym is not None:
                    self._call("NotifyKeyboardKeysym", (self.session_handle, {}, sym, 1))
                    self._call("NotifyKeyboardKeysym", (self.session_handle, {}, sym, 0))

    def close(self) -> None:
        self._closed = True
