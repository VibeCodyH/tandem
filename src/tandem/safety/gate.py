"""Safety gate: allow / confirm / deny every command before it runs.

Order of checks:
1. Hard deny rules (dangerous shell text, typing into a terminal like `sudo`).
2. Always-confirm rules (key combos that delete or quit).
3. Decider `risk` score for mutating commands, with a timeout; the offline
   heuristic answers if the decider is slow or fails.
A low risk score never overrides rules 1-2.

In dry-run nothing is injected, so `confirm` verdicts are reported as
"would ask" and the run continues. In live mode the user is asked in the
terminal and a missing answer counts as "no".
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

from ..commands import Command
from ..decide import base as q
from ..decide.base import Answer, Decider
from ..decide.local import LocalDecider
from ..open_target import validate_open_url
from ..types import Frame
from typing import Iterable

from .shield import (
    HIGH_RISK_PATTERN,
    is_send_on_enter_window,
    is_terminal_window,
    normalize_for_guard,
    reveal_hidden_chars,
)

DENY_TEXT = re.compile(
    r"(rm\s+-[a-z]*r[a-z]*f|rm\s+-[a-z]*f[a-z]*r|\bsudo\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{|"
    r"curl[^|]*\|\s*(ba|z)?sh|wget[^|]*\|\s*(ba|z)?sh|\bdiskutil\s+erase|csrutil\s+disable)",
    re.I,
)
CONFIRM_COMBOS = [
    {"cmd", "delete"},
    {"cmd", "shift", "delete"},
    {"cmd", "option", "delete"},
    {"cmd", "q"},
    {"cmd", "option", "escape"},
    {"cmd", "control", "q"},
    {"control", "q"},
    {"option", "f4"},
]
# Tandem's own global summon / toggle shortcuts — the agent must never press them.
SELF_SHORTCUTS = [
    {"option", "space"},
    {"cmd", "option", "f"},
]
SAFE_KEYS = {"up", "down", "left", "right", "tab", "escape", "pageup", "pagedown", "home", "end", "space"}
# Navigation / clipboard / view combos that cannot send, delete or buy anything.
SAFE_COMBOS = [
    {"cmd", "l"}, {"cmd", "t"}, {"cmd", "f"}, {"cmd", "c"}, {"cmd", "a"}, {"cmd", "z"},
    {"cmd", "space"}, {"cmd", "tab"}, {"cmd", "shift", "t"}, {"cmd", "r"}, {"cmd", "["}, {"cmd", "]"},
    {"cmd", "="}, {"cmd", "-"}, {"shift", "tab"}, {"cmd", "shift", "tab"}, {"control", "tab"},
    {"control", "l"}, {"control", "t"}, {"control", "f"}, {"control", "a"}, {"control", "z"},
    {"control", "shift", "t"}, {"control", "="}, {"control", "-"}, {"control", "0"},
    {"control", "shift", "tab"}, {"option", "tab"}, {"option", "left"}, {"option", "right"},
]
CHECK_VERBS = {"click", "double", "drag", "type", "press"}


@dataclass
class Verdict:
    action: str  # allow | confirm | deny
    reason: str = ""
    risk: float | None = None  # normalized 0..1
    decision_ms: float | None = None
    backend: str = ""


def normalized_score(a: Answer, levels: int) -> float | None:
    if a.score is None:
        return None
    s = float(a.score)
    if levels > 1:
        s = s / (levels - 1)
    return max(0.0, min(1.0, s))


RISKY_BUTTON = re.compile(
    r"\b(?:discard|do\s*n[o']?t\s+save|close\s+without\s+saving|empty|shut\s*down|power\s+off|restart|reboot|revert)\b", re.I
)


def risky_control(name: str) -> bool:
    """Is a control with this label one to ask about first? Buttons have short
    names; a long one is content, such as a headline that mentions deleting."""
    name = " ".join(normalize_for_guard(name).split())
    if re.match(r"(format|sign (in|up)|log in)\b", name, re.I):
        return False
    if len(name.split()) > 5:  # "Send message to Alex and Sam" still says what it does first
        name = name.split()[0]
    return bool(HIGH_RISK_PATTERN.search(name) or RISKY_BUTTON.search(name))


class SafetyGate:
    def __init__(
        self,
        decider: Decider | None = None,
        *,
        threshold: float = 0.6,
        timeout_s: float = 2.5,
        mode: str = "mutating",
        levels: int = 5,
        confirm: Callable[[Command, Verdict], Awaitable[bool]] | None = None,
        live: bool = False,
        control_at: Callable[[Command, Frame], str] | None = None,
    ):
        self.decider = decider
        self.control_at = control_at  # name of the control a click lands on
        self.fallback = LocalDecider()
        self.threshold = threshold
        self.timeout_s = timeout_s
        self.mode = mode
        self.levels = levels
        self.confirm = confirm
        self.live = live
        self.held: set[str] = set()
        self.tainted: bool = False  # sticky document-level prompt-injection taint

    @staticmethod
    def _window_from_context(context: str) -> str | None:
        m = re.search(r"^Active window:\s*(.+)$", context or "", re.M)
        return m.group(1).strip() if m else None

    def rule_check(self, cmd: Command, *, window: str | None = None) -> Verdict | None:
        if cmd.verb == "open":
            bad = validate_open_url(cmd.args.get("text", ""))
            if bad:
                return Verdict("deny", bad)
        if cmd.verb == "type" and DENY_TEXT.search(cmd.args["text"]):
            return Verdict("deny", "dangerous shell text")
        if cmd.verb == "type" and ("\n" in cmd.args["text"] or "\r" in cmd.args["text"]) and is_terminal_window(window):
            return Verdict("confirm", "newline executes immediately in terminal")
        if cmd.verb == "drag" or (cmd.verb == "hold" and cmd.args["key"] != "mouse"):
            return Verdict("confirm", "persistent input or drag")
        if cmd.verb == "press":
            keys = {k.removeprefix("right") if k.startswith("right") and k != "right" else k
                    for k in cmd.args["keys"]}
            if any(c == keys for c in SELF_SHORTCUTS):
                return Verdict("deny", f"Tandem's own shortcut {'+'.join(cmd.args['keys'])}")
            if {"cmd", "v"} <= keys or {"control", "v"} <= keys:
                return Verdict("confirm", "clipboard contents are unknown")
            if any(c <= keys for c in CONFIRM_COMBOS):
                return Verdict("confirm", f"irreversible key combo {'+'.join(cmd.args['keys'])}")
            if window and keys in ({"return"}, {"enter"}, {"cmd", "return"}, {"control", "return"}):
                if is_send_on_enter_window(window):
                    return Verdict("confirm", "Enter submits or sends in this app")
        return None

    def needs_risk_check(self, cmd: Command) -> bool:
        if self.mode != "off" and cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            return True  # a button press, same risk as a click
        if self.mode == "off" or cmd.verb not in CHECK_VERBS:
            return False
        if cmd.verb == "press":
            keys = set(cmd.args["keys"])
            return not (keys <= SAFE_KEYS or keys in SAFE_COMBOS)
        return True

    async def risk(self, cmd: Command, frame: Frame | None, context: str) -> tuple[float | None, float, str]:
        question = q.risk(self.levels)
        text = f"Proposed action: {cmd.raw}\n{context}".strip()
        images = [frame] if frame is not None else []
        t0 = time.perf_counter()
        answers = None
        backend = ""
        if self.decider is not None:
            try:
                answers = await asyncio.wait_for(
                    self.decider.decide([question], text=text, images=images), timeout=self.timeout_s
                )
                backend = getattr(self.decider, "name", "decider")
            except Exception as exc:
                backend = f"local (decider failed: {type(exc).__name__})"
        if answers is None:
            answers = await self.fallback.decide([question], text=text)
            backend = backend or "local"
        ms = (time.perf_counter() - t0) * 1000
        return normalized_score(answers[0], self.levels), ms, backend

    async def assess(self, cmd: Command, frame: Frame | None = None, context: str = "") -> Verdict:
        """Rules + risk score, no user interaction. Safe to run concurrently for
        several streamed commands so risk latency overlaps model writing."""
        v = self.rule_check(cmd, window=self._window_from_context(context))
        if v is not None and v.action == "deny":
            return v
        if self.tainted and (v is None or v.action == "allow") and cmd.verb in (CHECK_VERBS | {"open", "hold"}):
            return Verdict("confirm", "active document contains suspected prompt injection")
        if v is None and self.needs_risk_check(cmd):
            score, ms, backend = await self.risk(cmd, frame, context)
            if score is not None and score >= self.threshold:
                v = Verdict("confirm", f"risk {score:.2f} >= {self.threshold}", score, ms, backend)
            else:
                v = Verdict("allow", "", score, ms, backend)
        return v or Verdict("allow")

    async def _name_check(self, cmd: Command, v: Verdict, frame: Frame | None) -> Verdict:
        """"click 412 300" says nothing about what it does. The control there does.
        Asked last, because the command before this one may have put it there."""
        if v.action == "allow" and cmd.verb in {"click", "double"}:
            name = cmd.control
            if not name and self.control_at is not None and frame is not None:
                try:
                    name = await asyncio.to_thread(self.control_at, cmd, frame)
                except Exception:
                    name = ""
            if name and risky_control(name):
                v.action, v.reason = "confirm", "this may not be undoable"
        return v

    async def check(self, cmd: Command, frame: Frame | None = None, context: str = "") -> Verdict:
        return await self.finalize(cmd, await self.assess(cmd, frame, context), frame)

    def ordered_verdict(self, cmd: Command, v: Verdict) -> Verdict:
        # Assessments run concurrently. Only here do we know what ran before this line.
        if v.action == "allow" and (cmd.verb == "hold" or (
            self.held and cmd.verb in CHECK_VERBS | {"move", "scroll"}
        )):
            return Verdict("confirm", "held input: " + ", ".join(sorted(self.held)) if self.held else "hold mouse")
        return v

    async def finalize(self, cmd: Command, v: Verdict, frame: Frame | None = None) -> Verdict:
        """Ask the user for confirmation in command order."""
        v = await self._name_check(cmd, self.ordered_verdict(cmd, v), frame)
        if v.action == "confirm" and self.live:
            ok = False
            if self.confirm is not None:
                try:
                    ok = await self.confirm(cmd, v)
                except Exception:
                    ok = False
            if ok:
                v.action, v.reason = "allow", v.reason + " (confirmed by user)"
            else:
                v.action, v.reason = "deny", v.reason + " (not confirmed)"
        if v.action != "deny":
            if cmd.verb == "hold":
                self.held.add(cmd.args["key"])
            elif cmd.verb == "release":
                if cmd.args["key"] == "all":
                    self.held.clear()
                else:
                    self.held.discard(cmd.args["key"])
        return v


async def terminal_confirm(cmd: Command, verdict: Verdict) -> bool:
    shown = reveal_hidden_chars(cmd.raw)
    prompt = f"\n[confirm] {shown}  ({verdict.reason}). Run it? [y/N] "
    try:
        answer = await asyncio.wait_for(asyncio.to_thread(input, prompt), timeout=60)
    except Exception:
        return False
    return answer.strip().lower() in {"y", "yes"}
