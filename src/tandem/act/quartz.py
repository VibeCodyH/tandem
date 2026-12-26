"""Live input injection with Quartz CGEvent. Only used with --live.

Every event we post carries OUR_TAG in kCGEventSourceUserData so the
listen-only tap in `interrupt.py` can tell agent input from user input.
"""
from __future__ import annotations

import time

from .clipboard import PASTE_MIN_CHARS, paste_darwin
from .events import OSEvent

OUR_TAG = 0x05C7D1FE  # "tandem" marker in kCGEventSourceUserData


class QuartzBackend:
    name = "quartz"

    def __init__(self) -> None:
        import Quartz as Q

        self.Q = Q
        self.source = Q.CGEventSourceCreate(Q.kCGEventSourceStateHIDSystemState)
        # Let our events through even right after real user input.
        Q.CGEventSourceSetLocalEventsSuppressionInterval(self.source, 0.0)
        self.buttons_down: set[str] = set()
        self.down_codes: dict[str, int] = {}

    def _tag(self, ev) -> None:
        self.Q.CGEventSetIntegerValueField(ev, self.Q.kCGEventSourceUserData, OUR_TAG)

    def _post(self, ev, flags: int) -> None:
        Q = self.Q
        Q.CGEventSetFlags(ev, flags)
        self._tag(ev)
        Q.CGEventPost(Q.kCGHIDEventTap, ev)

    def _cursor(self) -> tuple[float, float]:
        p = self.Q.CGEventGetLocation(self.Q.CGEventCreate(None))
        return p.x, p.y

    def _mouse_types(self, button: str):
        Q = self.Q
        return {
            "left": (Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseUp, Q.kCGEventLeftMouseDragged, Q.kCGMouseButtonLeft),
            "right": (Q.kCGEventRightMouseDown, Q.kCGEventRightMouseUp, Q.kCGEventRightMouseDragged, Q.kCGMouseButtonRight),
            "middle": (Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseUp, Q.kCGEventOtherMouseDragged, Q.kCGMouseButtonCenter),
        }[button]

    def character_code(self, key: str) -> int:
        # Resolve the active layout without posting a probe. Never substitute
        # ANSI positions when a layout cannot produce the requested character.
        from AppKit import NSEvent
        from .keys import KEY_CODES

        for name, code in KEY_CODES.items():
            if len(name) != 1:
                continue
            probe = self.Q.CGEventCreateKeyboardEvent(self.source, code, True)
            self.Q.CGEventSetFlags(probe, 0)
            event = NSEvent.eventWithCGEvent_(probe)
            if event and (event.charactersIgnoringModifiers() or "").lower() == key:
                return code
        raise ValueError("unavailable key in active layout")

    def _send_cmd_v(self) -> None:
        from .keys import KEY_CODES, MODIFIER_FLAGS

        Q = self.Q
        cmd_flag = MODIFIER_FLAGS["cmd"]
        v_code = KEY_CODES["v"]
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(self.source, v_code, down)
            self._post(ev, cmd_flag)

    def post(self, e: OSEvent) -> None:
        Q = self.Q
        if e.kind == "sleep":
            time.sleep(e.ms / 1000.0)
            return
        if e.kind in {"mouse_move", "mouse_down", "mouse_up", "mouse_drag"}:
            x, y = (e.x, e.y) if e.x is not None else self._cursor()
            down_t, up_t, drag_t, btn = self._mouse_types(e.button)
            if e.kind == "mouse_move":
                etype = drag_t if self.buttons_down else Q.kCGEventMouseMoved
            elif e.kind == "mouse_down":
                etype = down_t
                self.buttons_down.add(e.button)
            elif e.kind == "mouse_up":
                etype = up_t
                self.buttons_down.discard(e.button)
            else:
                etype = drag_t
            ev = Q.CGEventCreateMouseEvent(self.source, etype, (x, y), btn)
            if e.kind in {"mouse_down", "mouse_up"}:
                Q.CGEventSetIntegerValueField(ev, Q.kCGMouseEventClickState, e.click_state)
            self._post(ev, e.flags)
            return
        if e.kind in {"key_down", "key_up"}:
            down = e.kind == "key_down"
            code = self.down_codes.get(e.key)
            if code is None:
                code = self.character_code(e.key) if len(e.key) == 1 else e.keycode
            ev = Q.CGEventCreateKeyboardEvent(self.source, code, down)
            self._post(ev, e.flags)
            if down:
                self.down_codes[e.key] = code
            else:
                self.down_codes.pop(e.key, None)
            return
        if e.kind == "unicode":
            text = e.text or ""
            if len(text) >= PASTE_MIN_CHARS and paste_darwin(text, send_cmd_v=self._send_cmd_v):
                return
            for down in (True, False):
                ev = Q.CGEventCreateKeyboardEvent(self.source, 0, down)
                Q.CGEventKeyboardSetUnicodeString(ev, len(text.encode("utf-16-le")) // 2, text)
                self._post(ev, e.flags)
            time.sleep(0.004)
            return
        if e.kind == "scroll":
            loc = (e.x, e.y) if e.x is not None and e.y is not None else self._cursor()
            phase_field = getattr(Q, "kCGScrollWheelEventScrollPhase", None)
            phase_began = getattr(Q, "kCGScrollPhaseBegan", 1)
            phase_ended = getattr(Q, "kCGScrollPhaseEnded", 4)
            ev = Q.CGEventCreateScrollWheelEvent(self.source, Q.kCGScrollEventUnitLine, 2, e.dy, e.dx)
            if hasattr(Q, "CGEventSetLocation"):
                Q.CGEventSetLocation(ev, loc)
            if phase_field is not None:
                Q.CGEventSetIntegerValueField(ev, phase_field, phase_began)
            self._post(ev, e.flags)
            if phase_field is not None:
                end_ev = Q.CGEventCreateScrollWheelEvent(self.source, Q.kCGScrollEventUnitLine, 2, 0, 0)
                if hasattr(Q, "CGEventSetLocation"):
                    Q.CGEventSetLocation(end_ev, loc)
                Q.CGEventSetIntegerValueField(end_ev, phase_field, phase_ended)
                self._post(end_ev, e.flags)
            return
        if e.kind == "open":
            from ..open_target import CannotOpen, launch_target

            ok, msg = launch_target(e.text or "")
            if not ok:
                raise CannotOpen(msg)
            return
        raise ValueError(f"unknown event kind {e.kind}")


class DryRunBackend:
    """Records events instead of posting them. Injects nothing."""

    name = "dry-run"

    def __init__(self) -> None:
        self.posted: list[OSEvent] = []

    def _send_cmd_v(self) -> None:
        from .keys import KEY_CODES, MODIFIER_FLAGS

        Q = self.Q
        cmd_flag = MODIFIER_FLAGS["cmd"]
        v_code = KEY_CODES["v"]
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(self.source, v_code, down)
            self._post(ev, cmd_flag)

    def post(self, e: OSEvent) -> None:
        self.posted.append(e)
