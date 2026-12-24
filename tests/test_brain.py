import asyncio

import pytest

from tandem.act.executor import Executor
from tandem.act.quartz import DryRunBackend
from tandem.brain import Brain, BrainConfig, timing_table
from tandem.capture.ring import FrameRing
from tandem.clock import SessionClock
from tandem.decide.fake import FakeDecider
from tandem.providers.fake import FakeProvider
from tandem.safety.gate import SafetyGate
from tandem.safety.killswitch import KillSwitch
from tandem.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


def make(script, decider=None, delay=0.0, **cfg):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    provider = FakeProvider(script=script, chunk=5, delay_s=delay)
    decider = decider or FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(**{"max_turns": 3, **cfg}),
        printer=lambda msg: None,
    )
    return brain, provider, backend, decider


def test_commands_dispatch_while_model_is_still_streaming():
    script = "click 10 10\n" + "x" * 200 + "\ndone \"ok\"\n"
    brain, provider, backend, _ = make(script, delay=0.005)
    result = asyncio.run(brain.run("test"))
    assert result.status == "done"
    first = result.timings[0]
    # The click was dispatched long before the provider finished streaming.
    assert first.dispatched_t is not None
    assert provider.timing.done_at is not None
    assert brain.clock.from_mono(provider.timing.done_at) - first.dispatched_t > 0.1
    assert [e.kind for e in backend.posted][:3] == ["mouse_move", "mouse_down", "mouse_up"]


def test_context_carries_held_modifiers_and_confirmed_commands():
    scripts = ["hold shift\nclick 5 5\n", 'release shift\ndone "ok"\n']
    brain, provider, backend, _ = make(scripts)
    result = asyncio.run(brain.run("select things"))
    assert result.status == "done" and result.turns == 2
    second_ctx = provider.calls[1]["messages"][1].content
    assert "Held modifiers: shift" in second_ctx
    assert "click 5 5 (ok, simulated, would ask user)" in second_ctx
    assert "Mode: dry-run" in second_ctx
    assert brain.executor.held.describe() == "none"


def test_rejected_lines_feed_back_and_risky_commands_are_flagged():
    scripts = ["click 99999 1\n", 'type "pay now"\ndone "x"\n']
    decider = FakeDecider({"risk": 4})
    brain, provider, backend, _ = make(scripts, decider=decider)
    result = asyncio.run(brain.run("t"))
    ctx2 = provider.calls[1]["messages"][1].content
    assert "rejected 'click 99999 1'" in ctx2
    typed = [t for t in result.timings if t.command.startswith("type")][0]
    assert typed.extra["verdict"] == "confirm" and typed.extra["risk"] == 1.0
    assert "risk" in decider.calls[0]["questions"]


def test_live_mode_denies_unconfirmed_risky_action():
    brain, provider, backend, _ = make(['type "delete everything"\ndone "x"\n'], decider=FakeDecider({"risk": 4}))
    brain.cfg.dry_run = False
    brain.gate.live = True  # no confirm callback -> deny
    result = asyncio.run(brain.run("t"))
    assert backend.posted == []
    assert result.timings[0].extra["verdict"] == "deny"


def test_kill_switch_stops_run():
    brain, provider, backend, _ = make(["click 1 1\n" * 50], delay=0.01)

    async def go():
        async def kill():
            await asyncio.sleep(0.05)
            brain.killswitch.trigger("test")

        asyncio.create_task(kill())
        return await brain.run("t")

    result = asyncio.run(go())
    assert result.status == "stopped"
    assert len(result.timings) < 50


def test_step_done_verification_and_timing_table():
    brain, provider, backend, decider = make(['done "finished"\n'])
    result = asyncio.run(brain.run("t"))
    assert result.summary == "finished"
    assert any("step_done" in c["questions"] for c in decider.calls)
    table = timing_table(result.timings)
    assert "obs" in table and "done" in table


def test_no_commands_produces_feedback():
    brain, provider, backend, _ = make(["I think I should click.\n", 'done "ok"\n'])
    asyncio.run(brain.run("t"))
    assert "no valid command lines" in provider.calls[1]["messages"][1].content


def test_note_and_task_commands_update_store():
    brain, provider, backend, _ = make(['note "the button is blue"\ntask add "second job"\ndone "ok"\n'])
    asyncio.run(brain.run("first job"))
    titles = [t.title for t in brain.tasks.list()]
    assert titles == ["first job", "second job"]
    assert brain.tasks.notes() == ["the button is blue"]


def test_done_with_low_step_done_is_unverified_in_dry_run():
    brain, provider, backend, _ = make(['done "searched"\n'], decider=FakeDecider({"risk": 0, "step_done": 0.0}))
    result = asyncio.run(brain.run("t"))
    assert result.status == "unverified" and result.verified_p == 0.0
    assert "step_done p=0.00" in result.error and "dry-run" in result.error
    assert len(provider.calls) == 1


def clicks(backend):
    return [e for e in backend.posted if e.kind == "mouse_down"]


def test_early_step_done_ends_task_before_the_next_turn_acts():
    # The model would click again; step_done already sees the task complete.
    scripts = ["click 10 10\n", 'click 20 20\ndone "x"\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.9}, delay_s=0.05)
    brain, provider, backend, _ = make(scripts, decider=decider, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert result.status == "done" and result.verified_p == 0.9 and result.turns == 1
    assert "step_done" in result.summary
    # The second turn streamed (overlapped) but its click was held, then dropped.
    assert len(provider.calls) == 2
    assert len(clicks(backend)) == 1
    assert [t.command for t in result.timings] == ["click 10 10"]


def test_early_step_done_below_threshold_lets_the_turn_act():
    scripts = ["click 10 10\n", 'click 20 20\ndone "x"\n']
    decider = FakeDecider({"risk": 0, "step_done": 0.6}, delay_s=0.05)
    brain, provider, backend, _ = make(scripts, decider=decider, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert result.status == "done" and result.turns == 2 and result.summary == "x"
    assert len(clicks(backend)) == 2


def test_early_step_done_is_off_in_dry_run_and_when_disabled():
    scripts = ["click 10 10\n", 'done "x"\n']
    for dry, thr in ((True, 0.8), (False, None)):
        brain, provider, backend, decider = make(scripts, app_response_timeout_s=0.05, early_done_threshold=thr)
        brain.cfg.dry_run = dry
        result = asyncio.run(brain.run("t"))
        assert result.turns == 2 and result.summary == "x"


def test_small_changes_never_trigger_needs_replan():
    brain, *_ = make(["done \"x\"\n"])
    f = Frame(b"", 1000, 500, 0.0)
    f.meta["changed_rect"] = []
    assert brain._small_change(f)
    f.meta["changed_rect"] = [0, 0, 50, 50]
    assert brain._small_change(f)
    f.meta["changed_rect"] = [0, 0, 400, 300]
    assert not brain._small_change(f)
    del f.meta["changed_rect"]
    assert not brain._small_change(f)


def test_settle_waits_for_what_the_button_opens():
    """The button lights up first (small), its page comes a moment later."""

    async def go(page_at):
        brain, *_ = make(['done "x"\n'], app_response_timeout_s=1.5)
        brain.cfg.dry_run = False
        brain._last_dispatch_t = brain.clock.now()

        async def screen():
            await asyncio.sleep(0.05)
            brain.ring.push(Frame(b"", 1280, 831, brain.clock.now(), changed=True, meta={"small": True}))
            if page_at:
                await asyncio.sleep(page_at)
                brain.ring.push(Frame(b"", 1280, 831, brain.clock.now(), changed=True, meta={"small": False}))

        task = asyncio.create_task(screen())
        start = brain.clock.now()
        assert await brain._settle()
        took = brain.clock.now() - start
        await task
        return brain.ring.newest().meta["small"], took

    assert asyncio.run(go(0.25))[0] is False, "it looked before the page was there"
    small, took = asyncio.run(go(None))
    assert small and took < 0.8, "a checkbox must not cost the full timeout"


def test_a_new_window_is_never_a_small_change():
    brain, *_ = make(["done \"x\"\n"])
    base = Frame(b"", 1000, 500, 0.0)
    base.meta["windows"] = 1
    f = Frame(b"", 1000, 500, 1.0)
    f.meta.update(changed_rect=[10, 10, 40, 20], windows=1)
    assert brain._small_change(f, base)
    f.meta["windows"] = 2  # a small dialog opened
    assert not brain._small_change(f, base)
    g = Frame(b"", 1000, 560, 1.0)  # the captured area grew
    g.meta.update(changed_rect=[10, 10, 40, 20], windows=1)
    assert not brain._small_change(g, base)


def test_done_with_low_step_done_keeps_going_in_live_mode():
    scripts = ['done "too early"\n', 'done "really done"\n']
    brain, provider, backend, _ = make(scripts, decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=2)
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("t"))
    assert len(provider.calls) == 2
    assert "not done yet" in provider.calls[1]["messages"][1].content
    assert result.status == "unverified" and "no turns left" in result.error


def test_inspect_attaches_crop_with_coordinate_mapping():
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (1280, 720), (30, 40, 50)).save(buf, format="JPEG")
    scripts = ["inspect 100 50 200 100\n", 'done "found it"\n']
    brain, provider, _, _ = make(scripts, max_turns=2)
    brain.ring.push(Frame(buf.getvalue(), 1280, 720, brain.clock.now(), display=DISPLAY))
    result = asyncio.run(brain.run("find small button"))
    assert result.status == "done"
    assert len(provider.calls) == 2
    # Turn 2 gets the full screenshot + zoomed crop and explicit mapping instructions.
    assert provider.calls[1]["images"] == 2
    ctx2 = provider.calls[1]["messages"][1].content
    assert "region (100,50)-(300,150)" in ctx2
    assert "Crop pixels are NOT screen pixels" in ctx2
    assert "screen_x = 100 + crop_x *" in ctx2


def test_stale_focus_guard_blocks_type_when_active_window_changes():
    windows = iter(["Brave — Search", "Terminal — bash"])
    scripts = ['type "secret"\n', 'done "stopped"\n']
    brain, provider, backend, _ = make(scripts, max_turns=2, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    brain.active_window = lambda: next(windows, "Terminal — bash")
    result = asyncio.run(brain.run("type into search"))
    assert result.status == "done"
    assert not any(e.kind == "unicode" for e in backend.posted)
    assert "Active window: Brave — Search" in provider.calls[0]["messages"][1].content
    assert "Active window changed mid-turn" in provider.calls[1]["messages"][1].content


def test_stale_focus_guard_allows_type_after_click_in_same_turn():
    windows = iter(["Brave — Search", "Brave — Address Bar"])
    scripts = ['click 200 100\ntype "hello"\ndone "ok"\n']
    brain, _, backend, _ = make(scripts, max_turns=2, app_response_timeout_s=0.05)
    brain.cfg.dry_run = False
    brain.active_window = lambda: next(windows, "Brave — Address Bar")
    result = asyncio.run(brain.run("click and type"))
    assert result.status == "done"
    assert any(e.kind == "unicode" for e in backend.posted)


def test_no_screen_change_gives_local_decider_one_verify_retry():
    from tandem.decide.local import LocalDecider

    scripts = ['click 200 200\ndone "clicked"\n', 'done "verified clicked"\n']
    brain, provider, _, _ = make(
        scripts,
        decider=LocalDecider(),
        max_turns=3,
        app_response_timeout_s=0.05,
        early_done_threshold=None,
    )
    brain.cfg.dry_run = False
    result = asyncio.run(brain.run("click button"))
    assert result.status == "done"
    assert len(provider.calls) == 2
    assert "No screen change detected after click 200 200" in provider.calls[1]["messages"][1].content


# ------------------------------------------------- the same thing over and over
def live(script):
    """Run it with a clock ticking somewhere on the screen, which looks like a reaction to every action."""
    brain, provider, _, _ = make(script, decider=FakeDecider({"risk": 0, "step_done": 0.1}), max_turns=6, replan_check=False)
    brain.cfg.dry_run, brain.gate.live = False, True

    async def go():
        async def tick():
            while True:
                await asyncio.sleep(0.02)
                brain.ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, brain.clock.now(), display=DISPLAY))

        clock = asyncio.create_task(tick())
        await brain.run("t")
        clock.cancel()

    asyncio.run(go())
    return [c["messages"][1].content for c in provider.calls]


def test_a_repeated_click_is_pointed_out_even_when_something_else_moved():
    seen = live(["click 234 288\n", "click 236 287\n", "click 234 288\n", 'done "x"\n'])
    assert "turns in a row" not in seen[1]
    assert "2 turns in a row: click 236 287" in seen[2] and "3 turns in a row" in seen[3]
    assert "No screen change" not in "".join(seen)


@pytest.mark.parametrize("script", [
    ["click 100 100\n", "click 300 100\n", "click 100 100\n"],
    ['click 9 9\ntype "one"\n', 'click 9 9\ntype "two"\n'],
    ["click 9 9\n", "click 9 9 right\n"],
    ["click 9 9\n", "click 9 9\npress return\n"],
], ids=["other places", "other text", "other button", "one more step"])
def test_different_actions_are_not_called_a_repeat(script):
    assert "turns in a row" not in "".join(live(script + ['done "x"\n']))


def test_an_app_that_does_not_open_is_reported_and_the_task_goes_on():
    """Haiku once answered `open "Coletta"`, the name of a mail's sender. The
    task ended on the spot with "provider error"."""
    from tandem.act.linux import LinuxBackend

    script = ['open "no such app Coletta"\ntype "secret"\n', 'click 5 5\ndone "ok"\n']
    brain, provider, backend, _ = make(script, dry_run=False, app_response_timeout_s=0.02)
    record = backend.post
    backend.post = lambda e: LinuxBackend.post(backend, e) if e.kind == "open" else record(e)
    result = asyncio.run(brain.run("find the mail from Coletta"))
    assert result.status == "done"
    assert "could not find app or URL" in provider.calls[1]["messages"][1].content
    assert "unicode" not in [e.kind for e in backend.posted], "typed into whatever had the focus"
