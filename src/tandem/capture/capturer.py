"""Continuous change-gated capture loop on a background thread."""
from __future__ import annotations

import threading
import time
from typing import Callable

from PIL import Image

from ..clock import SessionClock
from ..types import DisplayGeometry, Frame
from .gate import ChangeGate, encode_jpeg, fit_size
from .redact import RedactionPlan, apply_redactions
from .ring import FrameRing


class Capturer:
    """Grabs the chosen display at up to `fps`, keeps changed (or heartbeat)
    frames, encodes them to JPEG and pushes them into a FrameRing."""

    def __init__(
        self,
        backend,
        display: DisplayGeometry,
        clock: SessionClock,
        ring: FrameRing | None = None,
        *,
        fps: float = 4.0,
        max_edge: int = 1280,
        align: int = 1,
        jpeg_quality: int = 70,
        gate: ChangeGate | None = None,
        on_frame: Callable[[Frame], None] | None = None,
        display_picker: Callable[[], DisplayGeometry] | None = None,
        redactor: Callable[[DisplayGeometry], RedactionPlan] | None = None,
    ):
        self.backend = backend
        self.display = display
        self.display_picker = display_picker
        self.redactor = redactor
        self.clock = clock
        self.ring = ring or FrameRing()
        self.fps = fps
        self.max_edge = max_edge
        self.align = max(1, int(align))
        self.jpeg_quality = jpeg_quality
        self.gate = gate or ChangeGate()
        self.on_frame = on_frame
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"grabs": 0, "kept": 0, "errors": 0, "grab_ms": 0.0, "encode_ms": 0.0}
        self.last_error: str | None = None

    def capture_once(self) -> Frame | None:
        if self.display_picker is not None:
            try:
                cur = self.display_picker()
                if cur is not None and (cur.display_id != self.display.display_id or cur.name != self.display.name):
                    self.display = cur
                    # Reset change gate so the new display's first frame is always kept
                    self.gate.reset()
            except Exception:
                pass
        t = self.clock.now()
        t0 = time.monotonic()
        img: Image.Image = self.backend.grab(self.display, self.max_edge)
        plan: RedactionPlan | None = None
        if self.redactor is not None:
            try:
                plan = self.redactor(self.display)
            except Exception as exc:
                plan = RedactionPlan(fail_closed_reason=f"redaction failed: {exc}")
            img = apply_redactions(img, self.display, plan)
        if self.align > 1:
            target = fit_size(img.width, img.height, self.max_edge, align=self.align)
            if target != img.size:
                img = img.resize(target, Image.Resampling.BILINEAR)
        t1 = time.monotonic()
        self.stats["grabs"] += 1
        self.stats["grab_ms"] = round((t1 - t0) * 1000, 1)
        keep, changed, score = self.gate.check(img, t)
        if not keep:
            # The screen still matches the newest kept frame: record that so the
            # observation clock measures real staleness, not gate hold time.
            newest = self.ring.newest()
            if newest is not None:
                newest.meta["verified_t"] = t
                if plan is not None:
                    newest.meta["excluded_rects"] = list(plan.excluded_rects)
                    newest.meta["redaction_fail_closed"] = plan.fail_closed_reason
            return None
        jpeg = encode_jpeg(img, self.jpeg_quality)
        self.stats["encode_ms"] = round((time.monotonic() - t1) * 1000, 1)
        self.stats["kept"] += 1
        meta = {
            "grab_ms": self.stats["grab_ms"],
            "encode_ms": self.stats["encode_ms"],
            "backend": self.backend.name,
            "small": changed and not self.gate.big,
        }
        if plan is not None:
            meta["redacted_rects"] = len(plan.rects)
            meta["password_rects"] = len(plan.password_rects)
            meta["excluded_rects"] = list(plan.excluded_rects)
            if plan.fail_closed_reason:
                meta["redaction_fail_closed"] = plan.fail_closed_reason
        frame = Frame(
            jpeg=jpeg,
            width=img.width,
            height=img.height,
            t=t,
            display=self.display,
            changed=changed,
            diff=round(score, 2),
            meta=meta,
        )
        self.ring.push(frame)
        if self.on_frame:
            self.on_frame(frame)
        return frame

    def _run(self) -> None:
        period = 1.0 / max(self.fps, 0.1)
        while not self._stop.is_set():
            start = time.monotonic()
            try:
                self.capture_once()
            except Exception as exc:  # keep capturing; surface the last error
                self.stats["errors"] += 1
                self.last_error = str(exc)
            elapsed = time.monotonic() - start
            self._stop.wait(max(0.0, period - elapsed))

    def start(self) -> "Capturer":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="tandem-capture", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
