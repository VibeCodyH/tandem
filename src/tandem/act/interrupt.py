"""Listen-only input monitor: real user input interrupts the agent, Esc x2 kills.

- On Linux: reads physical `/dev/input/event*` devices via `evdev` + `selectors`
  and automatically skips our own virtual `tandem-virtual-input` device so
  injected input never self-interrupts. Works on Wayland (Hyprland/Sway) and X11.
- On macOS: listen-only CGEvent tap (`kCGEventTapOptionListenOnly`) ignoring
  events carrying `OUR_TAG`.
"""
from __future__ import annotations

import os
import selectors
import sys
import threading
import time
from collections import deque
from typing import Callable

from ..safety.killswitch import KillSwitch
from .linux import VIRTUAL_DEVICE_NAME
from .quartz import OUR_TAG

ESC_KEYCODE = 53  # canonical Esc code used by handle() and tests
LINUX_ESC_KEYCODE = 1  # evdev.ecodes.KEY_ESC
TAKEOVER_DISTANCE = 60  # how far the pointer must really travel within MOVE_WINDOW_S
MOVE_WINDOW_S = 0.5


class PointerTravel:
    """Tells someone taking the mouse from a shaking hand or a bumped desk.

    It counts how far the pointer ends up from where it was, not how much it
    moved: a tremor goes back and forth, a takeover goes somewhere."""

    def __init__(self, distance: float = TAKEOVER_DISTANCE):
        self.distance = distance
        self._moves: deque[tuple[float, int, int]] = deque()

    def moved(self, dx: int, dy: int, now: float) -> bool:
        self._moves.append((now, dx, dy))
        while now - self._moves[0][0] > MOVE_WINDOW_S:
            self._moves.popleft()
        x = sum(m[1] for m in self._moves)
        y = sum(m[2] for m in self._moves)
        if x * x + y * y < self.distance**2:
            return False
        self._moves.clear()
        return True


class UserInputMonitor:
    def __init__(
        self,
        killswitch: KillSwitch,
        on_user_input: Callable[[str], None] | None = None,
        on_kill: Callable[[], None] | None = None,
    ):
        self.killswitch = killswitch
        self.on_user_input = on_user_input
        self.on_kill = on_kill
        self.last_user_input: float | None = None  # time.monotonic
        self.user_events = 0
        self.error: str | None = None
        self.travel = PointerTravel()
        self._loop = None
        self._stop_r: int | None = None
        self._stop_w: int | None = None
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    # Exposed for tests: feed a synthetic event description.
    def handle(self, kind: str, keycode: int | None, tagged: bool, now: float | None = None) -> None:
        if tagged:
            return
        now = time.monotonic() if now is None else now
        if kind == "key_down" and keycode == ESC_KEYCODE:
            if self.killswitch.on_escape(now) and self.on_kill:
                self.on_kill()
                return
        self.last_user_input = now
        self.user_events += 1
        if self.on_user_input:
            self.on_user_input(kind)

    def idle_for(self) -> float:
        if self.last_user_input is None:
            return float("inf")
        return time.monotonic() - self.last_user_input

    # ------------------------------------------------------------------ Linux
    def _is_virtual_device(self, name: str) -> bool:
        low = (name or "").lower()
        return (
            VIRTUAL_DEVICE_NAME in low
            or "tandem" in low
            or "ydotoold" in low
            or "virtual-input" in low
        )

    def _run_linux(self) -> None:
        try:
            import evdev
            from evdev import ecodes
        except Exception as exc:
            self.error = f"python-evdev unavailable: {exc}"
            self._ready.set()
            return

        devices = []
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
            except Exception:
                continue
            if self._is_virtual_device(dev.name):
                dev.close()
                continue
            caps = dev.capabilities()
            if ecodes.EV_KEY in caps or ecodes.EV_REL in caps:
                devices.append(dev)
            else:
                dev.close()

        if not devices:
            self.error = (
                "cannot read /dev/input/event* devices (add your user to the input group: "
                "sudo usermod -aG input $USER && re-login)"
            )
            self._ready.set()
            return

        self._stop_r, self._stop_w = os.pipe()
        sel = selectors.DefaultSelector()
        sel.register(self._stop_r, selectors.EVENT_READ, data=None)
        for dev in devices:
            try:
                sel.register(dev.fd, selectors.EVENT_READ, data=dev)
            except Exception:
                dev.close()

        mouse_btns = {ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE, ecodes.BTN_SIDE, ecodes.BTN_EXTRA}
        self._ready.set()

        try:
            while not self._stopped.is_set():
                for key, _ in sel.select(timeout=0.5):
                    dev = key.data
                    if dev is None:
                        return
                    try:
                        for ev in dev.read():
                            if ev.type == ecodes.EV_KEY and ev.value == 1:
                                if ev.code == LINUX_ESC_KEYCODE:
                                    self.handle("key_down", ESC_KEYCODE, tagged=False)
                                elif ev.code in mouse_btns:
                                    self.handle("mouse_down", None, tagged=False)
                                else:
                                    self.handle("key_down", int(ev.code), tagged=False)
                            elif ev.type == ecodes.EV_REL:
                                if ev.code in (ecodes.REL_WHEEL, ecodes.REL_HWHEEL):
                                    self.handle("scroll", None, tagged=False)
                                elif ev.code in (ecodes.REL_X, ecodes.REL_Y):
                                    now = time.monotonic()
                                    across = ev.code == ecodes.REL_X
                                    if self.travel.moved(ev.value if across else 0, 0 if across else ev.value, now):
                                        self.handle("mouse_move", None, tagged=False, now=now)
                    except OSError:
                        try:
                            sel.unregister(dev.fd)
                        except Exception:
                            pass
                        try:
                            dev.close()
                        except Exception:
                            pass
                    except Exception:
                        pass
        finally:
            sel.close()
            for dev in devices:
                try:
                    dev.close()
                except Exception:
                    pass
            for fd_attr in ("_stop_r", "_stop_w"):
                fd = getattr(self, fd_attr)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    setattr(self, fd_attr, None)

    # ------------------------------------------------------------------ macOS
    def _run_darwin(self) -> None:
        try:
            import Quartz as Q
        except Exception as exc:
            self.error = f"pyobjc Quartz unavailable: {exc}"
            self._ready.set()
            return
        kinds = {
            Q.kCGEventKeyDown: "key_down",
            Q.kCGEventLeftMouseDown: "mouse_down",
            Q.kCGEventRightMouseDown: "mouse_down",
            Q.kCGEventOtherMouseDown: "mouse_down",
            Q.kCGEventScrollWheel: "scroll",
            Q.kCGEventMouseMoved: "mouse_move",
            Q.kCGEventLeftMouseDragged: "mouse_drag",
        }
        mask = 0
        for t in kinds:
            mask |= Q.CGEventMaskBit(t)
        holder: dict = {}

        def callback(proxy, etype, event, refcon):
            if etype in (Q.kCGEventTapDisabledByTimeout, Q.kCGEventTapDisabledByUserInput):
                if holder.get("tap") is not None:
                    Q.CGEventTapEnable(holder["tap"], True)
                return event
            kind = kinds.get(etype)
            if kind:
                tagged = Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUserData) == OUR_TAG
                keycode = (
                    Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode) if kind == "key_down" else None
                )
                try:
                    self.handle(kind, keycode, tagged)
                except Exception:
                    pass
            return event

        tap = Q.CGEventTapCreate(
            Q.kCGSessionEventTap, Q.kCGHeadInsertEventTap, Q.kCGEventTapOptionListenOnly, mask, callback, None
        )
        if tap is None:
            self.error = "could not create event tap (grant Input Monitoring to your terminal app)"
            self._ready.set()
            return
        holder["tap"] = tap
        src = Q.CFMachPortCreateRunLoopSource(None, tap, 0)
        self._loop = Q.CFRunLoopGetCurrent()
        Q.CFRunLoopAddSource(self._loop, src, Q.kCFRunLoopCommonModes)
        Q.CGEventTapEnable(tap, True)
        self._ready.set()
        Q.CFRunLoopRun()

    def _run(self) -> None:
        if sys.platform == "darwin":
            self._run_darwin()
        else:
            self._run_linux()

    def start(self) -> "UserInputMonitor":
        self._stopped.clear()
        self._thread = threading.Thread(target=self._run, name="tandem-input-tap", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return self

    def stop(self) -> None:
        self._stopped.set()
        if self._stop_w is not None:
            try:
                os.write(self._stop_w, b"x")
            except OSError:
                pass
        if self._loop is not None:
            import Quartz as Q

            Q.CFRunLoopStop(self._loop)
            self._loop = None
