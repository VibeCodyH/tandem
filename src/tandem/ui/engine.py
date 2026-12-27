"""Background async engine connecting the PyQt6 UI to Tandem's Brain, Voice
pipeline, Live mode, Local commands, Linux input backend, and KillSwitch."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import os
import re
import sys
from pathlib import Path
import threading
import time
from typing import Any
import unicodedata

from .marks import Marks
from .qt import QObject, Signal

from ..act import DryRunBackend, make_live_backend
from ..act import ax as ax_actions
from ..act.events import HeldState, OSEvent, plan_events
from ..act.aim import aim, intended_control
from ..act.ax import active_window, element_chain, focused_selection_info, query_actionable_elements, read_document_texts
from ..act.executor import Executor, Stoppable, Stopped
from ..act.history import ActionHistory, CheckpointLedger
from ..act.interrupt import UserInputMonitor
from ..act.mapping import Mapping
from ..act.ocr import read_window_ocr
from ..act.atspi import read_window as read_controls_window
from ..act.ax import press as ax_press
from ..routines import RoutineRunner, RoutineStore
from ..audio.agc import AdaptiveAGC
from ..audio.echo import EchoCanceller
from ..audio.listener import Listener
from ..audio.sources import AudioStreamPlayer, QuietWatch, Speaker, mic_chunks, pcm_rms, resample, system_audio_playing
from ..audio.stt import STT, ParakeetLocalTranscription, make_stt
from ..audio.vad import EnergyVAD
from ..audio.wakeword import WakeWordDetector
from ..brain import Brain, BrainConfig
from ..brain.controls import Controls
from ..brain.route import classify_intent_mode
from ..capture.backends import make_backend
from ..capture.capturer import Capturer
from ..capture.displays import active_window_info, cursor_position, focus_last_window, pick_display
from ..capture.gate import ChangeGate, align_for_model
from ..capture.redact import collect_redactions
from ..capture.ring import FrameRing
from ..clock import SessionClock
from ..commands import POINTER, parse_line
from ..config import Config, load_config, split_spec
from ..decide import get_decider
from ..handsfree import STOP, HandsFree, Intent, clean, required_confirm_verb
from ..local_commands import try_local_command
from ..pointing import Plan, Pointing
from ..providers import get_provider
from ..safety import KillSwitch, SafetyGate
from ..safety.gate import DENY_TEXT, risky_control
from ..safety.shield import reveal_hidden_chars, sanitize_untrusted
from ..tasks import TaskStore
from ..telemetry import Telemetry
from ..voice_setup import SetupError, set_autostart


HELP_SPOKEN = (
    'Say "show numbers" to click things, "show grid" to click anywhere, or "click" and a name. '
    'You can say open, scroll, type, press, undo that, and again. '
    'Say "go to sleep" when you are talking to someone. And at any time, say "stop".'
)
SCROLL_SPEEDS = [0.6, 0.35, 0.2, 0.12, 0.07, 0.04]  # seconds per line
MAX_SCROLL_S = 90.0
TOLD_TO_STOP = "The user said stop. Do nothing until they ask for something."


class _OverlayExecutor(Executor):
    """Executor wrapper that notifies the UI overlay right before each pointer action."""

    def __init__(self, backend, clock, killswitch, *, live: bool, on_target, background: bool = False):
        super().__init__(backend, clock, killswitch, live=live, background=background)
        self._on_target = on_target
        if live and not background:
            self.aim = aim

    async def execute(self, cmd, frame):
        if cmd.verb in POINTER and frame is not None:
            try:
                m = Mapping.for_frame(frame)
                x = cmd.args.get("x", cmd.args.get("x1"))
                y = cmd.args.get("y", cmd.args.get("y1"))
                if x is not None and y is not None:
                    gx, gy = m.to_global(x, y)
                    self._on_target(gx, gy, cmd.raw, self.live)
            except Exception:
                pass
        return await super().execute(cmd, frame)


class TandemEngine(QObject):
    """Runs Tandem's async brain, voice VAD loop, and live mode off the GUI thread."""

    state_changed = Signal(str)  # Idle | Listening | Asleep | Thinking | Working | Waiting | Paused | Done | Error
    log_line = Signal(str)
    transcript_updated = Signal(str)
    partial_transcript = Signal(str)
    mic_level = Signal(float)
    speech_started = Signal()
    overlay_target = Signal(float, float, str, str)  # gx, gy, label, hex_color
    confirm_needed = Signal(str, str, int)  # confirm_id, summary, countdown_s
    confirm_cleared = Signal()
    say_received = Signal(str)
    voice_toggled = Signal(bool)
    live_toggled = Signal(bool)
    task_driving = Signal(bool)
    help_requested = Signal()
    models_discovered = Signal(list, list)  # planner_models, live_models
    error_occurred = Signal(str)

    def __init__(self, prefs: dict[str, Any]) -> None:
        super().__init__()
        self.prefs = dict(prefs)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="tandem-engine", daemon=True)
        self._thread.start()

        self._killswitch = KillSwitch()
        self._monitor: UserInputMonitor | None = None
        self._warned_no_stop_key = False
        self._live_backend = None
        self._active_task: asyncio.Task | None = None
        self._voice_task: asyncio.Task | None = None
        self._live_task: asyncio.Task | None = None
        self._fetch_task: asyncio.Task | None = None
        self._fetch_gen: int = 0
        self._capturer: Capturer | None = None
        self._confirm_futs: dict[str, asyncio.Future] = {}
        self._confirm_verb: str | None = None
        self._quiet_probe = system_audio_playing
        self._quiet_watch = QuietWatch(probe=lambda: self._quiet_probe())
        self._active_brain: Brain | None = None
        self._voice_on = False
        self._live_on = False
        self._aec = EchoCanceller()
        self._agc = AdaptiveAGC(on_silence_change=self._on_mic_silence)
        self._wakeword: WakeWordDetector | None = None
        self._speaker = Speaker(on_playback_pcm=self._on_playback_pcm)
        self._handsfree = HandsFree(
            corrections=dict(self.prefs.get("voice_corrections") or {}), asleep=bool(os.environ.get("TANDEM_START_ASLEEP"))
        )
        self._last_intent: Intent | None = None  # what "again" does, unless the last command was a click
        self._last_plan: Plan | None = None  # that click
        self._marks = Marks(large=bool(self.prefs.get("large_ui")))
        self._pointing = Pointing(
            self._marks.show,
            ocr_read=lambda: read_window_ocr(incognito_shield=bool(self.prefs.get("incognito_shield", True))),
        )
        self._history = ActionHistory()
        self._checkpoint = CheckpointLedger()
        self._routines = RoutineStore()
        self._scroll_speed: int | None = None  # index into SCROLL_SPEEDS while scrolling
        self._typed: list[int] = []  # characters in each thing we typed into the window below
        self._typed_pid = 0
        # A local action that is still running on another thread asks this, not
        # the kill switch: the next command switches that one back on.
        self._cut_off = threading.Event()
        self._task_began = 0.0
        self._acting = 0  # more than 0 while a local action is using the mouse or keyboard
        self._live_held_at: float | None = None  # when the user told Live mode to stop
        self._live_player: AudioStreamPlayer | None = None
        self._live_said = ""  # what its voice said last
        self._last_result = ("done", "")  # how the last task ended

        # Also write every engine log line to ~/.local/share/tandem/app.log
        self._app_log = Path.home() / ".local" / "share" / "tandem" / "app.log"
        self.log_line.connect(self._write_app_log)

        # Start global listen-only Esc x2 + user-input monitor right away!
        self._start_monitor()

    def _on_playback_pcm(self, pcm: bytes, rate: int) -> None:
        if self.prefs.get("software_aec", True):
            self._aec.feed_reference(pcm, rate)

    def _on_mic_silence(self, silent: bool) -> None:
        if self._handsfree.asleep:
            return  # never log or emit anything from room audio while asleep
        if silent:
            msg = "Microphone appears muted or silent — check your mic switch or audio input."
            self.log_line.emit(msg)
            self.say_received.emit("Mic silent — check mute switch")
        else:
            self.log_line.emit("Microphone audio detected again.")

    def _wake_detector(self) -> WakeWordDetector | None:
        if self._wakeword is None and WakeWordDetector.is_available():
            self._wakeword = WakeWordDetector()
        return self._wakeword

    def _write_app_log(self, line: str) -> None:
        try:
            self._app_log.parent.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%H:%M:%S")
            with self._app_log.open("a", encoding="utf-8") as fh:
                fh.write(f"[{ts}] {line}\n")
        except Exception:
            pass

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _start_monitor(self) -> None:
        def on_user(kind: str) -> None:
            mode = self.prefs.get("mode")
            if mode == "background" and kind == "mouse_move":
                return  # Background mode keeps the pointer free for the user.
            if self._active_brain is not None and mode in {"drive", "background"}:
                self._active_brain.interrupt(f"user {kind}")
                self.log_line.emit(f"Paused: you took over ({kind})")
                self.state_changed.emit("Paused")
            elif self._acting and not self._confirm_futs and time.monotonic() - self._task_began > 0.25:
                # Not while a question is open: they may be reaching for its buttons.
                self._cut()
                self._loop.call_soon_threadsafe(self._hold_live)
                self.log_line.emit(f"Stopped: you took over ({kind})")
                self.state_changed.emit("Paused")

        def on_kill() -> None:
            self.log_line.emit("KILL SWITCH: Esc pressed twice — stopping everything!")
            self.stop_all()

        profile = str(self.prefs.get("pointer_takeover", "normal"))
        mon = UserInputMonitor(self._killswitch, on_user_input=on_user, on_kill=on_kill)
        if hasattr(mon, "set_profile"):
            mon.set_profile(profile)
        self._monitor = mon.start()
        if self._monitor.error:
            self.log_line.emit(f"Input monitor warning: {self._monitor.error}")

    def _get_live_backend(self):
        if self._live_backend is None:
            self._live_backend = make_live_backend()
        return self._live_backend

    def update_prefs(self, prefs: dict[str, Any]) -> None:
        autostart = bool(prefs.get("start_asleep", False))
        if "start_asleep" in prefs and autostart != bool(self.prefs.get("start_asleep", False)):
            try:
                set_autostart(autostart, self.log_line.emit)
            except (SetupError, OSError) as exc:
                self._fail(f"Tandem will not start at login: {exc}")
        self.prefs.update(prefs)
        self._handsfree.corrections = dict(self.prefs.get("voice_corrections") or {})
        self._marks.large = bool(self.prefs.get("large_ui"))
        if self._monitor is not None and "pointer_takeover" in prefs:
            self._monitor.set_profile(str(self.prefs.get("pointer_takeover", "normal")))

    def _make_config(self) -> Config:
        cfg = load_config(
            overrides={
                "provider": self.prefs.get("provider"),
                "decider": self.prefs.get("decider", "local"),
                "stt": self.prefs.get("stt", "auto"),
                "display": int(self.prefs.get("display", 0)),
            }
        )
        custom_url = (self.prefs.get("openai_compatible_base_url") or "").strip()
        if custom_url:
            cfg.base_urls["openai-compatible"] = custom_url.rstrip("/")
        cfg.live_provider = self.prefs.get("live_provider", cfg.live_provider)
        cfg.dry_run = self.prefs.get("mode", "dry-run") == "dry-run"
        cfg.runs_dir = str(Path.home() / ".local" / "share" / "tandem" / "runs")
        return cfg

    # ------------------------------------------------------------ public slots
    def run_text(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        asyncio.run_coroutine_threadsafe(self._on_typed(text), self._loop)

    def toggle_voice(self, enable: bool | None = None) -> None:
        target = (not self._voice_on) if enable is None else bool(enable)
        asyncio.run_coroutine_threadsafe(self._set_voice(target), self._loop)

    def toggle_live(self, enable: bool | None = None) -> None:
        target = (not self._live_on) if enable is None else bool(enable)
        asyncio.run_coroutine_threadsafe(self._set_live(target), self._loop)

    def wake(self) -> None:
        def _wake() -> None:
            if self._handsfree.asleep:
                self._handsfree.asleep = False
                self._show_resting_state()

        self._loop.call_soon_threadsafe(_wake)

    def _cut(self) -> None:
        """Stop input that is already on its way out. Any thread may call this."""
        self._killswitch.trigger("stop")
        self._cut_off.set()

    @contextmanager
    def _using_hands(self):
        """While this is open, touching the mouse or keyboard ends the task."""
        self._acting += 1
        try:
            yield
        finally:
            self._acting -= 1

    def _hold_live(self) -> None:
        """Keep Live mode still and quiet until the user speaks to it again.
        Otherwise the model carries on with its next step a second later."""
        if self._live_on:
            self._live_held_at = time.monotonic()
            if self._live_player is not None:
                self._live_player.hush()

    def stop_all(self) -> None:
        self._cut()
        asyncio.run_coroutine_threadsafe(self._stop_all_coro(), self._loop)

    def fetch_models(self) -> None:
        """Single-flight model discovery: cancels any stale in-flight probe."""
        def _launch() -> None:
            self._fetch_gen += 1
            gen = self._fetch_gen
            if self._fetch_task is not None and not self._fetch_task.done():
                self._fetch_task.cancel()
            self._fetch_task = asyncio.create_task(self._fetch_models_coro(gen))

        self._loop.call_soon_threadsafe(_launch)

    async def _fetch_models_coro(self, gen: int) -> None:
        from ..providers.discovery import discover_models

        try:
            cfg = self._make_config()
            found = await discover_models(cfg)
            if gen != self._fetch_gen:
                return  # superseded by a newer settings change
            self.models_discovered.emit(found["planner"], found["live"])
            self.log_line.emit(f"Loaded {len(found['planner'])} models from your configured providers")
        except asyncio.CancelledError:
            return
        except Exception as exc:
            if gen == self._fetch_gen:
                self.log_line.emit(f"Model fetch failed: {exc}")

    def reply_confirm(self, confirm_id: str, approved: bool) -> None:
        def _resolve() -> None:
            fut = self._confirm_futs.pop(confirm_id, None)
            if fut is not None and not fut.done():
                fut.set_result(approved)
            self.confirm_cleared.emit()

        self._loop.call_soon_threadsafe(_resolve)

    def shutdown(self) -> None:
        try:
            fut = asyncio.run_coroutine_threadsafe(self._stop_all_coro(), self._loop)
            fut.result(timeout=2.0)
        except Exception:
            pass
        self._marks.close()
        if hasattr(self._speaker, "close"):
            self._speaker.close()
        if self._wakeword is not None:
            self._wakeword.close()
            self._wakeword = None
        for stt in ParakeetLocalTranscription._shared.values():
            stt.close()
        if self._monitor is not None:
            self._monitor.stop()
        if self._live_backend is not None and hasattr(self._live_backend, "close"):
            try:
                self._live_backend.close()
            except Exception:
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)

    # ------------------------------------------------------------ task runner
    def _resolve_confirms(self, approved: bool) -> None:
        for fut in list(self._confirm_futs.values()):
            if not fut.done():
                fut.set_result(approved)
        self._confirm_futs.clear()
        self.confirm_cleared.emit()

    async def _stop_task(self) -> None:
        """Stop what Tandem is doing but keep listening. The kill switch goes
        first so input already on its way out is cut off."""
        self._cut()
        self._hold_live()
        self._speaker.stop()
        self._resolve_confirms(False)
        t, self._active_task = self._active_task, None
        if t is not None and not t.done():
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)

    async def _stop_all_coro(self) -> None:
        self._speaker.stop()
        self._pointing.hide()
        self._handsfree.dictating = False
        self._resolve_confirms(False)

        for attr in ("_active_task", "_voice_task", "_live_task", "_fetch_task"):
            t = getattr(self, attr)
            if t is not None and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
            setattr(self, attr, None)

        if self._capturer is not None:
            try:
                self._capturer.stop()
            except Exception:
                pass
            self._capturer = None

        self._active_brain = None
        if self._voice_on:
            self._voice_on = False
            self.voice_toggled.emit(False)
        if self._live_on:
            self._live_on = False
            self.live_toggled.emit(False)
        self.mic_level.emit(0.0)
        self.state_changed.emit("Paused")

    async def _start_task(self, text: str, times: int = 1) -> asyncio.Task:
        """Replace whatever is running with `text`."""
        return await self._start(lambda: self._execute_times(text, times))

    async def _start(self, make) -> asyncio.Task:
        """Run a coroutine as the current task. Returns at once, so the
        microphone keeps being heard while it works."""
        self._cut_off.set()
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            await asyncio.gather(self._active_task, return_exceptions=True)
        self._cut_off = threading.Event()
        self._killswitch.reset()
        if self.prefs.get("mode") in {"drive", "background"}:
            await asyncio.to_thread(focus_last_window)
        self._task_began = time.monotonic()
        task = asyncio.create_task(make())
        self._active_task = task
        task.add_done_callback(self._task_finished)
        return task

    async def _execute_times(self, text: str, times: int) -> None:
        for _ in range(times):
            if self._killswitch.stopped:
                return
            await self._execute_task(text)

    async def _run_text_coro(self, text: str) -> None:
        task = await self._start_task(text)
        await asyncio.gather(task, return_exceptions=True)

    def _task_finished(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            self._fail(f"{type(task.exception()).__name__}: {task.exception()}")
        if self._active_task is not task or not self._voice_on:
            return
        if not self.prefs.get("continuous_voice", True):
            asyncio.ensure_future(self._set_voice(False), loop=self._loop)
        else:
            # Leave the result on screen for a moment, then show the mic is still open.
            self._loop.call_later(1.5, self._show_resting_state)

    @property
    def _busy(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    def _show_resting_state(self) -> None:
        if not self._busy and not self._confirm_futs:
            self.state_changed.emit(self._resting_state())

    def _resting_state(self) -> str:
        if not (self._voice_on or self._live_on):
            return "Idle"
        if self._handsfree.asleep:
            return "Asleep"
        return "Dictating" if self._handsfree.dictating else "Listening"

    def _announce(self, text: str) -> None:
        """Say something to the user on screen, and aloud if they want speech."""
        self.say_received.emit(text)
        self.log_line.emit(f"Tandem: {text}")
        if self.prefs.get("speak_replies"):
            self._speaker.say(text)

    # -------------------------------------------------------- what was asked
    async def _on_typed(self, text: str) -> None:
        # Typing is deliberate: it works while asleep, and replaces a running task.
        asleep, self._handsfree.asleep = self._handsfree.asleep, False
        try:
            intent = self._handsfree.route(
                text, confirming=bool(self._confirm_futs), scrolling=self._scroll_speed is not None
            )
        finally:
            self._handsfree.asleep = asleep
        await self._act_on(intent)

    def _allow_voice_confirm(self) -> bool:
        """Refuse spoken approval when external speaker audio was playing (QuietWatch)."""
        if self.prefs.get("quiet_watch", True) and not self._quiet_watch.is_quiet():
            self.log_line.emit("Voice confirmation blocked: audio is playing on speakers (click Confirm or pause audio)")
            self.say_received.emit("Audio is playing on speakers — pause it or click Confirm.")
            return False
        return True

    async def _on_heard(self, transcript: str) -> None:
        if not transcript:
            self._show_resting_state()
            return
        intent = self._handsfree.route(
            transcript,
            busy=self._busy,
            confirming=bool(self._confirm_futs),
            scrolling=self._scroll_speed is not None,
            confirm_verb=self._confirm_verb,
            require_verb=bool(self.prefs.get("strict_verb_confirm", False)),
        )
        if self._handsfree.asleep and intent.kind != "wake":
            return  # never show or log what is said while asleep
        self.transcript_updated.emit(transcript)
        if intent.kind == "type" or intent.text.lower().startswith("type "):
            self.log_line.emit(f"Heard: {len(transcript)} characters to type")  # the log is a file on disk
        else:
            self.log_line.emit(f"Heard: {transcript!r}" + (f" ({intent.text})" if intent.kind == "ignore" else ""))
        if intent.kind == "yes" and self._confirm_futs and not self._allow_voice_confirm():
            return
        await self._act_on(intent)

    async def _on_interrupt(self, transcript: str) -> None:
        """Someone talks while Tandem does. Normally only "stop" gets through,
        and while a confirmation prompt is open, "no" and "confirm" get through
        too (each guarded against Tandem's own spoken echo)."""
        said = clean(transcript)
        if not said:
            return
        live = self._live_player is not None and self._live_player.is_playing
        spoken = self._live_said if live else self._speaker.text
        tail = said.split()[-1:]

        if self._confirm_futs:
            strict_verb = bool(self.prefs.get("strict_verb_confirm", False))
            intent = self._handsfree.route(
                transcript,
                busy=self._busy,
                confirming=True,
                confirm_verb=self._confirm_verb,
                require_verb=strict_verb,
            )
            if intent.kind == "no" or tail == ["no"]:
                if not (tail == ["no"] and re.search(r"\bno\b", spoken, re.I)):
                    self._speaker.stop()
                    await self._act_on(Intent("no"))
                return
            bare_confirm_ok = (tail == ["confirm"]) and not (strict_verb and self._confirm_verb)
            if intent.kind == "yes" or bare_confirm_ok:
                if not re.search(r"\bconfirm\b", spoken, re.I):
                    if not self._allow_voice_confirm():
                        return
                    self._speaker.stop()
                    await self._act_on(Intent("yes"))
                return
            if intent.kind == "stop" or tail == ["stop"]:
                if not re.search(r"\bstop\b", spoken, re.I):
                    self._speaker.stop()
                    await self._act_on(Intent("stop"))
                return
            return

        if said not in STOP and tail != ["stop"]:
            return
        own_word = re.search(r"\bstop\b", spoken, re.I)
        self._speaker.stop()
        if (self._busy or live) and not own_word:
            await self._act_on(Intent("stop"))

    async def _on_partial(self, transcript: str, over: bool) -> bool:
        """Streaming partial transcript from local CPU ASR.

        - While busy or confirming: fires urgent "stop" / "no" / "confirm" mid-utterance
          (<150 ms without waiting for end-of-speech silence), returning True to consume
          the utterance so it never double-fires.
        - While listening normally: shows live partial captions in the floating pill.
        - While asleep: strictly silent (never shows or logs room speech).
        """
        if self._handsfree.asleep:
            return False
        said = clean(transcript)
        if not said:
            return False

        live = self._live_player is not None and self._live_player.is_playing
        spoken = self._live_said if live else self._speaker.text
        tail = said.split()[-1:]

        if self._confirm_futs:
            strict_verb = bool(self.prefs.get("strict_verb_confirm", False))
            intent = self._handsfree.route(
                transcript,
                busy=self._busy,
                confirming=True,
                confirm_verb=self._confirm_verb,
                require_verb=strict_verb,
            )
            if intent.kind == "no" or (over and tail == ["no"]):
                if over and tail == ["no"] and re.search(r"\bno\b", spoken, re.I):
                    return False
                self._speaker.stop()
                self.transcript_updated.emit(transcript)
                self.log_line.emit(f"Heard (early): {transcript!r}")
                await self._act_on(Intent("no"))
                return True
            bare_confirm_ok = (over and tail == ["confirm"]) and not (strict_verb and self._confirm_verb)
            if intent.kind == "yes" or bare_confirm_ok:
                if over and re.search(r"\bconfirm\b", spoken, re.I):
                    return False
                if not self._allow_voice_confirm():
                    return True
                self._speaker.stop()
                self.transcript_updated.emit(transcript)
                self.log_line.emit(f"Heard (early): {transcript!r}")
                await self._act_on(Intent("yes"))
                return True
            if intent.kind == "stop" or (over and tail == ["stop"]):
                if over and re.search(r"\bstop\b", spoken, re.I):
                    return False
                self._speaker.stop()
                self.transcript_updated.emit(transcript)
                self.log_line.emit(f"Heard (early): {transcript!r}")
                await self._act_on(Intent("stop"))
                return True
            return False

        if self._busy or live:
            # Never match trailing "stop" inside ordinary room chatter when Tandem isn't talking.
            intent = self._handsfree.route(transcript, busy=True, confirming=False)
            is_stop = intent.kind == "stop" or (over and tail == ["stop"])
            if not is_stop:
                return False
            if over and re.search(r"\bstop\b", spoken, re.I):
                return False
            self._speaker.stop()
            self.transcript_updated.emit(transcript)
            self.log_line.emit(f"Heard (early): {transcript!r}")
            await self._act_on(Intent("stop"))
            return True

        if not over:
            self.partial_transcript.emit(transcript)
        return False

    async def _act_on(self, intent: Intent) -> None:
        kind = intent.kind
        if kind in {"command", "scroll", "type", "new_line"}:
            self._last_intent, self._last_plan = intent, None
        elif kind == "scratch":
            self._last_intent = self._last_plan = None
        if kind == "stop":
            was_busy = self._busy
            await self._stop_task()
            self.state_changed.emit("Paused")
            if not self._live_on:
                self._announce("Stopped." if was_busy else "Nothing is running.")
            self._loop.call_later(1.5, self._show_resting_state)
        elif kind in {"yes", "no"}:
            self._resolve_confirms(kind == "yes")
        elif kind == "sleep":
            await self._sleep()
        elif kind == "wake":
            self._handsfree.asleep = False
            if intent.text.strip():
                self.log_line.emit(f"Single-breath wake command: {intent.text!r}")
                follow = self._handsfree.route(
                    intent.text,
                    busy=self._busy,
                    confirming=bool(self._confirm_futs),
                    scrolling=self._scroll_speed is not None,
                    confirm_verb=self._confirm_verb,
                    require_verb=bool(self.prefs.get("strict_verb_confirm", False)),
                )
                await self._act_on(follow)
            else:
                self._announce("Listening.")
                self._show_resting_state()
        elif kind == "mic_off":
            self._announce("Microphone off.")
            # Not awaited: we are inside the loop it cancels.
            asyncio.create_task(self._set_live(False) if self._live_on else self._set_voice(False))
        elif kind == "help":
            self.help_requested.emit()
            self._announce(HELP_SPOKEN)
            self._show_resting_state()
        elif kind == "repeat":
            plan, last = self._last_plan, self._last_intent
            if plan is not None:
                await self._start(lambda: self._point_again(plan, intent.count))
            elif last is None:
                self._announce("There is nothing to repeat yet.")
            elif last.kind == "command":
                await self._start_task(last.text, intent.count)
            elif last.kind == "type":
                await self._start(lambda: self._dictate(last.text, intent.count))
            elif last.kind == "new_line":
                await self._start(lambda: self._new_line(last.count * intent.count))
            else:
                await self._act_on(last)
        elif kind == "scroll":
            await self._start(lambda: self._keep_scrolling(intent.text))
        elif kind == "speed":
            if self._scroll_speed is not None:
                self._scroll_speed = max(0, min(len(SCROLL_SPEEDS) - 1, self._scroll_speed + intent.count))
        elif kind in {"dictate", "end_dictation"}:
            self._handsfree.dictating = kind == "dictate"
            self._typed.clear()
            self._announce('Dictating. Say "stop dictation" when you are done.' if kind == "dictate" else "Done dictating.")
            self._show_resting_state()
        elif kind == "type":
            await self._start(lambda: self._dictate(intent.text))
        elif kind == "new_line":
            await self._start(lambda: self._new_line(intent.count))
        elif kind == "scratch":
            await self._start(self._scratch)
        elif kind == "command":
            if self._active_brain is not None and self._busy:
                self._active_brain.steer(intent.text)
                self.log_line.emit(f"Steering: {intent.text}")
                self.say_received.emit(f"Redirecting: {intent.text}")
            else:
                await self._start_task(intent.text)
        elif not self._busy:
            self._show_resting_state()

    # ------------------------------------------------- hands-free actions
    def _hands(self) -> tuple[Any, Executor]:
        """(backend, executor) for the current mode."""
        mode = self.prefs.get("mode", "dry-run")
        live = mode in {"drive", "background"}
        background = mode == "background"
        backend = self._get_live_backend() if live else DryRunBackend()
        return backend, Executor(backend, SessionClock(), self._killswitch, live=live, background=background)

    async def _post(self, events: list[OSEvent], done: str) -> bool:
        backend, ex = self._hands()
        with self._using_hands():
            error = await ex.post(events)
        if self._killswitch.stopped:
            return False  # whoever stopped it reports that
        if error:
            self._fail(error)
            return False
        prefix = "[dry-run] " if isinstance(backend, DryRunBackend) else ""
        self.log_line.emit(f"Instant: {prefix}{done}")
        self.state_changed.emit("Done")
        return True

    def _fail(self, message: str) -> None:
        self._last_result = ("failed", message)
        self.log_line.emit(f"Error: {message}")
        self.error_occurred.emit(message)
        self.state_changed.emit("Error")
        if self.prefs.get("speak_replies"):
            self._speaker.say(message[:160])

    async def _point(self, text: str) -> bool:
        """Numbers, grid and click-by-name. False if `text` is about something else."""
        plan: Plan | None = await asyncio.to_thread(self._pointing.plan, text)
        if plan is None:
            return False
        events = plan.events()
        if not events:
            if plan.say:
                self._announce(plan.say)
            self.log_line.emit(f"Instant: {plan.summary}")
            self.state_changed.emit("Done" if plan.ok else "Error")
            return True
        if risky_control(plan.about):
            if not await self._ask(f'click "{plan.about}"', "this may not be undoable"):
                self.log_line.emit(f"Left alone: {plan.about}")
                self.state_changed.emit("Paused")
                return True
            # Answering takes a while, and the button may have moved meanwhile.
            plan = await asyncio.to_thread(self._pointing.again, plan)
        await self._click(plan)
        return True

    async def _click(self, plan: Plan) -> bool:
        if not plan.ok:
            self._announce(plan.say)
            self.state_changed.emit("Error")
            return False
        self._last_plan = plan
        self._typed.clear()  # the click may have moved the caret
        mode = self.prefs.get("mode", "dry-run")
        if mode == "background":
            if plan.clicks and plan.clicks[2] == "left" and plan.clicks[3] == 1 and plan.target is not None:
                role = str(getattr(plan.target, "role", "") or "").lower()
                if role in {"text", "entry", "password text", "spin button", "combo box"}:
                    ok = await asyncio.to_thread(lambda: ax_actions.focus(plan.target) or ax_actions.press(plan.target))
                else:
                    ok = await asyncio.to_thread(ax_actions.press, plan.target)
                if ok:
                    self.log_line.emit(f"Instant (AX): {plan.summary}")
                    self.state_changed.emit("Done")
                    await self._renumber()
                    return True
            self._fail("Background mode could not click without moving the pointer. Switch to Drive mode for mouse clicks.")
            return False
        done = await self._post(plan.events(), plan.summary)
        await self._renumber()
        return done

    async def _point_again(self, plan: Plan, times: int) -> None:
        if risky_control(plan.about) and not await self._ask(f'click "{plan.about}" again', "this may not be undoable"):
            self.state_changed.emit("Paused")
            return
        with self._using_hands():
            for _ in range(times):
                if not await self._click(await asyncio.to_thread(self._pointing.again, plan)):
                    return
                await asyncio.sleep(0.15)

    async def _renumber(self) -> None:
        """With "always show numbers", number whatever the last action led to."""
        if self._pointing.keep and not self._killswitch.stopped:
            await asyncio.sleep(0.7)
            await asyncio.to_thread(self._pointing.refresh)

    async def _keep_scrolling(self, direction: str) -> None:
        _, ex = self._hands()
        dx, dy = {"down": (0, -1), "up": (0, 1), "left": (1, 0), "right": (-1, 0)}[direction]
        self._pointing.hide()
        await self._aim_at_window(ex)
        self._scroll_speed = 2
        self.state_changed.emit("Working")
        self.log_line.emit(f'Instant: scrolling {direction}, say "stop", "faster" or "slower"')
        end = time.monotonic() + MAX_SCROLL_S
        try:
            with self._using_hands():
                while time.monotonic() < end and not self._killswitch.stopped:
                    error = await ex.post([OSEvent("scroll", dx=dx, dy=dy)])
                    if error and not self._killswitch.stopped:
                        self._fail(error)
                        return
                    await asyncio.sleep(SCROLL_SPEEDS[self._scroll_speed])
            self.state_changed.emit("Paused" if self._killswitch.stopped else "Done")
        finally:
            self._scroll_speed = None

    async def _aim_at_window(self, ex: Executor) -> None:
        """Scrolling goes to whatever is under the pointer, and someone who works
        by voice may have left it on another window or screen."""
        win, at = await asyncio.to_thread(lambda: (active_window_info(), cursor_position()))
        if win and not (win.x <= at[0] < win.x + win.w and win.y <= at[1] < win.y + win.h):
            await ex.post([OSEvent("mouse_move", win.x + win.w / 2, win.y + win.h / 2)])

    @staticmethod
    def _focused_pid() -> int:
        win = active_window_info()
        return win.pid if win else 0

    def _remember_typing(self, text: str) -> None:
        # Marks that combine with the letter before them go with it.
        shown = sum(1 for c in text if not unicodedata.combining(c) and c not in "\u200d\ufe0f")
        pid = self._focused_pid()
        if pid != self._typed_pid:
            self._typed.clear()
        self._typed_pid = pid
        self._typed.append(shown)

    def _typing_continues(self) -> bool:
        return bool(self._typed) and self._typed_pid == self._focused_pid()

    async def _dictate(self, text: str, times: int = 1) -> None:
        for _ in range(times):
            piece = f" {text}" if self._typing_continues() else text
            if not await self._post([OSEvent("unicode", text=piece)], f"typed {len(piece)} characters"):
                return
            self._remember_typing(piece)

    async def _new_line(self, count: int) -> None:
        # Shift+Enter starts a line in chat boxes too, where Enter would send.
        cmd = parse_line("press shift+return")
        await self._post(plan_events(cmd, None, HeldState()) * count, "new line")
        self._typed.clear()

    async def _scratch(self) -> None:
        if not self._typing_continues():
            self._announce('I can only take back what I just typed here. Try "undo that".')
            self.state_changed.emit("Done")
            return
        count = self._typed.pop()
        cmd = parse_line("press backspace")
        await self._post(plan_events(cmd, None, HeldState()) * min(count, 2000), "took that back")

    async def _sleep(self) -> None:
        await self._stop_task()
        self._pointing.hide()
        self._handsfree.dictating = False
        listening = self._voice_on or self._live_on
        wake = self._wake_detector()
        local = self._local_stt()
        if listening and wake is None and local is None:
            # Waiting for a wake phrase with a cloud recogniser would stream the room to it.
            self._announce(
                "I can only sleep with an offline speech or wake-word model, so I am still listening. "
                "Install it with: tandem wake-setup or tandem voice-setup. Or say: turn off the microphone."
            )
            self._show_resting_state()
            return
        if self._live_on:
            # Live mode sends the room to its provider, so nobody sleeps in it.
            asyncio.create_task(self._sleep_from_live())  # not awaited: Live may be what called us
            return
        if listening:
            if wake is not None:
                try:
                    await wake.warm()
                    # Free the ~1 GB Parakeet worker while the ~5 MB KWS model guards sleep!
                    if local is not None:
                        local.close()
                except Exception as exc:
                    self.log_line.emit(f"Wake-word model failed ({exc}); falling back to offline STT")
                    wake = None
            if wake is None and local is not None:
                try:
                    await local.warm()
                except Exception as exc:  # asleep, it could never be woken by voice
                    self._announce(f"The offline speech model does not work, so I am still listening. {exc}")
                    self._show_resting_state()
                    return
        self._handsfree.asleep = True
        self._announce('Asleep. Say "wake up" or "Hey Tandem" when you need me.')
        self.state_changed.emit("Asleep" if self._voice_on else "Idle")

    async def _sleep_from_live(self) -> None:
        await self._set_live(False)
        await self._set_voice(True)
        await self._sleep()

    @staticmethod
    def _local_stt() -> STT | None:
        return ParakeetLocalTranscription.shared() if ParakeetLocalTranscription.is_available() else None

    async def _confirm_ui(self, cmd, verdict) -> bool:
        return await self._ask(await asyncio.to_thread(self._describe, cmd), verdict.reason or "")

    def _describe(self, cmd) -> str:
        """The action in words. "click 412 300" tells nobody what they are agreeing to."""
        frame = self._capturer.ring.newest() if self._capturer is not None else None
        if cmd.verb in {"click", "double"} and frame is not None:
            named = cmd.control or self._control_name(cmd, frame)
            if named:
                return f'{cmd.verb.replace("double", "double click")} "{reveal_hidden_chars(sanitize_untrusted(named))[:60]}"'
        return reveal_hidden_chars(cmd.raw)

    @staticmethod
    def _control_name(cmd, frame) -> str:
        try:
            t = intended_control(*Mapping.for_frame(frame).to_global(cmd.args["x"], cmd.args["y"]))
        except Exception:
            return ""
        return t.name if t is not None else ""

    async def _ask(self, action: str, why: str = "") -> bool:
        """Ask before `action`. Silence, speaker playback, or window focus hijack means no."""
        # Snapshot the target window before showing the prompt; this also caches
        # the target HWND/app for focus_last_window() on Windows and macOS.
        before_win = await asyncio.to_thread(active_window_info)
        shown_action = reveal_hidden_chars(action)
        cid = f"cfm_{int(time.monotonic() * 1000)}"
        fut = self._loop.create_future()
        self._confirm_futs[cid] = fut
        self._confirm_verb = required_confirm_verb(shown_action)
        self._quiet_watch.reset()
        stop_watch = asyncio.Event()
        watch_task = (
            asyncio.create_task(self._quiet_watch.watch(stop_watch, ignore=lambda: self._speaker.speaking))
            if self.prefs.get("quiet_watch", True)
            else None
        )
        self.state_changed.emit("Waiting")
        seconds = max(10, int(self.prefs.get("confirm_timeout_s", 60)))
        self.confirm_needed.emit(cid, f"{shown_action} — {why}" if why else shown_action, seconds)
        if self.prefs.get("speak_replies"):
            # Keep the spoken prompt short and avoid speaking "confirm"/"no" so
            # Tandem's own TTS echo never collides with the user's barge-in answer.
            self._speaker.say(f"Should I {shown_action}?")
        try:
            approved = await asyncio.wait_for(fut, timeout=seconds)
        except TimeoutError:
            approved = False
            self._announce("No answer, so I did not do it.")
        finally:
            stop_watch.set()
            if watch_task is not None:
                watch_task.cancel()
                await asyncio.gather(watch_task, return_exceptions=True)
            self._confirm_verb = None
            self._confirm_futs.pop(cid, None)
            self.confirm_cleared.emit()
            self.state_changed.emit("Working")
        if approved and self.prefs.get("mode") in {"drive", "background"}:
            await asyncio.to_thread(focus_last_window)  # answering with a button or key moved the focus to us
        if approved and before_win is not None:
            after_win = await asyncio.to_thread(active_window_info)
            if after_win is not None:
                changed = (
                    (before_win.pid and after_win.pid and after_win.pid != before_win.pid)
                    or (not before_win.pid and (after_win.app, after_win.title) != (before_win.app, before_win.title))
                )
                if changed:
                    self._announce("The active window changed while waiting, so I did not do it.")
                    return False
        return bool(approved)

    async def _execute_task(self, text: str) -> None:
        mode = self.prefs.get("mode", "dry-run")
        live_mode = mode in {"drive", "background"}
        background_mode = mode == "background"
        dry_run = not live_mode
        if live_mode and self._monitor is not None and self._monitor.error and not self._warned_no_stop_key:
            self._warned_no_stop_key = True
            self._announce("Esc twice and touching the mouse cannot stop me on this computer yet. "
                           'To fix it, run: tandem doctor. Until then, say "stop".')

        await self._execute_task_inner(text, live_mode=live_mode, dry_run=dry_run, background_mode=background_mode)

    async def _execute_task_inner(
        self, text: str, *, live_mode: bool, dry_run: bool, background_mode: bool = False
    ) -> None:
        # 0. Check 2-minute HMAC Continue recovery checkpoint before routing
        if text.strip().lower().rstrip(".!?") in {"continue", "resume", "keep going"}:
            cp = self._checkpoint.consume()
            if cp is not None:
                text = cp.resume_prompt()
                self.log_line.emit(f"Resuming 2-min checkpoint: {cp.task}")

        # 1. Try instant offline local command & saved semantic routines first (<15 ms, zero API cost!)
        if self.prefs.get("local_commands", True):
            matched_routine = self._routines.match(text)
            if matched_routine is not None:
                routine, slots = matched_routine
                backend = self._get_live_backend() if live_mode else DryRunBackend()
                runner = RoutineRunner(
                    read_controls=read_controls_window,
                    backend=backend,
                    ax_press=ax_press if live_mode else None,
                    active_window=active_window,
                )
                replay = await asyncio.to_thread(runner.run, routine, slots=slots, source="user", dry_run=dry_run)
                if replay.completed:
                    self.log_line.emit(f"Routine: {replay.summary}")
                    self._last_result = ("done", replay.summary)
                    self.state_changed.emit("Done")
                    return
                if replay.fallback_task:
                    self.log_line.emit(f"Routine fallback -> planner: {replay.reason}")
                    text = replay.fallback_task
            if await self._point(text):
                return
            self._pointing.hide()  # whatever comes next, those numbers are out of date
            if text.lower().startswith("type ") and DENY_TEXT.search(text) and not await self._ask(text, "this looks like a dangerous command"):
                self.state_changed.emit("Paused")
                return
            backend = self._get_live_backend() if live_mode else DryRunBackend()
            cut_off = self._cut_off
            hands = Stoppable(backend, lambda: cut_off.is_set() or self._killswitch.stopped)
            try:
                with self._using_hands():
                    if text.lower().startswith("scroll ") and live_mode:
                        await self._aim_at_window(self._hands()[1])
                    local_res = await asyncio.to_thread(try_local_command, text, hands, dry_run=dry_run)
            except Stopped:
                self._typed.clear()
                self.state_changed.emit("Paused")
                return
            if local_res.matched:
                self._typed.clear()
                if local_res.error:
                    self._fail(local_res.error)
                else:
                    if local_res.typed:
                        self._remember_typing(local_res.typed)
                        self._history.record_type(local_res.typed)
                    else:
                        self._history.record_shortcut(text)
                    self.log_line.emit(f"Instant: {local_res.summary}")
                    self._last_result = ("done", local_res.summary)
                    self.state_changed.emit("Paused" if self._killswitch.stopped else "Done")
                    await self._renumber()
                return

        # 2. Full Tandem streaming vision + planner brain
        cfg = self._make_config()
        if live_mode and split_spec(cfg.provider)[0] == "fake":
            msg = "Demo model only runs in Dry-run mode. Pick a real model in Settings for Drive mode."
            self._fail(msg)
            return

        self.state_changed.emit("Thinking")
        self.log_line.emit(f"Task ({'Drive' if live_mode else 'Dry-run'}): {text}")

        clock = SessionClock()
        tele = Telemetry(cfg.runs_dir, clock)
        tasks = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)
        ring = FrameRing(cfg.ring_size)
        capturer = None
        executor = None

        try:
            provider = get_provider(cfg.provider, cfg)
            decider_spec = cfg.decider
            try:
                decider = get_decider(decider_spec, cfg)
            except Exception:
                decider = get_decider("local", cfg)

            display = pick_display(cfg.display)
            cap_backend = make_backend("auto", cfg.exclude_bundle_ids)
            shield_on = bool(self.prefs.get("incognito_shield", cfg.incognito_shield))
            exclude_apps = tuple(cfg.exclude_bundle_ids)
            capturer = Capturer(
                cap_backend,
                display,
                clock,
                ring,
                fps=cfg.fps,
                max_edge=cfg.max_edge,
                align=align_for_model(cfg.provider),
                jpeg_quality=cfg.jpeg_quality,
                gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
                display_picker=(lambda: pick_display(0)) if cfg.display == 0 else None,
                redactor=lambda disp: collect_redactions(disp, incognito_shield=shield_on, exclude_apps=exclude_apps),
            )
            self._capturer = capturer
            capturer.start()
            mode_label = "Background" if background_mode else ("Drive" if live_mode else "Dry-run")
            self.log_line.emit(f"Watching {display.name or f'display {display.display_id}'} ({display.width_pt:.0f}x{display.height_pt:.0f}) via {cap_backend.name} [{mode_label}]")

            exec_backend = self._get_live_backend() if live_mode else DryRunBackend()

            def on_target(gx: float, gy: float, raw: str, is_live: bool) -> None:
                # Never pop up an overlay window in Drive mode (it can retile
                # windows on Hyprland and throw off click coordinates!).
                if not is_live and self.prefs.get("show_overlay", False):
                    self.overlay_target.emit(gx, gy, f"[dry] {raw}", "#38bdf8")
                self.state_changed.emit("Working")

            executor = _OverlayExecutor(
                exec_backend, clock, self._killswitch, live=live_mode, on_target=on_target, background=background_mode
            )
            gate = SafetyGate(
                decider,
                threshold=cfg.risk_threshold,
                timeout_s=cfg.risk_timeout_s,
                mode=cfg.risk_check,
                confirm=self._confirm_ui,
                live=live_mode,
                control_at=self._control_name if live_mode else None,
            )

            def printer(msg: str) -> None:
                self.log_line.emit(msg)
                if msg.startswith("say: "):
                    self._announce(msg[5:].strip().strip('"'))

            provider_vendor = split_spec(cfg.provider)[0]
            local_vlm = provider_vendor in {"openai-compatible", "ollama", "lmstudio", "vllm"}
            fallback_prov = None
            if cfg.fallback_provider:
                try:
                    fallback_prov = get_provider(cfg.fallback_provider, cfg)
                except Exception:
                    fallback_prov = None
            brain = Brain(
                provider=provider,
                fallback_provider=fallback_prov,
                decider=decider,
                ring=ring,
                executor=executor,
                gate=gate,
                clock=clock,
                telemetry=tele,
                tasks=tasks,
                killswitch=self._killswitch,
                printer=printer,
                cursor=cursor_position,
                ax_chain=element_chain,
                active_window=active_window,
                user_idle=(self._monitor.idle_for if self._monitor else None),
                controls=Controls(),
                selection_info=focused_selection_info if live_mode else None,
                document_texts=read_document_texts,
                config=BrainConfig(
                    max_turns=cfg.turns_for(live_mode),
                    max_seconds=cfg.seconds_for(live_mode),
                    max_tokens=cfg.max_tokens,
                    frames_per_turn=cfg.frames_per_turn,
                    app_response_timeout_s=cfg.app_response_timeout_s,
                    coordinate_space=cfg.coordinate_space,
                    tool_calls=cfg.tool_calls,
                    incognito_shield=bool(self.prefs.get("incognito_shield", cfg.incognito_shield)),
                    skip_image_when_clear=local_vlm,
                    dry_run=dry_run,
                    show_events=False,
                ),
            )
            route = classify_intent_mode(text)
            if route.mode == "answer":
                brain.hints.append(
                    "The user is asking a read-only question about what is on screen. "
                    "Answer briefly with say and finish with done; avoid mutating clicks unless needed."
                )
            elif route.mode == "show":
                brain.hints.append(
                    f"Show-Me mode: locate {route.target!r} and tell the user where it is with say and done. Do NOT click it."
                )
            self._active_brain = brain
            res = await brain.run(text)
            summary = res.summary or res.error or res.status
            self.log_line.emit(f"Result ({res.status}): {summary}")
            self._last_result = (res.status, summary)
            if res.status in {"stopped", "interrupted", "timeout", "max_turns"} and brain.confirmed:
                self._checkpoint.save(
                    task=text,
                    window=brain._turn_window or "",
                    completed_steps=brain.confirmed,
                    remaining_hint=summary,
                )
            if res.status == "done" or (dry_run and res.status in {"max_turns", "unverified"}):
                self.state_changed.emit("Done")
            elif res.status in {"stopped", "interrupted"}:
                self.state_changed.emit("Paused")
            else:
                self._fail(summary)
        except asyncio.CancelledError:
            self.state_changed.emit("Paused")
            raise
        except Exception as exc:
            self._fail(f"{type(exc).__name__}: {exc}")
        finally:
            self._active_brain = None
            if executor is not None:
                executor.release_all()
            if capturer is not None:
                capturer.stop()
            self._capturer = None
            tele.close()
            tasks.close()

    # -------------------------------------------------- hands-free voice loop
    async def _set_voice(self, enable: bool) -> None:
        if enable and self._live_on:
            await self._set_live(False)
        if not enable:
            if self._voice_task is not None and not self._voice_task.done():
                self._voice_task.cancel()
                await asyncio.gather(self._voice_task, return_exceptions=True)
            self._voice_task = None
            self._voice_on = False
            self.voice_toggled.emit(False)
            self.mic_level.emit(0.0)
            self.state_changed.emit("Idle")
            return
        if self._voice_on:
            return
        self._voice_on = True
        self.voice_toggled.emit(True)
        self._voice_task = asyncio.create_task(self._voice_loop())

    async def _voice_loop(self) -> None:
        cfg = self._make_config()
        local = self._local_stt()
        try:
            stt = make_stt(cfg.stt, cfg)
            listener = self._make_listener(stt, local)
            if local is not None:
                # Load it now: it answers when the cloud fails, and while asleep.
                asyncio.create_task(self._warm(local))
            if self._handsfree.asleep and local is None and self._wake_detector() is None:
                self._handsfree.asleep = False
            self.log_line.emit(f"Listening ({stt.name}) — speak naturally")
            self.state_changed.emit(self._resting_state())
            await listener.run()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.error_occurred.emit(f"Voice failed: {exc}")
            self.log_line.emit(f"Voice failed: {type(exc).__name__}: {exc}")
        finally:
            self._voice_on = False
            self.voice_toggled.emit(False)
            self.mic_level.emit(0.0)
            self.state_changed.emit("Idle")

    async def _warm(self, stt: ParakeetLocalTranscription) -> None:
        try:
            await stt.warm()
        except Exception as exc:
            self.log_line.emit(f"Offline speech model did not load: {exc}")
            if self._handsfree.asleep:
                self._handsfree.asleep = False
                self._announce("The offline speech model does not work, so I cannot sleep. I am listening.")
                self._show_resting_state()

    def _make_listener(self, stt: STT, local: STT | None) -> Listener:
        def problem(message: str) -> None:
            self.log_line.emit(message)
            self.error_occurred.emit(message)

        def speech_start() -> None:
            if not self._handsfree.asleep:
                self.speech_started.emit()

        def transcribing() -> None:
            if not self._busy and not self._confirm_futs and not self._handsfree.asleep:
                self.state_changed.emit("Thinking")

        def end_silence_ms() -> int:
            patience = int(self.prefs.get("end_silence_ms", 900))
            # "Stop" should not wait out the pause a whole sentence needs, but
            # someone who chose a longer pause still needs part of it.
            return max(450, patience // 2) if self._busy else patience

        async def on_wake(ev) -> None:
            self._handsfree.asleep = False
            kw = getattr(ev, "keyword", "") or "wake word"
            self.log_line.emit(f"Woke via KeywordSpotter ({kw})")
            if not getattr(ev, "trailing_pcm", b""):
                self._announce("Listening.")
            self._show_resting_state()

        self._agc.reset()
        self._aec.clear_reference()
        return Listener(
            # "Stop" and "confirm" must not wait for a network, or need one.
            lambda: local if local is not None and (self._handsfree.asleep or self._busy or self._confirm_futs) else stt,
            self._on_heard,
            fallback=local,
            speaking=lambda: self._speaker.speaking,
            on_interrupt=self._on_interrupt,
            end_silence_ms=end_silence_ms,
            on_level=self.mic_level.emit,
            on_speech_start=speech_start,
            on_partial=self._on_partial if local is not None else None,
            urgent=lambda: self._busy or bool(self._confirm_futs),
            on_transcribing=transcribing,
            on_problem=problem,
            agc=self._agc if self.prefs.get("mic_agc", True) else None,
            aec=self._aec if self.prefs.get("software_aec", True) else None,
            wakeword=self._wake_detector(),
            is_asleep=lambda: self._handsfree.asleep,
            on_wake=on_wake,
        )

    # ------------------------------------------------------ realtime live mode
    def _live_control_listener(self, cfg: Config, voice_playing) -> Listener | None:
        """The ear for words that must work whatever the realtime model does:
        "stop", "confirm", "no", "go to sleep" and "turn off the microphone"."""
        local = self._local_stt()
        try:
            stt = local or make_stt(cfg.stt, cfg)
        except Exception as exc:
            self.log_line.emit(f"No spoken stop in Live mode: {exc}")
            return None

        async def heard(transcript: str) -> None:
            intent = self._handsfree.route(transcript, busy=True, confirming=bool(self._confirm_futs))
            if intent.kind in {"stop", "yes", "no", "sleep", "mic_off"}:
                self.log_line.emit(f"Heard: {transcript!r}")
                await self._act_on(intent)

        return Listener(
            lambda: stt,
            heard,
            fallback=local,
            speaking=lambda: voice_playing() or self._speaker.speaking,
            on_interrupt=self._on_interrupt,
            on_partial=self._on_partial if local is not None else None,
            urgent=lambda: True,
            end_silence_ms=lambda: 450,
            on_problem=self.log_line.emit,
        )

    async def _set_live(self, enable: bool) -> None:
        if enable and self._voice_on:
            await self._set_voice(False)
        if not enable:
            if self._live_task is not None and not self._live_task.done():
                self._live_task.cancel()
                await asyncio.gather(self._live_task, return_exceptions=True)
            self._live_task = None
            self._live_on = False
            self.live_toggled.emit(False)
            self.mic_level.emit(0.0)
            self.state_changed.emit("Idle")
            return
        if self._live_on:
            return
        self._handsfree.asleep = self._handsfree.dictating = False
        self._live_held_at = None
        self._killswitch.reset()  # an earlier stop would silently block every live action
        self._live_on = True
        self.live_toggled.emit(True)
        self._live_task = asyncio.create_task(self._live_loop())

    async def _live_loop(self) -> None:
        """Always-on multimodal session (Gemini Live or OpenAI Realtime) watching
        your screen and hearing your voice simultaneously."""
        from ..live import LiveAgent, ProviderGrounder, Resolver, make_backend as make_live_rt

        cfg = self._make_config()
        mode = self.prefs.get("mode", "dry-run")
        live_mode = mode in {"drive", "background"}
        background_mode = mode == "background"
        clock = SessionClock()
        ring = FrameRing(cfg.ring_size)
        display = pick_display(cfg.display)
        cap_backend = make_backend("auto", cfg.exclude_bundle_ids)
        # When display == 0 (Auto), automatically follow whichever monitor holds
        # the active window (so opening X on DP-3 while the bar is on DP-2 works!).
        picker = (lambda: pick_display(0)) if cfg.display == 0 else None
        shield_on = bool(self.prefs.get("incognito_shield", cfg.incognito_shield))
        exclude_apps = tuple(cfg.exclude_bundle_ids)
        capturer = Capturer(
            cap_backend,
            display,
            clock,
            ring,
            fps=1.0,
            max_edge=cfg.max_edge,
            jpeg_quality=cfg.jpeg_quality,
            display_picker=picker,
            redactor=lambda disp: collect_redactions(disp, incognito_shield=shield_on, exclude_apps=exclude_apps),
        )
        self._capturer = capturer
        capturer.start()

        # Loaded on the first word, it would keep that first "stop" waiting.
        local = self._local_stt()
        warming = asyncio.create_task(self._warm(local)) if local is not None else None
        engine = self
        player = self._live_player = AudioStreamPlayer(
            rate=24000, echo_tail_s=0.65, on_playback_pcm=self._on_playback_pcm
        ).start()
        speech = EnergyVAD(rate=16000, margin_db=10.0, min_db=-46.0, noise_db=-52.0)
        tool_busy = False
        control_task: asyncio.Task | None = None

        class _LocalLiveSession:
            """Minimal Session adapter so LiveAgent runs locally inside the desktop app."""

            def __init__(self) -> None:
                self.cfg = cfg
                self.ring = ring
                self.clock = clock
                self.mode = mode if live_mode else "dry-run"
                self.state: dict = {}
                self.current = None
                self.job: asyncio.Task | None = None  # the delegated task
                self.tasks = self

            async def emit(self, kind: str, **data) -> None:
                if kind == "say" and data.get("text"):
                    engine.say_received.emit(str(data["text"]))
                    engine.log_line.emit(f"Live: {data['text']}")
                elif kind == "live.transcript" and data.get("text"):
                    role = data.get("role", "")
                    text = str(data["text"]).strip()
                    if role == "user" and text:
                        engine.transcript_updated.emit(text)
                    elif role == "agent":
                        engine._live_said = text
                    if data.get("final") and text:
                        who = "You" if role == "user" else "Tandem"
                        engine.log_line.emit(f"{who}: {text}")
                elif kind == "error" and data.get("message"):
                    engine.log_line.emit(f"Live error: {data['message']}")
                elif kind == "computer.label.updated" and data.get("label"):
                    engine.state_changed.emit(str(data["label"]))

            async def emit_media(self, kind: int, payload: bytes) -> None:
                if kind == 3 and payload and engine._live_held_at is None:
                    player.write(payload)

            async def label(self, value: str) -> None:
                engine.state_changed.emit(value)

            async def live_act(self, lines: list[str]) -> list[str]:
                nonlocal tool_busy
                from ..commands import parse_line

                if engine._live_held_at is not None:
                    return [f"skipped: {TOLD_TO_STOP}"]
                tool_busy = True
                if not engine._busy:
                    engine._killswitch.reset()  # "stop" ended the previous action, not this one
                try:
                    frame = ring.newest()
                    if not frame:
                        return ["error: no screen frame yet"]
                    exec_backend = engine._get_live_backend() if live_mode else DryRunBackend()

                    def on_target(gx: float, gy: float, raw: str, is_live: bool) -> None:
                        if not is_live and engine.prefs.get("show_overlay", False):
                            engine.overlay_target.emit(gx, gy, f"[dry] {raw}", "#38bdf8")

                    ex = _OverlayExecutor(
                        exec_backend, clock, engine._killswitch, live=live_mode, on_target=on_target, background=background_mode
                    )
                    decider = get_decider("local", cfg)
                    gate = SafetyGate(
                        decider,
                        confirm=engine._confirm_ui,
                        live=live_mode,
                        control_at=engine._control_name if live_mode else None,
                    )
                    done: list[str] = []
                    for line in lines:
                        cmd = parse_line(line, width=frame.width, height=frame.height)
                        if not hasattr(cmd, "verb"):
                            done.append(f"invalid: {line}")
                            continue
                        v = await gate.check(cmd, frame)
                        if v.action == "deny":
                            done.append(f"denied: {line}")
                            break
                        with engine._using_hands():
                            r = await ex.execute(cmd, frame)
                        if r.error:
                            done.append(f"error: {r.error}")
                            break
                        shown = f"type ({len(cmd.args['text'])} characters)" if cmd.verb == "type" else cmd.raw
                        engine.log_line.emit(f"Live act: {shown}")
                        done.append(cmd.raw)
                    return done
                finally:
                    tool_busy = False

            async def start(self, text: str) -> dict:
                if engine._live_held_at is not None:
                    raise ValueError(TOLD_TO_STOP)
                self.job = await engine._start_task(text)
                return {"task_id": 1, "title": text, "state": "running"}

            def get(self, task_id: int) -> int:
                return task_id

            def list(self) -> list[int]:
                return [1] if self.job is not None else []

            def describe(self, task: int) -> dict:
                if engine._busy:
                    return {"state": "running"}
                state, note = engine._last_result
                return {"state": state, "notes": [note]}

            async def stop(self) -> None:
                await engine._stop_task()

        session = _LocalLiveSession()
        rt_backend = None
        agent = None
        try:
            # Someone who asked for a longer pause needs it here too.
            patience = int(self.prefs.get("end_silence_ms", 900))
            rt_kwargs: dict[str, Any] = {"silence_ms": max(cfg.live_silence_ms, patience if patience > 900 else 0)}
            if split_spec(cfg.live_provider)[0] in {"openai-realtime", "realtime", "openai"}:
                rt_kwargs["speak"] = bool(self.prefs.get("speak_replies", False))
            rt_backend = make_live_rt(cfg.live_provider, cfg, **rt_kwargs)
            decider = get_decider("local", cfg)
            grounder = None
            # Prefer dedicated grounder if its key is configured; otherwise fall
            # back to the user's chosen planner model (e.g. openai:gpt-6.3-astra)
            # so Live mode can still visually locate elements without a Gemini key!
            for g_spec in (cfg.grounder, cfg.provider):
                if not g_spec or g_spec.startswith("fake:"):
                    continue
                try:
                    vendor = split_spec(g_spec)[0]
                    key_vendor = {"gemini-computer-use": "gemini", "claude": "anthropic", "google": "gemini"}.get(vendor, vendor)
                    if vendor in {"codex", "claude-cli", "gemini-cli", "ollama", "lmstudio", "vllm"} or cfg.api_key(key_vendor):
                        grounder = ProviderGrounder(g_spec, cfg)
                        break
                except Exception:
                    grounder = None

            async def ax_q():
                # Map AT-SPI2 global desktop elements into the current frame's pixel
                # coordinates (only elements on the captured display), off-thread.
                frame = ring.newest()
                if frame is None:
                    return None
                try:
                    raw_els = await asyncio.wait_for(asyncio.to_thread(query_actionable_elements), timeout=1.0)
                except Exception:
                    return None
                if not raw_els:
                    return None
                m = Mapping.for_frame(frame)
                sx = frame.width / max(1.0, m.width_pt)
                sy = frame.height / max(1.0, m.height_pt)
                mapped: list[dict] = []
                for el in raw_els:
                    cx = float(el["x"]) + float(el["w"]) / 2.0
                    cy = float(el["y"]) + float(el["h"]) / 2.0
                    if m.to_shot(cx, cy) is None:
                        continue
                    mapped.append(
                        {
                            "role": el["role"],
                            "title": el["title"],
                            "x": (float(el["x"]) - m.origin_x) * sx,
                            "y": (float(el["y"]) - m.origin_y) * sy,
                            "w": float(el["w"]) * sx,
                            "h": float(el["h"]) * sy,
                        }
                    )
                return mapped or None

            # When a vision grounder is available, use it directly on Linux so
            # AT-SPI2 never wastes 1.5s or false-matches Qt/tray widgets instead
            # of browser/web UI (e.g. X.com Notifications vs system tray).
            resolver = Resolver(None if grounder is not None else ax_q, grounder, ring.newest, chooser=decider)
            agent = LiveAgent(session, rt_backend, resolver, decider)
            if warming is not None:
                await warming
            await agent.start()
            g_name = grounder.name if grounder else "none (AX only)"
            self.log_line.emit(
                f"Live mode ON ({rt_backend.name}, grounder={g_name}) — watching "
                f"{'active display' if picker else (display.name or 'screen')} & listening"
            )
            self.state_changed.emit("Listening")

            control = self._live_control_listener(cfg, lambda: player.is_playing)
            if control is not None:
                control_task = asyncio.create_task(control.transcripts())

            async for chunk, rate in mic_chunks(rate=16000, chunk_ms=40):
                if not self._live_on:
                    break
                # The realtime model is deaf while its own tool runs, so "stop"
                # and "confirm" need an ear that is not.
                if control is not None:
                    # Always when it costs nothing and sends nothing anywhere.
                    if self._local_stt() is not None or tool_busy or self._busy or self._confirm_futs:
                        control.feed(chunk, rate)
                    else:
                        control.vad.reset()
                # Acoustic echo guard: mute desk mic while agent voice is playing
                # (+ echo tail) or while a tool is running, so the realtime model
                # NEVER hears its own speaker output and talks to itself.
                if not player.is_playing:  # fed all along, so it knows how loud the room is
                    began = any(ev.kind == "start" for ev in speech.feed(chunk))
                    if began and self._live_held_at is not None and time.monotonic() - self._live_held_at > 0.7:
                        self._live_held_at = None  # they are asking for something new
                if player.is_playing or tool_busy:
                    self.mic_level.emit(0.0)
                    pcm24 = bytes(len(resample(chunk, rate, 24000)))
                    agent.feed_audio(pcm24)
                    continue
                self.mic_level.emit(pcm_rms(chunk))
                agent.feed_audio(resample(chunk, rate, 24000))
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.log_line.emit(f"Live mode error: {exc}")
            self.error_occurred.emit(f"Live mode failed ({cfg.live_provider}): {exc}")
            self.state_changed.emit("Error")
        finally:
            if control_task is not None:
                control_task.cancel()
            self._live_player = None
            await player.close()
            if agent is not None:
                try:
                    await agent.close()
                except Exception:
                    pass
            elif rt_backend is not None:
                try:
                    await rt_backend.close()
                except Exception:
                    pass
            capturer.stop()
            self._capturer = None
            self._live_on = False
            self.live_toggled.emit(False)
            self.mic_level.emit(0.0)
            self.state_changed.emit("Idle")
