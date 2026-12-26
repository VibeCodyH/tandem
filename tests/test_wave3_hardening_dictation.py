"""Wave 3 tests: Win32 SendInput hardening, UOI_IO, privacy-safe clipboard paste, rolling overlap VAD."""
from __future__ import annotations

import array
import asyncio
import ctypes
import math
import sys
import types

import pytest

from tandem.act import clipboard as cb_mod
from tandem.act.events import OSEvent
from tandem.act.executor import Executor
from tandem.act.interrupt import UserInputMonitor
from tandem.act.quartz import OUR_TAG
from tandem.act.win32 import (
    INPUT_KEYBOARD,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    InputUncertain,
    OSRejected,
    Win32Backend,
    _INPUT,
    _KEYBDINPUT,
)
from tandem.audio.listener import RATE, Listener
from tandem.audio.vad import EnergyVAD, join_text
from tandem.clock import SessionClock
from tandem.commands import parse_line


# ------------------------------------------- 1. Win32 SendInput hardening
class _LayoutFakeUser32:
    def __init__(self, *, send_limit: int | None = None, vsc_map: dict[int, int] | None = None):
        self.send_limit = send_limit
        self.vsc_map = dict(vsc_map or {})
        self.calls: list[list[tuple]] = []

    def GetSystemMetrics(self, idx: int) -> int:
        return {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)

    def GetForegroundWindow(self) -> int:
        return 1001

    def GetWindowThreadProcessId(self, hwnd: int, _ptr) -> int:
        return 2002

    def GetKeyboardLayout(self, tid: int) -> int:
        return 0x04090409

    def MapVirtualKeyExW(self, vk: int, mode: int, hkl: int) -> int:
        return self.vsc_map.get(vk, 0)

    def SendInput(self, count: int, arr, _size: int) -> int:
        batch = []
        for i in range(count):
            it = arr[i]
            batch.append((it.type, it.ki.wVk, it.ki.wScan, it.ki.dwFlags, it.ki.dwExtraInfo))
        self.calls.append(batch)
        if self.send_limit is not None:
            lim = self.send_limit
            self.send_limit = None  # allow subsequent unwind batch to succeed
            return lim
        return count


def test_win32_sendinput_zero_raises_os_rejected_and_executor_catches_cleanly():
    fake = _LayoutFakeUser32(send_limit=0)
    b = Win32Backend(_user32=fake, use_clipboard_paste=False)
    with pytest.raises(OSRejected, match="UIPI"):
        b.post(OSEvent("key_down", key="a"))

    # Executor catches OSRejected cleanly into res.error without crashing
    fake2 = _LayoutFakeUser32(send_limit=0)
    b2 = Win32Backend(_user32=fake2, use_clipboard_paste=False)
    ex = Executor(b2, SessionClock(), live=True)
    res = asyncio.run(ex.execute(parse_line("press a"), None))
    assert res.error and "UIPI" in res.error and res.injected is False


def test_win32_partial_sendinput_unwinds_pressed_keys_in_reverse():
    fake = _LayoutFakeUser32(send_limit=2, vsc_map={0xA2: 0x1D, ord("V"): 0x2F})
    b = Win32Backend(_user32=fake, use_clipboard_paste=False)
    with pytest.raises(InputUncertain, match="2 of 4"):
        b._send_ctrl_v()
    assert len(fake.calls) == 2
    sent_batch, unwind_batch = fake.calls
    assert len(sent_batch) == 4
    # Confirmed prefix was [Ctrl↓, V↓] -> unwind must be [V↑, Ctrl↑] with exact scan codes & OUR_TAG
    assert [(e[1], e[2], bool(e[3] & KEYEVENTF_KEYUP), e[4]) for e in unwind_batch] == [
        (ord("V"), 0x2F, True, OUR_TAG),
        (0xA2, 0x1D, True, OUR_TAG),
    ]


def test_win32_layout_scan_codes_and_matched_keyup_ledger():
    # Start on QWERTY (A -> 0x1E), switch layout mid-hold (A -> 0x10 AZERTY)
    fake = _LayoutFakeUser32(vsc_map={ord("A"): 0x1E, 0x25: 0xE04B})
    b = Win32Backend(_user32=fake, use_clipboard_paste=False)
    b.post(OSEvent("key_down", key="a"))
    fake.vsc_map[ord("A")] = 0x10  # layout changed while key is held!
    b.post(OSEvent("key_up", key="a"))

    down_ev, up_ev = fake.calls[0][0], fake.calls[1][0]
    assert down_ev[2] == 0x1E and up_ev[2] == 0x1E  # matched release scan code!
    assert not (down_ev[3] & KEYEVENTF_KEYUP) and (up_ev[3] & KEYEVENTF_KEYUP)

    # 0xE0 prefix from MapVirtualKeyExW sets KEYEVENTF_EXTENDEDKEY with low-byte scan code
    b.post(OSEvent("key_down", key="left"))
    left_ev = fake.calls[2][0]
    assert left_ev[2] == 0x4B and (left_ev[3] & KEYEVENTF_EXTENDEDKEY)


# ------------------------------------------- 2. UOI_IO secure desktop detection
def test_win32_desktop_is_active_detects_secure_desktop():
    flag_val = [1]

    class FakeU32:
        def GetThreadDesktop(self, tid: int) -> int:
            return 99

        def GetUserObjectInformationW(self, hdesk, index, buf, size, needed) -> int:
            assert index == 6  # UOI_IO
            ctypes.memmove(buf, ctypes.byref(ctypes.c_int(flag_val[0])), ctypes.sizeof(ctypes.c_int))
            return 1

    class FakeK32:
        def GetCurrentThreadId(self) -> int:
            return 7

    assert UserInputMonitor._win32_desktop_is_active(FakeU32(), FakeK32()) is True
    flag_val[0] = 0
    assert UserInputMonitor._win32_desktop_is_active(FakeU32(), FakeK32()) is False


# ------------------------------------------- 3. Privacy-safe clipboard paste
def test_win32_paste_class_and_format_policies():
    assert cb_mod.win32_paste_method("Edit") == "wm_paste"
    assert cb_mod.win32_paste_method("RICHEDIT50W") == "wm_paste"
    assert cb_mod.win32_paste_method("Chrome_WidgetWin_1") == "ctrl_v"
    assert cb_mod.win32_paste_method("MozillaWindowClass") == "ctrl_v"
    assert cb_mod.win32_paste_method("Scintilla") == "ctrl_v"
    assert cb_mod.win32_paste_method("Notepad") == "ctrl_v"
    # Terminals and unknown classes must fall back to Unicode typing
    for blocked in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "Alacritty", "mintty", "UnknownWidget"):
        assert cb_mod.win32_paste_method(blocked) is None

    assert cb_mod.win32_formats_are_plain_text([]) is True
    assert cb_mod.win32_formats_are_plain_text([cb_mod.CF_UNICODETEXT, cb_mod.CF_LOCALE]) is True
    assert cb_mod.win32_formats_are_plain_text([cb_mod.CF_UNICODETEXT, 2]) is False  # CF_BITMAP
    assert cb_mod.win32_formats_are_plain_text([15]) is False  # CF_HDROP (file list)


def test_darwin_paste_policy_and_sequence_guarded_restore(monkeypatch):
    assert cb_mod.darwin_paste_allowed("Safari", ["public.utf8-plain-text"]) is True
    assert cb_mod.darwin_paste_allowed("Safari", []) is True
    assert cb_mod.darwin_paste_allowed("Terminal", ["public.utf8-plain-text"]) is False
    assert cb_mod.darwin_paste_allowed("Ghostty", []) is False
    assert cb_mod.darwin_paste_allowed("Safari", ["public.utf8-plain-text", "public.png"]) is False

    # Full simulated macOS pasteboard round-trip
    class FakeItem:
        def __init__(self, types_list):
            self._t = types_list

        def types(self):
            return self._t

    class FakePB:
        def __init__(self, initial: str | None = "prior clip", extra_types: list[str] | None = None):
            self.text = initial
            self.extra_types = extra_types or (["public.utf8-plain-text"] if initial is not None else [])
            self.data: dict[str, bytes] = {}
            self.cc = 10

        def pasteboardItems(self):  # noqa: N802
            return [FakeItem(self.extra_types)] if self.extra_types else []

        def stringForType_(self, t):  # noqa: N802
            return self.text

        def clearContents(self):  # noqa: N802
            self.text = None
            self.data.clear()
            self.extra_types = []
            self.cc += 1

        def setString_forType_(self, s, t):  # noqa: N802
            self.text = s
            self.extra_types = [t]

        def setData_forType_(self, b, t):  # noqa: N802
            self.data[t] = b

        def changeCount(self):  # noqa: N802
            return self.cc

    pb = FakePB("keep me safe")
    pasted: list[str] = []
    fake_appkit = types.SimpleNamespace(
        NSPasteboard=types.SimpleNamespace(generalPasteboard=lambda: pb),
        NSWorkspace=types.SimpleNamespace(
            sharedWorkspace=lambda: types.SimpleNamespace(
                frontmostApplication=lambda: types.SimpleNamespace(localizedName=lambda: "Safari")
            )
        ),
    )
    monkeypatch.setattr(cb_mod.sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)

    long_msg = "Hello Sarah, let's move our Tuesday sync to 3pm."
    ok = cb_mod.paste_darwin(
        long_msg,
        send_cmd_v=lambda: pasted.append((pb.text, sorted(pb.data.keys()))),
        settle_s=0.0,
    )
    assert ok is True
    assert pasted == [(long_msg, ["org.nspasteboard.ConcealedType", "org.nspasteboard.TransientType"])]
    assert pb.text == "keep me safe"  # prior plain-text clipboard restored!

    # If user/app changed clipboard during paste, do NOT overwrite their new clipboard
    def mutate_during_paste():
        pb.clearContents()
        pb.setString_forType_("brand new user copy", "public.utf8-plain-text")

    ok2 = cb_mod.paste_darwin(long_msg, send_cmd_v=mutate_during_paste, settle_s=0.0)
    assert ok2 is True
    assert pb.text == "brand new user copy"

    # Rich image clipboard -> refuses and preserves untouched
    pb_img = FakePB("alt", extra_types=["public.utf8-plain-text", "public.png"])
    fake_appkit.NSPasteboard = types.SimpleNamespace(generalPasteboard=lambda: pb_img)
    assert cb_mod.paste_darwin(long_msg, send_cmd_v=lambda: None, settle_s=0.0) is False
    assert pb_img.text == "alt"


def test_win32_backend_falls_back_to_unicode_when_clipboard_paste_declines(monkeypatch):
    fake = _LayoutFakeUser32()
    b = Win32Backend(_user32=fake, use_clipboard_paste=True)
    monkeypatch.setattr("tandem.act.win32.paste_win32", lambda text, **kw: False)
    long_text = "x" * 40
    b.post(OSEvent("unicode", text=long_text))
    assert len(fake.calls) == 1
    assert len(fake.calls[0]) == 80  # 40 down + 40 up UTF-16LE events
    assert all(ev[3] & KEYEVENTF_UNICODE for ev in fake.calls[0])


# ------------------------------------------- 4. Rolling overlap VAD & join_text
def test_join_text_merges_overlapping_words_without_duplication():
    assert join_text("send the email to Sarah about tomorrow,", "About tomorrow morning's meeting") == (
        "send the email to Sarah about tomorrow, morning's meeting"
    )
    assert join_text("one two three four", "three four five six") == "one two three four five six"
    assert join_text("hello world", "completely new sentence") == "hello world completely new sentence"
    assert join_text("", "only second") == "only second"
    assert join_text("only first", "") == "only first"


def test_energy_vad_splits_with_rolling_overlap_and_listener_stitches():
    chunk_samples = RATE * 30 // 1000  # 30 ms
    silence = b"\x00\x00" * chunk_samples
    tone = array.array("h", [int(14000 * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(chunk_samples)]).tobytes()

    vad = EnergyVAD(rate=RATE, start_ms=60, hangover_ms=300, max_utterance_s=0.6, overlap_s=0.18)
    ends = []
    for _ in range(10):
        vad.feed(silence)
    # 1.0 s of continuous speech -> crosses 0.6 s max_utterance_s while still speaking
    for _ in range(34):
        for ev in vad.feed(tone):
            if ev.kind == "end":
                ends.append(ev)
    # Now 0.45 s of silence -> closes final segment
    for _ in range(15):
        for ev in vad.feed(silence):
            if ev.kind == "end":
                ends.append(ev)

    assert len(ends) >= 2
    assert ends[0].continued is True
    assert ends[-1].continued is False
    # Second segment begins with the overlap bytes from the tail of the first segment
    overlap_bytes = int(0.18 * RATE) * 2
    assert ends[1].pcm[:overlap_bytes] == ends[0].pcm[-overlap_bytes:]

    # Listener stitches continued segments via join_text into ONE on_text delivery
    delivered: list[str] = []
    parts = iter(["please send the report to Alex", "report to Alex before five pm"])

    class FakeSTT:
        name = "fake"

        async def transcribe(self, pcm, rate):
            return next(parts)

    async def on_text(t: str):
        delivered.append(t)

    async def run_stitch():
        ear = Listener(lambda: FakeSTT(), on_text, vad=EnergyVAD(rate=RATE, start_ms=60, hangover_ms=300, max_utterance_s=0.6, overlap_s=0.18))
        await ear._q.put((ends[0].pcm, RATE, False, True))
        await ear._q.put((ends[-1].pcm, RATE, False, False))
        task = asyncio.create_task(ear.transcripts())
        for _ in range(50):
            if delivered:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run_stitch())
    assert delivered == ["please send the report to Alex before five pm"]
