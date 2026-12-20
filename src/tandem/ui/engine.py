"""Background async engine connecting the PyQt6 UI to Tandem's Brain, Voice
pipeline, Live mode, Local commands, Linux input backend, and KillSwitch."""
from __future__ import annotations

import asyncio
from pathlib import Path
import threading
import time
from typing import Any

from .qt import QObject, Signal

from ..act import DryRunBackend, make_live_backend
from ..act.ax import active_window, element_chain, query_actionable_elements
from ..act.executor import Executor
from ..act.interrupt import UserInputMonitor
from ..act.mapping import Mapping
from ..audio.sources import AudioStreamPlayer, mic_chunks, pcm_rms, resample, speak_text
from ..audio.stt import make_stt
from ..audio.vad import EnergyVAD
from ..brain import Brain, BrainConfig
from ..capture.backends import make_backend
from ..capture.capturer import Capturer
from ..capture.displays import cursor_position, focus_last_window, is_tandem_window_floating, pick_display
from ..capture.gate import ChangeGate
from ..capture.ring import FrameRing
from ..clock import SessionClock
from ..commands import POINTER
from ..config import Config, load_config, split_spec
from ..decide import get_decider
from ..local_commands import try_local_command
from ..providers import get_provider
from ..safety import KillSwitch, SafetyGate
from ..tasks import TaskStore
from ..telemetry import Telemetry


class _OverlayExecutor(Executor):
    """Executor wrapper that notifies the UI overlay right before each pointer action."""

    def __init__(self, backend, clock, killswitch, *, live: bool, on_target):
        super().__init__(backend, clock, killswitch, live=live)
        self._on_target = on_target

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

    state_changed = Signal(str)  # Idle | Listening | Thinking | Working | Waiting | Paused | Done | Error
    log_line = Signal(str)
    transcript_updated = Signal(str)
    mic_level = Signal(float)
    overlay_target = Signal(float, float, str, str)  # gx, gy, label, hex_color
    confirm_needed = Signal(str, str, int)  # confirm_id, summary, countdown_s
    confirm_cleared = Signal()
    say_received = Signal(str)
    voice_toggled = Signal(bool)
    live_toggled = Signal(bool)
    task_driving = Signal(bool)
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
        self._live_backend = None
        self._active_task: asyncio.Task | None = None
        self._voice_task: asyncio.Task | None = None
        self._live_task: asyncio.Task | None = None
        self._capturer: Capturer | None = None
        self._confirm_futs: dict[str, asyncio.Future] = {}
        self._active_brain: Brain | None = None
        self._voice_on = False
        self._live_on = False
        self._tts_mute_until = 0.0

        # Also write every engine log line to ~/.local/share/tandem/app.log
        self._app_log = Path.home() / ".local" / "share" / "tandem" / "app.log"
        self.log_line.connect(self._write_app_log)

        # Start global listen-only Esc x2 + user-input monitor right away!
        self._start_monitor()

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
            if self._active_brain is not None and self.prefs.get("mode") == "drive":
                self._active_brain.interrupt(f"user {kind}")
                self.log_line.emit(f"Paused: you took over ({kind})")
                self.state_changed.emit("Paused")

        def on_kill() -> None:
            self.log_line.emit("KILL SWITCH: Esc pressed twice — stopping everything!")
            self.stop_all()

        self._monitor = UserInputMonitor(self._killswitch, on_user_input=on_user, on_kill=on_kill).start()
        if self._monitor.error:
            self.log_line.emit(f"Input monitor warning: {self._monitor.error}")

    def _get_live_backend(self):
        if self._live_backend is None:
            self._live_backend = make_live_backend()
        return self._live_backend

    def update_prefs(self, prefs: dict[str, Any]) -> None:
        self.prefs.update(prefs)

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
        cfg.dry_run = self.prefs.get("mode", "dry-run") != "drive"
        cfg.runs_dir = str(Path.home() / ".local" / "share" / "tandem" / "runs")
        return cfg

    # ------------------------------------------------------------ public slots
    def run_text(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        asyncio.run_coroutine_threadsafe(self._run_text_coro(text), self._loop)

    def toggle_voice(self, enable: bool | None = None) -> None:
        target = (not self._voice_on) if enable is None else bool(enable)
        asyncio.run_coroutine_threadsafe(self._set_voice(target), self._loop)

    def toggle_live(self, enable: bool | None = None) -> None:
        target = (not self._live_on) if enable is None else bool(enable)
        asyncio.run_coroutine_threadsafe(self._set_live(target), self._loop)

    def stop_all(self) -> None:
        self._killswitch.trigger("stop")
        asyncio.run_coroutine_threadsafe(self._stop_all_coro(), self._loop)

    def fetch_models(self) -> None:
        asyncio.run_coroutine_threadsafe(self._fetch_models_coro(), self._loop)

    async def _fetch_models_coro(self) -> None:
        from ..providers.discovery import discover_models

        try:
            cfg = self._make_config()
            found = await discover_models(cfg)
            self.models_discovered.emit(found["planner"], found["live"])
            self.log_line.emit(f"Loaded {len(found['planner'])} models from your configured providers")
        except Exception as exc:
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
        if self._monitor is not None:
            self._monitor.stop()
        if self._live_backend is not None and hasattr(self._live_backend, "close"):
            try:
                self._live_backend.close()
            except Exception:
                pass
        self._loop.call_soon_threadsafe(self._loop.stop)

    # ------------------------------------------------------------ task runner
    async def _stop_all_coro(self) -> None:
        for cid, fut in list(self._confirm_futs.items()):
            if not fut.done():
                fut.set_result(False)
        self._confirm_futs.clear()
        self.confirm_cleared.emit()

        for attr in ("_active_task", "_voice_task", "_live_task"):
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

    async def _run_text_coro(self, text: str) -> None:
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            await asyncio.gather(self._active_task, return_exceptions=True)
        self._killswitch.reset()
        self._active_task = asyncio.create_task(self._execute_task(text))
        try:
            await self._active_task
        except asyncio.CancelledError:
            pass

    async def _confirm_ui(self, cmd, verdict) -> bool:
        cid = f"cfm_{int(time.monotonic() * 1000)}"
        fut = self._loop.create_future()
        self._confirm_futs[cid] = fut
        self.state_changed.emit("Waiting")
        summary = f"{cmd.raw} — {verdict.reason or 'requires confirmation'}"
        self.confirm_needed.emit(cid, summary, 30)
        try:
            approved = await asyncio.wait_for(fut, timeout=30.0)
        except TimeoutError:
            approved = False
        finally:
            self._confirm_futs.pop(cid, None)
            self.confirm_cleared.emit()
            self.state_changed.emit("Working")
        return bool(approved)

    async def _execute_task(self, text: str) -> None:
        live_mode = self.prefs.get("mode", "dry-run") == "drive"
        dry_run = not live_mode

        # Keep the hovering glass pill visible while thinking & acting so the
        # user sees the animated status; only hide if explicitly enabled AND
        # the user hasn't disabled auto-hide (default off for the sleek pill).
        if live_mode:
            focus_last_window()
            await asyncio.sleep(0.08)

        await self._execute_task_inner(text, live_mode=live_mode, dry_run=dry_run)

    async def _execute_task_inner(self, text: str, *, live_mode: bool, dry_run: bool) -> None:
        # 1. Try instant offline local command first (<15 ms, zero API cost!)
        if self.prefs.get("local_commands", True):
            low = text.strip().lower().rstrip(".!?")
            if low in {"stop", "cancel", "stop listening", "pause"}:
                self.log_line.emit(f"Command: {text} -> stopping")
                await self._stop_all_coro()
                return
            backend = self._get_live_backend() if live_mode else DryRunBackend()
            local_res = try_local_command(text, backend, dry_run=dry_run)
            if local_res.matched:
                if local_res.error:
                    self.log_line.emit(f"Local error: {local_res.error}")
                    self.error_occurred.emit(local_res.error)
                    self.state_changed.emit("Error")
                else:
                    self.log_line.emit(f"Instant: {local_res.summary}")
                    self.state_changed.emit("Done")
                return

        # 2. Full Tandem streaming vision + planner brain
        cfg = self._make_config()
        if live_mode and split_spec(cfg.provider)[0] == "fake":
            msg = "Demo model only runs in Dry-run mode. Pick a real model in Settings for Drive mode."
            self.log_line.emit(msg)
            self.error_occurred.emit(msg)
            self.state_changed.emit("Error")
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
            capturer = Capturer(
                cap_backend,
                display,
                clock,
                ring,
                fps=cfg.fps,
                max_edge=cfg.max_edge,
                jpeg_quality=cfg.jpeg_quality,
                gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
            )
            self._capturer = capturer
            capturer.start()
            self.log_line.emit(f"Watching {display.name or f'display {display.display_id}'} ({display.width_pt:.0f}x{display.height_pt:.0f}) via {cap_backend.name}")

            exec_backend = self._get_live_backend() if live_mode else DryRunBackend()

            def on_target(gx: float, gy: float, raw: str, is_live: bool) -> None:
                # Never pop up an overlay window in Drive mode (it can retile
                # windows on Hyprland and throw off click coordinates!).
                if not is_live and self.prefs.get("show_overlay", False):
                    self.overlay_target.emit(gx, gy, f"[dry] {raw}", "#38bdf8")
                self.state_changed.emit("Working")

            executor = _OverlayExecutor(exec_backend, clock, self._killswitch, live=live_mode, on_target=on_target)
            gate = SafetyGate(
                decider,
                threshold=cfg.risk_threshold,
                timeout_s=cfg.risk_timeout_s,
                mode=cfg.risk_check,
                confirm=self._confirm_ui,
                live=live_mode,
            )

            def printer(msg: str) -> None:
                self.log_line.emit(msg)
                if msg.startswith("say: "):
                    spoken = msg[5:].strip()
                    self.say_received.emit(spoken)
                    if self.prefs.get("speak_replies"):
                        self._tts_mute_until = time.monotonic() + max(1.4, len(spoken) * 0.075)
                        speak_text(spoken)

            brain = Brain(
                provider=provider,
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
                config=BrainConfig(
                    max_turns=cfg.max_turns,
                    max_seconds=cfg.max_seconds,
                    max_tokens=cfg.max_tokens,
                    frames_per_turn=cfg.frames_per_turn,
                    app_response_timeout_s=cfg.app_response_timeout_s,
                    coordinate_space=cfg.coordinate_space,
                    incognito_shield=bool(self.prefs.get("incognito_shield", cfg.incognito_shield)),
                    dry_run=dry_run,
                    show_events=False,
                ),
            )
            self._active_brain = brain
            res = await brain.run(text)
            summary = res.summary or res.error or res.status
            self.log_line.emit(f"Result ({res.status}): {summary}")
            if res.status in {"done", "max_turns"} or (dry_run and res.status == "unverified"):
                self.state_changed.emit("Done")
            elif res.status in {"stopped", "interrupted"}:
                self.state_changed.emit("Paused")
            else:
                self.state_changed.emit("Error")
        except asyncio.CancelledError:
            self.state_changed.emit("Paused")
            raise
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            self.log_line.emit(f"Error: {err}")
            self.error_occurred.emit(err)
            self.state_changed.emit("Error")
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
        try:
            stt = make_stt(cfg.stt, cfg)
        except Exception as exc:
            self.error_occurred.emit(f"STT setup failed: {exc}")
            self._voice_on = False
            self.voice_toggled.emit(False)
            self.state_changed.emit("Error")
            return

        vad = EnergyVAD(rate=16000, margin_db=10.0, min_db=-46.0, start_ms=90, hangover_ms=900, noise_db=-52.0)
        self.log_line.emit(f"Listening ({stt.name}) — speak naturally")
        self.state_changed.emit("Listening")

        utterance_q: asyncio.Queue[tuple[bytes, int] | None] = asyncio.Queue(maxsize=4)
        busy = False

        async def _mic_reader() -> None:
            try:
                async for chunk, rate in mic_chunks(rate=16000, chunk_ms=30):
                    if not self._voice_on:
                        break
                    # Continuously drain PipeWire while busy/speaking so stale audio never queues up!
                    if (
                        busy
                        or (self._active_task is not None and not self._active_task.done())
                        or time.monotonic() < self._tts_mute_until
                    ):
                        vad.reset()
                        self.mic_level.emit(0.0)
                        continue
                    self.mic_level.emit(pcm_rms(chunk))
                    events = vad.feed(chunk)
                    utterance = next((ev.pcm for ev in events if ev.kind == "end" and ev.pcm), None)
                    if utterance is None:
                        continue
                    # Drop ultra-short clicks/pops (<320ms) or silent glitches before hitting STT
                    if len(utterance) < int(rate * 2 * 0.32) or pcm_rms(utterance) < 0.010:
                        continue
                    if utterance_q.full():
                        try:
                            utterance_q.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    await utterance_q.put((utterance, rate))
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self.log_line.emit(f"Mic error: {exc}")
                self.error_occurred.emit(str(exc))
                self.state_changed.emit("Error")
            finally:
                try:
                    utterance_q.put_nowait(None)
                except asyncio.QueueFull:
                    pass

        reader_task = asyncio.create_task(_mic_reader())
        try:
            while self._voice_on:
                item = await utterance_q.get()
                if item is None or not self._voice_on:
                    break
                utterance, rate = item
                busy = True
                self.state_changed.emit("Thinking")
                try:
                    transcript = await stt.transcribe(utterance, rate)
                except Exception as exc:
                    self.log_line.emit(f"Transcription error: {exc}")
                    self.error_occurred.emit(str(exc))
                    busy = False
                    self.state_changed.emit("Listening")
                    continue
                transcript = transcript.strip()
                if not transcript:
                    busy = False
                    self.state_changed.emit("Listening")
                    continue
                self.transcript_updated.emit(transcript)
                self.log_line.emit(f"Heard: {transcript!r}")
                if transcript.lower().rstrip(".!?") in {"stop listening", "mute mic", "turn off mic"}:
                    self.log_line.emit("Voice turned off by spoken command.")
                    break
                await self._run_text_coro(transcript)
                # Brief cool-down so any trailing TTS / click noise finishes before re-arming VAD
                await asyncio.sleep(0.15)
                busy = False
                if not self.prefs.get("continuous_voice", True):
                    break
                if self._voice_on:
                    self.state_changed.emit("Listening")
        except asyncio.CancelledError:
            pass
        finally:
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
            self._voice_on = False
            self.voice_toggled.emit(False)
            self.mic_level.emit(0.0)
            self.state_changed.emit("Idle")

    # ------------------------------------------------------ realtime live mode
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
        self._live_on = True
        self.live_toggled.emit(True)
        self._live_task = asyncio.create_task(self._live_loop())

    async def _live_loop(self) -> None:
        """Always-on multimodal session (Gemini Live or OpenAI Realtime) watching
        your screen and hearing your voice simultaneously."""
        from ..live import LiveAgent, ProviderGrounder, Resolver, make_backend as make_live_rt

        cfg = self._make_config()
        live_mode = self.prefs.get("mode", "dry-run") == "drive"
        clock = SessionClock()
        ring = FrameRing(cfg.ring_size)
        display = pick_display(cfg.display)
        cap_backend = make_backend("auto", cfg.exclude_bundle_ids)
        # When display == 0 (Auto), automatically follow whichever monitor holds
        # the active window (so opening X on DP-3 while the bar is on DP-2 works!).
        picker = (lambda: pick_display(0)) if cfg.display == 0 else None
        capturer = Capturer(
            cap_backend,
            display,
            clock,
            ring,
            fps=1.0,
            max_edge=cfg.max_edge,
            jpeg_quality=cfg.jpeg_quality,
            display_picker=picker,
        )
        self._capturer = capturer
        capturer.start()

        engine = self
        player = AudioStreamPlayer(rate=24000, echo_tail_s=0.65).start()
        tool_busy = False

        class _LocalLiveSession:
            """Minimal Session adapter so LiveAgent runs locally inside the desktop app."""

            def __init__(self) -> None:
                self.cfg = cfg
                self.ring = ring
                self.clock = clock
                self.mode = "drive" if live_mode else "dry-run"
                self.state: dict = {}
                self.current = None
                self.job = None

            async def emit(self, kind: str, **data) -> None:
                if kind == "say" and data.get("text"):
                    engine.say_received.emit(str(data["text"]))
                    engine.log_line.emit(f"Live: {data['text']}")
                elif kind == "live.transcript" and data.get("text"):
                    role = data.get("role", "")
                    text = str(data["text"]).strip()
                    if role == "user" and text:
                        engine.transcript_updated.emit(text)
                    if data.get("final") and text:
                        who = "You" if role == "user" else "Tandem"
                        engine.log_line.emit(f"{who}: {text}")
                elif kind == "error" and data.get("message"):
                    engine.log_line.emit(f"Live error: {data['message']}")
                elif kind == "computer.label.updated" and data.get("label"):
                    engine.state_changed.emit(str(data["label"]))

            async def emit_media(self, kind: int, payload: bytes) -> None:
                if kind == 3 and payload:
                    player.write(payload)

            async def label(self, value: str) -> None:
                engine.state_changed.emit(value)

            async def live_act(self, lines: list[str]) -> list[str]:
                nonlocal tool_busy
                from ..commands import parse_line

                tool_busy = True
                try:
                    frame = ring.newest()
                    if not frame:
                        return ["error: no screen frame yet"]
                    exec_backend = engine._get_live_backend() if live_mode else DryRunBackend()

                    def on_target(gx: float, gy: float, raw: str, is_live: bool) -> None:
                        if not is_live and engine.prefs.get("show_overlay", False):
                            engine.overlay_target.emit(gx, gy, f"[dry] {raw}", "#38bdf8")

                    ex = _OverlayExecutor(exec_backend, clock, engine._killswitch, live=live_mode, on_target=on_target)
                    decider = get_decider("local", cfg)
                    gate = SafetyGate(decider, confirm=engine._confirm_ui, live=live_mode)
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
                        r = await ex.execute(cmd, frame)
                        if r.error:
                            done.append(f"error: {r.error}")
                            break
                        engine.log_line.emit(f"Live act: {cmd.raw}")
                        done.append(cmd.raw)
                    return done
                finally:
                    tool_busy = False

            async def start(self, text: str) -> dict:
                await engine._run_text_coro(text)
                return {"task_id": 1, "title": text}

            async def stop(self) -> None:
                await engine._stop_all_coro()

        session = _LocalLiveSession()
        rt_backend = None
        agent = None
        try:
            rt_kwargs: dict[str, Any] = {"silence_ms": cfg.live_silence_ms}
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
                    raw_els = await asyncio.wait_for(asyncio.to_thread(query_actionable_elements), timeout=0.35)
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
            await agent.start()
            g_name = grounder.name if grounder else "none (AX only)"
            self.log_line.emit(
                f"Live mode ON ({rt_backend.name}, grounder={g_name}) — watching "
                f"{'active display' if picker else (display.name or 'screen')} & listening"
            )
            self.state_changed.emit("Listening")

            async for chunk, rate in mic_chunks(rate=16000, chunk_ms=40):
                if not self._live_on:
                    break
                # Acoustic echo guard: mute desk mic while agent voice is playing
                # (+ echo tail) or while a tool is running, so the realtime model
                # NEVER hears its own speaker output and talks to itself.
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
