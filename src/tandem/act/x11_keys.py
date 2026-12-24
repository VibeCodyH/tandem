"""Letters the X11 keyboard does not have.

xdotool puts such a letter on a spare key, presses it, and takes it off again a
moment later. An app that looks the key up late finds nothing there and drops
the letter, however long the delay. Here the letters stay on their spare keys.
"""

from __future__ import annotations

import atexit
import ctypes
import functools
import time
from typing import Iterator

SETTLE_S = 0.5  # how long a busy app may take to read the letters already typed
FIRST_SPARE = 97  # below this are the letter keys, on every keyboard


def keysym(letter: str) -> int:
    code = ord(letter)
    return code if code <= 0xFF else 0x1000000 | code


@functools.cache
def spare_keys() -> SpareKeys:
    """One for the whole program: there are only about fifteen spare keys to share."""
    return SpareKeys()


def _lent_letter(syms: list[int]) -> str:
    """The letter this put on a key: the same one with and without Shift. Real keys leave the second empty."""
    sym = syms[0]
    if len(syms) < 2 or syms[1] != sym or set(syms) - {0, sym}:
        return ""
    if 0x20 <= sym <= 0xFF:
        return chr(sym)
    return chr(sym - 0x1000000) if 0x1000100 <= sym <= 0x110FFFF else ""


class SpareKeys:
    def __init__(self) -> None:
        x = ctypes.CDLL("libX11.so.6")
        x.XOpenDisplay.restype = ctypes.c_void_p
        x.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x.XDisplayKeycodes.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int)]
        x.XGetKeyboardMapping.restype = ctypes.POINTER(ctypes.c_ulong)
        x.XGetKeyboardMapping.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        x.XChangeKeyboardMapping.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_ulong), ctypes.c_int]
        x.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x.XFree.argtypes = [ctypes.c_void_p]
        self._x = x
        self._display = x.XOpenDisplay(None)
        if not self._display:
            raise OSError("no X11 display")
        self._typed_at = 0.0
        atexit.register(self._give_back)

    def _keys(self) -> dict[int, list[int]]:
        low, high, per = ctypes.c_int(), ctypes.c_int(), ctypes.c_int()
        self._x.XDisplayKeycodes(self._display, low, high)
        count = high.value - low.value + 1
        table = self._x.XGetKeyboardMapping(self._display, low.value, count, per)
        try:
            return {low.value + k: [table[k * per.value + i] for i in range(per.value)] for k in range(count)}
        finally:
            self._x.XFree(table)

    def _put(self, key: int, sym: int) -> None:
        self._x.XChangeKeyboardMapping(self._display, key, 2, (ctypes.c_ulong * 2)(sym, sym), 1)

    def _wait_until_read(self) -> None:
        time.sleep(max(0.0, self._typed_at + SETTLE_S - time.monotonic()))

    def _give_back(self) -> None:
        lent = self._find_lent(self._keys())
        if lent:
            self._wait_until_read()
            for key in lent.values():
                self._put(key, 0)
            self._x.XSync(self._display, 0)

    def _find_lent(self, keys: dict[int, list[int]]) -> dict[str, int]:
        """Read back each time: a new layout clears them, and a Tandem that was killed leaves some."""
        return {letter: k for k, syms in keys.items() if k >= FIRST_SPARE and (letter := _lent_letter(syms))}

    def parts(self, text: str) -> Iterator[str]:
        """The text in pieces, each with every letter on the keyboard when it is handed out.

        Every change makes the window manager set up its shortcuts again, so a
        letter stays on its key until the key is needed for another."""
        while text:
            keys = self._keys()
            lent = self._find_lent(keys)
            free = [k for k, syms in keys.items() if k >= FIRST_SPARE and not any(syms)]
            real = {sym for k, syms in keys.items() if k not in lent.values() for sym in syms}
            end = 0
            for letter in text:
                if letter >= " " and letter not in lent and keysym(letter) not in real:
                    if not free and not end:
                        self._wait_until_read()
                        free = list(lent.values())
                        lent.clear()
                    if not free:
                        break
                    lent[letter] = free.pop()
                    self._put(lent[letter], keysym(letter))
                end += 1
            self._x.XSync(self._display, 0)
            end = end or len(text)  # no spare keys at all: leave it to xdotool
            yield text[:end]
            self._typed_at = time.monotonic()
            text = text[end:]
