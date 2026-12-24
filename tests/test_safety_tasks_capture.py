import asyncio

from PIL import Image, ImageDraw
import pytest

from tandem.capture.gate import ChangeGate, downscale, encode_jpeg, fit_size
from tandem.capture.ring import FrameRing
from tandem.commands import parse_line
from tandem.decide.fake import FakeDecider
from tandem.safety.gate import SafetyGate
from tandem.safety.killswitch import KillSwitch
from tandem.tasks import TaskStore
from tandem.types import Frame


def run(coro):
    return asyncio.run(coro)


def test_deny_dangerous_text_without_asking_decider():
    d = FakeDecider({"risk": 0})
    v = run(SafetyGate(d).check(parse_line('type "sudo rm -rf /"')))
    assert v.action == "deny" and d.calls == []


def test_rule_confirm_beats_low_risk():
    v = run(SafetyGate(FakeDecider({"risk": 0})).check(parse_line("press cmd+q")))
    assert v.action == "confirm"


def test_decider_risk_threshold_and_normalization():
    gate = SafetyGate(FakeDecider({"risk": 4}), threshold=0.6, levels=5)
    v = run(gate.check(parse_line("click 10 10")))
    assert v.action == "confirm" and v.risk == 1.0
    v = run(SafetyGate(FakeDecider({"risk": 1}), levels=5).check(parse_line("click 10 10")))
    assert v.action == "allow" and v.risk == 0.25


def test_confirmation_cannot_be_split_or_padded():
    gate = SafetyGate(FakeDecider({"risk": 0}))
    for line in ("press rightcmd+q", "press cmd+a+q", "press cmd+shift+v",
                 "drag 1 2 3 4", "hold cmd", "press q", "release cmd",
                 "hold mouse", "move 1 1", "release mouse"):
        verdict = run(gate.check(parse_line(line)))
        assert verdict.action == ("allow" if line.startswith("release") else "confirm"), line
    assert run(gate.check(parse_line("move 1 1"))).action == "allow"


def test_safe_commands_skip_decider():
    d = FakeDecider()
    gate = SafetyGate(d)
    for line in ("move 1 1", "scroll 1 1 0 10", "wait 10", "press down", 'say "x"', "press cmd+l"):
        assert run(gate.check(parse_line(line))).action == "allow"
    assert d.calls == []


def test_slow_decider_falls_back_to_local_heuristic():
    gate = SafetyGate(FakeDecider({"risk": 0}, delay_s=0.5), timeout_s=0.05)
    v = run(gate.check(parse_line('type "send the payment now"')))
    assert v.backend.startswith("local") and v.action == "confirm"


def test_live_confirmation_callback():
    async def yes(cmd, verdict):
        return True

    async def no(cmd, verdict):
        return False

    line = parse_line("press cmd+q")
    assert run(SafetyGate(None, live=True, confirm=yes).check(line)).action == "allow"
    assert run(SafetyGate(None, live=True, confirm=no).check(line)).action == "deny"
    assert run(SafetyGate(None, live=True).check(line)).action == "deny"  # nobody to ask


def test_killswitch_window():
    ks = KillSwitch()
    assert not ks.on_escape(10.0)
    assert ks.on_escape(10.9)
    assert ks.stopped and ks.reason


def test_task_store(tmp_path):
    s = TaskStore(tmp_path / "t.sqlite")
    a = s.add("first")
    b = s.add("second")
    assert a.status == "active" and b.status == "queued"
    s.activate(b.id)
    assert s.active().id == b.id and s.get(a.id).status == "queued"
    s.note("remember x")
    assert s.notes(b.id) == ["remember x"]
    s.done(b.id)
    assert "#1" in s.summary() and "#2" not in s.summary()
    assert s.activate(99) is None


def test_fit_and_downscale():
    assert fit_size(3024, 1964, 1280) == (1280, 831)
    assert fit_size(800, 600, 1280) == (800, 600)
    img = downscale(Image.new("RGB", (2560, 1600)), 1280)
    assert img.size == (1280, 800)
    assert encode_jpeg(img)[:2] == b"\xff\xd8"


def test_change_gate():
    g = ChangeGate(threshold=2.0, heartbeat_s=1.0)
    black = Image.new("RGB", (200, 100), "black")
    white = Image.new("RGB", (200, 100), "white")
    assert g.check(black, 0.0)[:2] == (True, True)
    assert g.check(black, 0.2) == (False, False, 0.0)
    keep, changed, score = g.check(white, 0.4)
    assert keep and changed and score > 200
    assert g.check(white, 1.5)[:2] == (True, False)  # heartbeat


def _page(draw=lambda d: None, size=(2560, 1440)):
    img = Image.new("RGB", size, (245, 245, 245))
    d = ImageDraw.Draw(img)
    for y in range(80, size[1], 28):
        d.text((60, y), "The quick brown fox jumps over the lazy dog " * 8, fill=(30, 30, 30))
    draw(d)
    return downscale(img, 1280)


@pytest.mark.parametrize("what, draw, seen", [
    ("a ticked checkbox", lambda d: d.rectangle((900, 500, 918, 518), fill=(30, 100, 220)), True),
    ("a focus ring", lambda d: d.rectangle((900, 500, 1200, 536), outline=(30, 100, 220), width=2), True),
    ("an open menu", lambda d: d.rectangle((900, 500, 1120, 800), fill="white", outline=(120, 120, 120)), True),
    ("a blinking caret", lambda d: d.rectangle((900, 500, 901, 522), fill="black"), False),
    ("nothing", lambda d: None, False),
])
def test_the_gate_sees_what_a_click_does_to_one_control(what, draw, seen):
    g = ChangeGate()
    g.check(_page(), 0.0)
    keep, changed, _ = g.check(_page(draw), 0.25)
    assert (keep, changed) == (seen, seen), what
    assert not g.big, "only the control changed, not the page"


def test_ring_wait_for_change():
    async def go():
        ring = FrameRing(4)
        ring.push(Frame(b"", 1, 1, 1.0, changed=True))
        assert await ring.wait_change_after(1.0, 0.05) is None

        async def later():
            await asyncio.sleep(0.03)
            ring.push(Frame(b"", 1, 1, 2.0, changed=True))

        asyncio.create_task(later())
        f = await ring.wait_change_after(1.0, 1.0)
        assert f is not None and f.t == 2.0 and f.seq == 2

    run(go())
