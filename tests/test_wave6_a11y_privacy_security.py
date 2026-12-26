"""Wave 6 tests: pointer-free AX actions & Background mode, macOS shortcut fix,
assistive/controller PointerTravel profiles, fail-closed pre-JPEG blackout &
excluded-rect click blocking, QuietWatch speaker-spoof defense, verb-named
confirmations, and the security/ops hygiene bundle."""
from __future__ import annotations

import asyncio
from io import BytesIO
import math
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from tandem.act import DryRunBackend, ax
from tandem.act.atspi import Reading, Target
from tandem.act.ax import AXElement
from tandem.act import ax_darwin, uia_win32
from tandem.act.executor import Executor
from tandem.act.interrupt import POINTER_PROFILES, PointerTravel, UserInputMonitor
from tandem.audio.sources import QuietWatch, _linux_sink_inputs_playing
from tandem.brain.controls import Controls
from tandem.brain.loop import Brain, BrainConfig
from tandem.capture.capturer import Capturer
from tandem.capture.displays import (
    WindowInfo,
    parse_hyprland_visible_windows,
    parse_sway_visible_windows,
)
from tandem.capture.redact import (
    RedactionPlan,
    apply_redactions,
    collect_redactions,
    point_in_rects,
)
from tandem.capture.ring import FrameRing
from tandem.clock import SessionClock
from tandem.commands import Command, parse_line
from tandem.config import Config
from tandem.handsfree import HandsFree, required_confirm_verb
from tandem.local_commands import shortcut_phrases, spoken_combo, try_local_command
from tandem.open_target import validate_open_url
from tandem.providers._http import is_local_endpoint, timeout_for
from tandem.providers.fake import FakeProvider
from tandem.safety.gate import SafetyGate
from tandem.safety.killswitch import KillSwitch
from tandem.safety.shield import reveal_hidden_chars
from tandem.server.session import OBSERVATION_TTL_S, Session
from tandem.telemetry import Telemetry, read_run
from tandem.types import DisplayGeometry, Frame


# ------------------------------------------- 1. OS-aware macOS shortcut bugfix
def test_macos_shortcuts_use_cmd_and_linux_windows_use_ctrl():
    mac = shortcut_phrases("darwin")
    assert mac["copy"] == "cmd+c"
    assert mac["paste"] == "cmd+v"
    assert mac["undo"] == "cmd+z"
    assert mac["redo"] == "cmd+shift+z"
    assert mac["new tab"] == "cmd+t"
    assert mac["close tab"] == "cmd+w"
    assert mac["switch window"] == "cmd+tab"
    assert mac["close window"] == "cmd+w"
    assert mac["go back"] == "cmd+["
    assert mac["go forward"] == "cmd+]"
    assert mac["top of page"] == "cmd+up"
    assert mac["bottom of page"] == "cmd+down"

    for plat in ("linux", "win32"):
        other = shortcut_phrases(plat)
        assert other["copy"] == "ctrl+c"
        assert other["switch window"] == "alt+tab"
        assert other["close window"] == "alt+f4"
        assert other["go back"] == "alt+left"
        assert other["top of page"] == "ctrl+home"

    assert spoken_combo("primary a", platform="darwin") == (["cmd", "a"], 1)
    assert spoken_combo("primary a", platform="linux") == (["control", "a"], 1)

    res_mac = try_local_command("copy", DryRunBackend(), dry_run=True, platform="darwin")
    assert res_mac.matched and "cmd+c" in res_mac.summary
    res_lin = try_local_command("copy", DryRunBackend(), dry_run=True, platform="linux")
    assert res_lin.matched and "ctrl+c" in res_lin.summary


# ------------------------------------- 2. Direct pointer-free AX actions + Background mode
def test_linux_ax_press_focus_set_value_scroll_to_and_password_guard():
    calls: list[tuple] = []

    class FakeAtspiRef:
        def __init__(self, role_name="button"):
            self._role = role_name

        def get_role_name(self):
            return self._role

        def get_n_actions(self):
            return 2

        def get_action_name(self, idx):
            return ["showmenu", "click"][idx]

        def do_action(self, idx):
            calls.append(("do_action", idx))
            return True

        def get_component_iface(self):
            return self

        def grab_focus(self):
            calls.append(("grab_focus",))
            return True

        def scroll_to(self, kind):
            calls.append(("scroll_to", kind))
            return True

        def get_editable_text_iface(self):
            return self

        def set_text_contents(self, text):
            calls.append(("set_text_contents", text))
            return True

    btn = Target("button", "Save", 10, 10, 80, 30, ref=FakeAtspiRef("button"))
    assert ax.press(btn, _platform="linux") is True
    assert ("do_action", 1) in calls  # prefers "click" over "showmenu"
    assert ax.focus(btn, _platform="linux") is True
    assert ("grab_focus",) in calls
    assert ax.scroll_to(btn, _platform="linux") is True
    assert any(c[0] == "scroll_to" for c in calls)

    field = Target("entry", "Search", 10, 50, 200, 30, ref=FakeAtspiRef("entry"))
    assert ax.set_value(field, "hello", _platform="linux") is True
    assert ("set_text_contents", "hello") in calls

    pw = Target("password text", "Password", 10, 90, 200, 30, ref=FakeAtspiRef("password text"))
    assert ax.set_value(pw, "supersecret", _platform="linux") is False

    ro = Target("entry", "Date", 10, 130, 200, 30, ref=FakeAtspiRef("entry"), read_only=True)
    assert ax.set_value(ro, "2026-12-26", _platform="linux") is False


def test_darwin_ax_actions_and_password_guard():
    calls: list[tuple] = []

    class FakeAS:
        def AXUIElementSetMessagingTimeout(self, elem, t):
            pass

        def AXUIElementPerformAction(self, elem, name):
            calls.append(("action", elem["id"], name))
            return 0

        def AXUIElementSetAttributeValue(self, elem, attr, val):
            calls.append(("set", elem["id"], attr, val))
            return 0

        def AXUIElementCopyAttributeValue(self, elem, attr, _):
            return 0, elem.get(attr)

        def AXUIElementIsAttributeSettable(self, elem, attr, _):
            return 0, elem.get("settable", True)

    fake_as = FakeAS()
    btn = Target("button", "OK", 0, 0, 50, 20, ref={"id": "btn", "AXRole": "AXButton"})
    assert ax_darwin.press(btn, _as_mod=fake_as) is True
    assert ax_darwin.focus(btn, _as_mod=fake_as) is True
    assert ax_darwin.scroll_to(btn, _as_mod=fake_as) is True
    assert ("action", "btn", "AXPress") in calls
    assert ("set", "btn", "AXFocused", True) in calls
    assert ("action", "btn", "AXScrollToVisible") in calls

    entry = Target("entry", "Name", 0, 0, 100, 20, ref={"id": "fld", "AXRole": "AXTextField", "settable": True})
    assert ax_darwin.set_value(entry, "Cody", _as_mod=fake_as) is True
    assert ("set", "fld", "AXValue", "Cody") in calls

    pw = Target("entry", "Secret", 0, 0, 100, 20, ref={"id": "pw", "AXRole": "AXSecureTextField", "settable": True})
    assert ax_darwin.set_value(pw, "hunter2", _as_mod=fake_as) is False


def test_win32_uia_actions_and_password_guard():
    calls: list[tuple] = []

    class FakePat:
        def __init__(self, ro=False):
            self.CurrentIsReadOnly = ro

        def Invoke(self):
            calls.append(("Invoke",))

        def Select(self):
            calls.append(("Select",))

        def SetValue(self, v):
            calls.append(("SetValue", v))

        def ScrollIntoView(self):
            calls.append(("ScrollIntoView",))

    class FakeUiaElem:
        def __init__(self, patterns, *, is_pw=False):
            self._patterns = patterns
            self.CurrentIsPassword = is_pw

        def GetCurrentPattern(self, pid):
            return self._patterns.get(pid)

        def SetFocus(self):
            calls.append(("SetFocus",))

    tab = Target("page tab", "Tab 2", 0, 0, 80, 24, ref=FakeUiaElem({uia_win32.UIA_SELECTION_ITEM_PATTERN: FakePat()}))
    assert uia_win32.press(tab) is True
    assert ("Select",) in calls

    fld = Target(
        "entry",
        "Note",
        0,
        0,
        100,
        24,
        ref=FakeUiaElem(
            {uia_win32.UIA_VALUE_PATTERN: FakePat(), uia_win32.UIA_SCROLL_ITEM_PATTERN: FakePat()}
        ),
    )
    assert uia_win32.focus(fld) is True
    assert uia_win32.set_value(fld, "hi") is True
    assert uia_win32.scroll_to(fld) is True
    assert ("SetFocus",) in calls and ("SetValue", "hi") in calls and ("ScrollIntoView",) in calls

    pw = Target("entry", "Pass", 0, 0, 100, 24, ref=FakeUiaElem({uia_win32.UIA_VALUE_PATTERN: FakePat()}, is_pw=True))
    assert uia_win32.set_value(pw, "secret") is False


def test_background_executor_uses_ax_without_moving_pointer(monkeypatch):
    posted = []

    class SpyBackend:
        def post(self, ev):
            posted.append(ev)

    pressed: list[object] = []
    monkeypatch.setattr(ax, "press", lambda el: (pressed.append(el), True)[1])
    monkeypatch.setattr(ax, "element_chain", lambda gx, gy, depth=2: [])

    disp = DisplayGeometry(1, 0, 0, 1000, 800, 1.0)
    frame = Frame(b"", 1000, 800, 0.0, display=disp)
    t = Target("button", "Save", 100, 100, 80, 30, ref=object())
    cmd = Command("click", {"x": 140, "y": 115, "button": "left", "count": 1}, "click 140 115 left", target=t)

    ex = Executor(SpyBackend(), SessionClock(), KillSwitch(), live=True, background=True)
    res = asyncio.run(ex.execute(cmd, frame))
    assert res.error is None and res.ax_used is True and res.injected is True
    assert pressed == [t]
    assert posted == []  # pointer never moved!

    # Without an AX target or element under point, Background mode refuses to hijack the mouse
    cmd_no_ax = Command("click", {"x": 500, "y": 500, "button": "left", "count": 1}, "click 500 500 left")
    res2 = asyncio.run(ex.execute(cmd_no_ax, frame))
    assert res2.error is not None and "pointer" in res2.error.lower()
    assert posted == []


def test_controls_place_attaches_refound_target():
    disp = DisplayGeometry(1, 0, 0, 1000, 800, 1.0)
    frame = Frame(b"", 1000, 800, 0.0, display=disp)
    win = WindowInfo(123, "Editor", "App", 0, 0, 1000, 800)
    orig = Target("button", "Save", 100, 100, 60, 20, ref="ref1")
    moved = Target("button", "Save", 200, 120, 60, 20, ref="ref2")
    c = Controls(read=lambda *a, **k: Reading([orig], win), refind=lambda t, w: moved, window=lambda: win)
    spots = c.look(frame)
    assert 1 in spots
    cmd = Command("click", {"x": 130, "y": 110, "button": "left", "count": 1}, "click 130 110 left", on=(1,), control="Save")
    placed = c.place(cmd, frame)
    assert placed is not None and placed.target is moved
    assert placed.args["x"] == 230 and placed.args["y"] == 130


# ----------------------------------------- 3. PointerTravel assistive & drift profiles
def test_pointer_travel_profiles_assistive_controller_and_keys_only():
    # Assistive: 100px tremor/bump ignored, 150px intentional takeover triggers
    assistive = PointerTravel.from_profile("assistive")
    assert assistive.moved(100, 0, 1.0) is False
    assert assistive.moved(50, 0, 1.1) is True

    # Controller: steady 20 px/s joystick drift for 3 seconds never false-triggers
    ctrl = PointerTravel.from_profile("controller")
    t = 1.0
    for _ in range(30):
        t += 0.1
        assert ctrl.moved(2, 0, t) is False
    # Deliberate 200 px/s movement (20 px per 0.1 s) triggers cleanly
    triggered = False
    for _ in range(5):
        t += 0.1
        if ctrl.moved(20, 0, t):
            triggered = True
            break
    assert triggered is True

    # Keys & clicks only: huge pointer moves ignored, clicks/keys still trigger monitor
    events: list[str] = []
    mon = UserInputMonitor(KillSwitch(), on_user_input=events.append, pointer_profile="keys_only")
    mon.handle_pointer_pos(0, 0, tagged=False, now=1.0)
    mon.handle_pointer_pos(800, 600, tagged=False, now=1.1)
    assert events == []
    mon.handle("mouse_down", None, tagged=False, now=1.2)
    assert events == ["mouse_down"]
    mon.set_profile("normal")
    assert mon.pointer_profile == "normal" and mon.travel.distance == POINTER_PROFILES["normal"]["distance"]


# ------------------------------------ 4. Fail-closed pre-JPEG blackout & click guard
def test_pre_jpeg_redaction_blacks_out_password_and_side_by_side_vault():
    disp = DisplayGeometry(1, 0, 0, 400, 300, 1.0)
    normal_win = WindowInfo(10, "Login — Example", "Browser", 0, 0, 200, 300)
    vault_win = WindowInfo(20, "1Password — Personal Vault", "1Password", 220, 0, 180, 300)
    pw_target = Target("password text", "Password", 20, 100, 120, 24)

    plan = collect_redactions(
        disp,
        incognito_shield=True,
        windows_fn=lambda: [normal_win, vault_win],
        active_window_fn=lambda: normal_win,
        read_controls_fn=lambda w, budget_s=0.25: Reading([pw_target], w),
    )
    assert plan.fail_closed_reason is None
    assert len(plan.excluded_rects) == 1
    assert len(plan.password_rects) == 1

    # Feed bright red screen through Capturer with redactor BEFORE ChangeGate & JPEG encode
    class RedGrab:
        name = "fake"

        def grab(self, d, max_edge):
            return Image.new("RGB", (400, 300), (240, 40, 40))

    cap = Capturer(RedGrab(), disp, SessionClock(), FrameRing(), redactor=lambda d: plan)
    frame = cap.capture_once()
    assert frame is not None
    assert frame.meta["redacted_rects"] == 2
    assert len(frame.meta["excluded_rects"]) == 1

    decoded = Image.open(BytesIO(frame.jpeg)).convert("RGB")
    # Safe region (10, 10) remains bright red
    assert decoded.getpixel((10, 10))[0] > 200
    # Password field center (80, 112) is pure black
    assert sum(decoded.getpixel((80, 112))) < 15
    # Side-by-side 1Password window center (300, 150) is pure black
    assert sum(decoded.getpixel((300, 150))) < 15
    assert point_in_rects(300, 150, frame.meta["excluded_rects"]) is True
    assert point_in_rects(10, 10, frame.meta["excluded_rects"]) is False


def test_pre_jpeg_redaction_fails_closed_on_invalid_password_bounds_or_toctou():
    disp = DisplayGeometry(1, 0, 0, 400, 300, 1.0)
    win_a = WindowInfo(10, "Login", "Browser", 0, 0, 400, 300)
    win_b = WindowInfo(20, "Notes", "Editor", 0, 0, 400, 300)

    # 1. Invalid password bounds (w = 0)
    bad_pw = Target("password text", "Pass", 20, 100, 0, 24)
    p1 = collect_redactions(
        disp,
        windows_fn=lambda: [win_a],
        active_window_fn=lambda: win_a,
        read_controls_fn=lambda w, budget_s=0.25: Reading([bad_pw], w),
    )
    assert p1.fail_closed_reason is not None
    redacted = apply_redactions(Image.new("RGB", (400, 300), (255, 255, 255)), disp, p1)
    assert redacted.getpixel((10, 10)) == (0, 0, 0)
    assert redacted.getpixel((390, 290)) == (0, 0, 0)

    # 2. Foreground TOCTOU race while collecting password bounds
    seq = iter([win_a, win_b])
    good_pw = Target("password text", "Pass", 20, 100, 120, 24)
    p2 = collect_redactions(
        disp,
        windows_fn=lambda: [win_a],
        active_window_fn=lambda: next(seq),
        read_controls_fn=lambda w, budget_s=0.25: Reading([good_pw], w),
    )
    assert p2.fail_closed_reason is not None and "changed" in p2.fail_closed_reason


def test_brain_denies_click_inside_excluded_window_rect():
    disp = DisplayGeometry(1, 0, 0, 400, 300, 1.0)
    buf = BytesIO()
    Image.new("RGB", (400, 300), (20, 20, 20)).save(buf, "JPEG")
    ring = FrameRing()
    ring.push(
        Frame(
            jpeg=buf.getvalue(),
            width=400,
            height=300,
            t=0.0,
            display=disp,
            meta={"excluded_rects": [(220.0, 0.0, 180.0, 300.0)]},
        )
    )
    executed = []

    class SpyExec(Executor):
        async def execute(self, cmd, frame):
            executed.append(cmd)
            return await super().execute(cmd, frame)

    ex = SpyExec(DryRunBackend(), SessionClock(), KillSwitch(), live=False)
    provider = FakeProvider(script=["click 300 150\nclick 50 50\ndone \"tried\""])
    brain = Brain(
        provider=provider,
        decider=None,
        ring=ring,
        executor=ex,
        gate=SafetyGate(mode="off"),
        clock=SessionClock(),
        config=BrainConfig(max_turns=1, dry_run=True, verify_done=False),
        printer=lambda _m: None,
    )
    asyncio.run(brain.run("click vault"))
    assert executed == []  # first click denied, second skipped via _lost_place
    assert any("denied" in c and "excluded" in c for c in brain.confirmed)


def test_visible_windows_parsers_hyprland_and_sway():
    hypr_clients = (
        '[{"pid":1,"title":"1Password","class":"1password","at":[0,0],"size":[400,300],"mapped":true,"hidden":false,"workspace":{"id":1}},'
        ' {"pid":2,"title":"Hidden","class":"app","at":[0,0],"size":[400,300],"mapped":true,"hidden":true,"workspace":{"id":1}},'
        ' {"pid":3,"title":"OtherWS","class":"app","at":[0,0],"size":[400,300],"mapped":true,"hidden":false,"workspace":{"id":2}},'
        ' {"pid":4,"title":"Tandem","class":"tandem","at":[0,0],"size":[300,100],"mapped":true,"hidden":false,"workspace":{"id":1}}]'
    )
    hypr_mons = '[{"id":0,"activeWorkspace":{"id":1}}]'
    hw = parse_hyprland_visible_windows(hypr_clients, hypr_mons)
    assert len(hw) == 1 and hw[0].title == "1Password"

    sway_tree = (
        '{"nodes":[{"visible":true,"pid":11,"name":"Bitwarden","app_id":"bitwarden",'
        '"rect":{"x":10,"y":20,"width":500,"height":400},"window_rect":{"x":0,"y":0,"width":500,"height":400},"nodes":[]},'
        '{"visible":false,"pid":12,"name":"Minimized","app_id":"app","rect":{"x":0,"y":0,"width":100,"height":100},"nodes":[]}]}'
    )
    sw = parse_sway_visible_windows(sway_tree)
    assert len(sw) == 1 and sw[0].title == "Bitwarden"


# ----------------------------------------- 5. QuietWatch & Verb-Named Confirmation
def test_quiet_watch_and_pactl_sink_input_parser():
    playing_out = """Sink Input #42
\tState: RUNNING
\tCorked: no
"""
    paused_out = """Sink Input #42
\tState: CORKED
\tCorked: yes
\tMute: no
"""
    muted_out = """Sink Input #43
\tCorked: no
\tMute: yes
"""
    virtual_filter = """Sink Input #47
\tCorked: no
\tMute: no
\tProperties:
\t\tnode.virtual = "true"
\t\tnode.group = "filter-chain-123"
"""
    assert _linux_sink_inputs_playing(playing_out) is True
    assert _linux_sink_inputs_playing(paused_out) is False
    assert _linux_sink_inputs_playing(muted_out) is False
    assert _linux_sink_inputs_playing(virtual_filter) is False
    assert _linux_sink_inputs_playing("") is False

    now = [10.0]
    qw = QuietWatch(probe=lambda: False, hold_s=1.5, clock=lambda: now[0])
    assert qw.is_quiet() is True
    qw.record(True)
    assert qw.is_quiet() is False
    now[0] = 11.0
    assert qw.is_quiet() is False
    now[0] = 11.6
    assert qw.is_quiet() is True


def test_verb_named_confirmations_accept_matching_reject_mismatch_and_optional_strict():
    assert required_confirm_verb('click "Send email"') == "send"
    assert required_confirm_verb('click "Pay $49.99"') == "pay"
    assert required_confirm_verb('click "Delete account"') == "delete"
    assert required_confirm_verb('click "Open settings"') is None

    hf = HandsFree()
    # Matching verb phrases always work
    assert hf.route("yes, send", confirming=True, confirm_verb="send").kind == "yes"
    assert hf.route("Tandem, yes pay", confirming=True, confirm_verb="pay").kind == "yes"
    assert hf.route("confirm delete", confirming=True, confirm_verb="delete").kind == "yes"
    # Mismatched high-risk verb is rejected!
    assert hf.route("yes, send", confirming=True, confirm_verb="delete").kind == "ignore"
    # Default mode keeps bare "confirm" working for dysarthria/accessibility
    assert hf.route("confirm", confirming=True, confirm_verb="delete", require_verb=False).kind == "yes"
    # Strict mode requires the matching verb
    strict_res = hf.route("confirm", confirming=True, confirm_verb="delete", require_verb=True)
    assert strict_res.kind == "ignore" and "yes, delete" in strict_res.text
    assert hf.route("yes, delete", confirming=True, confirm_verb="delete", require_verb=True).kind == "yes"


# ----------------------------------------- 6. Security & Ops Hygiene Bundle
def test_telemetry_redacts_secrets_and_home_paths(tmp_path):
    home = str(Path.home())
    tele = Telemetry(tmp_path, SessionClock())
    tele.event(
        "turn",
        context=f"api_key=sk-1234567890abcdef123456 file={home}/Documents/taxes.pdf",
        nested={"token": "ghp_1234567890abcdef123456", "paths": [f"{home}/.ssh/id_rsa"]},
        count=3,
    )
    tele.close()
    recs = read_run(tele.path)
    assert len(recs) == 1
    rec = recs[0]
    assert "sk-1234567890abcdef123456" not in rec["context"]
    assert "[REDACTED]" in rec["context"]
    assert home not in rec["context"]
    assert "~/Documents/taxes.pdf" in rec["context"]
    assert rec["nested"]["token"] == "[REDACTED]"
    assert rec["nested"]["paths"] == ["~/.ssh/id_rsa"]
    assert rec["count"] == 3


def test_reveal_hidden_chars_surfaces_newlines_tabs_and_bidi_overrides():
    tricky = "hello\nrm -rf /\t\u202esafe\u200b"
    shown = reveal_hidden_chars(tricky)
    assert "↵" in shown
    assert "⇥" in shown
    assert "[U+202E]" in shown
    assert "[U+200B]" in shown
    assert "\n" not in shown and "\u202e" not in shown


def test_url_hygiene_and_app_aware_enter_risk():
    # URL hygiene blocks SSRF / non-HTTPS / credentials / raw IPs / internal domains
    for bad in (
        "http://example.com",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,<h1>hi</h1>",
        "https://user:pass@example.com",
        "https://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1:8080/admin",
        "https://[::1]/secret",
        "https://localhost/admin",
        "https://router.local/",
        "https://db.internal/status",
    ):
        assert validate_open_url(bad) is not None, bad

    # Public HTTPS URLs and normal app aliases pass
    for good in ("https://github.com/VibeCodyH/tandem", "youtube.com", "calculator", "youtube"):
        assert validate_open_url(good) is None, good

    gate = SafetyGate(mode="off")
    assert gate.rule_check(parse_line('open "http://169.254.169.254/latest"')).action == "deny"
    assert gate.rule_check(parse_line('open "https://github.com/VibeCodyH/tandem"')) is None

    # App-aware Enter risk in Slack / Terminal / Mail
    enter_cmd = parse_line("press return")
    assert gate.rule_check(enter_cmd, window="Slack — #general").action == "confirm"
    assert gate.rule_check(enter_cmd, window="Ghostty — zsh").action == "confirm"
    assert gate.rule_check(enter_cmd, window="Gmail — Compose").action == "confirm"
    assert gate.rule_check(enter_cmd, window="Firefox — Wikipedia") is None

    # Context-based Active window parsing in assess()
    v = asyncio.run(gate.assess(enter_cmd, context="Task: reply\nActive window: Discord — #dev"))
    assert v.action == "confirm" and "Enter" in v.reason

    # Newline typing in terminal requires confirm
    assert gate.rule_check(parse_line('type "ls\\n"'), window="Alacritty — bash").action == "confirm"
    assert gate.rule_check(parse_line('type "ls\\n"'), window="Notes — Scratchpad") is None


def test_loopback_aware_http_read_timeout():
    for local_url in (
        "http://127.0.0.1:8000/v1",
        "http://localhost:11434/v1",
        "http://192.168.1.50:8000/v1",
        "http://100.64.0.12:8000/v1",
        "http://server.local:8080/v1",
    ):
        assert is_local_endpoint(local_url) is True
        assert timeout_for(local_url).read == 180.0

    for cloud_url in ("https://api.openai.com/v1", "https://openrouter.ai/api/v1", "https://api.anthropic.com/v1"):
        assert is_local_endpoint(cloud_url) is False
        assert timeout_for(cloud_url).read == 30.0


def test_mcp_observation_id_single_use_ttl_and_stop_invalidation():
    s = Session(Config(provider="fake", decider="fake"))
    s.capture = SimpleNamespace(stop=lambda: None)
    buf = BytesIO()
    Image.new("RGB", (128, 96), "white").save(buf, "JPEG")
    s.ring.push(Frame(buf.getvalue(), 128, 96, 0.0, seq=1))

    async def run():
        try:
            obs = await s.call("observe")
            oid = obs["observation_id"]
            assert oid.startswith("obs_")
            # 1. Valid single-use token succeeds
            res = await s.call("act", lines=["click 10 10"], observation_id=oid)
            assert res and "simulated" in res[0]
            # 2. Replaying the same token is rejected!
            with pytest.raises(ValueError, match="observation_id"):
                await s.call("act", lines=["click 10 10"], observation_id=oid)
            # 3. Stop invalidates any issued token
            obs2 = await s.call("observe")
            await s.call("stop")
            with pytest.raises(ValueError, match="observation_id"):
                await s.call("act", lines=["click 10 10"], observation_id=obs2["observation_id"])
            # 4. Expired token (>30s) is rejected
            obs3 = await s.call("observe")
            s._observation = (obs3["observation_id"], s.clock.now() - OBSERVATION_TTL_S - 1.0)
            with pytest.raises(ValueError, match="observation_id"):
                await s.call("act", lines=["click 10 10"], observation_id=obs3["observation_id"])
        finally:
            await s.close()

    asyncio.run(run())


# ----------------------------------------- 7. UI Settings & QuietWatch Engine Wiring
def test_settings_dialog_and_confirm_text_wave6(monkeypatch):
    qt = pytest.importorskip("tandem.ui.qt")
    from tandem.ui import app as app_mod

    qapp = qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setattr(app_mod, "list_displays", lambda: [])
    dlg = app_mod.SettingsDialog({"mode": "background", "pointer_takeover": "controller", "strict_verb_confirm": True})
    try:
        assert dlg.mode_cb.currentData() == "background"
        assert dlg.takeover_cb.currentData() == "controller"
        assert dlg.strict_verb_chk.isChecked() is True
    finally:
        dlg.close()

    # Verify QuietWatch blocks spoken confirmation while external audio is playing
    from tandem.ui import engine as eng_mod
    from tandem.ui.secrets import default_ui_prefs

    monkeypatch.setattr(eng_mod.TandemEngine, "_start_monitor", lambda self: None)
    monkeypatch.setattr(eng_mod, "active_window_info", lambda: None)
    eng = eng_mod.TandemEngine({**default_ui_prefs(), "mode": "dry-run", "quiet_watch": True})
    try:
        async def check_quiet_block():
            eng._quiet_probe = lambda: True
            task = asyncio.create_task(eng._ask('click "Delete account"'))
            while not eng._confirm_futs:
                await asyncio.sleep(0.005)
            # Mark external audio playing
            eng._quiet_watch.record(True)
            await eng._on_heard("confirm")
            await asyncio.sleep(0.02)
            assert not task.done(), "Voice confirmation must be blocked while speakers are playing"
            # Clicking Confirm button still works!
            eng._resolve_confirms(True)
            return await asyncio.wait_for(task, timeout=2.0)

        assert asyncio.run_coroutine_threadsafe(check_quiet_block(), eng._loop).result(5) is True
    finally:
        eng.shutdown()
        qapp.processEvents()
