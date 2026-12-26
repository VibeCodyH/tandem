"""Live input injection on Windows via Win32 SendInput (ctypes, zero deps).

Every event carries OUR_TAG in dwExtraInfo so the WH_KEYBOARD_LL / WH_MOUSE_LL
hooks in `interrupt.py` ignore Tandem's own synthetic input while still letting
a real user mouse move or double-Esc stop Tandem immediately.
"""
from __future__ import annotations

import ctypes
import time
from typing import Iterable

from .clipboard import PASTE_MIN_CHARS, paste_win32
from .events import OSEvent
from .quartz import OUR_TAG


class InputError(RuntimeError):
    """OS rejected or partially delivered an input batch."""


class OSRejected(InputError):
    """Windows blocked input delivery (typically UIPI / elevated admin window)."""


class InputUncertain(InputError):
    """Windows accepted only a partial prefix of an input batch (do not replay)."""


# Win32 SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

MAPVK_VK_TO_VSC_EX = 4

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Canonical Tandem key name (from keys.py) -> Win32 Virtual-Key code
WIN32_VK: dict[str, int] = {
    # letters (VK_A..VK_Z == ASCII uppercase)
    **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
    # digits (VK_0..VK_9 == ASCII)
    **{c: ord(c) for c in "0123456789"},
    # US OEM punctuation
    "=": 0xBB,  # VK_OEM_PLUS
    "-": 0xBD,  # VK_OEM_MINUS
    "]": 0xDD,  # VK_OEM_6
    "[": 0xDB,  # VK_OEM_4
    "'": 0xDE,  # VK_OEM_7
    ";": 0xBA,  # VK_OEM_1
    "\\": 0xDC,  # VK_OEM_5
    ",": 0xBC,  # VK_OEM_COMMA
    "/": 0xBF,  # VK_OEM_2
    ".": 0xBE,  # VK_OEM_PERIOD
    "`": 0xC0,  # VK_OEM_3
    # named keys
    "return": 0x0D,  # VK_RETURN
    "tab": 0x09,  # VK_TAB
    "space": 0x20,  # VK_SPACE
    "delete": 0x08,  # VK_BACK (macOS "delete" is Backspace in Tandem's grammar)
    "escape": 0x1B,  # VK_ESCAPE
    "forwarddelete": 0x2E,  # VK_DELETE
    "home": 0x24,  # VK_HOME
    "end": 0x23,  # VK_END
    "pageup": 0x21,  # VK_PRIOR
    "pagedown": 0x22,  # VK_NEXT
    "left": 0x25,  # VK_LEFT
    "up": 0x26,  # VK_UP
    "right": 0x27,  # VK_RIGHT
    "down": 0x28,  # VK_DOWN
    "help": 0x2F,  # VK_HELP
    "capslock": 0x14,  # VK_CAPITAL
    **{f"f{i}": 0x6F + i for i in range(1, 13)},  # VK_F1 (0x70) .. VK_F12 (0x7B)
    "volumeup": 0xAF,  # VK_VOLUME_UP
    "volumedown": 0xAE,  # VK_VOLUME_DOWN
    "mute": 0xAD,  # VK_VOLUME_MUTE
    # modifiers
    "cmd": 0x5B,  # VK_LWIN
    "shift": 0xA0,  # VK_LSHIFT
    "option": 0xA4,  # VK_LMENU (Alt)
    "control": 0xA2,  # VK_LCONTROL
    "fn": 0x00,  # no Win32 VK; ignored cleanly
    "rightcmd": 0x5C,  # VK_RWIN
    "rightshift": 0xA1,  # VK_RSHIFT
    "rightoption": 0xA5,  # VK_RMENU
    "rightcontrol": 0xA3,  # VK_RCONTROL
}

EXTENDED_KEYS = frozenset({
    "forwarddelete", "home", "end", "pageup", "pagedown",
    "left", "right", "up", "down",
    "cmd", "rightcmd", "rightcontrol", "rightoption",
    "volumeup", "volumedown", "mute",
})


def vk_for_key(name: str) -> int:
    key = name.strip().lower()
    if key not in WIN32_VK:
        raise ValueError(f"unmapped Win32 key {name!r}")
    return WIN32_VK[key]


def normalize_virtual_desktop_xy(
    x: float,
    y: float,
    vx: int,
    vy: int,
    vw: int,
    vh: int,
) -> tuple[int, int]:
    """Map global virtual-desktop pixels into Win32 0..65535 absolute coords."""
    max_x = max(1, vw - 1)
    max_y = max(1, vh - 1)
    nx = round(((x - vx) * 65535.0) / max_x)
    ny = round(((y - vy) * 65535.0) / max_y)
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def utf16_code_units(text: str) -> list[int]:
    """Encode arbitrary Unicode (including astral emojis) into UTF-16LE code units."""
    raw = text.encode("utf-16-le")
    return [int.from_bytes(raw[i:i + 2], "little") for i in range(0, len(raw), 2)]


# Win32 SendInput ctypes structures (matching 32-bit and 64-bit Windows ABI)
_ULONG_PTR = ctypes.c_size_t


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", _ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _INPUT_UNION),
    ]


class Win32Backend:
    name = "win32"

    def __init__(self, *, _user32=None, use_clipboard_paste: bool = True) -> None:
        self._held_keys: dict[str, tuple[int, int, int]] = {}  # key -> (vk, scan, flags)
        self._use_clipboard_paste = use_clipboard_paste
        if _user32 is not None:
            self._u32 = _user32
        else:
            from ctypes import wintypes
            from ..capture.displays import ensure_win32_dpi_awareness

            ensure_win32_dpi_awareness()
            self._u32 = ctypes.WinDLL("user32", use_last_error=True)
            self._u32.SendInput.argtypes = [ctypes.c_uint, ctypes.POINTER(_INPUT), ctypes.c_int]
            self._u32.SendInput.restype = ctypes.c_uint
            self._u32.GetSystemMetrics.argtypes = [ctypes.c_int]
            self._u32.GetSystemMetrics.restype = ctypes.c_int
            self._u32.GetForegroundWindow.argtypes = []
            self._u32.GetForegroundWindow.restype = wintypes.HWND
            self._u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            self._u32.GetWindowThreadProcessId.restype = wintypes.DWORD
            self._u32.GetKeyboardLayout.argtypes = [wintypes.DWORD]
            self._u32.GetKeyboardLayout.restype = wintypes.HKL
            self._u32.MapVirtualKeyExW.argtypes = [wintypes.UINT, wintypes.UINT, wintypes.HKL]
            self._u32.MapVirtualKeyExW.restype = wintypes.UINT

    def _send(self, items: Iterable[_INPUT]) -> None:
        arr_list = list(items)
        if not arr_list:
            return
        arr = (_INPUT * len(arr_list))(*arr_list)
        sent = int(self._u32.SendInput(len(arr_list), arr, ctypes.sizeof(_INPUT)))
        if sent == len(arr_list):
            return
        if sent <= 0:
            raise OSRejected("Windows blocked input to this administrator window (UIPI)")
        # Partial delivery: unwind any confirmed key-down events in reverse so no key sticks.
        unwind: list[_INPUT] = []
        for it in reversed(arr_list[:sent]):
            if (
                it.type == INPUT_KEYBOARD
                and not (it.ki.dwFlags & KEYEVENTF_KEYUP)
                and not (it.ki.dwFlags & KEYEVENTF_UNICODE)
            ):
                unwind.append(
                    _INPUT(
                        type=INPUT_KEYBOARD,
                        ki=_KEYBDINPUT(
                            wVk=it.ki.wVk,
                            wScan=it.ki.wScan,
                            dwFlags=it.ki.dwFlags | KEYEVENTF_KEYUP,
                            time=0,
                            dwExtraInfo=OUR_TAG,
                        ),
                    )
                )
        if unwind:
            uarr = (_INPUT * len(unwind))(*unwind)
            self._u32.SendInput(len(unwind), uarr, ctypes.sizeof(_INPUT))
        raise InputUncertain(
            f"Windows only accepted {sent} of {len(arr_list)} input events (partial delivery — do not replay)"
        )

    def _resolve_key(self, key_name: str) -> tuple[int, int, int]:
        """Return (vk, scan, base_flags) using the foreground thread's keyboard layout."""
        norm = key_name.strip().lower()
        vk = vk_for_key(norm)
        flags = KEYEVENTF_EXTENDEDKEY if norm in EXTENDED_KEYS else 0
        scan = 0
        if vk and hasattr(self._u32, "MapVirtualKeyExW"):
            try:
                tid = 0
                if hasattr(self._u32, "GetForegroundWindow") and hasattr(self._u32, "GetWindowThreadProcessId"):
                    fg = self._u32.GetForegroundWindow()
                    if fg:
                        tid = int(self._u32.GetWindowThreadProcessId(fg, None))
                hkl = self._u32.GetKeyboardLayout(tid) if hasattr(self._u32, "GetKeyboardLayout") else 0
                vsc = int(self._u32.MapVirtualKeyExW(vk, MAPVK_VK_TO_VSC_EX, hkl))
                if vsc:
                    scan = vsc & 0xFF
                    if (vsc >> 8) in (0xE0, 0xE1):
                        flags |= KEYEVENTF_EXTENDEDKEY
            except Exception:
                pass
        return vk, scan, flags

    def _send_ctrl_v(self) -> None:
        ctrl_vk, ctrl_scan, ctrl_flags = self._resolve_key("control")
        v_vk, v_scan, v_flags = self._resolve_key("v")
        self._send([
            _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=ctrl_vk, wScan=ctrl_scan, dwFlags=ctrl_flags, time=0, dwExtraInfo=OUR_TAG)),
            _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=v_vk, wScan=v_scan, dwFlags=v_flags, time=0, dwExtraInfo=OUR_TAG)),
            _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=v_vk, wScan=v_scan, dwFlags=v_flags | KEYEVENTF_KEYUP, time=0, dwExtraInfo=OUR_TAG)),
            _INPUT(type=INPUT_KEYBOARD, ki=_KEYBDINPUT(wVk=ctrl_vk, wScan=ctrl_scan, dwFlags=ctrl_flags | KEYEVENTF_KEYUP, time=0, dwExtraInfo=OUR_TAG)),
        ])

    def _virtual_desktop(self) -> tuple[int, int, int, int]:
        u = self._u32
        vx = int(u.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(u.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = int(u.GetSystemMetrics(SM_CXVIRTUALSCREEN)) or 1920
        vh = int(u.GetSystemMetrics(SM_CYVIRTUALSCREEN)) or 1080
        return vx, vy, vw, vh

    def _move_input(self, x: float, y: float) -> _INPUT:
        nx, ny = normalize_virtual_desktop_xy(x, y, *self._virtual_desktop())
        return _INPUT(
            type=INPUT_MOUSE,
            mi=_MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE_NOCOALESCE,
                time=0,
                dwExtraInfo=OUR_TAG,
            ),
        )

    def _button_flag(self, button: str, down: bool) -> int:
        table = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }
        if button not in table:
            raise ValueError(f"unknown mouse button {button!r}")
        return table[button][0 if down else 1]

    def post(self, e: OSEvent) -> None:
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return

        if e.kind in {"mouse_move", "mouse_drag"}:
            if e.x is not None and e.y is not None:
                self._send([self._move_input(e.x, e.y)])
            return

        if e.kind in {"mouse_down", "mouse_up"}:
            items: list[_INPUT] = []
            if e.x is not None and e.y is not None:
                items.append(self._move_input(e.x, e.y))
            items.append(
                _INPUT(
                    type=INPUT_MOUSE,
                    mi=_MOUSEINPUT(
                        dx=0,
                        dy=0,
                        mouseData=0,
                        dwFlags=self._button_flag(e.button, e.kind == "mouse_down"),
                        time=0,
                        dwExtraInfo=OUR_TAG,
                    ),
                )
            )
            self._send(items)
            return

        if e.kind == "scroll":
            items = []
            if e.x is not None and e.y is not None:
                items.append(self._move_input(e.x, e.y))
            # Tandem positive dy scrolls DOWN; Win32 positive WHEEL_DELTA scrolls UP.
            if e.dy:
                clicks = max(1, round(abs(e.dy) / 60)) if abs(e.dy) >= 20 else abs(e.dy)
                delta = -clicks * WHEEL_DELTA if e.dy > 0 else clicks * WHEEL_DELTA
                items.append(
                    _INPUT(
                        type=INPUT_MOUSE,
                        mi=_MOUSEINPUT(
                            dx=0,
                            dy=0,
                            mouseData=delta & 0xFFFFFFFF,
                            dwFlags=MOUSEEVENTF_WHEEL,
                            time=0,
                            dwExtraInfo=OUR_TAG,
                        ),
                    )
                )
            if e.dx:
                clicks = max(1, round(abs(e.dx) / 60)) if abs(e.dx) >= 20 else abs(e.dx)
                delta = clicks * WHEEL_DELTA if e.dx > 0 else -clicks * WHEEL_DELTA
                items.append(
                    _INPUT(
                        type=INPUT_MOUSE,
                        mi=_MOUSEINPUT(
                            dx=0,
                            dy=0,
                            mouseData=delta & 0xFFFFFFFF,
                            dwFlags=MOUSEEVENTF_HWHEEL,
                            time=0,
                            dwExtraInfo=OUR_TAG,
                        ),
                    )
                )
            self._send(items)
            return

        if e.kind in {"key_down", "key_up"}:
            norm = e.key.strip().lower()
            if e.kind == "key_down":
                vk, scan, base_flags = self._resolve_key(norm)
                if vk == 0:
                    return
                self._held_keys[norm] = (vk, scan, base_flags)
                flags = base_flags
            else:
                held = self._held_keys.pop(norm, None)
                vk, scan, base_flags = held if held is not None else self._resolve_key(norm)
                if vk == 0:
                    return
                flags = base_flags | KEYEVENTF_KEYUP
            self._send([
                _INPUT(
                    type=INPUT_KEYBOARD,
                    ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=OUR_TAG),
                )
            ])
            return

        if e.kind == "unicode":
            text = e.text or ""
            if self._use_clipboard_paste and len(text) >= PASTE_MIN_CHARS and paste_win32(text, send_ctrl_v=self._send_ctrl_v):
                return
            units = utf16_code_units(text)
            items = []
            for code_unit in units:
                items.append(
                    _INPUT(
                        type=INPUT_KEYBOARD,
                        ki=_KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=OUR_TAG),
                    )
                )
                items.append(
                    _INPUT(
                        type=INPUT_KEYBOARD,
                        ki=_KEYBDINPUT(
                            wVk=0,
                            wScan=code_unit,
                            dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
                            time=0,
                            dwExtraInfo=OUR_TAG,
                        ),
                    )
                )
            self._send(items)
            if units:
                time.sleep(0.004)
            return

        if e.kind == "open":
            from ..open_target import CannotOpen, launch_target

            ok, msg = launch_target(e.text or "")
            if not ok:
                raise CannotOpen(msg)
            return

        raise ValueError(f"unknown event kind {e.kind}")
