"""The planner loop.

Per turn: take the newest frame, build context, stream the model, parse each
complete line and push it onto a dispatch queue while the model keeps
writing. A single dispatcher task runs safety -> executor in order. After the
stream ends, wait for the screen to react, then start the next turn with the
newest frame, held modifiers and confirmed commands.
"""
from __future__ import annotations

import asyncio
import re
import sys
import time
from dataclasses import dataclass, field, replace
from typing import Callable, TextIO, Protocol

from ..act.events import HeldState, OSEvent
from ..act.executor import ExecResult
from ..act.mapping import Mapping
from ..capture.gate import verify_scroll_direction
from ..capture.redact import point_in_rects
from ..clock import ActionTiming, SessionClock
from ..commands import MUTATING, NORM1000, Command, LineParser, Rejected, coordinate_space, parse_line
from ..decide import base as dq
from ..decide.base import Decider
from ..providers.base import Message, Provider
from ..safety.gate import SafetyGate, Verdict
from ..safety.killswitch import KillSwitch
from ..safety.shield import DocumentTaintGuard, blocked_window_reason, sanitize_untrusted
from ..tasks import TaskStore
from ..telemetry import Telemetry
from ..toolcalls import NO_SUCH_TOOL, TOOLS, use_tools
from ..types import Frame
from .controls import Controls
from .memory import TokenForecast, compact_talk
from .prompt import build_context, system_prompt, tools_prompt
from .verify import SelectionInfo, check_selection_guard, check_turn_end, should_skip_image

DEICTIC = re.compile(r"\b(this|that|these|those|here|there|it)\b", re.I)


@dataclass
class BrainConfig:
    max_turns: int = 6
    max_seconds: float = 120.0
    # Reasoning models spend this on thinking too; at 600 replies were cut off.
    max_tokens: int = 4096
    frames_per_turn: int = 1
    app_response_timeout_s: float = 1.5
    dry_run: bool = True
    verify_done: bool = True
    done_threshold: float = 0.5  # step_done below this: keep going, or report unverified
    # After a turn that acted but did not say done, ask step_done about the
    # whole task while the next planner turn starts; at or above this the task
    # ends verified and that turn's commands never run. None disables it.
    early_done_threshold: float | None = 0.8
    replan_check: bool | None = None  # default: on in live mode only
    replan_min_area: float = 0.02  # changes smaller than this share of the frame never trigger needs_replan
    show_events: bool = True
    # How the planner writes X Y: "auto" (the provider's convention), "pixels"
    # or "norm1000" (a 0-1000 grid, converted to the frame's pixels).
    coordinate_space: str = "auto"
    # "auto" (what suits the model), "on" (tool calls) or "off" (command lines).
    tool_calls: str = "auto"
    incognito_shield: bool = True  # block model sends on incognito/private windows (password vaults always blocked)
    earlier_screens: int = 2  # at most this many earlier screenshots a tool-call model sees again
    screen_drop_step: int = 2  # drop old screenshots in steps to preserve local KV prefix cache
    compact_at_tokens: int = 10500  # token-forecast watermark for memory compaction (0 disables)
    max_frame_age_s: float | None = 8.0  # live-mode capture-stall guard (None disables)
    end_check: bool = True  # <1 ms deterministic termination verifier (1 bounce budget)
    skip_image_when_clear: bool = False  # controls-only fast turn when 1 unique target & zero visual words
    taint_guard: bool = True  # sticky document-level prompt-injection tainting
    app_notes: dict[str, str] = field(default_factory=dict)  # optional user per-app preference notes


@dataclass
class RunResult:
    status: str  # done | unverified | max_turns | timeout | stuck | stopped | error
    summary: str = ""
    turns: int = 0
    commands: int = 0
    timings: list[ActionTiming] = field(default_factory=list)
    error: str | None = None
    verified_p: float | None = None  # step_done probability when the model said done


class Printer:
    def __init__(self, clock: SessionClock, out: TextIO | None = None):
        self.clock = clock
        self.out = out or sys.stdout

    def __call__(self, msg: str) -> None:
        self.out.write(f"[{self.clock.now():7.3f}] {msg}\n")
        self.out.flush()

    def raw(self, msg: str) -> None:
        self.out.write(msg + "\n")
        self.out.flush()


def _same_action(a: Command, b: Command, slack: float) -> bool:
    if a.verb != b.verb or a.args.keys() != b.args.keys():
        return False
    return all(abs(v - b.args[k]) <= slack if k in {"x", "y", "x1", "y1", "x2", "y2"} else v == b.args[k] for k, v in a.args.items())


def _mono_to_session(clock: SessionClock, mono: float | None) -> float | None:
    return None if mono is None else clock.from_mono(mono)


class FrameSource(Protocol):
    def latest(self, n: int = 1) -> list[Frame]: ...
    def newest(self) -> Frame | None: ...
    async def wait_first(self, timeout: float = 5) -> Frame | None: ...
    async def wait_change_after(self, t: float, timeout: float) -> Frame | None: ...


class CommandSink(Protocol):
    held: HeldState
    killswitch: KillSwitch
    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult: ...
    def release_all(self) -> list[OSEvent]: ...


MAX_COMMANDS = 25  # in one reply; the prompt asks for 6
# After one of these is refused, what follows would act on the wrong thing.
LEADS = re.compile(r"(?:click|double|drag|type|press|open|\w+click)\b", re.I)
EARLIER_SCREENS = 2  # at most this many earlier screenshots a tool-call model sees again
EARLIER_TURNS = 20  # and this many earlier turns, besides the first one
SAME_AGAIN = 3  # the same text typed in this many turns: say so
STUCK_AFTER = 4  # turns in a row that acted without the screen reacting
SAME_SPOT = 0.01  # of the picture's width: closer than this is the same point
SETTLE_S = 0.4  # no further change for this long: the screen has finished reacting


def _left_out(n: int, keep: int, step: int) -> int:
    """How many of the n oldest to leave out: at most `keep` stay, and the number moves in steps."""
    return max(0, -(-(n - keep) // step)) * step


class Brain:
    def __init__(
        self,
        *,
        provider: Provider,
        decider: Decider | None,
        ring: FrameSource,
        executor: CommandSink,
        gate: SafetyGate,
        clock: SessionClock,
        telemetry: Telemetry | None = None,
        tasks: TaskStore | None = None,
        killswitch: KillSwitch | None = None,
        config: BrainConfig | None = None,
        printer: Printer | Callable[[str], None] | None = None,
        cursor: Callable[[], tuple[float, float]] | None = None,
        ax_chain: Callable[[float, float], list] | None = None,
        active_window: Callable[[], str | None] | None = None,
        user_idle: Callable[[], float] | None = None,
        pointer=None,
        controls: Controls | None = None,
        selection_info: Callable[[], SelectionInfo | None] | None = None,
        document_texts: Callable[[], list[str]] | None = None,
        clipboard_counter: Callable[[], int | None] | None = None,
        fallback_provider: Provider | None = None,
    ):
        self.provider = provider
        self.fallback_provider = fallback_provider
        self._escalate_next = False
        # Pointer lane for `point "..."` lines; None = not available here.
        self.pointer = pointer
        # Numbered list of what is on screen; None = the planner works from the picture alone.
        self.controls = controls
        self._lost_place: str | None = None  # why the rest of this reply must not run
        self.decider = decider
        self.ring = ring
        self.tools = TOOLS if use_tools(provider, (config or BrainConfig()).tool_calls) else ()
        self.space = NORM1000 if self.tools else coordinate_space(provider, (config or BrainConfig()).coordinate_space)
        self.executor = executor
        self.gate = gate
        self.clock = clock
        self.telemetry = telemetry
        self.tasks = tasks or TaskStore()
        self.killswitch = killswitch or executor.killswitch
        self.cfg = config or BrainConfig()
        self.print = printer or Printer(clock)
        self.cursor = cursor
        self.ax_chain = ax_chain
        self.active_window = active_window
        self.user_idle = user_idle
        self.selection_info = selection_info
        self.document_texts = document_texts
        self.clipboard_counter = clipboard_counter
        self.confirmed: list[str] = []
        self.feedback: list[str] = []
        self.transcript: list[str] = []
        self.hints: list[str] = []
        self.timings: list[ActionTiming] = []
        self.extra_images: list[Frame] = []
        self.interrupted = asyncio.Event()
        self.user_took_over = asyncio.Event()
        self._steered = asyncio.Event()
        self._pending_steer: list[str] = []
        executor.user_took_over = self.user_took_over.is_set
        self.task_from_partial = False
        self._done_summary: str | None = None
        self._last_dispatch_t: float | None = None
        self._last_turn_dispatch_t: float | None = None
        self._last_turn_changed: bool | None = None
        self._last_mutating_cmd: Command | None = None
        self._verify_retries = 0
        self._turn_window: str | None = None
        self._turn_focus_changed = False
        self._shield_blocked: str | None = None
        self._capture_stalled: str | None = None
        self._watchers: list[asyncio.Task] = []  # app-response clocks, outlive their turn
        self._hold: asyncio.Event | None = None  # set = the next turn's commands may run
        self._turn_mutated = False
        self._typed_before: dict[str, int] = {}  # text -> turns that typed it
        self._acts: list[Command] = []  # what this turn did
        self._acts_before: list[Command] = []  # what the last turn that did anything did
        self._turn_history: list[list[Command]] = []  # last 4 turns for A-B-A-B oscillation detection
        self._same_turns = 0  # turns in a row that did exactly that
        self._turn_cmds: list[Command] = []  # all commands dispatched in current turn (for EndCheck)
        self._turn_said: list[str] = []  # say "..." texts emitted in current turn
        self._turn_spots: dict = {}  # spots listed in current turn
        self._turn_frame_before: Frame | None = None
        self._pending_toggles: list[tuple[Command, object, bool]] = []  # (cmd, target, before_ticked)
        self._end_check_bounces = 0
        self._taint = DocumentTaintGuard()
        self._deep_scanned: set[tuple[int, str]] = set()
        self._taint_tasks: list[asyncio.Task] = []
        self._clipboard_before: int | None = None
        self._talk: list[list[Message]] = []  # the turns so far, for a model that acts through tool calls
        self._told = ("", "")  # the task and task list that conversation has seen
        self._forecast = TokenForecast(compact_at_tokens=self.cfg.compact_at_tokens, keep_recent=self.cfg.earlier_screens)
        self._handover = ""
        self._prefetch_controls: tuple[int, str | None, asyncio.Task] | None = None
        self.last_point = None  # PointResult of the last `point` line

    # ------------------------------------------------------------------ utils
    def _log(self, type_: str, **fields) -> None:
        if self.telemetry:
            self.telemetry.event(type_, **fields)

    def interrupt(self, reason: str = "user input") -> None:
        """Called from the input monitor (any thread) when the user takes over."""
        if reason.startswith("user"):
            self.user_took_over.set()  # also cuts off a drag or typing that has begun
        self.interrupted.set()
        self._log("interrupt", reason=reason)

    def steer(self, text: str) -> None:
        """Redirect a running task mid-flight without losing conversation or screenshots.

        Aborts only the in-flight turn/queue, keeps `_talk` and `Capturer` alive,
        and injects the user's correction into the very next turn.
        """
        clean_text = text.strip()
        if not clean_text:
            return
        self.transcript.append(clean_text)
        self._pending_steer.append(clean_text)
        self._steered.set()
        self.interrupted.set()
        self._log("steer", text=clean_text)

    def add_utterance(self, text: str) -> None:
        """Final transcript. If the task started from a partial, upgrade it."""
        self.transcript.append(text)
        if self.task_from_partial and getattr(self, "task", None):
            self.task_from_partial = False
            if text.strip() != self.task.strip():
                self.feedback.append(f"The user finished speaking; full request: {text!r}")
                self.task = text

    def _cursor_px(self, frame: Frame) -> tuple[int, int] | None:
        if not self.cursor or frame.display is None:
            return None
        try:
            gx, gy = self.cursor()
        except Exception:
            return None
        if (gx, gy) == (0, 0):
            return None  # what desktops that do not tell answer
        return Mapping.for_frame(frame).to_shot(gx, gy)

    async def _decide(self, questions, *, text: str, images=()) -> list | None:
        if self.decider is None:
            return None
        t0 = time.perf_counter()
        try:
            answers = await asyncio.wait_for(self.decider.decide(questions, text=text, images=list(images)), 8.0)
        except Exception as exc:
            self.print(f"decide {','.join(q.name for q in questions)} failed: {type(exc).__name__}: {str(exc)[:120]}")
            self._log("decision_error", questions=[q.name for q in questions], error=str(exc)[:300])
            return None
        ms = (time.perf_counter() - t0) * 1000
        self._log(
            "decision",
            backend=getattr(self.decider, "name", ""),
            ms=round(ms, 1),
            answers=[{k: v for k, v in a.__dict__.items() if v is not None} for a in answers],
        )
        return answers

    # --------------------------------------------------------------- grounding
    async def ground_target(self, utterance: str, frame: Frame) -> None:
        """Resolve 'this/that' to an AX element near the cursor via `target`."""
        if not DEICTIC.search(utterance) or not self.ax_chain or not self.cursor or frame.display is None:
            return
        try:
            gx, gy = self.cursor()
            chain = self.ax_chain(gx, gy)
        except Exception:
            return
        labels, seen = [], set()
        for el in chain:
            lbl = el.label()
            if lbl not in seen:
                seen.add(lbl)
                labels.append((lbl, el))
        if len(labels) < 2:
            if labels:
                self.hints.append(f"Element under the cursor: {labels[0][0]}")
            return
        answers = await self._decide(
            [dq.target([l for l, _ in labels])], text=f"User said: {utterance}", images=[frame]
        )
        if not answers or answers[0].choice is None:
            return
        el = dict(labels)[answers[0].choice]
        m = Mapping.for_frame(frame)
        center = m.to_shot(el.x + el.w / 2, el.y + el.h / 2) if el.w else None
        if center and self.space == NORM1000:
            center = (round(center[0] * 1000 / frame.width), round(center[1] * 1000 / frame.height))
        where = f" at {center[0]} {center[1]}" if center else ""
        self.hints.append(f"User most likely means: {answers[0].choice}{where}")
        self.print(f"target -> {answers[0].choice}{where}")

    # ---------------------------------------------------------------- dispatch
    async def _dispatch(self, cmd: Command, timing: ActionTiming, frame: Frame, assessment: asyncio.Task | None = None) -> None:
        if self.killswitch.stopped or self.interrupted.is_set():
            self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
            if assessment is not None:
                assessment.cancel()
            return
        if self._lost_place and cmd.verb in MUTATING | {"move", "done", "point"}:
            # What follows a click that did not happen would land somewhere else.
            self.confirmed.append(f"{cmd.as_written} (skipped: {self._lost_place})")
            timing.extra["error"] = "skipped"
            if assessment is not None:
                assessment.cancel()
            return
        if cmd.verb == "point":
            if assessment is not None:
                assessment.cancel()  # each line the pointer returns is gated on its own
            await self._point(cmd, timing, frame)
            return
        if cmd.verb == "note":
            self.tasks.note(cmd.args["text"])
        elif cmd.verb == "task":
            self._task_cmd(cmd)
        elif cmd.verb == "say":
            self._turn_said.append(cmd.args["text"])
            self.print(f'say: "{cmd.args["text"]}"')
        elif cmd.verb == "inspect":
            self._inspect(cmd, frame)
        elif cmd.verb == "done":
            self._done_summary = cmd.args["text"] or "done"

        # Pre-execution selection / unsaved-draft guard (live mode, privacy-safe metadata only).
        if not self.cfg.dry_run and self.selection_info is not None and cmd.verb in {"type", "press", "click", "double"}:
            try:
                sel = await asyncio.to_thread(self.selection_info)
            except Exception:
                sel = None
            sg = check_selection_guard(cmd, self.task, sel)
            if sg.action == "skip":
                timing.dispatched_t = self.clock.now()
                timing.extra["verdict"] = "deny"
                timing.extra["error"] = "selection_guard"
                self.confirmed.append(f"{cmd.as_written} (skipped: existing text selected)")
                self.feedback.append(sg.reason)
                self.print(f"  SELECTION GUARD: {sg.reason}")
                self._log("selection_guard_skip", command=cmd.raw, reason=sg.reason)
                if assessment is not None:
                    assessment.cancel()
                self._finish_timing(timing)
                return
            if sg.action == "confirm":
                if assessment is not None:
                    assessment.cancel()
                assessment = asyncio.ensure_future(asyncio.sleep(0, result=Verdict("confirm", sg.reason)))

        if assessment is None:
            win_line = f"\nActive window: {self._turn_window}" if self._turn_window else ""
            context = f"Task: {self.task}{win_line}\nRecent: {self._recent()}"
            assessment = asyncio.ensure_future(self.gate.assess(cmd, frame, context))
        verdict: Verdict = await self.gate.finalize(cmd, await assessment, frame)
        timing.extra["verdict"] = verdict.action
        if verdict.risk is not None:
            timing.extra["risk"] = round(verdict.risk, 3)
            timing.extra["risk_ms"] = round(verdict.decision_ms or 0, 1)
            timing.extra["risk_backend"] = verdict.backend
        if verdict.action == "deny":
            timing.dispatched_t = self.clock.now()
            self.confirmed.append(f"{cmd.as_written} (denied: {verdict.reason})")
            self.print(f"  DENIED {cmd.raw}: {verdict.reason}")
            if cmd.on:
                self._lost_place = f"{cmd.as_written} was denied"
            self._finish_timing(timing)
            return
        # Stale-focus guard (live mode): if the focused window changed unexpectedly
        # before typing (and this turn hasn't intentionally clicked/opened/pressed),
        # refuse to type into the wrong window and let the planner re-observe.
        if (
            not self.cfg.dry_run
            and cmd.verb == "type"
            and self.active_window is not None
            and self._turn_window is not None
            and not self._turn_focus_changed
        ):
            cur_window = self._read_active_window()
            if cur_window is not None and cur_window != self._turn_window:
                timing.dispatched_t = self.clock.now()
                timing.extra["error"] = "stale_focus"
                msg = (
                    f"Active window changed mid-turn ({self._turn_window!r} -> {cur_window!r}); "
                    "skipped type to avoid typing into the wrong window. Re-check the screenshot."
                )
                self.confirmed.append(f"{cmd.as_written} (skipped: active window changed)")
                self.feedback.append(msg)
                self.print(f"  STALE FOCUS: {msg}")
                self._log("stale_focus", expected=self._turn_window, actual=cur_window, command=cmd.raw)
                self._finish_timing(timing)
                return
        if cmd.on and self.controls is not None:
            # Last thing before acting: asking the user can take a minute.
            placed = await asyncio.to_thread(self.controls.place, cmd, frame)
            if placed is None:
                self._lost_place = f"{cmd.as_written} is no longer there"
                timing.dispatched_t = self.clock.now()
                timing.extra["error"] = "control_gone"
                self.confirmed.append(f"{cmd.as_written} (skipped: it is no longer there)")
                self.feedback.append(f"{cmd.as_written}: that control moved out of view, changed or closed, so it and "
                                     "the rest of that reply did not run. Use the new list.")
                self.print(f"  GONE {cmd.as_written}")
                self._finish_timing(timing)
                return
            cmd = placed
            if (
                not self.cfg.dry_run
                and cmd.verb == "click"
                and getattr(cmd, "target", None) is not None
                and getattr(cmd.target, "ticked", None) is not None
            ):
                self._pending_toggles.append((cmd, cmd.target, bool(cmd.target.ticked)))
        # Refuse pointer actions whose coordinates fall inside a redacted/excluded window.
        excluded_rects = frame.meta.get("excluded_rects") or [] if frame is not None else []
        if excluded_rects and frame.display is not None and cmd.verb in {"click", "double", "move", "drag", "scroll"}:
            m = Mapping.for_frame(frame)
            pts: list[tuple[float, float]] = []
            if "x" in cmd.args and "y" in cmd.args:
                pts.append(m.to_global(cmd.args["x"], cmd.args["y"]))
            if "x1" in cmd.args and "y1" in cmd.args:
                pts.append(m.to_global(cmd.args["x1"], cmd.args["y1"]))
            if "x2" in cmd.args and "y2" in cmd.args:
                pts.append(m.to_global(cmd.args["x2"], cmd.args["y2"]))
            if any(point_in_rects(gx, gy, excluded_rects) for gx, gy in pts):
                reason = "target falls inside a private / excluded window"
                timing.dispatched_t = self.clock.now()
                timing.extra["verdict"] = "deny"
                timing.extra["error"] = "excluded_rect"
                self._lost_place = f"{cmd.as_written} targeted an excluded window"
                self.confirmed.append(f"{cmd.as_written} (denied: {reason})")
                self.feedback.append(f"{cmd.as_written} was blocked because it lies inside an excluded/private window.")
                self.print(f"  DENIED {cmd.raw}: {reason}")
                self._log("excluded_rect_blocked", command=cmd.raw, pts=pts)
                self._finish_timing(timing)
                return
        res = await self.executor.execute(cmd, frame)
        timing.dispatched_t = res.posted_t if res.posted_t is not None else self.clock.now()
        self._turn_cmds.append(cmd)
        if cmd.verb in MUTATING | {"move"}:
            self._acts.append(cmd)
        if cmd.verb in MUTATING:
            self._last_dispatch_t = timing.dispatched_t
            self._last_mutating_cmd = cmd
            if cmd.verb in {"click", "double", "open", "press", "drag"}:
                self._turn_focus_changed = True
        status = "ok" if res.error is None else f"error: {res.error}"
        if self.cfg.dry_run and res.events:
            status = "ok, simulated"
        if verdict.action == "confirm":
            status += ", would ask user" if self.cfg.dry_run else ""
        self.confirmed.append(f"{cmd.as_written} ({status})")
        self._report(cmd, res.events, verdict, timing)
        if res.error:
            timing.extra["error"] = res.error
            self.feedback.append(f"{cmd.as_written} failed: {res.error}")
            if cmd.verb == "type" and any(w in res.error.lower() for w in ("took over", "stopped", "interrupted")):
                self.feedback.append(
                    "Typing was interrupted partway; a prefix may already be in the field — "
                    "check the screenshot and do NOT repeat what is already typed."
                )
            if cmd.verb == "open":
                self._lost_place = f"{cmd.as_written} failed"
        self._finish_timing(timing)

    async def _point(self, cmd: Command, timing: ActionTiming, frame: Frame) -> None:
        """Hand one instruction to the pointer lane; gate and run each line it returns."""
        timing.extra["verdict"] = "allow"
        if self.pointer is None:
            timing.dispatched_t = self.clock.now()
            timing.extra["error"] = "no_pointer"
            self.confirmed.append(f"{cmd.raw} (error: no pointer lane)")
            self.feedback.append("point is unavailable here: it needs TANDEM_POINTER and a client with a target app. "
                                 "Use click/move/scroll lines instead.")
            self._finish_timing(timing)
            return
        sub_index = 0

        async def dispatch(line: str) -> bool:
            nonlocal sub_index
            if self.killswitch.stopped or self.interrupted.is_set():
                return False
            f = self.ring.newest() or frame
            sub = parse_line(line, width=f.width, height=f.height)
            if not isinstance(sub, Command) or sub.verb == "point":
                return False
            sub_index += 1
            now = self.clock.now()
            t = ActionTiming(timing.turn, timing.index, f"{line}  [point {sub_index}]", f.t, now, now, now, now)
            self.print(f"  point -> {line}")
            await self._dispatch(sub, t, f)
            last = self.timings[-1] if self.timings else None
            return last is t and t.extra.get("verdict") != "deny" and not t.extra.get("error")

        instruction = cmd.args["text"]
        self.print(f"point: {instruction!r} -> {self.pointer.name}")
        result = await self.pointer.point(
            instruction,
            frames=self.ring,
            dispatch=dispatch,
            should_stop=lambda: self.killswitch.stopped or self.interrupted.is_set(),
            stop_after_press=self.cfg.dry_run,
        )
        timing.dispatched_t = self.clock.now()
        summary = result.summary()
        self.print(f"  {summary}")
        self.confirmed.append(f"{cmd.raw} ({summary})")
        if result.status not in ("done", "pressed"):
            self.feedback.append(f"{cmd.raw} ended: {result.status} {result.detail}".strip())
        if result.status in ("error", "stopped"):
            timing.extra["error"] = f"point_{result.status}"
        self._log("point", instruction=instruction, status=result.status, detail=result.detail, steps=result.steps,
                  step_ms=[round(v, 1) for v in result.step_ms], inference_ms=[round(v, 1) for v in result.inference_ms],
                  setup_ms=round(result.setup_ms, 1), first_press_ms=result.first_press_ms, lines=result.lines)
        self.last_point = result
        self._finish_timing(timing)

    def _report(self, cmd: Command, events: list[OSEvent], verdict: Verdict, timing: ActionTiming) -> None:
        gate = verdict.action
        if verdict.risk is not None:
            gate += f" risk={verdict.risk:.2f} ({verdict.backend}, {verdict.decision_ms:.0f} ms)"
        if verdict.action == "confirm":
            gate += f" [{verdict.reason}]"
        evs = " ".join(e.describe() for e in events if e.kind != "sleep")
        if self.cfg.show_events and evs:
            prefix = "would post" if self.cfg.dry_run else "posted"
            self.print(f"  {prefix}: {evs}")
        self.print(f"  gate: {gate} | {timing.format()}")

    def _finish_timing(self, timing: ActionTiming) -> None:
        self.timings.append(timing)

    def _recent(self) -> str:
        """The last commands for the risk check, without control names: having
        clicked "Submit" says nothing about how risky the next command is."""
        return "; ".join(re.sub(r' \[[^"]*"[^"]*"\]', "", c) for c in self.confirmed[-4:])

    def _task_cmd(self, cmd: Command) -> None:
        op = cmd.args["op"]
        if op == "add":
            t = self.tasks.add(cmd.args["text"])
            self.feedback.append(f"task #{t.id} added ({t.status})")
        elif op == "activate":
            ok = self.tasks.activate(cmd.args["id"])
            self.feedback.append(f"task #{cmd.args['id']} {'activated' if ok else 'not found'}")
        elif op == "done":
            ok = self.tasks.done(cmd.args["id"])
            self.feedback.append(f"task #{cmd.args['id']} {'done' if ok else 'not found'}")

    def _read_active_window(self) -> str | None:
        if self.active_window is None:
            return None
        try:
            return self.active_window()
        except Exception:
            return None

    def _cancel_prefetch_controls(self) -> None:
        if self._prefetch_controls is not None:
            _, _, task = self._prefetch_controls
            self._prefetch_controls = None
            if not task.done():
                task.cancel()

    def _start_prefetch_controls(self, frame: Frame | None) -> None:
        """Speculatively read AT-SPI/AX/UIA controls in the background right after settle."""
        if self.controls is None or frame is None or self.cfg.dry_run:
            return
        self._cancel_prefetch_controls()
        win = self._read_active_window()
        if blocked_window_reason(win, incognito_shield=self.cfg.incognito_shield):
            return
        task = asyncio.create_task(
            asyncio.to_thread(self.controls.look, frame, incognito_shield=self.cfg.incognito_shield)
        )
        self._prefetch_controls = (frame.seq, win, task)

    async def _load_controls(self, frame: Frame) -> dict:
        pref = self._prefetch_controls
        self._prefetch_controls = None
        if pref is not None:
            seq, win, task = pref
            if seq == frame.seq and win == self._turn_window:
                try:
                    return await task
                except Exception as exc:
                    self._log("controls_error", error=str(exc)[:200])
                    return {}
            if not task.done():
                task.cancel()
        try:
            return await asyncio.to_thread(self.controls.look, frame, incognito_shield=self.cfg.incognito_shield)
        except Exception as exc:
            self._log("controls_error", error=str(exc)[:200])
            return {}

    def _look_closer(self, cmd: Command) -> None:
        """After a click that did nothing, show the planner that spot enlarged,
        so it corrects its aim instead of clicking the same point again."""
        frame = self.ring.newest()
        if cmd.verb not in {"click", "double"} or frame is None:
            return
        w, h = min(320, frame.width), min(200, frame.height)
        x = min(max(0, cmd.args["x"] - w // 2), frame.width - w)
        y = min(max(0, cmd.args["y"] - h // 2), frame.height - h)
        self.feedback.append("Do not click the same point again unless the close-up shows it is right.")
        self._inspect(Command("inspect", {"x": x, "y": y, "w": w, "h": h}, f"inspect {x} {y} {w} {h}"), frame)

    def _inspect(self, cmd: Command, frame: Frame) -> None:
        """Crop the region from the newest frame for the next turn, with exact
        coordinate mapping back to full-screenshot space, plus AX info."""
        from io import BytesIO

        from PIL import Image

        a = cmd.args
        try:
            img = Image.open(BytesIO(frame.jpeg))
            x0 = max(0, min(frame.width, int(a["x"])))
            y0 = max(0, min(frame.height, int(a["y"])))
            x1 = max(0, min(frame.width, int(a["x"] + a["w"])))
            y1 = max(0, min(frame.height, int(a["y"] + a["h"])))
            if x1 <= x0 or y1 <= y0:
                self.feedback.append(
                    f"inspect failed: empty crop ({x0},{y0})-({x1},{y1}) in {frame.width}x{frame.height}"
                )
                return
            box = (x0, y0, x1, y1)
            crop_w, crop_h = x1 - x0, y1 - y0
            crop = img.crop(box)
            scale = min(4.0, 1024 / max(crop_w, crop_h, 1))
            if scale > 1.0:
                out_w = max(1, round(crop_w * scale))
                out_h = max(1, round(crop_h * scale))
                crop = crop.resize((out_w, out_h), Image.Resampling.LANCZOS)
            buf = BytesIO()
            crop.convert("RGB").save(buf, "JPEG", quality=88)
            sx = crop_w / max(1, crop.width)
            sy = crop_h / max(1, crop.height)
            self.extra_images.append(
                Frame(jpeg=buf.getvalue(), width=crop.width, height=crop.height, t=frame.t, label=f"inspect {box}")
            )
            if self.space == NORM1000:
                gx0 = round(x0 * 1000 / max(1, frame.width))
                gy0 = round(y0 * 1000 / max(1, frame.height))
                gx1 = round(x1 * 1000 / max(1, frame.width))
                gy1 = round(y1 * 1000 / max(1, frame.height))
                self.feedback.append(
                    f"inspect crop attached (image 2): region ({gx0},{gy0})-({gx1},{gy1}) on 0-1000 grid "
                    f"(resized to {crop.width}x{crop.height}). Crop pixels are NOT screen coordinates — "
                    f"map back to the 0-1000 grid before clicking: "
                    f"grid_x = {gx0} + crop_x * {(gx1 - gx0) / max(1, crop.width):.4f}, "
                    f"grid_y = {gy0} + crop_y * {(gy1 - gy0) / max(1, crop.height):.4f}."
                )
            else:
                self.feedback.append(
                    f"inspect crop attached (image 2): region ({x0},{y0})-({x1},{y1}) of "
                    f"{frame.width}x{frame.height} resized to {crop.width}x{crop.height}. "
                    f"Crop pixels are NOT screen pixels — map back before clicking: "
                    f"screen_x = {x0} + crop_x * {sx:.4f}, screen_y = {y0} + crop_y * {sy:.4f}."
                )
        except Exception as exc:
            self.feedback.append(f"inspect failed: {exc}")
        if self.ax_chain and frame.display is not None:
            gx, gy = Mapping.for_frame(frame).to_global(a["x"] + a["w"] / 2, a["y"] + a["h"] / 2)
            try:
                chain = self.ax_chain(gx, gy)
            except Exception:
                chain = []
            if chain:
                ax_desc = sanitize_untrusted(" < ".join(e.label() for e in chain[:3]))
                self.feedback.append("AX at inspect center: " + ax_desc)

    # -------------------------------------------------------------- app watch
    async def _watch_app_response(self, timing: ActionTiming) -> None:
        if timing.dispatched_t is None:
            return
        f = await self.ring.wait_change_after(timing.dispatched_t, self.cfg.app_response_timeout_s)
        if f is not None:
            timing.app_response_t = f.t
            timing.extra["app_frame_seq"] = f.seq

    # ------------------------------------------------------------------- turn
    async def _turn(self, turn: int) -> tuple[int, bool]:
        """Run one planner turn. Returns (#commands, stopped_early)."""
        frames = self.ring.latest(self.cfg.frames_per_turn)
        frame = frames[-1]
        request_t = self.clock.now()
        obs_t = max(frame.t, frame.meta.get("verified_t", frame.t))
        if (
            not self.cfg.dry_run
            and self.cfg.max_frame_age_s is not None
            and (request_t - obs_t) > self.cfg.max_frame_age_s
        ):
            wait_for = getattr(self.ring, "wait_for", None)
            fresh = (
                await wait_for(lambda f: max(f.t, f.meta.get("verified_t", f.t)) > obs_t, timeout=2.0)
                if callable(wait_for)
                else None
            )
            if fresh is not None:
                frames = self.ring.latest(self.cfg.frames_per_turn)
                frame = frames[-1]
                request_t = self.clock.now()
                obs_t = max(frame.t, frame.meta.get("verified_t", frame.t))
            else:
                age = request_t - obs_t
                self._capture_stalled = f"Screen capture stalled (last frame {age:.1f}s old)"
                self.print(f"CAPTURE STALLED: {self._capture_stalled}")
                self._log("capture_stalled", turn=turn, frame_age_s=round(age, 2))
                return 0, True
        # feedback clock: this request includes the frames that showed earlier effects
        for t in self.timings:
            if t.app_response_t is not None and t.feedback_t is None and t.extra.get("app_frame_seq", 1 << 30) <= frame.seq:
                t.feedback_t = request_t
        causal_note: str | None = None
        if not self.cfg.dry_run and self._last_turn_dispatch_t is not None:
            delta_ms = round((obs_t - self._last_turn_dispatch_t) * 1000)
            if delta_ms >= 0:
                effect = "screen updated" if self._last_turn_changed else "no visible change yet"
                causal_note = f"Last action ran {delta_ms} ms before this screenshot ({effect})."
            else:
                causal_note = (
                    "Note: this screenshot was captured before your last action finished — "
                    "its effect is not visible here yet; do not repeat it."
                )
        cursor_px = self._cursor_px(frame)
        self._turn_window = self._read_active_window()
        self._turn_focus_changed = False
        fail_closed = frame.meta.get("redaction_fail_closed")
        if fail_closed:
            self._shield_blocked = str(fail_closed)
            self.print(f"SHIELD: paused — fail-closed redaction ({fail_closed})")
            self._log("shield_blocked", turn=turn, reason=str(fail_closed), window=self._turn_window)
            return 0, True
        shield_reason = blocked_window_reason(self._turn_window, incognito_shield=self.cfg.incognito_shield)
        if shield_reason:
            self._shield_blocked = shield_reason
            self.print(f"SHIELD: paused — refusing to send {shield_reason} to {self.provider.name}")
            self._log("shield_blocked", turn=turn, reason=shield_reason, window=self._turn_window)
            return 0, True
        spots = {}
        if self.controls is not None:
            spots = await self._load_controls(frame)
        self._turn_spots = spots
        self._turn_cmds = []
        self._turn_said = []
        self._pending_toggles = []
        self._turn_frame_before = frame
        if self.clipboard_counter is not None:
            try:
                self._clipboard_before = self.clipboard_counter()
            except Exception:
                self._clipboard_before = None
        else:
            self._clipboard_before = None

        # Sticky document-level prompt-injection tainting (full-tree scan once per document).
        if self.cfg.taint_guard:
            doc_key = DocumentTaintGuard.doc_key(0, self._turn_window)
            quick_texts = [self._turn_window or ""] + [t.name for t in (self.controls.listed.values() if self.controls else ())]
            self._taint.scan_texts(doc_key, quick_texts)
            if (
                self.document_texts is not None
                and not self._taint.is_tainted(doc_key)
                and doc_key not in self._deep_scanned
            ):
                self._deep_scanned.add(doc_key)

                async def _bg_scan(dk: tuple[int, str]) -> None:
                    try:
                        texts = await asyncio.to_thread(self.document_texts)
                        if self._taint.scan_texts(dk, texts):
                            if DocumentTaintGuard.doc_key(0, self._turn_window) == dk:
                                self.gate.tainted = True
                            self._log("document_tainted", window=self._turn_window)
                    except Exception:
                        pass

                self._taint_tasks.append(asyncio.create_task(_bg_scan(doc_key)))
            self.gate.tainted = self._taint.is_tainted(doc_key)
        else:
            self.gate.tainted = False

        self._lost_place = None
        safe_window = sanitize_untrusted(self._turn_window) if self._turn_window else None
        a = self.tasks.active()
        told = (self.task, self.tasks.summary())
        known = bool(self._talk) and told == self._told
        self._told = told
        context = build_context(
            task="" if known else self.task,
            frame=frame,
            turn=turn,
            max_turns=self.cfg.max_turns,
            held=self.executor.held.describe(),
            confirmed=self.confirmed,
            feedback=self.feedback,
            tasks_summary="" if known else told[1],
            notes=self.tasks.notes(a.id if a else None),
            transcript=self.transcript,
            cursor_px=cursor_px,
            active_window=safe_window,
            hints=self.hints,
            dry_run=self.cfg.dry_run,
            space=self.space,
            tools=bool(self.tools),
            later=bool(self._talk),
            causal_note=causal_note,
            app_notes=self.cfg.app_notes,
        )
        sent_feedback = list(self.feedback)
        self.feedback = []
        skip_img = self.cfg.skip_image_when_clear and should_skip_image(
            self.task, spots, has_extra_images=bool(self.extra_images)
        )
        images = [] if skip_img else (list(frames) + self.extra_images)
        self.extra_images = []
        listed = "\n\n" + self.controls.describe(spots, frame, self.space) if spots else ""
        system = tools_prompt() if self.tools else system_prompt(
            self.space, pointer=self.pointer is not None, controls=self.controls is not None)
        messages = [Message("system", system), *self._talk_so_far(), Message("user", context + listed)]
        done_before = len(self.confirmed)
        active_provider = self.provider
        escalated = False
        if self._escalate_next and self.fallback_provider is not None:
            active_provider = self.fallback_provider
            self._escalate_next = False
            escalated = True
            self.print(f"turn {turn}: escalating to fallback provider {active_provider.name}")
            self._log("escalated_to_fallback", turn=turn, provider=active_provider.name)
        self.print(
            f"turn {turn}: frame #{frame.seq} age {1000 * (request_t - obs_t):.0f} ms, "
            f"{'controls-only (no image)' if skip_img else f'{frame.width}x{frame.height}, {len(frame.jpeg) // 1024} KB'} -> {active_provider.name}"
        )
        # The names of everything on screen stay out of the log.
        self._log("turn", turn=turn, frame_seq=frame.seq, frame_t=frame.t, request_t=request_t, context=context,
                  controls=len(spots), skipped_image=skip_img, tainted=self.gate.tainted, escalated=escalated)

        parser = LineParser(width=frame.width, height=frame.height, space=self.space, controls=spots)
        queue: asyncio.Queue = asyncio.Queue()
        n_cmds = 0
        watchers: list[asyncio.Task] = []

        async def dispatcher() -> None:
            while True:
                item = await queue.get()
                if item is None:
                    return
                cmd, timing, assessment = item
                if self._hold is not None:
                    await self._hold.wait()  # an overlapped step_done may still end the task
                await self._dispatch(cmd, timing, frame, assessment)
                if timing.extra.get("error") in {"skipped", "control_gone", "stale_focus", "selection_guard"}:
                    continue  # nothing was done, so there is no effect to look for
                if cmd.verb in MUTATING and timing.extra.get("verdict") != "deny":
                    self._turn_mutated = True
                if not self.cfg.dry_run and cmd.verb in MUTATING:
                    w = asyncio.create_task(self._watch_app_response(timing))
                    watchers.append(w)
                    self._watchers.append(w)

        assessments = []
        disp_task = asyncio.create_task(dispatcher())
        replan_task = None
        if self.cfg.replan_check if self.cfg.replan_check is not None else not self.cfg.dry_run:
            replan_task = asyncio.create_task(self._replan_watch(request_t))
        offered = {"tools": self.tools} if self.tools else {}
        stream = active_provider.stream(messages, images=images, max_tokens=self.cfg.max_tokens, **offered)
        line_start: float | None = None
        stopped = refused = False
        typed: set[str] = set()
        text_parts: list[str] = []
        timing_obj = None

        def handle(parsed: list, now: float, ls: float | None) -> None:
            nonlocal n_cmds, refused
            pt = getattr(self.provider, "timing", None)
            headers_t = _mono_to_session(self.clock, getattr(pt, "headers_at", None))
            for p in parsed:
                if isinstance(p, Rejected):
                    self.print(f"rejected: {p.raw!r} ({p.reason})")
                    self._log("rejected", raw=p.raw, reason=p.reason)
                    sentence = self.tools and not getattr(self.provider, "last_calls", None)
                    if not sentence:  # not a call; a small model that reads it again copies it
                        self.feedback.append(f"rejected {p.raw!r}: {p.reason}")
                    if LEADS.match(p.raw) and not refused:
                        refused = True
                        if not sentence:
                            self.feedback.append("nothing after that line ran")
                    continue
                if refused and p.verb in MUTATING | {"move", "done", "point"}:
                    n_cmds += 1
                    continue
                n_cmds += 1
                if p.verb == "type":
                    typed.add(p.args["text"])
                t = ActionTiming(
                    turn=turn,
                    index=n_cmds,
                    command=p.raw,
                    frame_t=obs_t,
                    request_t=request_t,
                    headers_t=headers_t,
                    line_start_t=ls if ls is not None else now,
                    line_done_t=now,
                )
                self.print(f"cmd {turn}.{n_cmds}  {p.raw}")
                win_line = f"\nActive window: {self._turn_window}" if self._turn_window else ""
                context = f"Task: {self.task}{win_line}\nRecent: {self._recent()}"
                assessment = asyncio.create_task(self.gate.assess(p, frame, context))
                assessments.append(assessment)
                queue.put_nowait((p, t, assessment))

        try:
            async for chunk in stream:
                now = self.clock.now()
                text_parts.append(chunk)
                if self.killswitch.stopped or self.interrupted.is_set():
                    stopped = True
                    break
                if n_cmds >= MAX_COMMANDS:
                    self.feedback.append(f"Your reply was cut off after {n_cmds} commands. Send a few at a time.")
                    stopped = True
                    break
                if line_start is None and chunk.strip():
                    line_start = now
                if "\n" in chunk:
                    parsed = parser.feed(chunk)
                    handle(parsed, now, line_start)
                    line_start = now if parser.buffer.strip() else None
                else:
                    parser.feed(chunk)
            else:
                handle(parser.flush(), self.clock.now(), line_start)
            queue.put_nowait(None)
            await disp_task
        except (asyncio.CancelledError, Exception) as exc:
            if isinstance(exc, Exception):
                self.print(f"provider error: {type(exc).__name__}: {str(exc)[:300]}")
                self._log("provider_error", error=str(exc)[:500])
            if sent_feedback:
                self.feedback = sent_feedback + [f for f in self.feedback if f not in sent_feedback]
            children = [disp_task, *assessments, *watchers]
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            stopped = True  # close the model stream below
            raise
        finally:
            if replan_task:
                replan_task.cancel()
            aclose = getattr(stream, "aclose", None)
            if stopped and aclose:
                try:
                    await aclose()
                except Exception:
                    pass
        pt = getattr(active_provider, "timing", None)
        ttft = None
        if pt is not None and pt.first_token_at is not None:
            ttft = (pt.first_token_at - pt.request_start) * 1000
        self._log(
            "turn_done",
            turn=turn,
            commands=n_cmds,
            text="".join(text_parts),
            prose=parser.prose[-5:],
            ttft_ms=ttft,
            input_tokens=getattr(pt, "input_tokens", None),
            output_tokens=getattr(pt, "output_tokens", None),
            cached_tokens=getattr(pt, "cached_tokens", None),
        )
        if stopped and n_cmds == 0 and sent_feedback:
            self.feedback = sent_feedback + [f for f in self.feedback if f not in sent_feedback]
        if self.tools:
            self._remember_turn(
                turn,
                Message("user", context, images=() if skip_img else (frame,)),
                self.confirmed[done_before:],
                provider=active_provider,
            )
            self._forecast.observe(getattr(pt, "input_tokens", None))
            if self._forecast.should_compact(turn=turn, talk_len=len(self._talk)):
                a_now = self.tasks.active()
                comp = await compact_talk(
                    self._talk,
                    task=self.task,
                    keep_recent=self.cfg.earlier_screens,
                    pinned_utterances=self.transcript,
                    notes=self.tasks.notes(a_now.id if a_now else None),
                    prior_handover=self._handover,
                )
                self._talk = comp.talk
                self._handover = comp.handover
                self._forecast.mark_compacted(turn)
                self._log(
                    "memory_compacted",
                    turn=turn,
                    dropped_turns=comp.dropped_turns,
                    pinned_utterances=comp.pinned_count,
                    tokens_before=getattr(pt, "input_tokens", None),
                )
            if getattr(active_provider, "had_bad_json", False):
                self.feedback.append(
                    "One tool call had invalid JSON arguments and did not run; check the screenshot before retrying."
                )
        self._notice_repeats(typed)
        self._notice_same_turn(frame)
        unknown = [p for p in parser.prose if self.tools and p.startswith(NO_SUCH_TOOL)]
        self.feedback += unknown[:1]
        if n_cmds == 0 and not unknown:
            self.feedback.append("Your last reply had no usable tool call. Reply with tool calls only." if self.tools else
                                 "Your last reply had no valid command lines. Reply with commands only.")
            if parser.prose:
                self.print(f"model prose (ignored): {parser.prose[-1][:160]!r}")
        # App-response watchers keep running into the next turn: they only
        # fill in clocks, and the loop waits for the screen to react itself.
        return n_cmds, stopped

    def _remember_turn(self, turn: int, asked: Message, results: list[str], *, provider: Provider | None = None) -> None:
        """Computer-use models learned on a running conversation: screenshot,
        their own call, its result, the next screenshot. Shown only a summary
        of what they did, they do it again. A turn without a call is left out:
        small models that read such an answer of theirs copy it to the end."""
        src = provider or self.provider
        calls = tuple({**c, "id": f"call_{turn}_{i}"} for i, c in enumerate(getattr(src, "last_calls", None) or []))
        if not calls:
            return
        answers = results if len(results) == len(calls) else ["; ".join(results) or "nothing was done"] * len(calls)
        self._talk.append([asked, Message("assistant", getattr(src, "last_said", ""), calls=calls),
                           *(Message("tool", r, call_id=c["id"]) for c, r in zip(calls, answers))])

    def _talk_so_far(self) -> list[Message]:
        """The first turn, which has the task, and the latest ones; pictures only for the last few."""
        # A local server reads everything after a change again, so what is old
        # goes a few at a time and not one every turn.
        blind = _left_out(len(self._talk), self.cfg.earlier_screens, max(1, self.cfg.screen_drop_step))
        gone = _left_out(len(self._talk) - 1, EARLIER_TURNS, 10)
        return [replace(m, content="[old screenshot left out]\n" + m.content, images=()) if m.images and i < blind else m
                for i, turn in enumerate(self._talk) if i == 0 or i > gone for m in turn]

    def _notice_repeats(self, typed: set[str]) -> None:
        for text in typed:
            self._typed_before[text] = self._typed_before.get(text, 0) + 1
            if self._typed_before[text] >= SAME_AGAIN:
                self.feedback.append(
                    f"You have typed {text[:40]!r} in {self._typed_before[text]} turns and the task is still not done. "
                    "Typing it again will not help. Look at what is really on the screen and do it another way."
                )

    @staticmethod
    def _acts_match(a_list: list[Command], b_list: list[Command], slack: float) -> bool:
        return len(a_list) == len(b_list) and all(_same_action(a, b, slack) for a, b in zip(a_list, b_list))

    def _notice_same_turn(self, frame: Frame) -> None:
        """Small models can click one spot until time runs out, or ping-pong A-B-A-B.
        A clock or an ad moving on the screen looks like a reaction, so say it whatever moved."""
        acts, self._acts = self._acts, []
        if not acts:
            return
        slack = SAME_SPOT * frame.width
        before, self._acts_before = self._acts_before, acts
        self._turn_history.append(acts)
        if len(self._turn_history) > 4:
            self._turn_history.pop(0)

        same = self._acts_match(acts, before, slack)
        self._same_turns = self._same_turns + 1 if same else 1
        if self.cfg.dry_run:  # a dry run's picture never changes, and its prompt says so
            return
        if self._same_turns >= 2:
            self.print(f"same action {self._same_turns} turns in a row: {acts[-1].raw}")
            self.feedback.append(
                f"You did the same thing {self._same_turns} turns in a row: {'; '.join(a.as_written for a in acts)}. The screenshot shows "
                "what it led to. If that is not bringing the task closer, doing it again will not help: the target may be "
                "wrong, or that step may already be done. Do the next step, or try another way."
            )
            if self._same_turns == SAME_AGAIN and not self.extra_images:
                self._look_closer(acts[-1])
            if self.fallback_provider is not None:
                self._escalate_next = True
            return
        # Detect A -> B -> A -> B oscillation across the last 4 turns
        if (
            len(self._turn_history) == 4
            and self._acts_match(self._turn_history[0], self._turn_history[2], slack)
            and self._acts_match(self._turn_history[1], self._turn_history[3], slack)
            and not self._acts_match(self._turn_history[2], self._turn_history[3], slack)
        ):
            self.print("oscillation detected (A-B-A-B loop)")
            self._log("oscillation_detected", a=self._turn_history[2][-1].raw, b=self._turn_history[3][-1].raw)
            self.feedback.append(
                "You are oscillating back and forth between the same two actions (A -> B -> A -> B) without progress. "
                "Stop repeating those two steps; try a different control or keyboard shortcut."
            )
            if self.fallback_provider is not None:
                self._escalate_next = True

    async def _replan_watch(self, request_t: float) -> None:
        """Mid-stream stale-plan detection: an unexpected screen change (not
        right after our own action) triggers a `needs_replan` question."""
        checked_seq = 0
        base = self.ring.newest()  # what the planner was shown
        while True:
            await asyncio.sleep(0.1)
            f = self.ring.newest()
            if f is None or not f.changed or f.t <= request_t or f.seq <= checked_seq:
                continue
            if self._last_dispatch_t is not None and f.t - self._last_dispatch_t < 1.0:
                continue
            checked_seq = f.seq
            if self._small_change(f, base):
                continue  # a caret, a counter, the pointer: not a stale plan
            plan = "; ".join(self.confirmed[-6:]) or self.task
            answers = await self._decide([dq.needs_replan()], text=f"Task: {self.task}\nPlan so far: {plan}", images=[f])
            if answers and (answers[0].probability or 0) >= 0.6:
                self.print(f"needs_replan p={answers[0].probability:.2f}: stopping this turn")
                self.feedback.append("The screen changed unexpectedly; re-plan from the new screenshot.")
                self.interrupt("needs_replan")
                return

    def _small_change(self, f: Frame, base: Frame | None = None) -> bool:
        """True when the client says only a small region changed ([] = none).

        Never small when, compared with `base`, a window appeared or closed
        (the client's window count) or the captured area changed size: a
        dialog or sheet matters however few pixels it covers."""
        if base is not None and (
            f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height)
        ):
            return False
        if f.meta.get("small"):
            return True
        rect = f.meta.get("changed_rect")
        if not isinstance(rect, list):
            return False
        if not rect:
            return True
        if len(rect) != 4:
            return False
        return rect[2] * rect[3] < self.cfg.replan_min_area * f.width * f.height

    async def _settle(self) -> bool:
        """Wait (bounded) until the screen shows a reaction to our last action.

        Returns True if a screen change was observed (or no live mutation ran).
        """
        if not self.cfg.dry_run and self._last_dispatch_t is not None:
            end = self.clock.now() + self.cfg.app_response_timeout_s
            changed = seen = await self.ring.wait_change_after(self._last_dispatch_t, self.cfg.app_response_timeout_s)
            # A button lighting up comes first, what it opens a moment later.
            while seen is not None and seen.meta.get("small") and self.clock.now() < end:
                seen = await self.ring.wait_change_after(seen.t, min(SETTLE_S, end - self.clock.now()))
            return changed is not None
        return True

    async def _early_done(self) -> float | None:
        """step_done about the whole task on the settled frame."""
        frame = self.ring.newest()
        if frame is None:
            return None
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: everything the task asks for is complete.",
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        self.print(f"early step_done p={answers[0].probability:.2f} ({answers[0].latency_ms:.0f} ms)")
        return answers[0].probability

    async def _verify_done(self, summary: str) -> tuple[float | None, bool]:
        changed = await self._settle()  # the done turn may have acted: judge the frame that shows it
        frame = self.ring.newest()
        if frame is None:
            return None, changed
        answers = await self._decide(
            [dq.step_done()], text=f"Task: {self.task}\nExpected effect: {summary}", images=[frame]
        )
        if not answers:
            return None, changed
        p = answers[0].probability
        self.print(f"step_done p={p:.2f} ({answers[0].backend}, {answers[0].latency_ms:.0f} ms)")
        return p, changed

    # -------------------------------------------------------------------- run
    async def run(self, task: str) -> RunResult:
        self.task, self._talk = task, []
        self._handover = ""
        self._forecast = TokenForecast(compact_at_tokens=self.cfg.compact_at_tokens, keep_recent=self.cfg.earlier_screens)
        self._cancel_prefetch_controls()
        self._capture_stalled = None
        self._last_turn_dispatch_t = None
        self._last_turn_changed = None
        self._turn_history = []
        self._end_check_bounces = 0
        self._steered.clear()
        self._pending_steer.clear()
        start = self.clock.now()
        if self.tasks.active() is None:
            self.tasks.add(task, activate=True)
        first = await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult("error", error="no frames captured (Screen Recording permission?)")
        if self.transcript:
            await self.ground_target(self.transcript[-1], first)
        else:
            await self.ground_target(task, first)
        result = RunResult("max_turns")
        turn = nothing_moved = 0
        while turn < self.cfg.max_turns:
            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            if self.clock.now() - start > self.cfg.max_seconds:
                result.status = "timeout"
                result.summary = f"I stopped after {self.cfg.max_seconds / 60:g} minutes and did not finish"
                break
            if self.interrupted.is_set():
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                if self._steered.is_set() and not self.user_took_over.is_set():
                    steers = list(self._pending_steer)
                    self._pending_steer.clear()
                    self._steered.clear()
                    self.interrupted.clear()
                    self._done_summary = None
                    if steers:
                        joined = "; ".join(steers)
                        self.task = f"{self.task} — correction: {joined}"
                        self.feedback.append(
                            f"User mid-task steering (overrides conflicting earlier instructions): {joined!r}"
                        )
                        self.print(f"steered mid-task: {joined!r}")
                else:
                    self.print("interrupted: waiting for the user to be idle for 1.5 s")
                    while self.user_idle and self.user_idle() < 1.5 and not self.killswitch.stopped:
                        await asyncio.sleep(0.1)
                    self.interrupted.clear()
                    self.user_took_over.clear()
                    self._steered.clear()
                    self._done_summary = None
                    if not self.cfg.dry_run and callable(getattr(self.ring, "wait_for", None)):
                        resume_t = self.clock.now()
                        await self.ring.wait_for(lambda f: f.t > resume_t, timeout=1.5)
                    self.feedback.append(
                        "User control ended. Work from this fresh screenshot and never replay cancelled input."
                    )
            turn += 1
            early = None
            if (
                self._turn_mutated
                and self.cfg.early_done_threshold is not None
                and self.decider is not None
                and not self.cfg.dry_run
            ):
                # Overlap: the planner starts on the same frame while step_done
                # judges it; the planner's commands wait for the answer.
                self._hold = asyncio.Event()
                early = asyncio.create_task(self._early_done())
            self._turn_mutated = False
            turn_task = asyncio.create_task(self._turn(turn))
            if early is not None:
                try:
                    p = await early
                except BaseException:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
                if p is not None and p >= self.cfg.early_done_threshold:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    self._hold = None
                    self._log("early_done", turn=turn, p=p)
                    result.status, result.verified_p = "done", p
                    result.summary = f"verified complete by step_done (p={p:.2f}) without another planner turn"
                    turn -= 1  # that planner turn was abandoned before it acted
                    break
                self._hold.set()
                self._hold = None
            try:
                n, stopped = await turn_task
            except Exception as exc:
                result.status, result.error = "error", f"{type(exc).__name__}: {str(exc)[:300]}"
                break
            result.commands += n
            if self._capture_stalled is not None:
                result.status = "error"
                result.error = self._capture_stalled
                break
            if self._shield_blocked is not None:
                result.status = "stopped"
                result.summary = f"blocked by privacy shield: {self._shield_blocked}"
                break
            if stopped and self.killswitch.stopped:
                result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                break
            if self._done_summary is not None and not self._steered.is_set():
                summary = self._done_summary
                p, changed = (await self._verify_done(summary)) if self.cfg.verify_done else (None, True)
                result.verified_p = p
                # Deterministic <1 ms EndCheck before accepting done (max 1 bounce per task)
                if self.cfg.end_check and self._end_check_bounces < 1 and turn < self.cfg.max_turns:
                    copied_changed = None
                    if self.clipboard_counter is not None and self._clipboard_before is not None:
                        try:
                            after_cb = self.clipboard_counter()
                            if after_cb is not None:
                                copied_changed = after_cb != self._clipboard_before
                        except Exception:
                            pass
                    ec = check_turn_end(
                        task=self.task,
                        done_summary=summary,
                        said_texts=self._turn_said,
                        turn_cmds=self._turn_cmds,
                        spots=self._turn_spots,
                        screen_changed=changed,
                        copied_changed=copied_changed,
                        dry_run=self.cfg.dry_run,
                    )
                    if not ec.ok:
                        self._end_check_bounces += 1
                        self.print(f"EndCheck ({ec.code}): bouncing planner for 1 corrective turn")
                        self._log("end_check_bounce", turn=turn, code=ec.code)
                        self.feedback.append(ec.feedback)
                        self._done_summary = None
                        self._turn_mutated = False  # don't let _early_done short-circuit the bounce turn
                        continue
                # When using the offline local decider (which cannot see the screen),
                # give the planner one verification turn if a pointer click produced
                # zero visual change before accepting `done`.
                if (
                    not self.cfg.dry_run
                    and self._turn_mutated
                    and not changed
                    and self._last_mutating_cmd is not None
                    and self._last_mutating_cmd.verb in {"click", "double", "drag"}
                    and getattr(self.decider, "name", "") == "local"
                    and self._verify_retries < 1
                    and turn < self.cfg.max_turns
                ):
                    self._verify_retries += 1
                    self.print(
                        f"no screen change after {self._last_mutating_cmd.as_written}; asking planner to verify"
                    )
                    self.feedback.append(
                        f"No screen change detected after {self._last_mutating_cmd.as_written} "
                        f"({self.cfg.app_response_timeout_s:.1f}s). Verify on the new screenshot that "
                        f"the target was actually hit — if it missed, retry{'' if self.tools else ' or use inspect X Y W H to zoom in'}; "
                        "otherwise repeat done."
                    )
                    self._done_summary = None
                    continue
                if p is not None and p < self.cfg.done_threshold:
                    if not self.cfg.dry_run and turn < self.cfg.max_turns:
                        self.print(f"not done yet: step_done p={p:.2f} < {self.cfg.done_threshold}, continuing")
                        self.feedback.append(
                            f"Verifier thinks the task is not done yet (p={p:.2f}). Check the screen and continue."
                        )
                        self._done_summary = None
                        continue
                    why = "dry-run: the screen never changes" if self.cfg.dry_run else "no turns left"
                    result.status = "unverified"
                    result.summary = summary
                    result.error = (
                        f"model said done but step_done p={p:.2f} < {self.cfg.done_threshold} "
                        f"(the latest screenshot does not show the claimed effect; {why})"
                    )
                    break
                result.status, result.summary = "done", summary
                break
            # Let the screen react before the next observation.
            changed = await self._settle()
            # Catch passive `say "Would you like me to..."` turns (1 bounce max)
            if self.cfg.end_check and self._turn_said and self._end_check_bounces < 1 and turn < self.cfg.max_turns:
                ec = check_turn_end(
                    task=self.task,
                    done_summary=None,
                    said_texts=self._turn_said,
                    turn_cmds=self._turn_cmds,
                    spots=self._turn_spots,
                    screen_changed=changed,
                    dry_run=self.cfg.dry_run,
                )
                if not ec.ok:
                    self._end_check_bounces += 1
                    self.print(f"EndCheck ({ec.code}): nudging planner to act directly")
                    self._log("end_check_bounce", turn=turn, code=ec.code)
                    self.feedback.append(ec.feedback)
            # Discrete toggle verification: re-read checkbox/switch/radio boolean state via AX
            if not self.cfg.dry_run and self._pending_toggles and self.controls is not None:
                win_now = await asyncio.to_thread(self.controls.window)
                if win_now is not None:
                    for t_cmd, t_obj, before_val in self._pending_toggles:
                        refound = await asyncio.to_thread(self.controls.refind, t_obj, win_now)
                        if refound is not None and refound.ticked is not None and bool(refound.ticked) == before_val:
                            state_lbl = "ticked" if refound.ticked else "not ticked"
                            self.feedback.append(
                                f"Toggle check: {t_cmd.as_written} is still {state_lbl} after clicking — "
                                "click the tick box directly or press Space."
                            )
                            self._log("toggle_unchanged", command=t_cmd.raw, ticked=refound.ticked)
                self._pending_toggles = []
            # Directional scroll verification: tell the model immediately when a scroll hits an edge
            if (
                not self.cfg.dry_run
                and self._last_mutating_cmd is not None
                and self._last_mutating_cmd.verb == "scroll"
                and self._turn_frame_before is not None
            ):
                after_frame = self.ring.newest()
                if after_frame is not None and after_frame is not self._turn_frame_before:
                    dy = int(self._last_mutating_cmd.args.get("dy", 0))
                    dx = int(self._last_mutating_cmd.args.get("dx", 0))
                    direction = ("down" if dy > 0 else "up") if abs(dy) >= abs(dx) else ("right" if dx > 0 else "left")
                    try:
                        from io import BytesIO
                        from PIL import Image

                        b_im = Image.open(BytesIO(self._turn_frame_before.jpeg))
                        a_im = Image.open(BytesIO(after_frame.jpeg))
                        sv = verify_scroll_direction(b_im, a_im, direction)
                        if sv == "at_edge":
                            self.feedback.append(
                                f"Scroll check: reached the {direction} edge of the scrollable view; "
                                "scrolling further in this direction will not move it."
                            )
                        elif sv == "opposite":
                            self.feedback.append(
                                f"Scroll check: content moved opposite to '{direction}' (scroll sign may be inverted)."
                            )
                    except Exception:
                        pass
            if self._turn_mutated and self._last_dispatch_t is not None:
                self._last_turn_dispatch_t = self._last_dispatch_t
                self._last_turn_changed = changed
            else:
                self._last_turn_dispatch_t = None
                self._last_turn_changed = None
            if changed and turn < self.cfg.max_turns:
                self._start_prefetch_controls(self.ring.newest())
            if not self.cfg.dry_run and self._turn_mutated and not changed and self._last_mutating_cmd is not None:
                self.feedback.append(
                    f"No screen change detected after {self._last_mutating_cmd.as_written} "
                    f"({self.cfg.app_response_timeout_s:.1f}s). The action may have missed — check the "
                    f"screenshot, {'' if self.tools else 'use inspect X Y W H to zoom in, '}or try a keyboard shortcut."
                )
                self._look_closer(self._last_mutating_cmd)
                nothing_moved += 1
                if nothing_moved >= STUCK_AFTER:
                    result.status = "stuck"
                    result.summary = "I am stuck: nothing I try changes the screen"
                    break
            elif changed:
                nothing_moved = 0
        if result.status == "max_turns":
            result.summary = f"I used all {turn} steps and did not finish"
        result.turns = turn
        # Clocks still waiting for a screen change are not worth waiting for.
        self._cancel_prefetch_controls()
        for t_bg in self._taint_tasks:
            if not t_bg.done():
                t_bg.cancel()
        if self._taint_tasks:
            await asyncio.gather(*self._taint_tasks, return_exceptions=True)
            self._taint_tasks = []
        for w in self._watchers:
            w.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        self._watchers = []
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        result.timings = self.timings
        for t in self.timings:
            self._log("timing", **t.to_dict())
        self._log("run_done", status=result.status, summary=result.summary, turns=turn, commands=result.commands, error=result.error)
        return result


def timing_table(timings: list[ActionTiming]) -> str:
    cols = ["observation", "transport", "inference", "line", "dispatch", "app_response", "feedback", "total"]
    short = ["obs", "net", "inf", "line", "disp", "app", "fb", "total"]
    head = f"{'#':>5}  {'command':<34}" + "".join(f"{s:>7}" for s in short)
    rows = [head, "-" * len(head)]
    for t in timings:
        c = t.clocks()
        cells = "".join(f"{'-' if c[k] is None else f'{c[k]:.0f}':>7}" for k in cols)
        cmd = t.command if len(t.command) <= 34 else t.command[:31] + "..."
        rows.append(f"{t.turn}.{t.index:<3}  {cmd:<34}{cells}")
    return "\n".join(rows)
