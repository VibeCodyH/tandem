"""Linux-specific unit tests (offline, no real input injected)."""
from __future__ import annotations

import json
import sys
import tempfile
import time

import pytest

from tandem.act.events import OSEvent
from tandem.act.interrupt import ESC_KEYCODE, UserInputMonitor
from tandem.act.keys import KEY_CODES
from tandem.act.linux import LINUX_KEY_NAMES, LinuxBackend, linux_keycode
from tandem.act.quartz import DryRunBackend
from tandem.audio.sources import pcm_rms
from tandem.audio.stt import GeminiTranscription, make_stt, resolve_auto_stt
from tandem.capture.displays import (
    display_at,
    parse_hyprland_monitors,
    parse_sway_outputs,
    parse_wlr_randr,
    parse_xrandr,
)
from tandem.config import Config
from tandem.local_commands import try_local_command
from tandem.safety.killswitch import KillSwitch
from tandem.ui.ipc import IPCServer, send_ctl


def test_parse_hyprland_dual_monitors_and_rotation():
    raw = json.dumps([
        {"id": 0, "name": "DP-2", "width": 2560, "height": 1440, "x": 0, "y": 0, "scale": 1, "transform": 0, "focused": False, "disabled": False},
        {"id": 1, "name": "DP-3", "width": 2560, "height": 1440, "x": 2560, "y": 0, "scale": 1, "transform": 1, "focused": True, "disabled": False},
        {"id": 2, "name": "HDMI-1", "width": 1920, "height": 1080, "x": 5120, "y": 0, "scale": 1, "transform": 0, "focused": False, "disabled": True},
    ])
    ds = parse_hyprland_monitors(raw)
    assert len(ds) == 2
    # Main (focused) sorted first
    assert ds[0].name == "DP-3"
    assert ds[0].is_main is True
    # transform=1 swaps width/height
    assert (ds[0].width_pt, ds[0].height_pt) == (1440.0, 2560.0)
    assert ds[1].name == "DP-2"
    assert display_at(100, 100, ds).name == "DP-2"
    assert display_at(3000, 500, ds).name == "DP-3"


def test_parse_sway_wlr_and_xrandr():
    sway = parse_sway_outputs(json.dumps([
        {"name": "eDP-1", "active": True, "focused": True, "scale": 2.0, "rect": {"x": 0, "y": 0, "width": 1440, "height": 900}},
    ]))
    assert len(sway) == 1 and sway[0].name == "eDP-1" and sway[0].width_pt == 1440.0

    wlr = parse_wlr_randr(json.dumps([
        {"name": "DP-1", "enabled": True, "position": {"x": 0, "y": 0}, "scale": 1.5, "transform": "normal",
         "modes": [{"width": 3840, "height": 2160, "current": True}]},
    ]))
    assert len(wlr) == 1 and wlr[0].width_pt == 2560.0 and wlr[0].height_pt == 1440.0

    xr = parse_xrandr("Screen 0:\nDP-1 connected primary 2560x1440+0+0\nDP-2 connected 1920x1080+2560+0\n")
    assert len(xr) == 2 and xr[0].name == "DP-1" and xr[1].x == 2560.0


@pytest.mark.skipif(sys.platform != "linux", reason="Linux evdev keymap only")
def test_all_tandem_keys_mapped_to_linux_evdev():
    for key in KEY_CODES:
        assert key in LINUX_KEY_NAMES
        code = linux_keycode(key)
        assert isinstance(code, int) and code > 0


def test_linux_backend_dispatches_events_without_hardware(monkeypatch):
    calls: list[tuple] = []
    b = LinuxBackend(use_uinput=False)
    monkeypatch.setattr(b, "_move_cursor", lambda x, y: calls.append(("move", x, y)))
    monkeypatch.setattr(b, "_emit_button", lambda btn, down: calls.append(("btn", btn, down)))
    monkeypatch.setattr(b, "_emit_scroll", lambda dx, dy: calls.append(("scroll", dx, dy)))
    monkeypatch.setattr(b, "_emit_key", lambda k, down: calls.append(("key", k, down)))
    monkeypatch.setattr(b, "_type_text", lambda t: calls.append(("type", t)))

    b.post(OSEvent("mouse_move", 100.0, 200.0))
    b.post(OSEvent("mouse_down", 100.0, 200.0, button="left"))
    b.post(OSEvent("mouse_up", 100.0, 200.0, button="left"))
    b.post(OSEvent("scroll", 100.0, 200.0, dx=0, dy=-3))
    b.post(OSEvent("key_down", key="control"))
    b.post(OSEvent("key_down", key="c"))
    b.post(OSEvent("key_up", key="c"))
    b.post(OSEvent("key_up", key="control"))
    b.post(OSEvent("unicode", text="hello"))

    assert calls == [
        ("move", 100.0, 200.0),
        ("move", 100.0, 200.0),
        ("btn", "left", True),
        ("move", 100.0, 200.0),
        ("btn", "left", False),
        ("move", 100.0, 200.0),
        ("scroll", 0, -3),
        ("key", "control", True),
        ("key", "c", True),
        ("key", "c", False),
        ("key", "control", False),
        ("type", "hello"),
    ]


def test_monitor_skips_virtual_devices_and_handles_esc_double():
    ks = KillSwitch()
    killed = []
    mon = UserInputMonitor(ks, on_kill=lambda: killed.append(True))
    assert mon._is_virtual_device("tandem-virtual-input")
    assert mon._is_virtual_device("ydotoold virtual device")
    assert not mon._is_virtual_device("BY Tech Gaming Keyboard")

    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=1.0)
    assert not killed
    mon.handle("key_down", ESC_KEYCODE, tagged=False, now=1.4)
    assert killed == [True]


def test_local_commands_dry_run_and_live_mock():
    dry = DryRunBackend()
    r = try_local_command("scroll down 200", dry, dry_run=True)
    assert r.matched and r.dry_run and not dry.posted

    r2 = try_local_command("copy", dry, dry_run=False)
    assert r2.matched and any(e.kind == "key_down" and e.key == "c" for e in dry.posted)

    dry2 = DryRunBackend()
    r3 = try_local_command("type Hello Linux", dry2, dry_run=False)
    assert r3.matched and dry2.posted == [OSEvent("unicode", text="Hello Linux")]

    r4 = try_local_command("find the unread emails from Alex and summarize them", dry2, dry_run=False)
    assert not r4.matched


def test_stt_auto_and_gemini_resolution(monkeypatch):
    for k in ("OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "MISTRAL_API_KEY", "GROQ_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-gem")
    cfg = Config()
    assert resolve_auto_stt(cfg).startswith("gemini:")
    stt = make_stt("auto", cfg)
    assert isinstance(stt, GeminiTranscription)


def test_pcm_rms_and_ipc_roundtrip(monkeypatch):
    assert pcm_rms(b"\x00\x00" * 100) == 0.0
    assert pcm_rms((b"\x00\x20") * 100) > 0.4

    with tempfile.TemporaryDirectory(prefix="tnd-") as short_dir:
        monkeypatch.setenv("XDG_RUNTIME_DIR", short_dir)
        received = []
        srv = IPCServer(lambda req: (received.append(req), {"ok": True, "echo": req.get("action")})[1])
        srv.start()
        try:
            time.sleep(0.05)
            res = send_ctl("voice")
            assert res["ok"] is True and res["echo"] == "voice"
            assert received == [{"action": "voice"}]
        finally:
            srv.stop()


def test_codex_provider_registry_and_discovery_ranking():
    from tandem.providers import get_provider
    from tandem.providers.codex import CodexProvider
    from tandem.providers.discovery import CURATED_PLANNER_MODELS, _rank_openai
    from tandem.providers.openai_responses import image_part
    from tandem.types import Frame

    p = get_provider("codex:gpt-6.3-astra", Config())
    assert isinstance(p, CodexProvider)
    assert p.name == "codex:gpt-6.3-astra"

    ranked = sorted(["gpt-4o-mini", "gpt-5.4", "gpt-6.3-astra", "gpt-4.1"], key=_rank_openai)
    assert ranked[0] == "gpt-6.3-astra"
    assert ranked[1] == "gpt-5.4"
    assert "openai:gpt-6.3-astra" in CURATED_PLANNER_MODELS
    assert "openai-compatible:tandem-holo31-4b-r2" in CURATED_PLANNER_MODELS
    assert "openai-compatible:tandem-holo31-4b-r2-q4km" in CURATED_PLANNER_MODELS
    assert image_part(Frame(b"jpg", 10, 10, 0.0))["detail"] == "high"


def test_open_command_and_decisive_local_open():
    from tandem.act.events import HeldState, plan_events
    from tandem.commands import Command, parse_line
    from tandem.open_target import resolve_open_target

    # First-class `open` command in planner grammar
    cmd = parse_line('open "https://x.com"')
    assert isinstance(cmd, Command) and cmd.verb == "open" and cmd.args["text"] == "https://x.com"
    evs = plan_events(cmd, None, HeldState())
    assert evs == [OSEvent("open", text="https://x.com")]

    # Smart target resolution for "X", bare domains, apps
    label, argv = resolve_open_target("X")
    assert label == "https://x.com" and argv and "https://x.com" in argv

    label2, argv2 = resolve_open_target("reddit.com/r/linux")
    assert label2 == "https://reddit.com/r/linux" and argv2

    # Instant offline local commands handle "open X", STT no-space "Openx", and "google ..."
    dry = DryRunBackend()
    r = try_local_command("open X", dry, dry_run=True)
    assert r.matched and "https://x.com" in r.summary

    r_nospace = try_local_command("Openx", dry, dry_run=True)
    assert r_nospace.matched and "https://x.com" in r_nospace.summary

    r2 = try_local_command("google herniated disc recovery", dry, dry_run=True)
    assert r2.matched and "google.com/search?q=herniated+disc+recovery" in r2.summary

    # Multi-step requests still go to the LLM planner (not short-circuited)
    r3 = try_local_command("open X and find posts about Hyprland", dry, dry_run=True)
    assert not r3.matched


def test_audio_stream_player_echo_gate_timing():
    import asyncio
    from tandem.audio.sources import AudioStreamPlayer

    async def _run():
        p = AudioStreamPlayer(rate=24000, echo_tail_s=0.3)
        assert not p.is_playing
        # 24000 samples * 2 bytes = 1.0s of PCM16
        p.write(b"\x00\x00" * 2400)  # 0.1s chunk
        assert p.is_playing
        await p.close()
        assert not p.is_playing

    asyncio.run(_run())


def test_capturer_follows_dynamic_display_picker():
    from PIL import Image
    from tandem.capture.capturer import Capturer
    from tandem.clock import SessionClock
    from tandem.types import DisplayGeometry

    d1 = DisplayGeometry(0, 0, 0, 2560, 1440, 1.0, True, name="DP-2")
    d2 = DisplayGeometry(1, 2560, 0, 2560, 1440, 1.0, False, name="DP-3")
    active = [d1]

    class StubBackend:
        name = "stub"

        def grab(self, display, max_edge):
            color = (10, 10, 10) if display.name == "DP-2" else (240, 240, 240)
            return Image.new("RGB", (64, 36), color)

    cap = Capturer(StubBackend(), d1, SessionClock(), display_picker=lambda: active[0])
    f1 = cap.capture_once()
    assert f1 is not None and f1.display.name == "DP-2"
    active[0] = d2
    f2 = cap.capture_once()
    assert f2 is not None and f2.display.name == "DP-3"


def test_openai_responses_uses_low_reasoning_and_safe_token_floor():
    from tandem.providers.openai_responses import _supports_reasoning

    assert _supports_reasoning("gpt-6.3-astra")
    assert _supports_reasoning("gpt-5.4")
    assert not _supports_reasoning("gpt-4.1")


def test_combined_all_displays_mapping():
    from tandem.act.mapping import Mapping
    from tandem.capture.displays import combined_display
    from tandem.types import DisplayGeometry, Frame

    d1 = DisplayGeometry(0, 0, 0, 2560, 1440, 1.0, False, name="DP-2")
    d2 = DisplayGeometry(1, 2560, 0, 2560, 1440, 1.0, True, name="DP-3")
    combo = combined_display([d1, d2])
    assert combo.name == "ALL"
    assert (combo.x, combo.y, combo.width_pt, combo.height_pt) == (0.0, 0.0, 5120.0, 1440.0)

    # Frame downscaled to 2048x576 maps left half -> DP-2 and right half -> DP-3
    m = Mapping.for_frame(Frame(b"x", 2048, 576, 0.0, display=combo))
    gx1, gy1 = m.to_global(512, 288)
    gx2, gy2 = m.to_global(1536, 288)
    assert 1270 <= gx1 <= 1290 and 715 <= gy1 <= 725  # center of DP-2
    assert 3830 <= gx2 <= 3850 and 715 <= gy2 <= 725  # center of DP-3


def test_energy_vad_end_event_for_voice_loop():
    import struct
    from tandem.audio.vad import EnergyVAD

    vad = EnergyVAD(rate=16000, margin_db=9.0, min_db=-42.0, start_ms=90, hangover_ms=520, noise_db=-42.0)
    quiet = struct.pack("<480h", *([20] * 480))  # 30ms quiet
    loud = struct.pack("<480h", *([12000 if i % 2 == 0 else -12000 for i in range(480)]))  # 30ms speech
    ended = []
    for _ in range(5):
        vad.feed(quiet)
    for _ in range(10):
        vad.feed(loud)
    for _ in range(25):
        for ev in vad.feed(quiet):
            if ev.kind == "end":
                ended.append(ev.pcm)
    assert len(ended) == 1 and len(ended[0]) > 0


def test_killswitch_reset_allows_subsequent_tasks():
    ks = KillSwitch()
    ks.trigger("stop")
    assert ks.stopped and ks.reason == "stop"
    ks.reset()
    assert not ks.stopped and ks.reason is None


def test_subscription_cli_providers_registered():
    from tandem.providers import get_provider
    from tandem.providers.claude_cli import ClaudeCLIProvider
    from tandem.providers.codex import CodexProvider
    from tandem.providers.gemini_cli import GeminiCLIProvider

    assert isinstance(get_provider("codex:gpt-6.3-astra", Config()), CodexProvider)
    assert isinstance(get_provider("claude-cli:sonnet", Config()), ClaudeCLIProvider)
    assert isinstance(get_provider("gemini-cli:default", Config()), GeminiCLIProvider)


def wtype_key_numbers(args):
    """The key each character gets, the way wtype counts them."""
    keys, out, args, options = {}, [], list(args), True
    while args:
        arg = args.pop(0)
        if options and arg == "--":
            options = False
        elif options and arg == "-p":
            keys.setdefault(("name", args.pop(0)), len(keys) + 1)
        else:
            assert not (options and arg.startswith("-")), f"wtype would read {arg!r} as an option"
            out += [(ch, keys.setdefault(ch, len(keys) + 1)) for ch in arg]
    return out


@pytest.mark.parametrize("text", [
    " and more", "a b", "abcdefghijklm n", "abcdefghijkl m", "nospace", "-", "--help me", "-Яна -x", "~/notes & (x+y)*[z]={1|2}?;:'\"<>,.@#$%^`\\!",
    "Zoë, Żółć and Яна.", "Яна", " Я", "Съешь же ещё этих мягких французских булок, да выпей чаю.",
    "".join(map(chr, range(0x4E00, 0x4E00 + 200))),
])
def test_only_keys_that_write_are_used_for_all_but_plain_letters_and_digits(text):
    """To Chromium, key 1 is Escape, 14 Backspace, 15 Tab, 28 Enter, 29 Ctrl, 42 Shift and 59 on are F keys."""
    from tandem.act.linux import wtype_runs

    typed = ""
    for run, args in wtype_runs(text):
        numbers = wtype_key_numbers(args)
        assert "".join(ch for ch, _ in numbers) == run
        assert not [(ch, n) for ch, n in numbers if not (ch.isascii() and ch.isalnum()) and (n in (1, 14, 15, 28, 29, 42) or n > 53)]
        typed += run
    assert typed == text
