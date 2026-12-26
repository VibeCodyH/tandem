"""Wave 1 hands-free accessibility & cross-OS tests.

Verifies:
- PointerTravel tremor filtering for absolute pointer coords (Windows/macOS)
  including safe anchor updates on Tandem's own tagged jumps
- Confirmation TTS echo-safe barge-in ("no" / "confirm" / "stop")
- Confirmation context-binding against mid-wait focus hijacks
- Listener on_speech_start callback
- Cross-OS capture exclusion (SCK PID + currentProcess fallback, Marks env)
- macOS AXUIElementSetMessagingTimeout & paired scroll gesture phases
- Cross-platform focus_last_window (Windows & macOS)
"""
from __future__ import annotations

import array
import asyncio
import math
import os
import sys
import types

import pytest

from tandem.act.atspi import Target
from tandem.act.events import OSEvent
from tandem.act.interrupt import ESC_KEYCODE, UserInputMonitor
from tandem.act.quartz import OUR_TAG, QuartzBackend
from tandem.audio.listener import RATE, Listener
from tandem.capture import displays as disp_mod
from tandem.capture.backends import SCKBackend
from tandem.capture.displays import WindowInfo
from tandem.safety.killswitch import KillSwitch
from tandem.types import DisplayGeometry


# ------------------------------------------- 1. cross-OS tremor filter
def test_absolute_pointer_tremor_does_not_interrupt_win_or_mac():
    events: list[str] = []
    mon = UserInputMonitor(KillSwitch(), on_user_input=events.append)
    # 4 seconds of 8 Hz, +-25 px hand tremor around (500, 500)
    for i in range(500):
        t = i / 125.0
        x = 500.0 + 25.0 * math.sin(2.0 * math.pi * 8.0 * t)
        mon.handle_pointer_pos(x, 500.0, tagged=False, now=t)
    assert events == []


def test_tagged_tandem_jump_updates_anchor_so_next_tremor_does_not_trigger():
    events: list[str] = []
    mon = UserInputMonitor(KillSwitch(), on_user_input=events.append)
    mon.handle_pointer_pos(100.0, 100.0, tagged=False, now=0.0)
    # Tandem moves cursor 700 px away
    mon.handle_pointer_pos(800.0, 400.0, tagged=True, now=0.05)
    # User hand twitches 3 px at the new location — must NOT look like a 703 px jump
    mon.handle_pointer_pos(803.0, 401.0, tagged=False, now=0.08)
    assert events == []
    # Deliberate user drag of 80 px DOES interrupt
    for step in range(1, 9):
        mon.handle_pointer_pos(803.0 + step * 10.0, 401.0, tagged=False, now=0.10 + step * 0.01)
    assert events == ["mouse_move"]


def test_untagged_escape_double_tap_still_triggers_kill():
    kills: list[bool] = []
    ks = KillSwitch()
    mon = UserInputMonitor(ks, on_kill=lambda: kills.append(True))
    mon.handle("key_down", ESC_KEYCODE, tagged=True, now=1.0)
    mon.handle("key_down", ESC_KEYCODE, tagged=True, now=1.1)
    assert kills == []
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=2.0)
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=2.1)
    assert kills == [True] and ks.stopped


# ------------------------------------------- 2. confirm TTS barge-in & context binding
@pytest.fixture
def engine_stub(monkeypatch):
    pytest.importorskip("tandem.ui.qt")
    from tandem.ui import engine as mod
    from tandem.ui.secrets import default_ui_prefs

    class FakeMonitor:
        error = None

        def __init__(self, *a, **kw):
            pass

        def start(self):
            return self

        def stop(self):
            pass

        def idle_for(self):
            return 99.0

    monkeypatch.setattr(mod, "UserInputMonitor", FakeMonitor)
    monkeypatch.setattr(mod, "focus_last_window", lambda: None)
    monkeypatch.setattr(mod, "system_audio_playing", lambda: False)
    monkeypatch.setattr(mod.Marks, "show", lambda self, style, marks: None)
    prefs = {**default_ui_prefs(), "mode": "drive", "speak_replies": True}
    eng = mod.TandemEngine(prefs)
    eng._write_app_log = lambda line: None
    spoken: list[str] = []

    class FakeSpeaker:
        text = ""
        speaking = False
        stopped = 0

        def say(self, msg: str) -> None:
            self.text = msg
            self.speaking = True
            spoken.append(msg)

        def stop(self) -> None:
            self.speaking = False
            self.stopped += 1

    eng._speaker = FakeSpeaker()
    eng._spoken = spoken
    eng._mod = mod
    yield eng
    eng.shutdown()


def test_confirm_spoken_prompt_avoids_self_echo_and_accepts_no_and_confirm_barge_in(engine_stub, monkeypatch):
    monkeypatch.setattr(engine_stub._mod, "active_window_info", lambda: None)

    async def run_case(reply_text: str, action: str = 'click "Delete account"'):
        task = asyncio.create_task(engine_stub._ask(action))
        while not engine_stub._confirm_futs:
            await asyncio.sleep(0.005)
        await engine_stub._on_interrupt(reply_text)
        return await asyncio.wait_for(task, timeout=2.0)

    # 1. "no" interrupts TTS immediately and denies
    res_no = asyncio.run_coroutine_threadsafe(run_case("Should I click delete account no"), engine_stub._loop).result(5)
    assert res_no is False
    assert engine_stub._spoken[-1] == 'Should I click "Delete account"?'
    assert "confirm" not in engine_stub._spoken[-1].lower()
    assert engine_stub._speaker.stopped >= 1

    # 2. "confirm" interrupts TTS immediately and approves
    res_yes = asyncio.run_coroutine_threadsafe(run_case("confirm"), engine_stub._loop).result(5)
    assert res_yes is True

    # 3. Safety echo guard: if the action itself contains the word "confirm", TTS echo must NOT auto-approve!
    async def run_echo_guard():
        task = asyncio.create_task(engine_stub._ask('click "Confirm order"'))
        while not engine_stub._confirm_futs:
            await asyncio.sleep(0.005)
        await engine_stub._on_interrupt("Should I click confirm order confirm")
        await asyncio.sleep(0.03)
        assert not task.done(), "TTS echo containing 'confirm' must not auto-approve"
        engine_stub._resolve_confirms(False)
        return await asyncio.wait_for(task, timeout=2.0)

    assert asyncio.run_coroutine_threadsafe(run_echo_guard(), engine_stub._loop).result(5) is False


def test_confirm_aborts_when_active_window_changes_mid_wait(engine_stub, monkeypatch):
    win_a = WindowInfo(pid=100, title="Mail", app="Chrome", x=0, y=0, w=800, h=600)
    win_b = WindowInfo(pid=200, title="Urgent DM", app="Slack", x=0, y=0, w=800, h=600)
    current = [win_a]
    monkeypatch.setattr(engine_stub._mod, "active_window_info", lambda: current[0])

    async def run_hijack():
        task = asyncio.create_task(engine_stub._ask('click "Send"'))
        while not engine_stub._confirm_futs:
            await asyncio.sleep(0.005)
        current[0] = win_b  # focus stolen while user was deciding
        engine_stub._resolve_confirms(True)
        return await asyncio.wait_for(task, timeout=2.0)

    approved = asyncio.run_coroutine_threadsafe(run_hijack(), engine_stub._loop).result(5)
    assert approved is False
    assert any("active window changed" in msg.lower() for msg in engine_stub._spoken)

    # Same PID with a harmless title update (e.g., unread badge) still succeeds
    current[0] = win_a

    async def run_same_app():
        task = asyncio.create_task(engine_stub._ask('click "Send"'))
        while not engine_stub._confirm_futs:
            await asyncio.sleep(0.005)
        current[0] = WindowInfo(pid=100, title="(2) Mail", app="Chrome", x=0, y=0, w=800, h=600)
        engine_stub._resolve_confirms(True)
        return await asyncio.wait_for(task, timeout=2.0)

    assert asyncio.run_coroutine_threadsafe(run_same_app(), engine_stub._loop).result(5) is True


# ------------------------------------------- 3. Listener on_speech_start
def test_listener_fires_on_speech_start_only_when_not_speaking():
    starts: list[bool] = []
    speaking = [False]
    ear = Listener(
        lambda: None,
        None,
        fallback=object(),
        speaking=lambda: speaking[0],
        on_interrupt=lambda t: None,
        on_speech_start=lambda: starts.append(True),
    )
    chunk_samples = RATE * 30 // 1000
    silence = b"\x00\x00" * chunk_samples
    tone = array.array("h", [int(14000 * math.sin(2 * math.pi * 440 * i / RATE)) for i in range(chunk_samples)]).tobytes()

    for _ in range(15):
        ear.feed(silence)
    for _ in range(6):
        ear.feed(tone)
    assert len(starts) == 1

    # While Tandem is talking (over=True), on_speech_start must not fire
    speaking[0] = True
    for _ in range(10):
        ear.feed(silence)
    for _ in range(6):
        ear.feed(tone)
    assert len(starts) == 1


# ------------------------------------------- 4. Capture exclusion & Marks env
def test_sck_filter_excludes_own_pid_and_current_process_fallback(monkeypatch):
    recorded: dict = {}

    class FakeApp:
        def __init__(self, pid: int, bid: str | None):
            self._pid, self._bid = pid, bid

        def processID(self):  # noqa: N802
            return self._pid

        def bundleIdentifier(self):  # noqa: N802
            return self._bid

    class FakeDisplay:
        def displayID(self):  # noqa: N802
            return 42

    class FakeFilter:
        @classmethod
        def alloc(cls):
            return cls()

        def initWithDisplay_excludingApplications_exceptingWindows_(self, d, apps, wins):  # noqa: N802
            recorded["apps"] = list(apps)
            return self

    fake_sck = types.SimpleNamespace(SCContentFilter=FakeFilter)
    monkeypatch.setitem(sys.modules, "ScreenCaptureKit", fake_sck)

    own_proc = FakeApp(os.getpid(), None)
    other = FakeApp(999999, "com.example.other")
    extra = FakeApp(888888, "com.tandem.extra")

    # Case A: own PID absent from applications() -> falls back to currentProcess()
    content_a = types.SimpleNamespace(
        displays=lambda: [FakeDisplay()],
        applications=lambda: [other, extra],
        currentProcess=lambda: own_proc,
    )
    be = object.__new__(SCKBackend)
    be.exclude = {"com.tandem.extra"}
    be._filter = None
    be._filter_display = None
    be._filter_at = 0.0
    be._content = lambda: content_a
    be._get_filter(DisplayGeometry(42, 0, 0, 1280, 800, 1.0))
    assert extra in recorded["apps"] and own_proc in recorded["apps"] and other not in recorded["apps"]

    # Case B: own PID present in applications() with bundleIdentifier=None -> matched by PID, not duplicated
    be._filter = None
    content_b = types.SimpleNamespace(
        displays=lambda: [FakeDisplay()],
        applications=lambda: [own_proc, other],
        currentProcess=lambda: own_proc,
    )
    be._content = lambda: content_b
    be._get_filter(DisplayGeometry(42, 0, 0, 1280, 800, 1.0))
    assert recorded["apps"] == [own_proc]


def test_marks_only_forces_xcb_on_linux(monkeypatch):
    from tandem.ui import marks as marks_mod

    seen_envs: list[dict] = []

    class FakeProc:
        stdin = types.SimpleNamespace(write=lambda b: None, flush=lambda: None, close=lambda: None)

        def poll(self):
            return None

    def fake_popen(cmd, **kw):
        seen_envs.append(dict(kw["env"]))
        return FakeProc()

    monkeypatch.setattr(marks_mod.subprocess, "Popen", fake_popen)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)

    monkeypatch.setattr(marks_mod.sys, "platform", "linux")
    marks_mod.Marks()._start()
    assert seen_envs[-1].get("QT_QPA_PLATFORM") == "xcb"

    for plat in ("win32", "darwin"):
        monkeypatch.setattr(marks_mod.sys, "platform", plat)
        marks_mod.Marks()._start()
        assert "QT_QPA_PLATFORM" not in seen_envs[-1]


# ------------------------------------------- 5. macOS AX timeout & Quartz scroll phases
def test_ax_darwin_sets_messaging_timeout():
    from tandem.act import ax_darwin

    timeouts: list[tuple[object, float]] = []

    class FakeAS:
        kAXValueCGPointType = 1
        kAXValueCGSizeType = 2

        @staticmethod
        def AXIsProcessTrusted():
            return True

        @staticmethod
        def AXUIElementCreateApplication(pid):
            return ("app", pid)

        @staticmethod
        def AXUIElementSetMessagingTimeout(elem, sec):
            timeouts.append((elem, sec))

        @staticmethod
        def AXUIElementSetAttributeValue(elem, attr, val):
            return 0

        @staticmethod
        def AXUIElementCopyAttributeValue(elem, attr, _):
            if elem == ("app", 77) and attr == "AXFocusedWindow":
                return 0, ("win", 77)
            if elem == ("win", 77) and attr == "AXRole":
                return 0, "AXWindow"
            if elem == ("btn", 1):
                if attr == "AXRole":
                    return 0, "AXButton"
                if attr == "AXTitle":
                    return 0, "Save"
                if attr == "AXPosition":
                    return 0, types.SimpleNamespace(x=10.0, y=20.0)
                if attr == "AXSize":
                    return 0, types.SimpleNamespace(width=80.0, height=30.0)
            return -1, None

        @staticmethod
        def AXValueGetValue(val, _kind, _):
            return True, val

    win = WindowInfo(77, "Doc", "App", 0, 0, 800, 600)
    ax_darwin.read_window(win, _as_mod=FakeAS)
    assert (("app", 77), ax_darwin.AX_MESSAGING_TIMEOUT_S) in timeouts

    t = Target("button", "Save", 10, 20, 80, 30, ref=("btn", 1))
    ax_darwin.still_there(t, win, _as_mod=FakeAS)
    assert (("btn", 1), ax_darwin.AX_MESSAGING_TIMEOUT_S) in timeouts


def test_quartz_scroll_emits_began_and_ended_phases_with_location():
    posted: list[dict] = []

    class FakeQ:
        kCGScrollEventUnitLine = 0
        kCGEventSourceUserData = 42
        kCGHIDEventTap = 0
        kCGScrollWheelEventScrollPhase = 99
        kCGScrollPhaseBegan = 1
        kCGScrollPhaseEnded = 4

        @staticmethod
        def CGEventCreateScrollWheelEvent(src, unit, count, dy, dx):
            return {"dy": dy, "dx": dx, "fields": {}, "loc": None, "flags": 0}

        @staticmethod
        def CGEventSetLocation(ev, loc):
            ev["loc"] = loc

        @staticmethod
        def CGEventSetIntegerValueField(ev, field, val):
            ev["fields"][field] = val

        @staticmethod
        def CGEventSetFlags(ev, flags):
            ev["flags"] = flags

        @staticmethod
        def CGEventPost(tap, ev):
            posted.append(ev)

    be = object.__new__(QuartzBackend)
    be.Q = FakeQ
    be.source = object()
    be.buttons_down = set()
    be.down_codes = {}
    be.post(OSEvent("scroll", x=320.0, y=240.0, dx=0, dy=-3))

    assert len(posted) == 2
    began, ended = posted
    assert began["dy"] == -3 and began["dx"] == 0
    assert began["loc"] == (320.0, 240.0)
    assert began["fields"][FakeQ.kCGScrollWheelEventScrollPhase] == FakeQ.kCGScrollPhaseBegan
    assert began["fields"][FakeQ.kCGEventSourceUserData] == OUR_TAG

    assert ended["dy"] == 0 and ended["dx"] == 0
    assert ended["loc"] == (320.0, 240.0)
    assert ended["fields"][FakeQ.kCGScrollWheelEventScrollPhase] == FakeQ.kCGScrollPhaseEnded
    assert ended["fields"][FakeQ.kCGEventSourceUserData] == OUR_TAG


# ------------------------------------------- 6. Cross-platform focus_last_window
def test_focus_last_window_darwin_restores_only_when_tandem_is_frontmost(monkeypatch):
    activated: list[int] = []
    raised: list[object] = []
    front_pid = [os.getpid()]

    class FakeRunningApp:
        def __init__(self, pid: int, name: str = ""):
            self._pid, self._name = pid, name

        def processIdentifier(self):  # noqa: N802
            return self._pid

        def localizedName(self):  # noqa: N802
            return self._name

        def activateWithOptions_(self, opts):  # noqa: N802
            activated.append(self._pid)
            return True

        @classmethod
        def runningApplicationWithProcessIdentifier_(cls, pid):  # noqa: N802
            return cls(pid, "Safari")

    fake_appkit = types.SimpleNamespace(
        NSWorkspace=types.SimpleNamespace(
            sharedWorkspace=lambda: types.SimpleNamespace(
                frontmostApplication=lambda: FakeRunningApp(front_pid[0], "Tandem" if front_pid[0] == os.getpid() else "Safari")
            )
        ),
        NSRunningApplication=FakeRunningApp,
    )
    fake_as = types.SimpleNamespace(
        AXUIElementCreateApplication=lambda pid: ("app", pid),
        AXUIElementSetMessagingTimeout=lambda elem, sec: None,
        AXUIElementCopyAttributeValue=lambda elem, attr, _: (
            (0, [("win", "Docs")]) if attr == "AXWindows" else (0, "Docs") if attr == "AXTitle" else (-1, None)
        ),
        AXUIElementPerformAction=lambda elem, act: raised.append((elem, act)) or 0,
        AXUIElementSetAttributeValue=lambda elem, attr, val: 0,
    )
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)
    monkeypatch.setitem(sys.modules, "ApplicationServices", fake_as)
    monkeypatch.setattr(disp_mod, "_last_darwin_window", (4321, "Docs", (0.0, 0.0, 800.0, 600.0)))

    # When Safari already has focus, do nothing
    front_pid[0] = 4321
    assert disp_mod._focus_last_window_darwin() is False
    assert activated == [] and raised == []

    # When Tandem has focus, restore Safari + raise Docs
    front_pid[0] = os.getpid()
    assert disp_mod._focus_last_window_darwin() is True
    assert activated == [4321] and raised == [(("win", "Docs"), "AXRaise")]


def test_exclude_from_capture_fails_soft_and_sets_darwin_sharing_none(monkeypatch):
    qt = pytest.importorskip("tandem.ui.qt")

    assert qt.exclude_from_capture(None) is False

    # Offscreen mode always returns False safely
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(qt.sys, "platform", "darwin")
    assert qt.exclude_from_capture(types.SimpleNamespace(winId=lambda: 12345)) is False

    # Non-offscreen darwin sets NSWindowSharingNone (0)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    shared: list[int] = []

    class FakeWin:
        def setSharingType_(self, mode: int):  # noqa: N802
            shared.append(mode)

    class FakeView:
        def window(self):
            return FakeWin()

    fake_objc = types.SimpleNamespace(objc_object=lambda c_void_p: FakeView())
    monkeypatch.setitem(sys.modules, "objc", fake_objc)
    assert qt.exclude_from_capture(types.SimpleNamespace(winId=lambda: 98765)) is True
    assert shared == [0]
