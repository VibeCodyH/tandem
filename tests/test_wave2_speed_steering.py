"""Wave 2 speed, KV-cache telemetry, mid-task steering, causal receipts & guardrails tests."""
from __future__ import annotations

import asyncio
import json

import pytest
from PIL import Image

from tandem.act.events import OSEvent
from tandem.act.executor import ExecResult, Executor
from tandem.act.quartz import DryRunBackend
from tandem.brain import Brain, BrainConfig
from tandem.capture.capturer import Capturer
from tandem.capture.gate import align_for_model, downscale, fit_size
from tandem.capture.ring import FrameRing
from tandem.clock import SessionClock
from tandem.commands import parse_line
from tandem.decide.fake import FakeDecider
from tandem.handsfree import HandsFree
from tandem.providers.openai_compatible import OpenAICompatibleProvider
from tandem.safety.gate import SafetyGate
from tandem.safety.killswitch import KillSwitch
from tandem.toolcalls import TOOLS, CallReader
from tandem.types import DisplayGeometry, Frame

from test_providers import FRAME, MSGS, mock, sse  # noqa: F401
from test_toolcalls import DONE, begin, deltas


# ------------------------------------------- 1. cached_tokens telemetry
def test_openai_compatible_reads_cached_tokens_and_llama_cache_n(mock):
    # OpenAI / OpenRouter prompt_tokens_details.cached_tokens
    mock(lambda r: sse([
        {"choices": [{"delta": {"content": 'done "ok"\n'}}]},
        {"choices": [], "usage": {"prompt_tokens": 1200, "completion_tokens": 40,
                                  "prompt_tokens_details": {"cached_tokens": 960}}},
    ]))
    p = OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1")

    async def go():
        return [c async for c in p.stream(MSGS, images=(FRAME,), max_tokens=50)]

    asyncio.run(go())
    assert p.timing.input_tokens == 1200 and p.timing.output_tokens == 40
    assert p.timing.cached_tokens == 960

    # llama.cpp timings.cache_n
    mock(lambda r: sse([
        {"choices": [{"delta": {"content": 'done "ok"\n'}}]},
        {"choices": [], "usage": {"prompt_tokens": 2000, "completion_tokens": 30},
         "timings": {"cache_n": 1750, "prompt_n": 250}},
    ]))
    asyncio.run(go())
    assert p.timing.cached_tokens == 1750


# ------------------------------------------- 2. 32 px capture alignment
def test_32px_alignment_for_qwen_holo_tandem_models():
    assert align_for_model("openai-compatible:tandem-holo31-4b-r2-q4km") == 32
    assert align_for_model("Hcompany/Holo-3.1-4B") == 32
    assert align_for_model("Qwen/Qwen3.5-9B") == 32
    assert align_for_model("anthropic:claude-haiku-5-5") == 1

    # Default align=1 preserves exact original behavior
    assert fit_size(3024, 1964, 1280) == (1280, 831)
    # 16:9 1080p keeps exact unstretched 1280x720 (snapping to 736 would add +2.2% Y stretch)
    assert fit_size(1920, 1080, 1280, align=32) == (1280, 720)
    # Portrait 1080x1920 keeps exact unstretched 720x1280
    assert fit_size(1080, 1920, 1280, align=32) == (720, 1280)
    # Already-aligned 2560x1600 -> 1280x800 (0% distortion)
    assert fit_size(2560, 1600, 1280, align=32) == (1280, 800)
    # Near-32 aspect (e.g. MacBook 3024x1964 -> 1280x832, <0.2% distortion) snaps cleanly to 32px
    w, h = fit_size(3024, 1964, 1280, align=32)
    assert (w, h) == (1280, 832) and w % 32 == 0 and h % 32 == 0

    img = downscale(Image.new("RGB", (3024, 1964)), 1280, align=32)
    assert img.size == (1280, 832)


def test_capturer_snaps_frames_when_align_32():
    class FakeBackend:
        name = "fake"

        def grab(self, display, max_edge):
            return Image.new("RGB", (1280, 831), "white")

    cap = Capturer(
        FakeBackend(),
        DisplayGeometry(1, 0, 0, 3024, 1964, 2.0),
        SessionClock(),
        max_edge=1280,
        align=32,
    )
    frame = cap.capture_once()
    assert frame is not None and (frame.width, frame.height) == (1280, 832)


# ------------------------------------------- 3. Mid-task voice steering
def test_handsfree_recognizes_mid_task_steering_prefixes_while_busy():
    hf = HandsFree()
    i1 = hf.route("wait, click the other one", busy=True)
    assert i1.kind == "command" and i1.text == "click the other one"
    i2 = hf.route("actually open Firefox instead", busy=True)
    assert i2.kind == "command" and i2.text == "open Firefox instead"
    # Single-word "wait" or room chatter still ignored while busy
    assert hf.route("wait", busy=True).kind == "ignore"
    assert hf.route("wait here", busy=True).kind == "ignore"
    assert hf.route("so I told him yes we can stop by the store", busy=True).kind == "ignore"


def test_brain_steer_redirects_without_wiping_conversation_or_waiting_for_mouse_idle(mock):
    bodies: list[dict] = []
    display = DisplayGeometry(1, 0, 0, 1280, 736, 1.0)

    def answer(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return sse(deltas(begin(0, "click", '{"x": 100, "y": 100}')))
        if len(bodies) == 2:
            # Mid-turn steer arrives during turn 2 before turn 3
            brain.steer("click the second tab instead")
            return sse(deltas(begin(0, "click", '{"x": 200, "y": 100}')))
        return sse(DONE)

    mock(answer)
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 736, clock.now(), display=display))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1"),
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        user_idle=lambda: 0.0,  # would hang forever if steer mistakenly waited for mouse idle!
        config=BrainConfig(max_turns=4, app_response_timeout_s=0.02),
        printer=lambda m: None,
    )
    res = asyncio.run(brain.run("open the first tab"))
    assert res.status == "done" and len(bodies) == 3
    # Turn 3 kept Turn 1's conversation history AND received the steering correction!
    turn3_msgs = bodies[2]["messages"]
    assert any(m["role"] == "assistant" for m in turn3_msgs), "conversation history was wiped"
    last_user_text = "".join(p.get("text", "") for p in turn3_msgs[-1]["content"])
    assert "click the second tab instead" in last_user_text
    assert "mid-task steering" in last_user_text.lower()


# ------------------------------------------- 4. Causal receipts, fresh-frame fence, stall guard & partial typing
def test_causal_receipt_and_fresh_frame_fence_in_live_mode(mock):
    bodies: list[dict] = []
    display = DisplayGeometry(1, 0, 0, 1280, 736, 1.0)
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()

    def answer(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return sse(deltas(begin(0, "click", '{"x": 300, "y": 200}')))
        return sse(DONE)

    mock(answer)
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 736, clock.now(), display=display, changed=True))

    class UpdatingBackend(DryRunBackend):
        def post(self, e: OSEvent) -> None:
            super().post(e)
            if e.kind == "mouse_up":
                # Simulate screen updating 50 ms after click
                ring.push(Frame(b"\xff\xd8jpeg2", 1280, 736, clock.now() + 0.05, display=display, changed=True))

    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1"),
        decider=decider,
        ring=ring,
        executor=Executor(UpdatingBackend(), clock, ks, live=True),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=3, dry_run=False, verify_done=False, early_done_threshold=None,
                           replan_check=False, app_response_timeout_s=0.1),
        printer=lambda m: None,
    )
    res = asyncio.run(brain.run("click button"))
    assert res.status == "done" and len(bodies) == 2
    turn2_text = "".join(p.get("text", "") for p in bodies[1]["messages"][-1]["content"])
    assert "Last action ran" in turn2_text and "before this screenshot (screen updated)" in turn2_text


def test_capture_stall_watchdog_aborts_live_turn_instead_of_acting_blind(mock):
    mock(lambda r: sse(DONE))
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()
    # Frame timestamped 15 seconds in the past
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 736, clock.now() - 15.0, changed=True))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1"),
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks, live=True),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=2, dry_run=False, max_frame_age_s=5.0, replan_check=False),
        printer=lambda m: None,
    )
    # Speed up wait_for inside the stall check (still honors wait_first's predicate)
    orig_wait_for = ring.wait_for

    async def fast_wait_for(pred, timeout, poll=0.015):
        return await orig_wait_for(pred, min(timeout, 0.05), poll=0.01)

    ring.wait_for = fast_wait_for  # type: ignore[method-assign]
    res = asyncio.run(brain.run("click something"))
    assert res.status == "error" and "stalled" in (res.error or "").lower()


def test_interrupted_typing_emits_no_repeat_prefix_warning():
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()
    frame = Frame(b"\xff\xd8jpeg", 1280, 736, clock.now())
    ring.push(frame)

    class CutTypeSink:
        held = Executor(DryRunBackend(), clock, ks).held
        killswitch = ks
        user_took_over = lambda self: False

        async def execute(self, cmd, f):
            return ExecResult(cmd, [], error="stopped: you took over", posted_t=clock.now())

        def release_all(self):
            return []

    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1"),
        decider=decider,
        ring=ring,
        executor=CutTypeSink(),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        printer=lambda m: None,
    )
    brain.task = "type email"
    from tandem.clock import ActionTiming

    cmd = parse_line('type "hello world"')
    t = ActionTiming(1, 1, cmd.raw, frame.t, clock.now(), None, clock.now(), clock.now())
    asyncio.run(brain._dispatch(cmd, t, frame))
    assert any("do NOT repeat what is already typed" in fb for fb in brain.feedback)


# ------------------------------------------- 5. Guardrails (self-hotkey block & bad-JSON note)
def test_safety_gate_denies_tandem_own_shortcuts():
    gate = SafetyGate()
    for combo in ("press alt+space", "press option+space", "press super+alt+f", "press cmd+option+f"):
        v = gate.rule_check(parse_line(combo))
        assert v is not None and v.action == "deny" and "Tandem" in v.reason, combo
    # Normal shortcuts (Spotlight cmd+space, browser ctrl+l) stay allowed
    assert gate.rule_check(parse_line("press cmd+space")) is None
    assert gate.rule_check(parse_line("press ctrl+l")) is None


def test_bad_json_tool_call_sets_recovery_note(mock):
    r = CallReader()
    out = list(r.feed([begin(0, "click", '{"x": 5')])) + list(r.flush())
    assert out == ["click 0 left\n"] and r.bad_json == ["click"]

    bodies: list[dict] = []

    def answer(request):
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return sse(deltas(begin(0, "click", '{"x": 5')))
        return sse(DONE)

    mock(answer)
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 736, clock.now()))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1"),
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=2),
        printer=lambda m: None,
    )
    asyncio.run(brain.run("click"))
    turn2_text = "".join(p.get("text", "") for p in bodies[1]["messages"][-1]["content"])
    assert "invalid JSON arguments" in turn2_text


def test_versioned_feedback_survives_provider_error(mock):
    def fail(request):
        raise RuntimeError("transient connection reset")

    mock(fail)
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 736, clock.now()))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=OpenAICompatibleProvider("tandem-4b", None, "http://localhost:1/v1"),
        decider=decider,
        ring=ring,
        executor=Executor(DryRunBackend(), clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=2),
        printer=lambda m: None,
    )
    brain.feedback.append("important prior warning")
    res = asyncio.run(brain.run("do thing"))
    assert res.status == "error"
    assert "important prior warning" in brain.feedback


def test_engine_routes_busy_voice_command_to_active_brain_steer(monkeypatch):
    pytest.importorskip("tandem.ui.qt")
    from tandem.handsfree import Intent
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
    monkeypatch.setattr(mod.Marks, "show", lambda self, style, marks: None)
    eng = mod.TandemEngine({**default_ui_prefs(), "mode": "dry-run", "speak_replies": False})
    eng._write_app_log = lambda line: None

    steered: list[str] = []
    started: list[str] = []

    class FakeBrain:
        def steer(self, text: str) -> None:
            steered.append(text)

    async def fake_start_task(text: str, times: int = 1):
        started.append(text)

    try:
        eng._active_brain = FakeBrain()
        eng._active_task = eng._loop.create_future()  # looks running (not done)
        eng._start_task = fake_start_task  # type: ignore[method-assign]
        asyncio.run_coroutine_threadsafe(eng._act_on(Intent("command", "click the second one")), eng._loop).result(5)
        assert steered == ["click the second one"] and started == []
    finally:
        eng._active_task = None
        eng._active_brain = None
        eng.shutdown()
