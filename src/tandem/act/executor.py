"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Callable

from ..clock import SessionClock
from ..commands import Command
from ..open_target import CannotOpen
from ..safety.killswitch import KillSwitch
from ..types import Frame
from . import ax
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping
from .win32 import InputError

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait", "open"}
_FIELD_ROLES = {"text", "entry", "password text", "spin button", "combo box"}


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    injected: bool = False
    ax_used: bool = False  # True when executed directly via Accessibility without moving the pointer
    error: str | None = None


class Executor:
    def __init__(
        self,
        backend,
        clock: SessionClock,
        killswitch: KillSwitch | None = None,
        live: bool = False,
        *,
        background: bool = False,
        prefer_ax: bool = False,
    ):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.background = background
        self.prefer_ax = prefer_ax
        self.held = HeldState()
        self.aim: Callable[[float, float], tuple[float, float]] | None = None  # corrects near misses
        self.user_took_over: Callable[[], bool] = lambda: False

    def _stopped(self) -> str | None:
        if self.killswitch.stopped:
            return "stopped by kill switch"
        return "stopped: you took over" if self.user_took_over() else None

    @staticmethod
    def _try_ax_click(cmd: Command, frame: Frame | None) -> bool:
        """Activate a single left-click directly via Accessibility without moving the pointer."""
        if cmd.verb != "click":
            return False
        if cmd.args.get("button", "left") != "left" or int(cmd.args.get("count", 1)) != 1:
            return False
        candidates: list[object] = []
        if getattr(cmd, "target", None) is not None:
            candidates.append(cmd.target)
        elif frame is not None and frame.display is not None and "x" in cmd.args and "y" in cmd.args:
            try:
                gx, gy = Mapping.for_frame(frame).to_global(cmd.args["x"], cmd.args["y"])
                candidates.extend(ax.element_chain(gx, gy, depth=2))
            except Exception:
                pass
        for el in candidates:
            role = str(getattr(el, "role", "") or "").lower().removeprefix("ax")
            if role in _FIELD_ROLES or role in {"textfield", "textarea", "searchfield", "securetextfield"}:
                if ax.focus(el) or ax.press(el):
                    return True
            else:
                if ax.press(el):
                    return True
        return False

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        if self.live and (self.background or self.prefer_ax):
            if cmd.verb == "click" and cmd.args.get("button", "left") == "left" and int(cmd.args.get("count", 1)) == 1:
                if self._stopped():
                    res.error = self._stopped()
                    res.posted_t = self.clock.now()
                    return res
                if await asyncio.to_thread(self._try_ax_click, cmd, frame):
                    res.ax_used = True
                    res.injected = True
                    res.posted_t = self.clock.now()
                    return res
                if self.background:
                    res.error = "cannot click here without moving the pointer; switch to Drive mode to move the mouse"
                    res.posted_t = self.clock.now()
                    return res
            elif self.background and cmd.verb in {"move", "click", "double", "drag"}:
                res.error = f"background mode keeps the pointer yours (cannot run {cmd.verb}; switch to Drive mode)"
                res.posted_t = self.clock.now()
                return res
            elif self.background and cmd.verb == "scroll":
                if getattr(cmd, "target", None) is not None and await asyncio.to_thread(ax.scroll_to, cmd.target):
                    res.ax_used = True
                    res.injected = True
                    res.posted_t = self.clock.now()
                    return res
                res.error = "background mode keeps the pointer yours (cannot scroll without an accessibility target)"
                res.posted_t = self.clock.now()
                return res
            elif self.background and cmd.verb == "type" and getattr(cmd, "target", None) is not None:
                # Focus via AX without moving the pointer before typing (or set_value if non-password).
                await asyncio.to_thread(ax.focus, cmd.target)
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return res
        if self.aim is not None and not self.background and cmd.verb in {"click", "double"} and not cmd.on:
            await self._correct(res.events)
        try:
            await self._post_events(res)
        except (CannotOpen, InputError) as exc:
            res.error = str(exc)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _correct(self, events: list[OSEvent]) -> None:
        placed = [e for e in events if e.kind.startswith("mouse_") and e.x is not None]
        if not placed:
            return
        x, y = await asyncio.to_thread(self.aim, placed[0].x, placed[0].y)
        for e in placed:
            e.x, e.y = x, y

    async def post(self, events: list[OSEvent]) -> str | None:
        """Post events that did not come from a planner command. Returns an error
        or None. Whatever happens, no button or key is left held down."""
        res = ExecResult(None, events)
        try:
            await self._post_events(res)
        except Exception as exc:
            res.error = str(exc)
        finally:
            self.release_all()
        return res.error

    async def _post_events(self, res: ExecResult) -> None:
        prev: OSEvent | None = None
        for ev in res.events:
            res.error = self._stopped()
            if res.error:
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            res.error = self._stopped()
            if res.error:
                break
            # Noted before it is pressed, so a cut-off can never leave it down.
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
            await self._send(ev)
            if ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_up":
                self.held.button = None
            prev = ev

    async def _send(self, ev: OSEvent) -> None:
        """Post one event. A backend that starts a program for each event would
        otherwise keep "stop" from being heard until the last one is out."""
        if not getattr(self.backend, "slow", False):
            self.backend.post(ev)
            return
        sent = asyncio.ensure_future(asyncio.to_thread(self.backend.post, ev))
        try:
            await asyncio.shield(sent)
        except asyncio.CancelledError:
            await asyncio.wait([sent])  # half an event is worse than one more
            raise

    def release_all(self) -> list[OSEvent]:
        evs = release_all(self.held)
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs


class Stopped(Exception):
    """The user stopped this action part way."""


class Stoppable:
    """A backend that refuses to go on once `stopped()` says so, for code that
    posts its own events in a loop on another thread."""

    def __init__(self, backend, stopped: Callable[[], bool]) -> None:
        self.backend = backend
        self.stopped = stopped
        self._down: list[OSEvent] = []

    def __getattr__(self, name):
        return getattr(self.backend, name)

    def post(self, ev: OSEvent) -> None:
        if self.stopped() and ev.kind not in {"key_up", "mouse_up"}:
            for down in reversed(self._down):
                self.backend.post(replace(down, kind=down.kind.replace("_down", "_up")))
            self._down.clear()
            raise Stopped
        if ev.kind in {"key_down", "mouse_down"}:
            self._down.append(ev)
        elif ev.kind in {"key_up", "mouse_up"}:
            self._down = [d for d in self._down if (d.key, d.button) != (ev.key, ev.button)]
        self.backend.post(ev)
