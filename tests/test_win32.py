"""Unit tests for Windows Win32 SendInput backend and UI Automation controls."""
from __future__ import annotations

from dataclasses import dataclass, field
import sys
from types import SimpleNamespace

import pytest

from tandem.act import uia_win32
from tandem.act.events import OSEvent
from tandem.act.keys import KEY_CODES
from tandem.act.quartz import OUR_TAG
from tandem.act.win32 import (
    EXTENDED_KEYS,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_MOVE_NOCOALESCE,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEEVENTF_WHEEL,
    WHEEL_DELTA,
    Win32Backend,
    normalize_virtual_desktop_xy,
    utf16_code_units,
    vk_for_key,
)
from tandem.capture.displays import WindowInfo
from tandem.types import DisplayGeometry


def test_every_tandem_key_has_a_win32_vk():
    for key in KEY_CODES:
        vk = vk_for_key(key)
        assert isinstance(vk, int) and 0 <= vk <= 0xFF


def test_virtual_desktop_normalization_handles_negative_secondary_monitor():
    # Secondary 1920x1080 monitor to the left of primary 1920x1080 -> virtual (-1920, 0, 3840, 1080)
    assert normalize_virtual_desktop_xy(-1920, 0, -1920, 0, 3840, 1080) == (0, 0)
    assert normalize_virtual_desktop_xy(1919, 1079, -1920, 0, 3840, 1080) == (65535, 65535)
    mx, my = normalize_virtual_desktop_xy(0, 540, -1920, 0, 3840, 1080)
    assert 32700 <= mx <= 32850 and 32700 <= my <= 32850


def test_utf16_code_units_handles_ascii_and_astral_emoji():
    assert utf16_code_units("Hi") == [ord("H"), ord("i")]
    # Astral emoji U+1F680 (rocket) splits into two UTF-16 surrogates
    units = utf16_code_units("🚀")
    assert len(units) == 2 and 0xD800 <= units[0] <= 0xDBFF and 0xDC00 <= units[1] <= 0xDFFF


class _FakeUser32:
    def __init__(self, vx=0, vy=0, vw=1920, vh=1080):
        self.metrics = {76: vx, 77: vy, 78: vw, 79: vh}
        self.sent = []

    def GetSystemMetrics(self, idx: int) -> int:
        return self.metrics.get(idx, 0)

    def SendInput(self, count: int, arr, _size: int) -> int:
        for i in range(count):
            it = arr[i]
            if it.type == INPUT_MOUSE:
                self.sent.append(("mouse", it.mi.dx, it.mi.dy, it.mi.mouseData, it.mi.dwFlags, it.mi.dwExtraInfo))
            elif it.type == INPUT_KEYBOARD:
                self.sent.append(("key", it.ki.wVk, it.ki.wScan, it.ki.dwFlags, it.ki.dwExtraInfo))
        return count


def test_win32_backend_stamps_our_tag_and_encodes_events():
    fake = _FakeUser32(0, 0, 1920, 1080)
    b = Win32Backend(_user32=fake)

    b.post(OSEvent("mouse_down", x=960, y=540, button="left"))
    b.post(OSEvent("mouse_up", x=960, y=540, button="left"))
    b.post(OSEvent("scroll", x=100, y=200, dx=0, dy=120))  # positive dy = scroll DOWN -> negative Win32 delta
    b.post(OSEvent("key_down", key="left"))
    b.post(OSEvent("key_up", key="left"))
    b.post(OSEvent("unicode", text="ok"))

    assert all(ev[-1] == OUR_TAG for ev in fake.sent), "every Win32 SendInput event must carry OUR_TAG"
    # Click move + down + move + up
    assert fake.sent[0][4] == (MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK | MOUSEEVENTF_MOVE_NOCOALESCE)
    assert fake.sent[1][4] == MOUSEEVENTF_LEFTDOWN
    assert fake.sent[3][4] == MOUSEEVENTF_LEFTUP

    # Scroll down has negative mouseData (encoded unsigned 32-bit)
    wheel = next(ev for ev in fake.sent if ev[0] == "mouse" and ev[4] == MOUSEEVENTF_WHEEL)
    signed_delta = wheel[3] - (1 << 32) if wheel[3] >= (1 << 31) else wheel[3]
    assert signed_delta == -2 * WHEEL_DELTA

    # Arrow key sets KEYEVENTF_EXTENDEDKEY
    assert "left" in EXTENDED_KEYS
    k_down = next(ev for ev in fake.sent if ev[0] == "key" and ev[1] == 0x25 and not (ev[3] & KEYEVENTF_KEYUP))
    assert k_down[3] & KEYEVENTF_EXTENDEDKEY

    # Unicode emits down + up per code unit
    uni = [ev for ev in fake.sent if ev[0] == "key" and (ev[3] & KEYEVENTF_UNICODE)]
    assert [ev[2] for ev in uni] == [ord("o"), ord("o"), ord("k"), ord("k")]


# ----------------------------------------------------------- UI Automation
@dataclass
class _FakeUIAElem:
    CurrentControlType: int
    CurrentName: str = ""
    CurrentHelpText: str = ""
    CurrentBoundingRectangle: tuple[float, float, float, float] | None = None
    CurrentIsEnabled: bool = True
    CurrentIsOffscreen: bool = False
    CurrentHasKeyboardFocus: bool = False
    CurrentIsPassword: bool = False
    patterns: dict = field(default_factory=dict)
    children: list = field(default_factory=list)

    def GetCurrentPattern(self, pid: int):
        return self.patterns.get(pid)


class _FakeWalker:
    def GetFirstChildElement(self, elem):
        return elem.children[0] if elem.children else None

    def GetNextSiblingElement(self, elem):
        return getattr(elem, "_next", None)


def _link_siblings(parent: _FakeUIAElem) -> _FakeUIAElem:
    for i, ch in enumerate(parent.children):
        ch._next = parent.children[i + 1] if i + 1 < len(parent.children) else None
        _link_siblings(ch)
    return parent


WIN = WindowInfo(pid=99, title="Notepad", app="notepad", x=100, y=50, w=800, h=600)
DISPLAY = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1920, height_pt=1080, scale=1.0, is_main=True)


def test_uia_read_window_extracts_controls_and_preserves_privacy(monkeypatch):
    monkeypatch.setattr(uia_win32, "list_displays", lambda: [DISPLAY])

    save = _FakeUIAElem(50000, CurrentName="Save", CurrentBoundingRectangle=(120, 80, 200, 110))
    chk = _FakeUIAElem(
        50002, CurrentName="Auto-save", CurrentBoundingRectangle=(120, 120, 240, 145),
        patterns={uia_win32.UIA_TOGGLE_PATTERN: SimpleNamespace(CurrentToggleState=1)},
    )
    edit = _FakeUIAElem(
        50004, CurrentName="Email", CurrentHasKeyboardFocus=True, CurrentBoundingRectangle=(120, 160, 340, 190),
        patterns={uia_win32.UIA_VALUE_PATTERN: SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="secret@example.com")},
    )
    pw = _FakeUIAElem(
        50004, CurrentName="Password", CurrentIsPassword=True, CurrentBoundingRectangle=(120, 200, 340, 230),
        patterns={uia_win32.UIA_VALUE_PATTERN: SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="hunter2")},
    )
    disabled = _FakeUIAElem(50000, CurrentName="Disabled", CurrentIsEnabled=False, CurrentBoundingRectangle=(300, 80, 380, 110))
    offscreen = _FakeUIAElem(50000, CurrentName="Hidden", CurrentIsOffscreen=True, CurrentBoundingRectangle=(400, 80, 480, 110))

    root = _link_siblings(_FakeUIAElem(50032, CurrentName="Notepad", children=[save, chk, edit, pw, disabled, offscreen]))
    uia = SimpleNamespace(ControlViewWalker=_FakeWalker())

    reading = uia_win32.read_window(WIN, _uia=uia, _root=root)
    assert reading.problem == ""
    by_name = {t.name: t for t in reading.targets}
    assert set(by_name) == {"Save", "Auto-save", "Email", "Password"}
    assert by_name["Save"].role == "button"
    assert by_name["Auto-save"].role == "check box" and by_name["Auto-save"].ticked is True
    assert by_name["Email"].role == "entry" and by_name["Email"].focused is True and by_name["Email"].empty is False
    assert by_name["Password"].role == "password text"
    assert "secret@example.com" not in str(reading.targets)
    assert "hunter2" not in str(reading.targets)


def test_uia_still_there_tracks_moves_and_refuses_renamed_or_disabled(monkeypatch):
    monkeypatch.setattr(uia_win32, "list_displays", lambda: [DISPLAY])

    btn = _FakeUIAElem(50000, CurrentName="Submit", CurrentBoundingRectangle=(140, 100, 230, 130))
    root = _link_siblings(_FakeUIAElem(50032, children=[btn]))
    uia = SimpleNamespace(ControlViewWalker=_FakeWalker())

    (target,) = uia_win32.read_window(WIN, _uia=uia, _root=root).targets
    assert (target.x, target.y) == (140, 100)

    btn.CurrentBoundingRectangle = (220, 180, 310, 210)
    moved = uia_win32.still_there(target, WIN)
    assert moved is not None and (moved.x, moved.y) == (220, 180)

    btn.CurrentName = "Delete All"
    assert uia_win32.still_there(target, WIN) is None

    btn.CurrentName = "Submit"
    btn.CurrentIsEnabled = False
    assert uia_win32.still_there(target, WIN) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only live OS check")
def test_windows_live_apis_and_backend():
    from tandem.act import make_live_backend
    from tandem.capture.displays import cursor_position, list_displays

    assert isinstance(make_live_backend(), Win32Backend)
    assert isinstance(list_displays(), list)
    x, y = cursor_position()
    assert isinstance(x, float) and isinstance(y, float)
