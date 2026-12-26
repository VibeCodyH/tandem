"""Tandem itself against real windows: what it says it clicked must be what the
app says was clicked. The app's own event log is the judge.

Nothing here is mocked: the accessibility bus, the window manager, the input
and the four toolkits are real.
"""

import json
import os
import subprocess
import time

import pytest

from tandem.act import aim as aiming
from tandem.act.atspi import read_window
from tandem.act.events import HeldState, OSEvent, plan_events
from tandem.act.executor import Executor
from tandem.act.linux import LinuxBackend
from tandem.capture.displays import active_window_info
from tandem.clock import SessionClock
from tandem.commands import parse_line
from tandem.local_commands import try_local_command
from tandem.pointing import Pointing

SESSION = os.environ.get("TANDEM_E2E_SESSION", "x11")
KINDS = ("gtk3", "gtk4", "qt", "chromium")
x11_only = pytest.mark.skipif(SESSION != "x11", reason="X11 session only")


@pytest.fixture(scope="module", autouse=True)
def in_session(e2e_session):
    before = dict(os.environ)
    os.environ.clear()
    os.environ.update(e2e_session.env)
    if e2e_session.mode == "sway":
        e2e_session.wlr("move 5 5\n")  # a desktop has a mouse plugged in; this one needs it said
    yield
    os.environ.clear()
    os.environ.update(before)


@pytest.fixture
def hands(in_session):
    backend = LinuxBackend(use_uinput=False)
    ex = Executor(backend, SessionClock(), live=True)

    class Hands:
        drawn = []

        def __init__(self):
            self.backend = backend
            self.pointing = Pointing(lambda style, marks: self.drawn.append((style, marks)))

        def post(self, events):
            import asyncio

            assert asyncio.run(ex.post(events)) is None

        def say(self, text):
            plan = self.pointing.plan(text)
            assert plan is not None, f"not understood: {text}"
            self.post(plan.events())
            return plan

    return Hands()


def ready(app, name="Button 12", timeout=8.0):
    """Wait for the window to be active and its controls published and in place, as a user would."""
    end = time.monotonic() + timeout
    r = last = None
    while time.monotonic() < end:
        win = active_window_info()
        if win is not None:
            r = read_window(win)
            now = [(t.name, t.x, t.y) for t in r.targets]
            if now == last and any(t.name == name for t in r.targets):
                return r
            last = now
        time.sleep(0.2)
    raise AssertionError(f"{app.kind}: controls never appeared: {r}")


def hits(app, since):
    return [e["widget"] for e in app.log()[since:] if e["event"] == "clicked"]


def expect(app, since, wid):
    app.wait_for(lambda: hits(app, since), timeout=5)
    time.sleep(0.25)  # a second, stray click would show up now
    assert hits(app, since) == [wid]


@pytest.mark.parametrize("kind", KINDS)
def test_reported_positions_match_the_app(launch, hands, kind):
    """The app knows where it drew each button. Tandem must agree."""
    app = launch(kind)
    r = ready(app)
    wx, wy = app.window_pos()
    geom = app.geom()
    for i in range(1, 13):
        x, y, w, h = geom[f"btn-{i:02d}"]
        t = next(t for t in r.targets if t.name == f"Button {i}")
        assert abs(t.center[0] - (wx + x + w / 2)) <= 4, (t, wx, x, w)
        assert abs(t.center[1] - (wy + y + h / 2)) <= 4, (t, wy, y, h)
    assert "Disabled" not in [t.name for t in r.targets], "disabled controls get no number"


@pytest.mark.parametrize("kind", KINDS)
def test_click_every_button_by_number(launch, hands, kind):
    app = launch(kind)
    ready(app)
    for i in range(1, 13):
        assert hands.say("show numbers").ok
        n = [t.name for t in hands.pointing.numbers].index(f"Button {i}") + 1
        mark = len(app.log())
        hands.say(str(n))
        expect(app, mark, f"btn-{i:02d}")


def test_a_date_picker_gets_a_number_even_though_it_cannot_be_typed_in(launch, hands):
    app = launch("chromium")
    r = ready(app, "Pick a date")
    picker = next(t for t in r.targets if t.name == "Pick a date")
    assert picker.read_only
    assert not next(t for t in r.targets if t.name == "Type here").read_only
    since = len(app.log())
    hands.say("click pick a date")
    expect(app, since, "picker")


@pytest.fixture
def keyboard(hands):
    """The headless Wayland desktop has none, and without one GTK and Qt say nothing has the focus."""
    if SESSION != "sway":
        yield
        return
    with subprocess.Popen(["wtype", "-s", "60000", "-k", "Shift_L"]) as attached:
        yield
        attached.kill()


@pytest.mark.parametrize("kind", KINDS)
def test_it_knows_what_is_ticked_and_where_the_keyboard_is(launch, hands, keyboard, kind):
    app = launch(kind)
    r = ready(app)
    x, y, w, h = app.geom()["text-field"]
    wx, wy = app.window_pos()
    at = wx + x + w / 2, wy + y + h / 2
    field = lambda: aiming.control_at(read_window().targets, *at)
    box = lambda: next(t for t in read_window().targets if "enable option" in t.name.lower())
    ticks = lambda: [e for e in app.log() if e["widget"] == "checkbox"]
    assert box().ticked is False and field().ticked is None

    hands.pointing.number([box()])
    hands.say("1")
    app.wait_for(lambda: len(ticks()) == 1, timeout=5)
    app.wait_for(lambda: box().ticked, timeout=3)
    assert not field().focused

    hands.pointing.number([field()])
    hands.say("1")
    app.wait_for(lambda: field().focused and field().empty, timeout=3)
    assert [t for t in read_window().targets if t.focused and t.role == field().role] == [field()]
    hands.post([OSEvent("unicode", text="abc")])
    app.wait_for(lambda: field().focused and not field().empty, timeout=3)


@pytest.mark.parametrize("kind", KINDS)
def test_click_by_name(launch, hands, kind):
    app = launch(kind)
    ready(app)
    for said, wid in [("click button 7", "btn-07"), ("click refresh view", "icon-btn"), ("Click button twelve.", "btn-12")]:
        mark = len(app.log())
        hands.say(said)
        expect(app, mark, wid)


@pytest.mark.parametrize("kind", KINDS)
def test_numbers_follow_a_window_that_moved(launch, hands, kind):
    app = launch(kind)
    ready(app)
    hands.say("show numbers")
    n = [t.name for t in hands.pointing.numbers].index("Button 5") + 1
    x, y = app.window_pos()
    app.move(x + 137, y + 61)
    mark = len(app.log())
    hands.say(f"click {n}")
    expect(app, mark, "btn-05")


@pytest.mark.parametrize("kind", KINDS)
def test_numbers_do_not_click_a_window_that_is_gone(launch, hands, kind):
    first = launch(kind)
    ready(first)
    hands.say("show numbers")
    second = launch(kind)
    ready(second)
    first.close()
    mark = len(second.log())
    plan = hands.say("1")
    time.sleep(0.4)
    assert not plan.ok and hits(second, mark) == []


@pytest.mark.parametrize("kind", KINDS)
def test_grid_reaches_a_button_without_accessibility(launch, hands, kind):
    app = launch(kind)
    ready(app)
    x, y, w, h = app.geom()["btn-08"]
    wx, wy = app.window_pos()
    tx, ty = wx + x + w / 2, wy + y + h / 2
    hands.say("show grid")
    for _ in range(4):
        gx, gy, gw, gh = hands.pointing.grid[-1]
        col, row = int((tx - gx) / (gw / 3)), int((ty - gy) / (gh / 3))
        hands.say(str(row * 3 + col + 1))
    mark = len(app.log())
    hands.say("click")
    expect(app, mark, "btn-08")


@pytest.mark.parametrize("kind", KINDS)
def test_near_miss_lands_on_the_button_and_open_space_is_left_alone(launch, hands, kind):
    app = launch(kind)
    r = ready(app)
    t = next(t for t in r.targets if t.name == "Button 1")
    x, y = t.x - 4, t.y - 4  # just outside its top left corner
    aimed = aiming.aim(x, y)
    if aimed != (x, y):  # two buttons can be too close together to tell
        assert aimed == pytest.approx(t.center, abs=1)
        mark = len(app.log())
        hands.backend._move_cursor(*aimed)
        for d in (True, False):
            hands.backend._emit_button("left", d)
        expect(app, mark, "btn-01")
    win = r.window
    assert aiming.aim(win.x - 200, win.y - 200) == (win.x - 200, win.y - 200)


@pytest.mark.parametrize("kind", KINDS)
def test_type_and_take_back(launch, hands, kind):
    app = launch(kind)
    r = ready(app)
    x, y, w, h = app.geom()["text-field"]
    middle = app.window_pos()[0] + x + w / 2, app.window_pos()[1] + y + h / 2
    field = aiming.control_at(r.targets, *middle)  # not a browser's address bar
    hands.pointing.number([field])
    hands.say("1")
    time.sleep(0.3)
    res = try_local_command("Type Hello World.", hands.backend, dry_run=False)
    assert res.matched and res.typed

    def text():
        got = [e["text"] for e in app.log() if e["widget"] == "text-field" and e["event"] == "changed"]
        return got[-1] if got else ""

    app.wait_for(lambda: text() == res.typed, timeout=5)
    if SESSION == "sway" and kind == "gtk3":
        return  # GTK3 ignores Backspace from wtype; real installs use /dev/uinput, absent here
    for _ in res.typed:
        assert try_local_command("press backspace", hands.backend, dry_run=False).matched
    app.wait_for(lambda: text() == "", timeout=5)

    assert try_local_command("Type wrong words.", hands.backend, dry_run=False).typed
    app.wait_for(lambda: text().lower().startswith("wrong words"), timeout=5)
    assert try_local_command("select all", hands.backend, dry_run=False).matched  # a two-key shortcut
    assert try_local_command("Type right.", hands.backend, dry_run=False).typed
    app.wait_for(lambda: text().lower().startswith("right"), timeout=5)


@pytest.mark.parametrize("kind", KINDS)
def test_typed_text_arrives_whole(launch, hands, kind):
    """Dictation goes on with a space, and long text is sent in pieces."""
    app = launch(kind)
    r = ready(app)
    x, y, w, h = app.geom()["text-field"]
    wx, wy = app.window_pos()
    cx, cy = wx + x + w / 2, wy + y + h / 2
    target = aiming.control_at(r.targets, cx, cy)
    deadline = time.monotonic() + 3.0
    while target is None and time.monotonic() < deadline:
        time.sleep(0.15)
        target = aiming.control_at(read_window(r.window).targets, cx, cy)
    assert target is not None, f"text-field control not found at ({cx:.0f},{cy:.0f})"
    hands.pointing.number([target])
    hands.say("1")
    time.sleep(0.3)
    text = lambda: ([""] + [e["text"] for e in app.log() if e["widget"] == "text-field" and e["event"] == "changed"])[-1]
    want = ""
    for part in (
        "First words", " and then more", " a long line of words that reaches past the middle of the field",
        " abcdefghijklm n", "abcdefghijklm n", "abcdefghijkl m", " Zoë paid 12.50 (cash); OK?",
        " The quick brown fox jumps over the lazy dog, 0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ end",
    ):
        want += part
        hands.post(plan_events(parse_line("type " + json.dumps(part, ensure_ascii=False)), None, HeldState()))
        time.sleep(0.6)  # a second, stray letter would show up now
        end = time.monotonic() + 5
        while text() != want and time.monotonic() < end:  # a busy machine may be slow, but may lose nothing
            time.sleep(0.05)
        assert text() == want
    whole = " Sphinx of black quartz, judge my vow: 0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ (all at once)"
    hands.post([OSEvent("unicode", text=whole)])  # how spoken text is typed
    app.wait_for(lambda: text() == want + whole, timeout=5)


@pytest.mark.parametrize("kind", KINDS)
def test_signs_and_letters_that_are_not_on_the_keyboard_arrive(launch, hands, kind):
    """On X11 up to half of the letters a US keyboard does not have got lost, even
    on an idle machine. On Wayland some letters and signs were Backspace or Escape
    to Chromium."""
    app = launch(kind)
    r = ready(app)
    x, y, w, h = app.geom()["text-field"]
    wx, wy = app.window_pos()
    cx, cy = wx + x + w / 2, wy + y + h / 2
    target = aiming.control_at(r.targets, cx, cy)
    deadline = time.monotonic() + 3.0
    while target is None and time.monotonic() < deadline:
        time.sleep(0.15)
        target = aiming.control_at(read_window(r.window).targets, cx, cy)
    assert target is not None, f"text-field control not found at ({cx:.0f},{cy:.0f})"
    hands.pointing.number([target])
    hands.say("1")
    time.sleep(0.3)
    text = lambda: ([""] + [e["text"] for e in app.log() if e["widget"] == "text-field" and e["event"] == "changed"])[-1]
    lines = ["Zoë, Żółć and Яна. "] * 6 + ["Съешь же ещё этих мягких французских булок, да выпей чаю. ", "Ελληνικά, עברית, 日本語、中文 — “fin”. ", "--help & (x+y)*[z]={1|2}?;:'\"<>,@#$%^`\\! ok."]
    for i, line in enumerate(lines, 1):
        hands.post([OSEvent("unicode", text=line)])
        end = time.monotonic() + 5
        while text().count(".") < i and time.monotonic() < end:
            time.sleep(0.05)
    time.sleep(0.2)
    assert text().rstrip() == "".join(lines).rstrip()


@pytest.mark.skipif(SESSION != "sway", reason="Wayland session only")
def test_the_first_letter_is_never_lost(launch, hands):
    """Each piece of text comes from a new virtual keyboard. On a busy machine Qt
    missed its first letter about three times in a hundred."""
    app = launch("qt")
    r = ready(app)
    x, y, w, h = app.geom()["text-field"]
    wx, wy = app.window_pos()
    cx, cy = wx + x + w / 2, wy + y + h / 2
    target = aiming.control_at(r.targets, cx, cy)
    deadline = time.monotonic() + 3.0
    while target is None and time.monotonic() < deadline:
        time.sleep(0.15)
        target = aiming.control_at(read_window(r.window).targets, cx, cy)
    assert target is not None, f"text-field control not found at ({cx:.0f},{cy:.0f})"
    hands.pointing.number([target])
    hands.say("1")
    time.sleep(0.3)
    busy = [subprocess.Popen(["sh", "-c", "while :; do :; done"]) for _ in range(2 * len(os.sched_getaffinity(0)))]
    try:
        for i in range(60):
            assert try_local_command("press backspace" if i % 2 else "select all", hands.backend, dry_run=False).matched
            before = len(app.log())
            hands.post([OSEvent("unicode", text="Wrong words.")])
            app.wait_for(lambda: any(e.get("text", "").endswith("words.") for e in app.log()[before:]), timeout=5)
            typed = [e["text"] for e in app.log()[before:] if e["event"] == "changed" and e["text"]]
            assert typed[-1].endswith("Wrong words."), f"round {i}: {typed[-1][-14:]!r}"
    finally:
        for p in busy:
            p.kill()


class Planner:
    """A model that reads the numbered list and answers with a number from it."""

    name, supports_images, supports_audio_in = "planner", True, False

    def __init__(self, *replies):
        from tandem.providers.base import StreamTiming

        self.replies, self.timing, self.seen = list(replies), StreamTiming(), []

    async def stream(self, messages, *, images=(), tools=(), max_tokens=0):
        import re

        self.seen.append(messages[1].content)
        reply = self.replies.pop(0) if self.replies else 'done "ok"\n'
        number = lambda m: re.search(rf'^#(\d+) [^"]*"{m.group(1)}"', self.seen[-1], re.M | re.I).group(1)
        yield re.sub(r"<(.*?)>", lambda m: "#" + number(m), reply)


def plan_and_act(hands, planner, before_click=None, **limits):
    """The planner loop on the real desktop, from the list to the click."""
    import asyncio

    from tandem.brain import Brain, BrainConfig
    from tandem.brain.controls import Controls
    from tandem.capture.displays import pick_display
    from tandem.capture.ring import FrameRing
    from tandem.decide.fake import FakeDecider
    from tandem.safety.gate import SafetyGate
    from tandem.safety.killswitch import KillSwitch
    from tandem.types import Frame

    clock, ring, ks, screen = SessionClock(), FrameRing(), KillSwitch(), pick_display(0)
    small = 0.7  # the model never sees the screen at full size
    ring.push(Frame(b"", round(screen.width_pt * small), round(screen.height_pt * small), clock.now(), display=screen))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    controls = Controls()
    if before_click is not None:
        place = controls.place
        controls.place = lambda cmd, frame: (before_click(), place(cmd, frame))[1]
    brain = Brain(
        provider=planner, decider=decider, ring=ring, executor=Executor(hands.backend, clock, ks, live=True), clock=clock,
        gate=SafetyGate(decider, live=True), killswitch=ks, printer=lambda m: None, controls=controls,
        config=BrainConfig(max_turns=3, dry_run=False, app_response_timeout_s=0.1, replan_check=False,
                           early_done_threshold=None, verify_done=False),
    )
    return asyncio.run(brain.run("test"))


@pytest.mark.parametrize("kind", KINDS)
def test_the_planner_clicks_by_number(launch, hands, kind):
    app = launch(kind)
    ready(app)
    for i in (1, 7, 12):
        mark = len(app.log())
        plan_and_act(hands, Planner(f"click <Button {i}>\n"))
        expect(app, mark, f"btn-{i:02d}")


@pytest.mark.parametrize("kind", KINDS)
def test_the_planner_click_follows_a_window_that_moved(launch, hands, kind):
    app = launch(kind)
    ready(app)
    x, y = app.window_pos()

    def nudge():
        app.move(x + 137, y + 61)
        time.sleep(0.3)

    mark = len(app.log())
    plan_and_act(hands, Planner("click <Button 5>\n"), before_click=nudge)
    expect(app, mark, "btn-05")


@pytest.mark.parametrize("kind", KINDS)
def test_the_planner_does_not_click_or_type_into_another_window(launch, hands, kind):
    first = launch(kind)
    ready(first)
    other = []

    def switch():
        if not other:
            other.append(launch(kind))
            ready(other[0])

    planner = Planner('click <Button 5>\ntype "hello"\n')
    plan_and_act(hands, planner, before_click=switch)
    time.sleep(0.4)
    assert hits(first, 0) == [] and hits(other[0], 0) == []
    assert not [e for e in other[0].log() if e["widget"] == "text-field" and e.get("text")]
    assert "Use the new list" in planner.seen[1]


@pytest.mark.parametrize("kind", KINDS)
def test_the_planner_types_at_the_end_of_a_field(launch, hands, kind):
    app = launch(kind)
    r = ready(app)
    x, y, w, h = app.geom()["text-field"]
    wx, wy = app.window_pos()
    field = aiming.control_at(r.targets, wx + x + w / 2, wy + y + h / 2)
    text = lambda: ([""] + [e["text"] for e in app.log() if e["widget"] == "text-field" and e["event"] == "changed"])[-1]
    long = "a long line of words that reaches past the middle of the field "
    write = lambda words: plan_and_act(hands, Planner(f'type <{field.name}> "{words}"\n'))
    write(long)
    app.wait_for(lambda: text() == long, timeout=8)
    if SESSION == "sway" and kind == "gtk3":
        return  # GTK3 ignores End from wtype, like Backspace above
    write("and its end")
    app.wait_for(lambda: text() == long + "and its end", timeout=8)


@pytest.mark.parametrize("kind", KINDS)
def test_scrolling_moves_the_list_down_and_back(launch, hands, kind):
    app = launch(kind)
    ready(app)
    top = lambda: app.geom()["row-00"][1]
    x, y, w, h = app.geom()["list"]
    wx, wy = app.window_pos()
    hands.backend._move_cursor(wx + x + w / 2, wy + y + h / 2)
    start = top()
    assert try_local_command("scroll down", hands.backend, dry_run=False).matched
    app.wait_for(lambda: top() < start - 20, timeout=5)
    time.sleep(0.5)
    for _ in range(3):
        assert try_local_command("scroll up", hands.backend, dry_run=False).matched
    app.wait_for(lambda: abs(top() - start) <= 1, timeout=5)


@pytest.mark.parametrize("kind", KINDS)
def test_a_ticked_checkbox_counts_as_a_change_and_a_moved_pointer_does_not(launch, hands, kind):
    from tandem.capture.backends import make_backend
    from tandem.capture.displays import pick_display
    from tandem.capture.gate import ChangeGate

    app = launch(kind)
    r = ready(app)
    screen, camera, gate = pick_display(0), make_backend(), ChangeGate()
    look = lambda: gate.check(camera.grab(screen, 1280), time.monotonic())[1]
    box = next((t for t in r.targets if "enable option" in t.name.lower()), None)
    assert box, f"no checkbox in {r}"
    hands.backend._move_cursor(r.window.x + 3, r.window.y + r.window.h - 3)
    time.sleep(0.5)
    look()
    hands.backend._move_cursor(r.window.x + 40, r.window.y + r.window.h - 3)
    time.sleep(0.4)
    assert not look(), f"only the pointer moved: {gate.box}"
    hands.pointing.number([box])
    mark = len(app.log())
    hands.say("1")
    app.wait_for(lambda: [e for e in app.log()[mark:] if e["widget"] == "checkbox"], timeout=5)
    end = time.monotonic() + 3
    while not (seen := look()) and time.monotonic() < end:
        time.sleep(0.1)
    assert seen, "the tick was not noticed"


@x11_only
def test_overlay_is_visible_and_clicks_go_through_it(launch, hands, tmp_path):
    from PIL import Image, ImageChops
    from tandem.ui.marks import Marks

    app = launch("gtk3")
    r = ready(app)
    shot = lambda name: subprocess.run(["import", "-window", "root", str(tmp_path / name)], check=True, env=dict(os.environ))
    marks = Marks()
    try:
        shot("before.png")
        hands.pointing.show = marks.show
        hands.say("show numbers")
        time.sleep(1.5)
        shot("during.png")
        before, during = (Image.open(tmp_path / n).convert("RGB") for n in ("before.png", "during.png"))
        t = next(t for t in r.targets if t.name == "Button 3")
        box = tuple(int(v) for v in (t.x - 2, t.y - 2, t.x + 26, t.y + 22))
        assert ImageChops.difference(before.crop(box), during.crop(box)).getbbox(), "no label on Button 3"
        x, y, w, h = (int(v) for v in (r.window.x, r.window.y, r.window.w, r.window.h))
        window = (x, y, x + w, y + h)
        changed = ImageChops.difference(before.crop(window), during.crop(window)).convert("L").point(lambda v: 255 if v > 8 else 0)
        covered = changed.histogram()[255] / (w * h)
        assert 0 < covered < 0.15, f"the overlay hides {covered:.0%} of the window"
        assert active_window_info().title == r.window.title, "the overlay took the focus"
        mark = len(app.log())
        hands.backend._move_cursor(*t.center)
        for d in (True, False):
            hands.backend._emit_button("left", d)
        expect(app, mark, "btn-03")
        log_dir = os.environ.get("TANDEM_E2E_LOG_DIR")
        if log_dir:
            during.save(os.path.join(log_dir, "overlay.png"))
            hands.say("show grid")
            time.sleep(0.5)
            shot("grid.png")
            Image.open(tmp_path / "grid.png").save(os.path.join(log_dir, "grid.png"))
    finally:
        marks.close()
