"""Live input injection on Linux (Wayland/Hyprland/Sway & X11).

Architecture:
- Pointer movement: Hyprland Lua/classic `hyprctl` dispatcher (exact pixel
  positioning across multi-monitor setups), X11 `xdotool`, or uinput fallback.
- Mouse clicks, drags, scroll, and key combos: persistent virtual `evdev.UInput`
  device named `VIRTUAL_DEVICE_NAME` (instant <1 ms latency, ignored by our
  listen-only `UserInputMonitor` so agent input never self-interrupts).
  Automatically falls back to `ydotool` / `wlrctl` / `xdotool` if `/dev/uinput`
  is unavailable.
- Text typing (`unicode`): `wtype` on Wayland (full UTF-8, layout-independent),
  with `xdotool` / `UInput` / `wl-copy` fallbacks.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Iterator

from .events import OSEvent
from .x11_keys import spare_keys

VIRTUAL_DEVICE_NAME = "tandem-virtual-input"

# Tandem canonical key name -> Linux input-event-codes.h (evdev.ecodes.KEY_*)
LINUX_KEY_NAMES: dict[str, str] = {
    # letters
    **{c: f"KEY_{c.upper()}" for c in "abcdefghijklmnopqrstuvwxyz"},
    # digits
    **{d: f"KEY_{d}" for d in "0123456789"},
    # punctuation
    "=": "KEY_EQUAL",
    "-": "KEY_MINUS",
    "]": "KEY_RIGHTBRACE",
    "[": "KEY_LEFTBRACE",
    "'": "KEY_APOSTROPHE",
    ";": "KEY_SEMICOLON",
    "\\": "KEY_BACKSLASH",
    ",": "KEY_COMMA",
    "/": "KEY_SLASH",
    ".": "KEY_DOT",
    "`": "KEY_GRAVE",
    # named keys
    "return": "KEY_ENTER",
    "tab": "KEY_TAB",
    "space": "KEY_SPACE",
    "delete": "KEY_BACKSPACE",
    "forwarddelete": "KEY_DELETE",
    "escape": "KEY_ESC",
    "home": "KEY_HOME",
    "end": "KEY_END",
    "pageup": "KEY_PAGEUP",
    "pagedown": "KEY_PAGEDOWN",
    "left": "KEY_LEFT",
    "right": "KEY_RIGHT",
    "down": "KEY_DOWN",
    "up": "KEY_UP",
    "help": "KEY_HELP",
    "capslock": "KEY_CAPSLOCK",
    **{f"f{i}": f"KEY_F{i}" for i in range(1, 13)},
    "volumeup": "KEY_VOLUMEUP",
    "volumedown": "KEY_VOLUMEDOWN",
    "mute": "KEY_MUTE",
    # modifiers
    "cmd": "KEY_LEFTMETA",
    "shift": "KEY_LEFTSHIFT",
    "option": "KEY_LEFTALT",
    "control": "KEY_LEFTCTRL",
    "fn": "KEY_FN",
    "rightcmd": "KEY_RIGHTMETA",
    "rightshift": "KEY_RIGHTSHIFT",
    "rightoption": "KEY_RIGHTALT",
    "rightcontrol": "KEY_RIGHTCTRL",
}

# Fallback shifted ASCII table for uinput typing when wtype is unavailable
_SHIFTED_ASCII: dict[str, str] = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]",
    "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/", "~": "`",
}

_XDO_KEYS: dict[str, str] = {
    "return": "Return", "tab": "Tab", "space": "space", "delete": "BackSpace",
    "forwarddelete": "Delete", "escape": "Escape", "home": "Home", "end": "End",
    "pageup": "Prior", "pagedown": "Next", "left": "Left", "right": "Right",
    "up": "Up", "down": "Down", "capslock": "Caps_Lock",
    "cmd": "Super_L", "rightcmd": "Super_R", "shift": "Shift_L", "rightshift": "Shift_R",
    "option": "Alt_L", "rightoption": "Alt_R", "control": "Control_L", "rightcontrol": "Control_R",
    "=": "equal", "-": "minus", "[": "bracketleft", "]": "bracketright",
    "'": "apostrophe", ";": "semicolon", "\\": "backslash", ",": "comma",
    "/": "slash", ".": "period", "`": "grave",
    **{f"f{i}": f"F{i}" for i in range(1, 13)},
}

_WTYPE_MODS = {"shift": "shift", "rightshift": "shift", "control": "ctrl", "rightcontrol": "ctrl",
               "option": "alt", "rightoption": "alt", "cmd": "logo", "rightcmd": "logo"}


def linux_keycode(key: str) -> int:
    """Resolve a canonical Tandem key name to its Linux evdev keycode."""
    from evdev import ecodes

    k = key.strip().lower()
    ename = LINUX_KEY_NAMES.get(k)
    if ename is None or not hasattr(ecodes, ename):
        raise ValueError(f"unsupported Linux key: {key!r}")
    return int(getattr(ecodes, ename))


# Letters, digits and signs on a real keyboard. Between them are Escape,
# Backspace, Tab, Enter, Ctrl and Shift, and after them the F keys.
WRITING_KEYS = {*range(2, 14), *range(16, 28), *range(30, 42), *range(43, 54)}


def wtype_runs(text: str) -> Iterator[tuple[str, list[str]]]:
    """`text` as wtype runs: what each types, and its arguments.

    wtype numbers its keys in the order characters first appear. For all but
    plain letters and digits, Chromium goes by that number: key 1 is Escape, key
    14 a Backspace, which also eats the letter before it, and a page can take
    key 28 for Enter. So those only go on keys that write something. Letting go
    of a key nobody pressed does nothing except use up a number.
    """
    dashes = text[: len(text) - len(text.lstrip("-"))]
    if dashes:  # it would read them as an option
        yield dashes, ["-p", "F13", "--", dashes]
        text = text[len(dashes):]
    args, seen, used, spare, start, piece = [], set(), 0, 13, 0, 0
    for i, ch in enumerate(text):
        if ch in seen:
            continue
        if not (ch.isascii() and ch.isalnum()):
            key = next((k for k in range(used + 1, 54) if k in WRITING_KEYS), None)
            if key is None:  # all used: go on with a new keyboard
                yield text[start:i], [*args, text[piece:i]]
                args, seen, used, spare, start, piece, key = [], set(), 0, 13, i, i, 2
            if key > used + 1:
                args += [text[piece:i]] if i > piece else []
                for _ in range(key - used - 1):
                    args += ["-p", f"F{spare}"]
                    spare += 1
                piece, used = i, key - 1
        seen.add(ch)
        used += 1
    if text:
        yield text[start:], [*args, text[piece:]]


class LinuxBackend:
    """Live Linux input injection backend."""

    name = "linux"
    slow = True  # most events start a program

    def __init__(self, *, use_uinput: bool = True, init_delay_s: float = 0.15) -> None:
        self.is_hyprland = bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and shutil.which("hyprctl"))
        self.is_sway = bool(os.environ.get("SWAYSOCK") and shutil.which("swaymsg"))
        self.is_wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
        self.has_wtype = bool(shutil.which("wtype"))
        self.has_xdotool = bool(shutil.which("xdotool"))
        self.has_ydotool = bool(shutil.which("ydotool"))
        self.has_wlrctl = bool(shutil.which("wlrctl"))
        self._hypr_move_style: str | None = None  # "lua" | "classic"
        self.buttons_down: set[str] = set()
        self.keys_down: set[str] = set()
        self._ui = None
        self._ecodes = None
        self._init_delay_s = init_delay_s
        if use_uinput:
            self._init_uinput()

    def _init_uinput(self) -> None:
        if not os.access("/dev/uinput", os.W_OK):
            return
        try:
            from evdev import UInput, ecodes

            key_codes = sorted(
                {int(getattr(ecodes, name)) for name in LINUX_KEY_NAMES.values() if hasattr(ecodes, name)}
                | {ecodes.BTN_LEFT, ecodes.BTN_RIGHT, ecodes.BTN_MIDDLE}
            )
            cap = {
                ecodes.EV_KEY: key_codes,
                ecodes.EV_REL: [
                    ecodes.REL_X,
                    ecodes.REL_Y,
                    ecodes.REL_WHEEL,
                    ecodes.REL_HWHEEL,
                ],
            }
            self._ui = UInput(cap, name=VIRTUAL_DEVICE_NAME)
            self._ecodes = ecodes
            if self._init_delay_s > 0:
                time.sleep(self._init_delay_s)
        except Exception:
            self._ui = None
            self._ecodes = None

    def close(self) -> None:
        if self._ui is not None:
            try:
                for b in list(self.buttons_down):
                    self._emit_button(b, False)
                for k in list(self.keys_down):
                    self._emit_key(k, False)
                self._ui.close()
            except Exception:
                pass
            self._ui = None

    def __del__(self) -> None:
        self.close()

    # --------------------------------------------------------------- cursor
    def _hypr_move(self, ix: int, iy: int) -> bool:
        styles = [self._hypr_move_style] if self._hypr_move_style else ["lua", "classic"]
        for style in styles:
            if style == "lua":
                cmd = ["hyprctl", "dispatch", f"hl.dsp.cursor.move({{ x = {ix}, y = {iy} }})"]
            else:
                cmd = ["hyprctl", "dispatch", "movecursor", str(ix), str(iy)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0, check=False)
            if proc.returncode == 0 and proc.stdout.strip() == "ok":
                self._hypr_move_style = style
                return True
        return False

    @staticmethod
    def _sway_cursor(*what: str) -> bool:
        proc = subprocess.run(["swaymsg", "--", "seat", "-", "cursor", *what], capture_output=True, timeout=2.0, check=False)
        return proc.returncode == 0

    def _move_cursor(self, x: float, y: float) -> None:
        ix, iy = int(round(x)), int(round(y))
        if self.is_hyprland:
            if self._hypr_move(ix, iy):
                return
        if self.is_sway and self._sway_cursor("set", str(ix), str(iy)):
            return
        if not self.is_wayland and self.has_xdotool:
            # No --sync: it waits for the pointer to move, forever if it is already there.
            subprocess.run(["xdotool", "mousemove", str(ix), str(iy)], check=False, timeout=2.0)
            return
        if self.has_ydotool:
            subprocess.run(["ydotool", "mousemove", "--absolute", "-x", str(ix), "-y", str(iy)], check=False, timeout=2.0)
            return
        raise RuntimeError("no cursor movement method available (need Hyprland hyprctl, ydotool, or xdotool)")

    # --------------------------------------------------------------- buttons
    def _button_code(self, button: str) -> int:
        ec = self._ecodes
        return {"left": ec.BTN_LEFT, "right": ec.BTN_RIGHT, "middle": ec.BTN_MIDDLE}[button]

    def _emit_button(self, button: str, down: bool) -> None:
        if self._ui is not None:
            ec = self._ecodes
            self._ui.write(ec.EV_KEY, self._button_code(button), 1 if down else 0)
            self._ui.syn()
        elif self.is_sway:
            btn = {"left": "button1", "middle": "button2", "right": "button3"}[button]
            if not self._sway_cursor("press" if down else "release", btn):
                raise RuntimeError("Sway refused the mouse click")
        elif self.has_ydotool:
            # ydotool click hex flags: 0x40=down, 0x80=up; 0=left, 1=right, 2=middle
            btn_idx = {"left": 0, "right": 1, "middle": 2}[button]
            flag = (0x40 if down else 0x80) | btn_idx
            subprocess.run(["ydotool", "click", hex(flag)], check=False, timeout=2.0)
        elif not self.is_wayland and self.has_xdotool:
            btn = {"left": "1", "middle": "2", "right": "3"}[button]
            subprocess.run(["xdotool", "mousedown" if down else "mouseup", btn], check=False, timeout=2.0)
        elif self.has_wlrctl:
            if down:  # wlrctl can only do a whole click, so the release is already done
                subprocess.run(["wlrctl", "pointer", "click", button], check=False, timeout=2.0)
        else:
            raise RuntimeError("no mouse button backend available (grant /dev/uinput access or install ydotool)")
        if down:
            self.buttons_down.add(button)
        else:
            self.buttons_down.discard(button)

    # --------------------------------------------------------------- scroll
    def _emit_scroll(self, dx: int, dy: int) -> None:
        if self._ui is not None:
            ec = self._ecodes
            # In OSEvent: dy < 0 means scroll down (same sign as Linux REL_WHEEL).
            if dy:
                steps = abs(dy)
                direction = 1 if dy > 0 else -1
                for _ in range(steps):
                    self._ui.write(ec.EV_REL, ec.REL_WHEEL, direction)
                    self._ui.syn()
                    if steps > 1:
                        time.sleep(0.008)
            if dx:
                steps = abs(dx)
                direction = -1 if dx > 0 else 1
                for _ in range(steps):
                    self._ui.write(ec.EV_REL, ec.REL_HWHEEL, direction)
                    self._ui.syn()
                    if steps > 1:
                        time.sleep(0.008)
            return
        if not self.is_wayland and self.has_xdotool:
            if dy:
                btn = "4" if dy > 0 else "5"
                subprocess.run(["xdotool", "click", "--repeat", str(abs(dy)), "--delay", "10", btn], check=False, timeout=2.0)
            if dx:
                btn = "6" if dx > 0 else "7"
                subprocess.run(["xdotool", "click", "--repeat", str(abs(dx)), "--delay", "10", btn], check=False, timeout=2.0)
            return
        if self.has_wlrctl:
            # 15 is one notch of a wheel.
            subprocess.run(["wlrctl", "pointer", "scroll", str(-15 * dy), str(-15 * dx)], check=False, timeout=2.0)
            return
        raise RuntimeError("no scroll backend available (grant /dev/uinput access or install wlrctl/xdotool)")

    # --------------------------------------------------------------- keyboard
    def _emit_key(self, key: str, down: bool) -> None:
        if self._ui is not None:
            code = linux_keycode(key)
            self._ui.write(self._ecodes.EV_KEY, code, 1 if down else 0)
            self._ui.syn()
        elif not self.is_wayland and self.has_xdotool:
            xk = _XDO_KEYS.get(key, key)
            subprocess.run(["xdotool", "keydown" if down else "keyup", xk], check=False, timeout=2.0)
        elif self.has_ydotool:
            code = linux_keycode(key)
            subprocess.run(["ydotool", "key", f"{code}:{1 if down else 0}"], check=False, timeout=2.0)
        elif self.is_wayland and self.has_wtype:
            # wtype lets go of everything when it exits, so a combo is sent whole
            # when its last key goes down. Its keyboard is new each time: without
            # the wait, Qt and Chromium miss the key every time. GTK3 apps still
            # ignore Backspace from it, which is why uinput is tried first.
            if down and key not in _WTYPE_MODS:
                mods = sorted({_WTYPE_MODS[k] for k in self.keys_down if k in _WTYPE_MODS})
                subprocess.run(["wtype", "-s", "60", *(a for m in mods for a in ("-M", m)), "-k", _XDO_KEYS.get(key, key)],
                               capture_output=True, timeout=2.0, check=False)
        else:
            raise RuntimeError("no keyboard backend available (install wtype or grant /dev/uinput access)")
        if down:
            self.keys_down.add(key)
        else:
            self.keys_down.discard(key)

    def _type_uinput(self, text: str) -> None:
        if self._ui is None:
            raise RuntimeError("uinput unavailable for typing")
        ec = self._ecodes
        for ch in text:
            if ch == "\n":
                self._emit_key("return", True)
                self._emit_key("return", False)
            elif ch == "\t":
                self._emit_key("tab", True)
                self._emit_key("tab", False)
            elif ch == " ":
                self._emit_key("space", True)
                self._emit_key("space", False)
            elif ch in LINUX_KEY_NAMES:
                self._emit_key(ch, True)
                self._emit_key(ch, False)
            elif "A" <= ch <= "Z":
                self._ui.write(ec.EV_KEY, ec.KEY_LEFTSHIFT, 1)
                self._ui.syn()
                self._emit_key(ch.lower(), True)
                self._emit_key(ch.lower(), False)
                self._ui.write(ec.EV_KEY, ec.KEY_LEFTSHIFT, 0)
                self._ui.syn()
            elif ch in _SHIFTED_ASCII:
                base = _SHIFTED_ASCII[ch]
                self._ui.write(ec.EV_KEY, ec.KEY_LEFTSHIFT, 1)
                self._ui.syn()
                self._emit_key(base, True)
                self._emit_key(base, False)
                self._ui.write(ec.EV_KEY, ec.KEY_LEFTSHIFT, 0)
                self._ui.syn()
            time.sleep(0.004)

    def _type_text(self, text: str) -> None:
        if not text:
            return
        if self.is_wayland and self.has_wtype:
            parts = text.split("\n")
            for idx, part in enumerate(parts):
                if part:
                    for run, args in wtype_runs(part):
                        # Without the wait, a busy machine loses the first letter now and then.
                        proc = subprocess.run(["wtype", "-s", "60", *args], capture_output=True, timeout=4.0, check=False)
                        if proc.returncode != 0 and self._ui is not None:
                            self._type_uinput(run)
                if idx < len(parts) - 1:
                    subprocess.run(["wtype", "-s", "60", "-k", "Return"], capture_output=True, timeout=2.0, check=False)
            time.sleep(0.006)
            return
        if not self.is_wayland and self.has_xdotool:
            for part in spare_keys().parts(text):
                subprocess.run(["xdotool", "type", "--delay", "2", "--clearmodifiers", "--", part], check=False,
                               timeout=5.0 + len(part) * 0.02)
            return
        if self._ui is not None:
            self._type_uinput(text)
            return
        if self.has_ydotool:
            subprocess.run(["ydotool", "type", "--key-delay", "2", "--", text], check=False, timeout=5.0)
            return
        raise RuntimeError("no text typing backend available (install wtype or grant /dev/uinput)")

    # --------------------------------------------------------------- OSEvent API
    def post(self, e: OSEvent) -> None:
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if e.kind == "mouse_move":
            if e.x is not None and e.y is not None:
                self._move_cursor(e.x, e.y)
            return
        if e.kind == "mouse_drag":
            if e.x is not None and e.y is not None:
                self._move_cursor(e.x, e.y)
            return
        if e.kind == "mouse_down":
            if e.x is not None and e.y is not None:
                self._move_cursor(e.x, e.y)
            self._emit_button(e.button, True)
            return
        if e.kind == "mouse_up":
            if e.x is not None and e.y is not None:
                self._move_cursor(e.x, e.y)
            self._emit_button(e.button, False)
            return
        if e.kind == "scroll":
            if e.x is not None and e.y is not None:
                self._move_cursor(e.x, e.y)
            self._emit_scroll(e.dx, e.dy)
            return
        if e.kind == "key_down":
            if e.key is None:
                raise ValueError("key_down missing key name")
            self._emit_key(e.key, True)
            return
        if e.kind == "key_up":
            if e.key is None:
                raise ValueError("key_up missing key name")
            self._emit_key(e.key, False)
            return
        if e.kind == "unicode":
            self._type_text(e.text or "")
            return
        if e.kind == "open":
            from ..open_target import CannotOpen, launch_target

            ok, msg = launch_target(e.text or "")
            if not ok:
                raise CannotOpen(msg)
            return
        raise ValueError(f"unknown event kind {e.kind}")
