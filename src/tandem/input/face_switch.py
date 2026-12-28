"""Optional webcam Face Switches & Semantic Head-Dwell (`tandem[face]`).

Clean-room nonverbal & severe-motor-disability input stack (inspired by
Google Project Gameface):
- Maps MediaPipe's 52 ARKit blendshapes to Tandem actions with per-gesture
  hold debounce, hysteresis release, cooldown, and asymmetric wink guards so
  natural two-eye blinks or tremors never misfire:
    * jawOpen       -> silent emergency "stop"
    * browInnerUp   -> "confirm" / wake
    * left wink     -> "click" (requires right eye open)
    * right wink    -> "cancel" / "no" (requires left eye open)
- `SemanticHeadDwell`: converts smoothed head yaw/pitch (with deadzone + EMA
  tremor filter) into cursor coordinates that snap magnetically onto live
  accessibility controls (`AT-SPI`/`AX`/`UIA`) and trigger pointer-free
  `ax.press()` after dwelling for `dwell_ms`.
- Base Tandem stays dependency-free: `mediapipe` and `opencv-python-headless`
  are only imported when `WebcamFaceLoop.start()` is invoked.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import threading
import time
from typing import Callable

from ..act.aim import control_at
from ..act.atspi import Target


# ----------------------------------------------------------- Face Switch Rules
@dataclass(frozen=True)
class FaceSwitchBinding:
    """One ARKit blendshape -> Tandem action mapping with hold & symmetry guards."""

    name: str
    action: str  # stop | confirm | click | cancel | scroll_down | show_numbers
    blendshape: str  # ARKit blendshape key, e.g. "jawOpen", "eyeBlinkLeft"
    threshold: float = 0.55
    release_threshold: float = 0.35
    hold_ms: float = 220.0
    cooldown_ms: float = 600.0
    # Optional mutual-exclusion blendshape that MUST stay <= max_other (e.g.
    # left wink requires eyeBlinkRight <= 0.25 so normal blinking never clicks).
    exclude_blendshape: str = ""
    exclude_max: float = 0.25


DEFAULT_BINDINGS: tuple[FaceSwitchBinding, ...] = (
    FaceSwitchBinding(
        name="mouth_open_stop",
        action="stop",
        blendshape="jawOpen",
        threshold=0.55,
        release_threshold=0.30,
        hold_ms=220.0,
        cooldown_ms=700.0,
    ),
    FaceSwitchBinding(
        name="eyebrow_raise_confirm",
        action="confirm",
        blendshape="browInnerUp",
        threshold=0.50,
        release_threshold=0.28,
        hold_ms=280.0,
        cooldown_ms=800.0,
    ),
    FaceSwitchBinding(
        name="left_wink_click",
        action="click",
        blendshape="eyeBlinkLeft",
        threshold=0.65,
        release_threshold=0.35,
        hold_ms=180.0,
        cooldown_ms=550.0,
        exclude_blendshape="eyeBlinkRight",
        exclude_max=0.25,
    ),
    FaceSwitchBinding(
        name="right_wink_cancel",
        action="cancel",
        blendshape="eyeBlinkRight",
        threshold=0.65,
        release_threshold=0.35,
        hold_ms=180.0,
        cooldown_ms=550.0,
        exclude_blendshape="eyeBlinkLeft",
        exclude_max=0.25,
    ),
)


@dataclass(frozen=True)
class FaceSwitchEvent:
    action: str
    binding: str
    score: float
    t: float


@dataclass
class _BindingState:
    held_since: float | None = None
    latched: bool = False
    last_fired: float = -1e9


class FaceSwitchDetector:
    """Debounced 52-blendshape state machine emitting clean `FaceSwitchEvent`s."""

    def __init__(self, bindings: tuple[FaceSwitchBinding, ...] | list[FaceSwitchBinding] = DEFAULT_BINDINGS) -> None:
        self.bindings = tuple(bindings)
        self._state: dict[str, _BindingState] = {b.name: _BindingState() for b in self.bindings}

    @staticmethod
    def is_available() -> bool:
        try:
            import cv2  # noqa: F401
            import mediapipe  # noqa: F401

            return True
        except Exception:
            return False

    def reset(self) -> None:
        for st in self._state.values():
            st.held_since = None
            st.latched = False
            st.last_fired = -1e9

    def update(self, blendshapes: dict[str, float], t: float) -> list[FaceSwitchEvent]:
        """Process one frame of ARKit blendshapes at timestamp `t` (seconds)."""
        events: list[FaceSwitchEvent] = []
        for b in self.bindings:
            st = self._state[b.name]
            val = float(blendshapes.get(b.blendshape, 0.0))
            excl = float(blendshapes.get(b.exclude_blendshape, 0.0)) if b.exclude_blendshape else 0.0
            active = val >= b.threshold and (not b.exclude_blendshape or excl <= b.exclude_max)

            if st.latched:
                if val <= b.release_threshold or (b.exclude_blendshape and excl > b.exclude_max):
                    st.latched = False
                    st.held_since = None
                continue

            if not active:
                st.held_since = None
                continue

            if st.held_since is None:
                st.held_since = t
                continue

            held_ms = (t - st.held_since) * 1000.0
            since_last_ms = (t - st.last_fired) * 1000.0
            if held_ms >= b.hold_ms and since_last_ms >= b.cooldown_ms:
                st.latched = True
                st.last_fired = t
                events.append(FaceSwitchEvent(action=b.action, binding=b.name, score=val, t=t))
        return events


# ------------------------------------------------------- Semantic Head-Dwell
@dataclass(frozen=True)
class DwellEvent:
    action: str  # move | dwell_activate
    x: float
    y: float
    target: Target | None = None
    progress: float = 0.0  # 0.0 .. 1.0


def _distance_to_target(t: Target, x: float, y: float) -> float:
    dx = max(t.x - x, 0.0, x - (t.x + t.w))
    dy = max(t.y - y, 0.0, y - (t.y + t.h))
    return math.hypot(dx, dy)


class SemanticHeadDwell:
    """Maps head yaw/pitch to screen coordinates with magnetic AX snapping and dwell activation."""

    def __init__(
        self,
        *,
        screen_w: float = 1280.0,
        screen_h: float = 720.0,
        origin_x: float = 0.0,
        origin_y: float = 0.0,
        deadzone: float = 0.04,
        smoothing: float = 0.25,
        snap_px: float = 36.0,
        dwell_ms: float = 850.0,
        steady_radius_px: float = 24.0,
    ) -> None:
        self.screen_w = max(1.0, float(screen_w))
        self.screen_h = max(1.0, float(screen_h))
        self.origin_x = float(origin_x)
        self.origin_y = float(origin_y)
        self.deadzone = max(0.0, float(deadzone))
        self.smoothing = min(1.0, max(0.05, float(smoothing)))
        self.snap_px = max(0.0, float(snap_px))
        self.dwell_ms = max(150.0, float(dwell_ms))
        self.steady_radius_px = max(4.0, float(steady_radius_px))

        self._cx = self.origin_x + self.screen_w / 2.0
        self._cy = self.origin_y + self.screen_h / 2.0
        self._initialized = False
        self._anchor_x = self._cx
        self._anchor_y = self._cy
        self._anchor_key: tuple[str, str, int, int] | None = None
        self._dwell_since: float | None = None
        self._fired_for_anchor = False

    def reset(self) -> None:
        self._initialized = False
        self._dwell_since = None
        self._fired_for_anchor = False
        self._anchor_key = None

    def _snap_target(self, targets: list[Target], x: float, y: float) -> Target | None:
        if not targets:
            return None
        inside = control_at(targets, x, y)
        if inside is not None:
            return inside
        if self.snap_px <= 0:
            return None
        nearest = min(targets, key=lambda t: _distance_to_target(t, x, y))
        return nearest if _distance_to_target(nearest, x, y) <= self.snap_px else None

    @staticmethod
    def _target_key(t: Target | None) -> tuple[str, str, int, int] | None:
        if t is None:
            return None
        return (t.role, t.name, round(t.x / 4), round(t.y / 4))

    def update(
        self,
        yaw: float,
        pitch: float,
        t: float,
        *,
        targets: list[Target] | None = None,
    ) -> DwellEvent:
        """Advance head cursor with normalized `yaw`, `pitch` in `[-1, 1]`."""
        ny = 0.0 if abs(yaw) < self.deadzone else max(-1.0, min(1.0, float(yaw)))
        np_ = 0.0 if abs(pitch) < self.deadzone else max(-1.0, min(1.0, float(pitch)))
        raw_x = self.origin_x + (ny + 1.0) * 0.5 * self.screen_w
        raw_y = self.origin_y + (np_ + 1.0) * 0.5 * self.screen_h

        if not self._initialized:
            self._cx, self._cy = raw_x, raw_y
            self._initialized = True
        else:
            a = self.smoothing
            self._cx = self._cx * (1.0 - a) + raw_x * a
            self._cy = self._cy * (1.0 - a) + raw_y * a

        snapped = self._snap_target(targets or [], self._cx, self._cy)
        out_x, out_y = snapped.center if snapped is not None else (self._cx, self._cy)
        tkey = self._target_key(snapped)

        same_spot = (
            (tkey is not None and tkey == self._anchor_key)
            or (tkey is None and self._anchor_key is None and math.hypot(out_x - self._anchor_x, out_y - self._anchor_y) <= self.steady_radius_px)
        )
        if not same_spot:
            self._anchor_x, self._anchor_y = out_x, out_y
            self._anchor_key = tkey
            self._dwell_since = t
            self._fired_for_anchor = False
            return DwellEvent("move", out_x, out_y, target=snapped, progress=0.0)

        if self._dwell_since is None:
            self._dwell_since = t
        elapsed_ms = max(0.0, (t - self._dwell_since) * 1000.0)
        progress = min(1.0, elapsed_ms / self.dwell_ms)
        if progress >= 1.0 and not self._fired_for_anchor:
            self._fired_for_anchor = True
            return DwellEvent("dwell_activate", out_x, out_y, target=snapped, progress=1.0)
        return DwellEvent("move", out_x, out_y, target=snapped, progress=progress)


# --------------------------------------------------------- Optional Webcam Loop
class WebcamFaceLoop:
    """Background webcam loop feeding MediaPipe FaceLandmarker into FaceSwitchDetector + SemanticHeadDwell."""

    def __init__(
        self,
        *,
        detector: FaceSwitchDetector | None = None,
        dwell: SemanticHeadDwell | None = None,
        on_switch: Callable[[FaceSwitchEvent], None] | None = None,
        on_dwell: Callable[[DwellEvent], None] | None = None,
        read_targets: Callable[[], list[Target]] | None = None,
        camera_index: int = 0,
        fps: float = 20.0,
        model_path: str = "",
    ) -> None:
        self.detector = detector or FaceSwitchDetector()
        self.dwell = dwell
        self.on_switch = on_switch
        self.on_dwell = on_dwell
        self.read_targets = read_targets
        self.camera_index = int(camera_index)
        self.fps = max(5.0, min(30.0, float(fps)))
        self.model_path = model_path
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if not FaceSwitchDetector.is_available():
            raise RuntimeError(
                "Webcam Face Switches require the face extra. From the cloned Tandem repository, "
                "use the same Python environment as Tandem to run: python -m pip install -e '.[face]' "
                "(or uv pip install -e '.[face]' in that environment). See the README Install section."
            )
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="tandem-face-switch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        import cv2  # type: ignore[import-not-found]
        import mediapipe as mp  # type: ignore[import-not-found]

        if not self.model_path:
            return
        cap = cv2.VideoCapture(self.camera_index)
        if not cap.isOpened():
            return
        base_opts = mp.tasks.BaseOptions(model_asset_path=self.model_path)
        opts = mp.tasks.vision.FaceLandmarkerOptions(
            base_options=base_opts,
            output_face_blendshapes=True,
            output_facial_transformation_matrixes=True,
            num_faces=1,
        )
        period = 1.0 / self.fps
        try:
            with mp.tasks.vision.FaceLandmarker.create_from_options(opts) as landmarker:
                while not self._stop.is_set():
                    t0 = time.monotonic()
                    ok, frame = cap.read()
                    if not ok:
                        time.sleep(0.05)
                        continue
                    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                    mp_img = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                    res = landmarker.detect(mp_img)
                    now = time.monotonic()
                    if res.face_blendshapes:
                        scores = {c.category_name: float(c.score) for c in res.face_blendshapes[0]}
                        for ev in self.detector.update(scores, now):
                            if self.on_switch is not None:
                                self.on_switch(ev)
                    if self.dwell is not None and res.face_landmarks:
                        nose = res.face_landmarks[0][1]
                        yaw = (0.5 - float(nose.x)) * 2.4
                        pitch = (float(nose.y) - 0.5) * 2.4
                        targets = self.read_targets() if self.read_targets else []
                        dev = self.dwell.update(yaw, pitch, now, targets=targets)
                        if self.on_dwell is not None:
                            self.on_dwell(dev)
                    rem = period - (time.monotonic() - t0)
                    if rem > 0:
                        time.sleep(rem)
        finally:
            cap.release()
