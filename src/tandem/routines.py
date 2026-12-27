"""Secret-free semantic routines & parameterized voice macros (`macros.toml`).

Clean-room design (inspired by ZeroDrag & opendive):
- Records steps strictly by semantic accessibility identity `(role, name)` —
  never raw pixel screenshots, never password fields.
- Auto-disqualifies any recording that touches `"password text"` or types
  credentials/tokens/OTPs (`redact_secrets` + secret heuristics).
- Supports parameterized `{{slot}}` voice phrases (e.g. `"email {{person}} about {{topic}}"`),
  optional `expect` assertions (`expect_window`, `expect_control`, `expect_gone`),
  and native-speed replay falling back seamlessly to Tandem-4B on any miss.
- Strict voice/user-only execution guard: untrusted `source="model"` callers
  can NEVER trigger saved user routines (defends against prompt injection).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import tomllib
from typing import Any, Callable

from .act.atspi import Reading, Target
from .act.events import HeldState, OSEvent, plan_events
from .act.keys import parse_combo
from .commands import parse_line
from .pointing import match_name
from .safety.shield import redact_secrets

DEFAULT_MACROS_PATH = Path.home() / ".config" / "tandem" / "macros.toml"

_SLOT_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_SENSITIVE_FIELD = re.compile(r"\b(?:password|passcode|passphrase|pin|otp|cvv|ssn|secret|token|2fa)\b", re.I)
_OTP_CODE = re.compile(r"^\d{6,8}$")


@dataclass(frozen=True)
class RoutineStep:
    action: str  # click | double | type | press | open | wait
    role: str = ""
    name: str = ""
    text: str = ""  # for type / press / open (may include {{slot}})
    expect_window: str = ""
    expect_control: str = ""
    expect_gone: str = ""


@dataclass(frozen=True)
class Routine:
    name: str
    phrase: str  # e.g. "email {{person}} about {{topic}}"
    app: str = ""
    steps: tuple[RoutineStep, ...] = ()

    @property
    def slots(self) -> tuple[str, ...]:
        seen: list[str] = []
        for m in _SLOT_RE.finditer(self.phrase):
            if m.group(1) not in seen:
                seen.append(m.group(1))
        return tuple(seen)

    def match_phrase(self, utterance: str) -> dict[str, str] | None:
        """Match spoken `utterance` against `self.phrase`, extracting `{{slot}}` values."""
        cleaned = re.sub(r"[.!?]+$", "", (utterance or "").strip()).strip()
        if not cleaned:
            return None
        parts: list[str] = []
        pos = 0
        for m in _SLOT_RE.finditer(self.phrase):
            parts.append(re.escape(self.phrase[pos : m.start()]))
            parts.append(f"(?P<{m.group(1)}>.+?)")
            pos = m.end()
        parts.append(re.escape(self.phrase[pos:]))
        pattern = "^" + "".join(parts) + "$"
        hit = re.match(pattern, cleaned, flags=re.I)
        if not hit:
            return None
        return {k: v.strip() for k, v in hit.groupdict().items()}


def substitute_slots(text: str, values: dict[str, str]) -> str:
    if not text or not values:
        return text
    return _SLOT_RE.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def _looks_secret(*, role: str = "", name: str = "", text: str = "", window: str = "") -> str | None:
    if (role or "").strip().lower() == "password text":
        return "step targets a password field"
    if _SENSITIVE_FIELD.search(name or ""):
        return f"step targets sensitive field {name!r}"
    if text:
        if redact_secrets(text) != text:
            return "typed text contains a credential or token"
        if _OTP_CODE.match(text.strip()) and _SENSITIVE_FIELD.search(window or ""):
            return "typed text looks like a one-time security code"
    return None


class RoutineRecorder:
    """Collects semantic `(role, name)` steps and auto-disqualifies on secrets."""

    def __init__(self, name: str, phrase: str, *, app: str = "") -> None:
        self.name = name
        self.phrase = phrase
        self.app = app
        self.steps: list[RoutineStep] = []
        self.disqualified_reason: str | None = None

    @property
    def disqualified(self) -> bool:
        return self.disqualified_reason is not None

    def record(self, step: RoutineStep, *, window: str = "") -> bool:
        """Append `step` if secret-free; returns False and disqualifies routine if secret detected."""
        if self.disqualified:
            return False
        bad = _looks_secret(role=step.role, name=step.name, text=step.text, window=window)
        if bad:
            self.disqualified_reason = bad
            self.steps.clear()
            return False
        self.steps.append(step)
        return True

    def finish(self) -> Routine | None:
        if self.disqualified or not self.steps:
            return None
        return Routine(name=self.name, phrase=self.phrase, app=self.app, steps=tuple(self.steps))


def _toml_str(s: str) -> str:
    return json.dumps(s)


def dump_routines_toml(routines: list[Routine]) -> str:
    lines: list[str] = ["# Tandem semantic voice routines (secret-free: role + name only)", ""]
    for r in routines:
        lines.append("[[routines]]")
        lines.append(f"name = {_toml_str(r.name)}")
        lines.append(f"phrase = {_toml_str(r.phrase)}")
        if r.app:
            lines.append(f"app = {_toml_str(r.app)}")
        for s in r.steps:
            lines.append("[[routines.steps]]")
            lines.append(f"action = {_toml_str(s.action)}")
            if s.role:
                lines.append(f"role = {_toml_str(s.role)}")
            if s.name:
                lines.append(f"name = {_toml_str(s.name)}")
            if s.text:
                lines.append(f"text = {_toml_str(s.text)}")
            if s.expect_window:
                lines.append(f"expect_window = {_toml_str(s.expect_window)}")
            if s.expect_control:
                lines.append(f"expect_control = {_toml_str(s.expect_control)}")
            if s.expect_gone:
                lines.append(f"expect_gone = {_toml_str(s.expect_gone)}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def load_routines_toml(text: str) -> list[Routine]:
    data = tomllib.loads(text) if text.strip() else {}
    out: list[Routine] = []
    for item in data.get("routines") or []:
        steps = tuple(
            RoutineStep(
                action=str(s.get("action", "")),
                role=str(s.get("role", "")),
                name=str(s.get("name", "")),
                text=str(s.get("text", "")),
                expect_window=str(s.get("expect_window", "")),
                expect_control=str(s.get("expect_control", "")),
                expect_gone=str(s.get("expect_gone", "")),
            )
            for s in (item.get("steps") or [])
        )
        out.append(
            Routine(
                name=str(item.get("name", "")),
                phrase=str(item.get("phrase", "")),
                app=str(item.get("app", "")),
                steps=steps,
            )
        )
    return out


class RoutineStore:
    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path else DEFAULT_MACROS_PATH

    def load(self) -> list[Routine]:
        if not self.path.is_file():
            return []
        return load_routines_toml(self.path.read_text(encoding="utf-8"))

    def save(self, routines: list[Routine]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(dump_routines_toml(routines), encoding="utf-8")
        tmp.replace(self.path)

    def upsert(self, routine: Routine) -> None:
        existing = [r for r in self.load() if r.name != routine.name]
        existing.append(routine)
        self.save(existing)

    def match(self, utterance: str) -> tuple[Routine, dict[str, str]] | None:
        for r in self.load():
            slots = r.match_phrase(utterance)
            if slots is not None:
                return r, slots
        return None


@dataclass(frozen=True)
class ReplayResult:
    completed: bool
    steps_run: int
    summary: str
    failed_step: int | None = None
    reason: str = ""
    fallback_task: str = ""


class RoutineRunner:
    """Executes semantic routines at native OS speed with 4B fallback on any miss."""

    def __init__(
        self,
        *,
        read_controls: Callable[[], Reading],
        backend: Any,
        ax_press: Callable[[Target], bool] | None = None,
        active_window: Callable[[], str | None] | None = None,
        open_fn: Callable[[str], tuple[bool, str]] | None = None,
    ) -> None:
        self.read_controls = read_controls
        self.backend = backend
        self.ax_press = ax_press
        self.active_window = active_window
        self.open_fn = open_fn

    def _find_target(self, step: RoutineStep, slots: dict[str, str]) -> Target | None:
        reading = self.read_controls()
        want_name = substitute_slots(step.name, slots)
        cands = reading.targets
        if step.role:
            role_filtered = [t for t in cands if t.role.lower() == step.role.lower()]
            if role_filtered:
                cands = role_filtered
        hits = match_name(cands, want_name)
        return hits[0] if len(hits) == 1 else None

    def _check_expect(self, step: RoutineStep, slots: dict[str, str]) -> str | None:
        if step.expect_window:
            want_w = substitute_slots(step.expect_window, slots).lower()
            cur_w = (self.active_window() or "").lower() if self.active_window else ""
            if want_w not in cur_w:
                return f"expected window containing {want_w!r}, got {cur_w!r}"
        if step.expect_control or step.expect_gone:
            reading = self.read_controls()
            if step.expect_control:
                want_c = substitute_slots(step.expect_control, slots)
                if not match_name(reading.targets, want_c):
                    return f"expected control {want_c!r} did not appear"
            if step.expect_gone:
                gone_c = substitute_slots(step.expect_gone, slots)
                if match_name(reading.targets, gone_c):
                    return f"control {gone_c!r} is still present"
        return None

    def run(
        self,
        routine: Routine,
        *,
        slots: dict[str, str] | None = None,
        source: str = "voice",
        dry_run: bool = False,
    ) -> ReplayResult:
        """Replay `routine`. Strictly refuses untrusted `source='model'` invocations."""
        if source not in {"voice", "user"}:
            return ReplayResult(
                completed=False,
                steps_run=0,
                summary="blocked",
                failed_step=0,
                reason=f"refused routine {routine.name!r}: routines may only be invoked directly by the user (source={source!r})",
            )
        vals = dict(slots or {})
        ran = 0
        for idx, step in enumerate(routine.steps):
            text = substitute_slots(step.text, vals)
            if step.action in {"click", "double"}:
                target = self._find_target(step, vals)
                if target is None:
                    return ReplayResult(
                        completed=False,
                        steps_run=ran,
                        summary=f"routine paused at step {idx + 1}",
                        failed_step=idx,
                        reason=f"control {step.role!r} {step.name!r} not found unambiguously",
                        fallback_task=f"Continue routine {routine.name!r} from step {idx + 1}: {step.action} {step.name!r}",
                    )
                if not dry_run:
                    if step.action == "click" and self.ax_press is not None and self.ax_press(target):
                        pass
                    else:
                        cx, cy = target.center
                        count = 2 if step.action == "double" else 1
                        self.backend.post(OSEvent("mouse_move", cx, cy))
                        for c in range(1, count + 1):
                            self.backend.post(OSEvent("mouse_down", cx, cy, button="left", click_state=c))
                            self.backend.post(OSEvent("mouse_up", cx, cy, button="left", click_state=c))
            elif step.action == "type":
                if not dry_run:
                    self.backend.post(OSEvent("unicode", text=text))
            elif step.action == "press":
                keys = parse_combo(text)
                if not keys:
                    return ReplayResult(
                        completed=False,
                        steps_run=ran,
                        summary="invalid key combo",
                        failed_step=idx,
                        reason=f"unknown key combo {text!r}",
                    )
                if not dry_run:
                    cmd = parse_line(f"press {'+'.join(keys)}")
                    for ev in plan_events(cmd, None, HeldState()):
                        self.backend.post(ev)
            elif step.action == "open":
                if not dry_run and self.open_fn is not None:
                    ok, msg = self.open_fn(text)
                    if not ok:
                        return ReplayResult(
                            completed=False,
                            steps_run=ran,
                            summary=msg,
                            failed_step=idx,
                            reason=msg,
                            fallback_task=f"Open {text!r} and finish routine {routine.name!r}",
                        )
            ran += 1
            if not dry_run:
                miss = self._check_expect(step, vals)
                if miss:
                    return ReplayResult(
                        completed=False,
                        steps_run=ran,
                        summary=f"postcondition failed at step {idx + 1}",
                        failed_step=idx,
                        reason=miss,
                        fallback_task=f"Continue routine {routine.name!r} after step {idx + 1} ({miss})",
                    )
        return ReplayResult(completed=True, steps_run=ran, summary=f"completed routine {routine.name!r} ({ran} steps)")
