"""Voice control with spoken commands.

`speech/` holds 29 phrases in two ElevenLabs voices. `speech/transcripts.json` is what the
offline recogniser really wrote for them, punctuation and digits included, so
these tests do not depend on anyone's idea of what it might write. The tests
that need the recogniser itself are skipped where it is not installed.
"""
import asyncio
import json
from pathlib import Path
import time
import wave

import pytest

from tandem.audio.listener import CHUNK_MS, RATE, Listener
from tandem.audio.stt import ParakeetLocalTranscription
from tandem.handsfree import HELP_TOPICS, HandsFree
from tandem.local_commands import try_local_command
from tandem.act import DryRunBackend

SPEECH = Path(__file__).parent / "speech"
WROTE = json.loads((SPEECH / "transcripts.json").read_text())
VOICES = ("a", "b")
SILENCE = b"\0" * (RATE * CHUNK_MS // 1000 * 2)

needs_model = pytest.mark.skipif(
    not ParakeetLocalTranscription.is_available(), reason="offline speech model not installed (tandem voice-setup)"
)

NEWS = "and-coming-up-after-the-break-wake-up-to"
CHAT = "so-i-told-him-yes-we-can-stop-by-the-sto"


def wrote(phrase):
    return [WROTE[f"{phrase}.{v}.wav"] for v in VOICES]


@pytest.mark.parametrize(
    "phrase, kind, count",
    [
        ("stop", "stop", 1), ("stop-it", "stop", 1), ("tandem-stop", "stop", 1), ("cancel", "stop", 1),
        ("go-to-sleep", "sleep", 1), ("what-can-i-say", "help", 1), ("again", "repeat", 1),
        ("do-that-three-times", "repeat", 3), ("scratch-that", "scratch", 1), ("start-scrolling-down", "scroll", 1),
        ("click-seven", "command", 1), ("seven", "command", 1), ("undo-that", "command", 1),
    ],
)
def test_phrases_mean_what_they_say(phrase, kind, count):
    for text in wrote(phrase):
        intent = HandsFree().route(text)
        assert (intent.kind, intent.count) == (kind, count), text


def test_only_a_deliberate_phrase_approves():
    for phrase, kind in [("confirm", "yes"), ("yes-i-am-sure", "yes"), ("no", "no"), ("cancel", "no"), ("stop", "stop")]:
        for text in wrote(phrase):
            got = HandsFree().route(text, busy=True, confirming=True).kind
            assert got == kind or (kind == "stop" and got == "no"), text
    for phrase in ("yes", CHAT, NEWS, "again", "seven"):  # a bare "yes" is said to other people all day
        for text in wrote(phrase):
            assert HandsFree().route(text, busy=True, confirming=True).kind != "yes", text


def test_talk_in_the_room_does_nothing_while_busy_or_asleep():
    for phrase in (NEWS, CHAT, "yes", "scroll-down"):
        for text in wrote(phrase):
            assert HandsFree().route(text, busy=True).kind == "ignore", text
            assert HandsFree(asleep=True).route(text).kind == "ignore", text
    for text in wrote("wake-up"):
        assert HandsFree(asleep=True).route(text).kind == "wake", text
    for text in wrote("tandem-open-youtube"):  # its name redirects it
        assert HandsFree().route(text, busy=True).kind == "command", text


def test_dictation_types_everything_but_its_own_words():
    h = HandsFree(dictating=True)
    for phrase in (CHAT, NEWS, "again", "scroll-down", "yes", "confirm", "wake-up"):
        for text in wrote(phrase):
            assert (h.route(text).kind, h.route(text).text) == ("type", text)
    for text in wrote("scratch-that"):
        assert h.route(text).kind == "scratch"
    for text in wrote("stop"):
        assert h.route(text).kind == "end_dictation"


def test_every_phrase_in_the_help_does_something(monkeypatch):
    """Whatever the help tells people to say must be understood without a model."""
    from tandem import open_target, pointing
    from tandem.pointing import Pointing
    from tandem.types import DisplayGeometry

    # "open files" needs a file manager, which a build machine does not have.
    monkeypatch.setattr(open_target.shutil, "which", lambda name, *a, **k: f"/usr/bin/{name}")
    monkeypatch.setattr(pointing, "pick_display", lambda index: DisplayGeometry(0, 0, 0, 1920, 1080, 1.0))

    not_alone = {"mark, then drag", "Tandem, open my mail instead", "confirm", "no"}
    for title, phrases in HELP_TOPICS:
        for said in phrases:
            if said in not_alone:
                continue
            asleep = said == "wake up"
            intent = HandsFree(asleep=asleep).route(said, scrolling=said in {"faster", "slower"})
            if intent.kind != "command":
                assert intent.kind != "ignore", (title, said)
                continue
            if try_local_command(intent.text, DryRunBackend(), dry_run=True).matched:
                continue
            from tandem.act.atspi import Reading, Target

            seen = [Target("button", n, 10.0 * i, 0, 9, 9) for i, n in enumerate(["Save", *"bcdefgh"])]
            p = Pointing(lambda style, marks: None, read=lambda: Reading(seen), refind=lambda t, w: t, window=lambda: object())
            if said not in {"click Save", "show numbers", "show grid", "always show numbers"}:
                p.numbers = seen
            if title == "Click anywhere" and said != "show grid":
                p.plan("show grid")
            assert p.plan(intent.text) is not None, (title, said)


# ------------------------------------------------------------- with the model
def clip(name):
    with wave.open(str(SPEECH / name)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2)
        return w.readframes(w.getnframes())


class FakeMic:
    """Plays clips into the listener a little faster than real time, with silence between them."""

    def __init__(self):
        self.waiting = []

    def say(self, phrase, voice="a"):
        pcm = clip(f"{phrase}.{voice}.wav")
        self.waiting += [pcm[i : i + len(SILENCE)].ljust(len(SILENCE), b"\0") for i in range(0, len(pcm), len(SILENCE))]
        self.waiting += [SILENCE] * 45

    async def __call__(self, rate, chunk_ms):
        assert (rate, chunk_ms) == (RATE, CHUNK_MS)
        while True:
            yield (self.waiting.pop(0) if self.waiting else SILENCE), RATE
            await asyncio.sleep(0.004)


@pytest.fixture
def app(monkeypatch):
    pytest.importorskip("tandem.ui.qt")
    P = ParakeetLocalTranscription
    from tandem.ui import engine as mod
    from tandem.ui.secrets import default_ui_prefs

    mic = FakeMic()
    real = mod.Listener
    monkeypatch.setattr(mod, "Listener", lambda *a, **kw: real(*a, mic=mic, **kw))
    monkeypatch.setattr(mod.TandemEngine, "_start_monitor", lambda self: None)
    monkeypatch.setattr(mod, "active_window_info", lambda: None)
    monkeypatch.setattr(mod, "system_audio_playing", lambda: False)
    drawn = []
    monkeypatch.setattr(mod.Marks, "show", lambda self, style, marks: drawn.append((style, marks)))
    e = mod.TandemEngine({**default_ui_prefs(), "stt": "parakeet:local", "mode": "dry-run", "speak_replies": False})
    log = []
    e._write_app_log = log.append
    emit = lambda name: getattr(e, name)
    for name in ("log_line", "state_changed", "say_received", "confirm_needed", "transcript_updated"):
        emit(name).connect(lambda *a, n=name: log.append((n, *a)), mod_direct())
    e.mic, e.seen, e.drawn = mic, log, drawn
    e.toggle_voice(True)
    yield e
    e.shutdown()
    P._shared.clear()


def mod_direct():
    from tandem.ui.qt import Qt

    return Qt.ConnectionType.DirectConnection


def until(check, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return time.monotonic()
        time.sleep(0.01)
    raise AssertionError("timed out")


def lines(e, name="log_line"):
    return [x[1] for x in e.seen if isinstance(x, tuple) and x[0] == name]


def heard(e, n):
    until(lambda: len(lines(e, "transcript_updated")) >= n, 15)


@needs_model
@pytest.mark.parametrize("voice", VOICES)
def test_spoken_stop_ends_a_running_task(app, voice):
    app.mic.say("start-scrolling-down", voice)
    until(lambda: app._scroll_speed is not None, 20)
    app.mic.say(CHAT, voice)  # contains the word "stop"
    heard(app, 2)
    time.sleep(0.2)
    assert app._busy, "talk in the room stopped the task"
    app.mic.say("stop", voice)
    until(lambda: not app._busy)
    assert "Stopped." in lines(app, "say_received")
    assert app._voice_on, "stop must not turn off the microphone"


@needs_model
def test_sleep_ignores_and_forgets_the_room_until_woken(app):
    app.mic.say("go-to-sleep")
    until(lambda: app._handsfree.asleep, 20)
    before = len(app.seen)
    for phrase in (NEWS, CHAT, "scroll-down", "stop"):
        app.mic.say(phrase)
    until(lambda: not app.mic.waiting)
    time.sleep(1.0)
    assert app._handsfree.asleep
    told = [x for x in app.seen[before:] if "asleep" not in str(x).lower()]
    assert told == [], "nothing said in the room may be shown or logged while asleep"
    app.mic.say("wake-up")
    until(lambda: not app._handsfree.asleep)
    app.mic.say("scroll-down")
    until(lambda: any("scroll down" in x for x in lines(app)))


@needs_model
@pytest.mark.parametrize("answer, clicked", [("confirm", True), ("no", False), ("yes", None), (CHAT, None)])
def test_risky_click_waits_for_a_spoken_answer(app, answer, clicked):
    from tandem.act.atspi import Reading, Target

    target = Target("button", "Delete account", 100, 100, 80, 20)
    app._pointing.read = lambda: Reading([target])
    app._pointing.refind = lambda t, w: t
    app._pointing.window = lambda: object()
    app.run_text("click delete account")
    until(lambda: app._confirm_futs)
    app.mic.say(answer)
    heard(app, 1)
    if clicked is None:
        time.sleep(0.3)
        assert app._confirm_futs, "that was not an answer"
        app.mic.say("no")
    until(lambda: not app._busy)
    assert any(x.startswith("Instant") and "clicked Delete account" in x for x in lines(app)) is bool(clicked)


@needs_model
def test_numbers_then_a_number_then_again(app):
    from tandem.act.atspi import Reading, Target

    targets = [Target("button", f"Thing {i}", 50 * i, 10, 40, 20) for i in range(1, 9)]
    app._pointing.read = lambda: Reading(targets)
    app._pointing.refind = lambda t, w: t
    app._pointing.window = lambda: object()
    app.mic.say("show-numbers")
    until(lambda: app._pointing.numbers, 20)
    assert app.drawn[-1][1][6] == (7, (350, 10, 40, 20))
    app.mic.say("seven", "b")
    until(lambda: sum("clicked Thing 7" in x for x in lines(app)) == 1)
    until(lambda: not app._busy)
    app.mic.say("again")
    until(lambda: sum("clicked Thing 7" in x for x in lines(app)) == 2)


@needs_model
def test_stop_is_understood_quickly(app):
    """From the end of the word to the task being over, in audio time plus work time."""
    app.mic.say("start-scrolling-down")
    until(lambda: app._scroll_speed is not None, 20)
    t0 = time.monotonic()
    app.mic.say("stop")
    played = len(clip("stop.a.wav")) / 2 / RATE
    until(lambda: not app._busy)
    # The clip is played faster than real time, so this is the work left over.
    assert time.monotonic() - t0 < played + 1.5


@needs_model
def test_single_words_survive_the_voice_detector():
    """Clips that came back empty when the whole closing pause was sent along,
    or that did so with a little noise in the room."""
    import array
    import random

    from tandem.handsfree import parse_number

    async def main():
        stt, wrong, asked = ParakeetLocalTranscription(), [], 0
        try:
            for path in sorted((SPEECH / "numbers").glob("*.wav")):
                want = parse_number(path.name.split(".")[0].replace("-", " "))
                for noise in (0, 40, 100):  # about -58 and -50 dBFS
                    rng = random.Random(noise)
                    samples = array.array("h", bytes(SILENCE * 25) + clip(f"numbers/{path.name}") + SILENCE * 45)
                    if noise:
                        samples = array.array("h", (max(-32768, min(32767, int(s + rng.gauss(0, noise)))) for s in samples))
                    pcm, ear = samples.tobytes(), Listener(lambda: stt, None)
                    for i in range(0, len(pcm) - len(SILENCE) + 1, len(SILENCE)):
                        ear.feed(pcm[i : i + len(SILENCE)])
                    heard = " ".join([await stt.transcribe(*ear._q.get_nowait()[:2]) for _ in range(ear._q.qsize())])
                    asked += 1
                    if parse_number(heard) != want:
                        wrong.append((path.name, noise, heard))
        finally:
            stt.close()
        return wrong, asked

    wrong, asked = asyncio.run(main())
    assert asked >= 42
    assert len(wrong) <= asked // 20, wrong


# ---------------------------------------------------------- the microphone
def test_microphone_that_goes_away_comes_back():
    opened, problems, texts = [], [], []

    class STT:
        name = "x"

        async def transcribe(self, pcm, rate):
            return "stop"

    async def mic(rate, chunk_ms):
        opened.append(1)
        if len(opened) == 1:
            yield SILENCE, RATE
            raise OSError("unplugged")
        if len(opened) == 2:
            return
        pcm = clip("stop.a.wav")
        for i in range(0, len(pcm) - len(SILENCE), len(SILENCE)):
            yield pcm[i : i + len(SILENCE)], RATE
        while True:
            yield SILENCE, RATE
            await asyncio.sleep(0.001)

    async def main():
        async def on_text(t):
            texts.append(t)

        task = asyncio.create_task(Listener(STT, on_text, mic=mic, on_problem=problems.append).run(retry_s=0.01))
        for _ in range(300):
            await asyncio.sleep(0.01)
            if texts:
                break
        task.cancel()

    asyncio.run(main())
    assert texts == ["stop"] and len(opened) == 3
    assert "unplugged" in problems[0]
