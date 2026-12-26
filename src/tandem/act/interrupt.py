"""Listen-only input monitor: real user input interrupts the agent, Esc x2 kills.

- On Linux: reads physical `/dev/input/event*` devices via `evdev` + `selectors`
  and automatically skips our own virtual `tandem-virtual-input` device so
  injected input never self-interrupts. Works on Wayland (Hyprland/Sway) and X11.
- On macOS: listen-only CGEvent tap (`kCGEventTapOptionListenOnly`) ignoring
  events carrying `OUR_TAG`.
"""
from __future__ import annotations

import math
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

POINTER_PROFILES: dict[str, dict[str, float | bool]] = {
    "normal": {"distance": float(TAKEOVER_DISTANCE), "drift_px_s": 0.0, "ignore_move": False},
    "assistive": {"distance": 140.0, "drift_px_s": 0.0, "ignore_move": False},
    "controller": {"distance": 64.0, "drift_px_s": 25.0, "ignore_move": False},
    "keys_only": {"distance": float("inf"), "drift_px_s": 0.0, "ignore_move": True},
}


class PointerTravel:
    """Tells someone taking the mouse from a shaking hand, bumped desk, or drifting controller.

    It counts how far the pointer ends up from where it was, not how much it
    moved: a tremor goes back and forth, a takeover goes somewhere. Optional
    `drift_px_s` absorbs steady slow drift from joysticks or head-trackers, and
    `ignore_move` limits takeover to deliberate clicks and key presses."""

    def __init__(
        self,
        distance: float = TAKEOVER_DISTANCE,
        *,
        drift_px_s: float = 0.0,
        ignore_move: bool = False,
    ):
        self.distance = float(distance)
        self.drift_px_s = max(0.0, float(drift_px_s))
        self.ignore_move = bool(ignore_move)
        self._moves: deque[tuple[float, float, float]] = deque()
        self._last_t: float | None = None

    @classmethod
    def from_profile(cls, profile: str = "normal") -> "PointerTravel":
        spec = POINTER_PROFILES.get((profile or "normal").lower(), POINTER_PROFILES["normal"])
        return cls(
            distance=float(spec["distance"]),
            drift_px_s=float(spec["drift_px_s"]),
            ignore_move=bool(spec["ignore_move"]),
        )

    def moved(self, dx: int, dy: int, now: float) -> bool:
        if self.ignore_move:
            self._last_t = now
            return False
        eff_dx, eff_dy = float(dx), float(dy)
        if self.drift_px_s > 0.0 and self._last_t is not None:
            dt = max(1e-3, min(MOVE_WINDOW_S, now - self._last_t))
            step = math.hypot(eff_dx, eff_dy)
            bleed = self.drift_px_s * dt
            if step <= bleed:
                self._last_t = now
                return False
            scale = (step - bleed) / step
            eff_dx *= scale
            eff_dy *= scale
        self._last_t = now
        self._moves.append((now, eff_dx, eff_dy))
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
        pointer_profile: str = "normal",
    ):
        self.killswitch = killswitch
        self.on_user_input = on_user_input
        self.on_kill = on_kill
        self.last_user_input: float | None = None  # time.monotonic
        self.user_events = 0
        self.error: str | None = None
        self.pointer_profile = pointer_profile
        self.travel = PointerTravel.from_profile(pointer_profile)
        self._last_ptr: tuple[float, float] | None = None
        self.secure_desktop = False
        self.hook_refreshes = 0
        self._refresh_hooks = threading.Event()
        self._loop = None
        self._win_tid: int | None = None
        self._stop_r: int | None = None
        self._stop_w: int | None = None
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def set_profile(self, profile: str) -> None:
        self.pointer_profile = profile if profile in POINTER_PROFILES else "normal"
        self.travel = PointerTravel.from_profile(self.pointer_profile)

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

    def handle_pointer_pos(self, x: float, y: float, tagged: bool, now: float | None = None) -> None:
        """Filter absolute pointer moves (Windows/macOS) through PointerTravel.

        Updating `_last_ptr` on tagged moves ensures Tandem's own pointer jumps
        never produce a phantom delta on the user's next micro-tremor.
        """
        if tagged:
            self._last_ptr = (float(x), float(y))
            return
        now = time.monotonic() if now is None else now
        prev = self._last_ptr
        self._last_ptr = (float(x), float(y))
        if prev is None:
            return
        dx = int(round(x - prev[0]))
        dy = int(round(y - prev[1]))
        if dx == 0 and dy == 0:
            return
        if self.travel.moved(dx, dy, now):
            self.handle("mouse_move", None, tagged=False, now=now)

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
    def _install_darwin_system_observers(self, *, _appkit=None, _foundation=None):
        """Subscribe to macOS sleep, lock/resign, screen-sleep, and display changes.

        Returns a cleanup callback. Always fails soft when AppKit is absent.
        """
        try:
            AppKit = _appkit
            Foundation = _foundation
            if AppKit is None:
                import AppKit  # type: ignore[no-redef]
            if Foundation is None:
                import Foundation  # type: ignore[no-redef]
        except Exception:
            return lambda: None

        tokens: list[tuple[object, object]] = []

        def _on_system_event(_note) -> None:
            try:
                self.handle("system_pause", None, tagged=False)
            except BaseException:
                pass

        try:
            ws = AppKit.NSWorkspace.sharedWorkspace()
            ws_nc = ws.notificationCenter()
            for attr in (
                "NSWorkspaceWillSleepNotification",
                "NSWorkspaceSessionDidResignActiveNotification",
                "NSWorkspaceScreensDidSleepNotification",
            ):
                name = getattr(AppKit, attr, None)
                if name is not None:
                    tok = ws_nc.addObserverForName_object_queue_usingBlock_(name, None, None, _on_system_event)
                    tokens.append((ws_nc, tok))
            default_nc = Foundation.NSNotificationCenter.defaultCenter()
            disp_name = getattr(AppKit, "NSApplicationDidChangeScreenParametersNotification", None)
            if disp_name is not None:
                tok = default_nc.addObserverForName_object_queue_usingBlock_(disp_name, None, None, _on_system_event)
                tokens.append((default_nc, tok))
        except Exception:
            pass

        def cleanup() -> None:
            for nc, tok in tokens:
                try:
                    nc.removeObserver_(tok)
                except Exception:
                    pass
            tokens.clear()

        return cleanup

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
                try:
                    if kind == "mouse_move":
                        loc = Q.CGEventGetLocation(event)
                        self.handle_pointer_pos(loc.x, loc.y, tagged)
                    else:
                        keycode = (
                            Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
                            if kind == "key_down"
                            else None
                        )
                        self.handle(kind, keycode, tagged)
                except BaseException:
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
        cleanup_observers = self._install_darwin_system_observers()
        self._ready.set()
        try:
            Q.CFRunLoopRun()
        finally:
            cleanup_observers()

    def request_hook_refresh(self) -> None:
        """Ask the Windows input hook thread to atomically reinstall WH_KEYBOARD_LL."""
        self._refresh_hooks.set()

    @staticmethod
    def _win32_desktop_is_active(u32, k32) -> bool:
        """True when the interactive user desktop is active (False on UAC / lock screen)."""
        import ctypes
        from ctypes import wintypes

        UOI_IO = 6
        try:
            hdesk = u32.GetThreadDesktop(k32.GetCurrentThreadId())
            if not hdesk:
                return True
            flag = wintypes.BOOL(1)
            needed = wintypes.DWORD(0)
            if u32.GetUserObjectInformationW(hdesk, UOI_IO, ctypes.byref(flag), ctypes.sizeof(flag), ctypes.byref(needed)):
                return bool(flag.value)
        except Exception:
            pass
        return True

    # ---------------------------------------------------------------- Windows
    def _run_win32(self) -> None:
        import ctypes
        from ctypes import wintypes

        WH_KEYBOARD_LL = 13
        WH_MOUSE_LL = 14
        WM_KEYDOWN = 0x0100
        WM_SYSKEYDOWN = 0x0104
        WM_MOUSEMOVE = 0x0200
        WM_LBUTTONDOWN = 0x0201
        WM_RBUTTONDOWN = 0x0204
        WM_MBUTTONDOWN = 0x0207
        WM_MOUSEWHEEL = 0x020A
        WM_MOUSEHWHEEL = 0x020E
        VK_ESCAPE = 0x1B

        _ULONG_PTR = ctypes.c_size_t
        _LRESULT = ctypes.c_ssize_t

        class _KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("vkCode", wintypes.DWORD),
                ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", _ULONG_PTR),
            ]

        class _MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [
                ("pt", wintypes.POINT),
                ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", _ULONG_PTR),
            ]

        HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

        try:
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
            u32.SetWindowsHookExW.restype = wintypes.HHOOK
            u32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
            u32.CallNextHookEx.restype = _LRESULT
            u32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
            u32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
            u32.GetMessageW.restype = wintypes.BOOL
            u32.PeekMessageW.argtypes = [
                ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT,
            ]
            u32.PeekMessageW.restype = wintypes.BOOL
            u32.MsgWaitForMultipleObjectsEx.argtypes = [
                wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            ]
            u32.MsgWaitForMultipleObjectsEx.restype = wintypes.DWORD
            u32.GetThreadDesktop.argtypes = [wintypes.DWORD]
            u32.GetThreadDesktop.restype = wintypes.HANDLE
            u32.GetUserObjectInformationW.argtypes = [
                wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
            ]
            u32.GetUserObjectInformationW.restype = wintypes.BOOL
            k32.GetCurrentThreadId.restype = wintypes.DWORD
            k32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            k32.GetModuleHandleW.restype = wintypes.HMODULE
        except Exception as exc:
            self.error = f"Win32 input hook unavailable: {exc}"
            self._ready.set()
            return

        def kbd_cb(nCode, wParam, lParam):
            if nCode >= 0 and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                try:
                    info = ctypes.cast(lParam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                    # Distinguish Tandem's own events by OUR_TAG (not LLKHF_INJECTED) so
                    # assistive tools (eye-trackers, switch software, OSKs) can still stop us.
                    tagged = int(info.dwExtraInfo) == OUR_TAG
                    code = ESC_KEYCODE if int(info.vkCode) == VK_ESCAPE else int(info.vkCode)
                    self.handle("key_down", code, tagged)
                except BaseException:
                    pass
            return u32.CallNextHookEx(None, nCode, wParam, lParam)

        def mouse_cb(nCode, wParam, lParam):
            if nCode >= 0:
                try:
                    info = ctypes.cast(lParam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    tagged = int(info.dwExtraInfo) == OUR_TAG
                    if wParam == WM_MOUSEMOVE:
                        self.handle_pointer_pos(float(info.pt.x), float(info.pt.y), tagged)
                    elif wParam in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN):
                        self.handle("mouse_down", None, tagged)
                    elif wParam in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                        self.handle("scroll", None, tagged)
                except BaseException:
                    pass
            return u32.CallNextHookEx(None, nCode, wParam, lParam)

        # Keep ctypes callback objects alive for the lifetime of the hooks.
        self._win_kbd_proc = HOOKPROC(kbd_cb)
        self._win_mouse_proc = HOOKPROC(mouse_cb)
        hmod = k32.GetModuleHandleW(None)
        kh = u32.SetWindowsHookExW(WH_KEYBOARD_LL, self._win_kbd_proc, hmod, 0)
        mh = u32.SetWindowsHookExW(WH_MOUSE_LL, self._win_mouse_proc, hmod, 0)
        if not kh or not mh:
            if kh:
                u32.UnhookWindowsHookEx(kh)
            if mh:
                u32.UnhookWindowsHookEx(mh)
            self.error = "could not install Windows low-level input hooks"
            self._ready.set()
            return

        self._win_tid = int(k32.GetCurrentThreadId())
        self._ready.set()
        msg = wintypes.MSG()
        PM_REMOVE = 0x0001
        WM_QUIT = 0x0012
        QS_ALLINPUT = 0x04FF
        MWMO_INPUTAVAILABLE = 0x0004
        try:
            while not self._stopped.is_set():
                u32.MsgWaitForMultipleObjectsEx(0, None, 250, QS_ALLINPUT, MWMO_INPUTAVAILABLE)
                quit_seen = False
                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_QUIT:
                        quit_seen = True
                        break
                if quit_seen or self._stopped.is_set():
                    break
                active = self._win32_desktop_is_active(u32, k32)
                if not active and not self.secure_desktop:
                    self.secure_desktop = True
                    try:
                        self.handle("secure_desktop", None, tagged=False)
                    except BaseException:
                        pass
                elif active and self.secure_desktop:
                    self.secure_desktop = False
                    self._refresh_hooks.set()  # desktop switch can drop LL hooks
                if self._refresh_hooks.is_set():
                    self._refresh_hooks.clear()
                    # Install replacement hook BEFORE unhooking old handle for zero killswitch gap.
                    new_kh = u32.SetWindowsHookExW(WH_KEYBOARD_LL, self._win_kbd_proc, hmod, 0)
                    if new_kh:
                        u32.UnhookWindowsHookEx(kh)
                        kh = new_kh
                        self.hook_refreshes += 1
        finally:
            u32.UnhookWindowsHookEx(kh)
            u32.UnhookWindowsHookEx(mh)
            self._win_tid = None

    def _run(self) -> None:
        if sys.platform == "darwin":
            self._run_darwin()
        elif sys.platform == "win32":
            self._run_win32()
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
        if self._win_tid is not None:
            try:
                import ctypes

                ctypes.WinDLL("user32").PostThreadMessageW(self._win_tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:
                pass
            self._win_tid = None
        if self._loop is not None:
            import Quartz as Q

            Q.CFRunLoopStop(self._loop)
            self._loop = None
