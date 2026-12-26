"""The person must always win: stop, taking over, sleeping, and what "again" means.

These run the real engine in Drive mode with a backend that only records, and
the spoken commands from `test_handsfree`.
"""
import array
import asyncio
import threading
import time

import pytest

from tandem.act import DryRunBackend
from tandem.act.atspi import Reading, Target
from tandem.act.events import OSEvent
from tandem.act.executor import Executor, Stoppable, Stopped
from tandem.audio.listener import RATE, Listener
from tandem.audio.sources import pcm_rms
from tandem.audio.stt import ParakeetLocalTranscription
from tandem.clock import SessionClock
from tandem.pointing import match_name
from tandem.types import DisplayGeometry, Frame

from test_handsfree import SILENCE, FakeMic, clip, lines, mod_direct, needs_model, until


class Hands(DryRunBackend):
    """Takes as long per event as starting xdotool does."""

    name = "recorder"
    slow = True

    def post(self, e):
        time.sleep(0.02)
        super().post(e)

    def count(self, kind, key=None):
        return sum(e.kind == kind and (key is None or e.key == key) for e in self.posted)


@pytest.fixture
def app(monkeypatch):
    pytest.importorskip("tandem.ui.qt")
    from tandem.ui import engine as mod
    from tandem.ui.secrets import default_ui_prefs

    class Monitor:
        error = None

        def __init__(self, killswitch, on_user_input, on_kill):
            self.user = on_user_input

        def start(self):
            return self

        def stop(self):
            pass

        def idle_for(self):
            return 99.0

    hands, mic = Hands(), FakeMic()
    mic.chunk_ms = None
    real = mod.Listener
    monkeypatch.setattr(mod, "Listener", lambda *a, **kw: real(*a, mic=mic, **kw))
    monkeypatch.setattr(mod, "UserInputMonitor", Monitor)
    monkeypatch.setattr(mod, "make_live_backend", lambda: hands)
    monkeypatch.setattr(mod, "active_window_info", lambda: None)
    monkeypatch.setattr(mod, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(mod, "focus_last_window", lambda: None)
    monkeypatch.setattr(mod, "system_audio_playing", lambda: False)
    monkeypatch.setattr(mod.Marks, "show", lambda self, style, marks: None)
    prefs = {**default_ui_prefs(), "stt": "parakeet:local", "mode": "drive", "speak_replies": False, "live_provider": "fake:x"}
    e = mod.TandemEngine(prefs)
    e.seen, e.hands, e.mic, e.mod = [], hands, mic, mod
    e._write_app_log = lambda line: None
    for name in ("log_line", "state_changed", "say_received"):
        getattr(e, name).connect(lambda *a, n=name: e.seen.append((n, *a)), mod_direct())
    button = Target("button", "Next page", 100, 100, 80, 20)
    e._pointing.read = lambda: Reading([button])
    e._pointing.refind = lambda t, w: t
    e._pointing.window = lambda: object()
    e.hear = lambda text: asyncio.run_coroutine_threadsafe(e._on_heard(text), e._loop).result(10)
    e.idle = lambda: until(lambda: not e._busy)
    yield e
    e.shutdown()
    ParakeetLocalTranscription._shared.clear()


# ----------------------------------------------------------------------- stop
def test_stop_ends_a_repeated_key_and_a_new_command_does_not_revive_it(app):
    app.hear("press down 20 times")
    until(lambda: app.hands.count("key_down", "down") >= 2)
    app.hear("stop")
    app.hear("press a")  # switches the kill switch back on straight away
    app.idle()
    time.sleep(0.3)
    downs = app.hands.count("key_down", "down")
    assert downs < 8
    assert app.hands.count("key_up", "down") == downs, "a key was left held down"
    assert app.hands.count("key_down", "a") == 1


def test_an_interrupted_action_lets_go_of_what_it_holds():
    backend, stop = DryRunBackend(), threading.Event()
    hands = Stoppable(backend, stop.is_set)
    hands.post(OSEvent("key_down", key="ctrl"))
    hands.post(OSEvent("key_down", key="x"))
    stop.set()
    with pytest.raises(Stopped):
        hands.post(OSEvent("key_down", key="y"))
    assert [(e.kind, e.key) for e in backend.posted[2:]] == [("key_up", "x"), ("key_up", "ctrl")]


def test_a_slow_backend_does_not_make_tandem_deaf():
    """Posting must leave the loop free, or "stop" is heard only at the end."""

    async def main():
        hands, turns = Hands(), 0
        ex = Executor(hands, SessionClock(), live=True)
        job = asyncio.create_task(ex.post([OSEvent("mouse_down", 0, 0), *[OSEvent("mouse_drag", i, i) for i in range(30)]]))
        while not job.done() and turns < 20:
            await asyncio.sleep(0.01)
            turns += 1
        assert turns == 20
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        assert hands.posted[-1].kind == "mouse_up" and len(hands.posted) < 30

    asyncio.run(main())


@pytest.mark.parametrize("said", ["start scrolling down", "press down 20 times", "do that 20 times"])
def test_taking_the_mouse_ends_local_actions(app, said):
    if said.startswith("do that"):
        app.hear("press down")
        app.idle()
    app.hear(said)
    until(lambda: len(app.hands.posted) >= 6)
    time.sleep(0.3)
    assert app._busy
    app._monitor.user("mouse_move")
    app.idle()
    posted = len(app.hands.posted)
    time.sleep(0.2)
    assert len(app.hands.posted) == posted
    assert lines(app, "state_changed")[-1] == "Paused"
    assert any(x.startswith("Stopped: you took over") for x in lines(app))


def test_reaching_for_the_answer_buttons_is_not_taking_over(app):
    app._pointing.read = lambda: Reading([Target("button", "Delete account", 0, 0, 80, 20)])
    app.hear("click delete account")
    until(lambda: app._confirm_futs)
    time.sleep(0.3)
    app._monitor.user("mouse_move")
    app.hear("confirm")
    app.idle()
    assert app.hands.count("mouse_down") == 1


def test_an_answer_gives_the_focus_back_before_acting(app, monkeypatch):
    order = []
    monkeypatch.setattr(app.mod, "focus_last_window", lambda: order.append(len(app.hands.posted)))
    app.hear("type sudo rm -rf /")
    until(lambda: app._confirm_futs)
    app.hear("confirm")
    app.idle()
    assert order == [0, 0] and app.hands.count("unicode") == 1


# -------------------------------------------------------------- being heard
@pytest.mark.parametrize("voice", ["a", "b"])
@pytest.mark.parametrize("patience", [900, 2500])
def test_a_quiet_word_is_heard_however_long_the_pause(voice, patience):
    """The level used to be averaged over the closing pause too."""
    loud = array.array("h", clip(f"stop.{voice}.wav"))
    softer = 0.014 / pcm_rms(loud.tobytes())  # just over the level the voice detector opens at
    ear = Listener(lambda: None, None, end_silence_ms=lambda: patience)
    pcm = bytes(SILENCE * 25) + array.array("h", (int(s * softer) for s in loud)).tobytes() + SILENCE * 100
    for i in range(0, len(pcm) - len(SILENCE) + 1, len(SILENCE)):
        ear.feed(pcm[i : i + len(SILENCE)])
    assert ear._q.qsize() == 1


def test_a_click_of_the_tongue_is_not_a_word():
    ear = Listener(lambda: None, None, end_silence_ms=lambda: 900)
    pop = array.array("h", [12000, -12000] * (RATE // 50)).tobytes()  # 40 ms
    pcm = bytes(SILENCE * 25) + pop + SILENCE * 60
    for i in range(0, len(pcm) - len(SILENCE) + 1, len(SILENCE)):
        ear.feed(pcm[i : i + len(SILENCE)])
    assert ear._q.empty()


def test_stop_gets_through_while_tandem_is_talking(app):
    interrupt = lambda text: asyncio.run_coroutine_threadsafe(app._on_interrupt(text), app._loop).result(10)
    app.hear("start scrolling down")
    until(lambda: app._scroll_speed is not None)
    app._speaker.text = "Opening your mail."
    interrupt("opening your")
    assert app._busy
    interrupt("opening your mail. Stop.")
    app.idle()
    app.hear("start scrolling down")
    until(lambda: app._scroll_speed is not None)
    app._speaker.text = 'Until then, say "stop".'  # its own voice must not stop it
    interrupt("Until then, say stop.")
    assert app._busy
    app.hear("stop")


# ------------------------------------------------------ what "again" repeats
def test_again_repeats_the_last_thing_not_an_older_click(app):
    app.hear("click next page")
    app.idle()
    app._handsfree.dictating = True
    app.hear("hello")
    app.idle()
    app._handsfree.dictating = False
    app.hear("do that twice")
    app.idle()
    assert app.hands.count("mouse_down") == 1
    assert [e.text for e in app.hands.posted if e.kind == "unicode"] == ["hello", " hello", " hello"]
    app.hear("scratch that")
    app.idle()
    app.hear("again")
    app.idle()
    assert app.hands.count("mouse_down") == 1 and app.hands.count("unicode") == 3
    assert "There is nothing to repeat yet." in lines(app, "say_received")


def test_scratch_that_does_nothing_after_a_click(app):
    """The caret may be in the middle of something the user wrote."""
    app.hear("type hello")
    app.idle()
    app.hear("click next page")
    app.idle()
    before = len(app.hands.posted)
    app.hear("scratch that")
    app.idle()
    assert len(app.hands.posted) == before


def test_save_never_presses_dont_save():
    targets = [Target("button", n, 0, 0, 9, 9) for n in ("Don't Save", "Close without saving", "Cancel")]
    assert match_name(targets, "save") == []
    assert [t.name for t in match_name(targets, "don't save")] == ["Don't Save"]


def test_the_log_file_gets_no_dictated_words(app):
    app._handsfree.dictating = True
    app.hear("my secret is swordfish")
    app.idle()
    app._handsfree.dictating = False
    app.hear("type swordfish")
    app.idle()
    assert app.hands.count("unicode") == 2
    assert not [x for x in lines(app) if "swordfish" in x]


# ---------------------------------------------------------------------- sleep
def test_it_does_not_fall_asleep_when_it_could_not_be_woken(app, monkeypatch):
    class Broken:
        async def warm(self):
            raise RuntimeError("no model")

    monkeypatch.setattr(app, "_local_stt", lambda: Broken())
    app._voice_on = True
    app.hear("go to sleep")
    assert not app._handsfree.asleep
    app._voice_on = False


# ------------------------------------------------------------------ Live mode
@pytest.fixture
def live(app, monkeypatch):
    """Live mode with a scripted model in place of the paid one."""
    import tandem.live
    from tandem.live.fake import FakeLiveBackend

    act = lambda key: [("act", {"lines": [f"press {key}"]})]
    model = FakeLiveBackend(script=[act("a"), act("b"), act("c")], silence_ms=300, think_s=1.6)

    class Screen:
        def __init__(self, backend, display, clock, ring, **kw):
            self.ring = ring

        def start(self):
            self.ring.push(Frame(b"", 100, 100, 0.0))

        def stop(self):
            pass

    async def microphone(rate, chunk_ms):
        async for chunk in app.mic(RATE, 30):
            yield chunk

    monkeypatch.setattr(tandem.live, "make_backend", lambda *a, **kw: model)
    monkeypatch.setattr(app.mod, "make_backend", lambda *a: None)
    monkeypatch.setattr(app.mod, "Capturer", Screen)
    monkeypatch.setattr(app.mod, "pick_display", lambda i: DisplayGeometry(0, 0, 0, 100, 100, 1.0))
    monkeypatch.setattr(app.mod, "mic_chunks", microphone)
    app.model = model
    app.toggle_live(True)
    until(lambda: any("Live mode ON" in x for x in lines(app)))
    return app


class SlowEar:
    """An offline speech model that takes a moment to load, as on a slow computer."""

    name, ready, broken = "slow", False, False

    async def warm(self):
        await asyncio.sleep(0.5)
        if self.broken:
            raise RuntimeError("no model")
        self.ready = True


@pytest.fixture(params=["works", "broken"])
def ear(request, app, monkeypatch):
    from tandem.live.fake import FakeLiveBackend

    ear = SlowEar()
    ear.broken = request.param == "broken"
    ear.ready_when_live_began = []
    connect = FakeLiveBackend.connect

    async def connecting(self, system, tools):
        ear.ready_when_live_began.append(ear.ready)
        await connect(self, system, tools)

    monkeypatch.setattr(FakeLiveBackend, "connect", connecting)
    monkeypatch.setattr(app, "_local_stt", lambda: ear)
    return ear


def test_live_mode_cannot_act_before_it_can_hear_stop(ear, live):
    assert live._live_on
    if ear.broken:
        assert any("did not load" in x for x in lines(live)), "nobody was told that a spoken stop will not work"
    else:
        assert ear.ready_when_live_began == [True]


@needs_model
def test_live_mode_stays_still_after_stop_until_spoken_to(live):
    live.mic.say("scroll-down")
    until(lambda: live.hands.count("key_down", "a") == 1, 20)
    live.mic.say("stop")  # the model hears it too, and answers by doing something
    until(lambda: len(live.model.results) == 2, 20)
    assert "said stop" in str(live.model.results[1]) and live.hands.count("key_down", "b") == 0
    assert live._live_on
    live.mic.say("scroll-down")
    until(lambda: live.hands.count("key_down", "c") == 1, 20)


@needs_model
def test_go_to_sleep_leaves_live_mode(live):
    """Live mode streams the room to its provider. Asleep must not."""
    live.mic.say("go-to-sleep")
    until(lambda: live._handsfree.asleep, 20)
    assert not live._live_on and live._voice_on
    live.mic.say("wake-up")
    until(lambda: not live._handsfree.asleep, 20)
