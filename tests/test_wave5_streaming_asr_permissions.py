"""Wave 5 tests: streaming single-flight partial ASR (<150 ms mid-utterance stop/confirm),
live partial captions, PipeWire AEC detection, and macOS Permissions inspector & deep links."""
from __future__ import annotations

import array
import asyncio
import math
import types

import pytest

from tandem.audio.listener import RATE, Listener
from tandem.audio.sources import find_linux_aec_source
from tandem.audio.stt import ParakeetLocalTranscription
from tandem.audio.vad import EnergyVAD
from tandem.permissions import (
    MACOS_SETTINGS_URLS,
    PermissionRow,
    inspect_macos_permissions,
    open_permission_settings,
)


def _tone_and_silence(rate: int = RATE):
    chunk_samples = rate * 30 // 1000
    silence = b"\x00\x00" * chunk_samples
    tone = array.array("h", [int(14000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(chunk_samples)]).tobytes()
    return tone, silence


# ------------------------------------------- 1. Single-flight partial ASR & early consumption
def test_listener_single_flight_partial_fires_mid_utterance_and_suppresses_duplicate_end():
    tone, silence = _tone_and_silence()
    partial_calls: list[tuple[str, bool]] = []
    final_calls: list[str] = []

    class FastLocalSTT:
        name = "local-fast"
        calls = 0

        async def transcribe_partial(self, pcm: bytes, rate: int) -> str:
            self.calls += 1
            return "stop"

        async def transcribe(self, pcm: bytes, rate: int) -> str:
            return "stop"

    stt = FastLocalSTT()

    async def run():
        async def on_text(t: str) -> None:
            final_calls.append(t)

        async def on_partial(text: str, over: bool) -> bool:
            partial_calls.append((text, over))
            return text == "stop"  # consume mid-utterance!

        ear = Listener(
            lambda: stt,
            on_text,
            fallback=stt,
            on_partial=on_partial,
            urgent=lambda: True,
            urgent_partial_interval_s=0.0,
            vad=EnergyVAD(rate=RATE, start_ms=60, hangover_ms=600),
            end_silence_ms=lambda: 600,
        )
        t_final = asyncio.create_task(ear.transcripts())
        t_part = asyncio.create_task(ear.partials())
        await asyncio.sleep(0.01)

        # Feed silence + 240 ms of speech (NO closing silence yet!)
        for _ in range(10):
            ear.feed(silence)
        for _ in range(8):
            ear.feed(tone)
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.03)

        # Mid-utterance "stop" fired BEFORE any closing silence!
        assert partial_calls == [("stop", False)]
        assert final_calls == []

        # Now feed full 900 ms of closing silence -> MUST NOT double-fire final on_text!
        for _ in range(30):
            ear.feed(silence)
        await asyncio.sleep(0.03)
        assert final_calls == []

        t_final.cancel()
        t_part.cancel()
        await asyncio.gather(t_final, t_part, return_exceptions=True)

    asyncio.run(run())


def test_listener_partial_slot_replaces_stale_audio_with_zero_backlog():
    tone, silence = _tone_and_silence()
    seen_lengths: list[int] = []
    release = asyncio.Event()
    entered = asyncio.Event()

    class SlowOnceSTT:
        name = "slow-once"

        async def transcribe_partial(self, pcm: bytes, rate: int) -> str:
            seen_lengths.append(len(pcm))
            if len(seen_lengths) == 1:
                entered.set()
                await release.wait()
            return f"len-{len(pcm)}"

        async def transcribe(self, pcm: bytes, rate: int) -> str:
            return "final"

    async def run():
        got: list[str] = []
        ear = Listener(
            lambda: SlowOnceSTT(),
            lambda t: asyncio.sleep(0),
            fallback=SlowOnceSTT(),
            on_partial=lambda text, over: got.append(text) or False,
            partial_interval_s=0.0,
            vad=EnergyVAD(rate=RATE, start_ms=60, hangover_ms=900),
        )
        t_part = asyncio.create_task(ear.partials())
        await asyncio.sleep(0.01)

        for _ in range(10):
            ear.feed(silence)
        # First burst enters decode and blocks on `release`
        for _ in range(7):
            ear.feed(tone)
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # 10 more chunks arrive while decode #1 is busy -> slot overwrites, no backlog!
        for _ in range(10):
            ear.feed(tone)
        release.set()
        await asyncio.sleep(0.05)

        t_part.cancel()
        await asyncio.gather(t_part, return_exceptions=True)
        # At most 2 decodes ran (first + latest), NOT 11!
        assert len(seen_lengths) == 2 and seen_lengths[1] > seen_lengths[0]
        assert len(got) == 2

    asyncio.run(run())


def test_parakeet_transcribe_partial_trims_long_audio_and_uses_short_timeout():
    p = ParakeetLocalTranscription()
    asked: list[tuple[int, float | None]] = []

    async def fake_ask(pcm: bytes, rate: int, *, timeout_s: float | None = None) -> str:
        asked.append((len(pcm), timeout_s))
        return "trimmed"

    p._ask = fake_ask  # type: ignore[method-assign]
    ten_seconds = b"\x00\x00" * (RATE * 10)
    out = asyncio.run(p.transcribe_partial(ten_seconds, RATE, max_seconds=4.0))
    assert out == "trimmed"
    assert asked == [(RATE * 4 * 2, 2.0)]


# ------------------------------------------- 2. Engine mid-utterance stop/confirm & live pill captions
@pytest.fixture
def engine_wave5(monkeypatch):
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
    monkeypatch.setattr(mod, "active_window_info", lambda: None)
    monkeypatch.setattr(mod, "focus_last_window", lambda: None)
    monkeypatch.setattr(mod.Marks, "show", lambda self, style, marks: None)
    eng = mod.TandemEngine({**default_ui_prefs(), "mode": "dry-run", "speak_replies": False})
    eng._write_app_log = lambda line: None
    yield eng
    eng.shutdown()


def test_engine_on_partial_emits_captions_stops_busy_and_guards_asleep_and_chatter(engine_wave5):
    from tandem.ui.qt import Qt

    partials: list[str] = []
    engine_wave5.partial_transcript.connect(partials.append, Qt.ConnectionType.DirectConnection)

    async def run():
        # 1. Idle listening -> emits live partial caption, returns False
        assert await engine_wave5._on_partial("open youtube", False) is False
        assert partials == ["open youtube"]

        # 2. Asleep -> completely silent, never emits caption or acts
        engine_wave5._handsfree.asleep = True
        assert await engine_wave5._on_partial("stop", False) is False
        assert partials == ["open youtube"]
        engine_wave5._handsfree.asleep = False

        # 3. Busy: ordinary room chatter mentioning "stop" does NOT trigger early stop
        fut = engine_wave5._loop.create_future()
        engine_wave5._active_task = fut
        assert await engine_wave5._on_partial("so I told him yes we can stop", False) is False
        assert engine_wave5._active_task is fut

        # 4. Busy: direct "stop" triggers immediately and returns True (consumed!)
        assert await engine_wave5._on_partial("stop", False) is True
        assert engine_wave5._active_task is None

        # 5. Confirm open: bare "yes" ignored, "confirm" approves early and returns True
        cfut = engine_wave5._loop.create_future()
        engine_wave5._confirm_futs["c1"] = cfut
        assert await engine_wave5._on_partial("yes", False) is False
        assert not cfut.done()
        assert await engine_wave5._on_partial("confirm", False) is True
        assert cfut.done() and cfut.result() is True

    asyncio.run_coroutine_threadsafe(run(), engine_wave5._loop).result(5)


# ------------------------------------------- 3. PipeWire AEC helper
def test_find_linux_aec_source_prefers_echo_cancel_node():
    sources = [
        ("alsa_input.usb-mic", "alsa_input.usb-mic"),
        ("echo-cancel-source", "echo-cancel-source"),
    ]
    assert find_linux_aec_source(sources) == "echo-cancel-source"
    assert find_linux_aec_source([("alsa_input.usb-mic", "USB Mic")]) is None


# ------------------------------------------- 4. macOS Permissions inspector & Settings UI
def test_macos_permissions_detects_partial_post_vs_ax_split_and_urls():
    class FakeQ:
        @staticmethod
        def CGPreflightScreenCaptureAccess():
            return True

        @staticmethod
        def CGPreflightListenEventAccess():
            return False

        @staticmethod
        def CGPreflightPostEventAccess():
            return True

    class FakeAV:
        AVMediaTypeAudio = "soun"

        class AVCaptureDevice:
            @staticmethod
            def authorizationStatusForMediaType_(t):
                return 3  # ok

    # PostEvent=True, AXIsProcessTrusted=False -> must flag PARTIAL with tccutil reset command!
    rows = inspect_macos_permissions(_quartz=FakeQ, _ax_trusted=False, _av=FakeAV)
    by_key = {r.key: r for r in rows}
    assert by_key["screen_recording"].status == "ok"
    assert by_key["input_monitoring"].status == "MISSING"
    assert by_key["accessibility"].status == "PARTIAL"
    assert "tccutil reset Accessibility" in by_key["accessibility"].reset_cmd
    assert by_key["accessibility"].settings_url == MACOS_SETTINGS_URLS["accessibility"]
    assert by_key["microphone"].status == "ok"

    # Both True -> clean ok
    rows_ok = inspect_macos_permissions(_quartz=FakeQ, _ax_trusted=True, _av=FakeAV)
    assert {r.key: r.status for r in rows_ok}["accessibility"] == "ok"

    # open_permission_settings rejects arbitrary schemes
    assert open_permission_settings("https://evil.example") is False
    assert open_permission_settings("file:///etc/passwd") is False

    # doctor_fixes emits tailored PARTIAL guidance with tccutil reset
    from tandem.cli import doctor_fixes
    from tandem.config import Config

    fixes = doctor_fixes(
        [("Screen Recording", "ok", ""), ("Accessibility", "PARTIAL", ""), ("Microphone", "ok", "")],
        set(),
        {"ollama"},
        Config(provider="ollama:tandem-4b", decider="local"),
        host_app="Terminal",
    )
    assert len(fixes) == 1 and "half-granted" in fixes[0] and "tccutil reset Accessibility" in fixes[0]


def test_settings_dialog_renders_permission_buttons_with_accessible_names(monkeypatch):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QPushButton
    from tandem.ui import app as appmod
    from tandem import permissions as perm_mod

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(
        perm_mod,
        "inspect_permissions",
        lambda: [
            PermissionRow(
                "accessibility",
                "Accessibility",
                "PARTIAL",
                "Toggle off and back on",
                MACOS_SETTINGS_URLS["accessibility"],
                "tccutil reset Accessibility",
            ),
            PermissionRow("microphone", "Microphone", "ok", "Voice commands", MACOS_SETTINGS_URLS["microphone"], ""),
        ],
    )
    dlg = appmod.SettingsDialog({"provider": "fake:demo", "voice_corrections": {}})
    app.processEvents()
    try:
        btns = [b.text() for b in dlg._perm_container.findChildren(QPushButton)]
        assert btns.count("Open Settings…") == 2
        assert btns.count("Copy reset cmd") == 1
        for b in dlg._perm_container.findChildren(QPushButton):
            assert b.accessibleName().strip()
            assert b.accessibleDescription().strip()
    finally:
        dlg.deleteLater()
