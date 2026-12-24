"""Animated Tandem Mascot Orb widget.

Renders a floating translucent glowing cloud-halo orb containing the green
gradient Tandem 'T' mascot with Grok-Bot-style tilted pill eyes and
expressive state-driven character animations:
  - Idle: gentle float, natural blinks, occasional curious eye glances
  - Listening: reactive undulating neon cloud halo, attentive tilt, sound arcs
  - Thinking: cycles between sliding on smart glasses + scanning, and looking
    around curiously with floating thought bubbles
  - Working: cycles between speed-typing with the T's top-bar "hands" on a
    mini holographic keyboard, and driving/clicking with a glowing mini cursor
  - Done: joyful bounce, arms-up celebration, happy crescent eyes & sparkles
  - Error: playful head shake & bewildered squinted eyes
"""
from __future__ import annotations

import math

from .qt import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPointF,
    QRadialGradient,
    QRectF,
    Qt,
    QWidget,
)


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _smoothstep(t: float) -> float:
    t = _clamp(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


class TandemMascotOrb(QWidget):
    """Floating circular mascot orb with undulating plasma halo & animated T character."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(136, 114)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._state = "Idle"
        self._phase = 0.0
        self._state_t = 0.0
        self._mic = 0.0
        self._smooth_mic = 0.0
        self._reduced_motion = False

    def set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self._state_t = 0.0
            self.update()

    def set_reduced_motion(self, reduced: bool) -> None:
        """Freeze on one frame per state; set_state() still repaints."""
        reduced = bool(reduced)
        if reduced != self._reduced_motion:
            self._reduced_motion = reduced
            self.update()

    @property
    def reduced_motion(self) -> bool:
        return self._reduced_motion

    def set_mic(self, level: float) -> None:
        self._mic = _clamp(level, 0.0, 1.0)

    def step(self, dt: float = 0.016) -> None:
        if self._reduced_motion:
            return
        self._phase = (self._phase + dt) % 10000.0
        self._state_t += dt
        self._smooth_mic += (self._mic - self._smooth_mic) * 0.28
        self.update()

    # ------------------------------------------------------------------ painting
    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        cx = self.width() / 2.0
        cy = self.height() / 2.0 + 1.0
        t = self._phase
        st = self._state_t
        state = self._state
        mic = self._smooth_mic

        # 1. Undulating neon cloud halo & outer ambient bloom
        self._paint_halo(p, cx, cy, t, st, state, mic)

        # 2. Inner dark obsidian-glass circular medallion
        self._paint_core_disc(p, cx, cy, state, mic)

        # 3. Expressive animated green-gradient 'T' character inside the circle
        p.save()
        clip = QPainterPath()
        clip.addEllipse(QRectF(cx - 28.5, cy - 28.5, 57.0, 57.0))
        p.setClipPath(clip)
        self._paint_mascot(p, cx, cy, t, st, state, mic)
        p.restore()

        # 4. Crisp specular glass arc over top of the inner orb
        self._paint_glass_cap(p, cx, cy)

        # 5. External celebratory sparkles for Done / Thinking
        if state == "Done":
            self._paint_done_sparkles(p, cx, cy, st)
        elif state == "Thinking":
            self._paint_thought_bubbles(p, cx, cy, st)

        p.end()

    # --------------------------------------------------------- halo & medallion
    def _halo_palette(self, state: str) -> tuple[QColor, QColor, QColor, float, float]:
        """Return (outer_glow, mid_cloud, inner_rim, lobe_amp, spin_speed)."""
        if state == "Listening":
            return (
                QColor(56, 189, 248, 175),
                QColor(52, 211, 153, 235),
                QColor(236, 254, 255, 245),
                min(4.6, 2.8 + self._smooth_mic * 3.0),
                2.5,
            )
        if state == "Thinking":
            return (
                QColor(168, 85, 247, 175),
                QColor(56, 189, 248, 225),
                QColor(243, 232, 255, 235),
                3.1,
                2.2,
            )
        if state == "Working":
            return (
                QColor(34, 211, 238, 180),
                QColor(74, 222, 128, 235),
                QColor(224, 255, 244, 245),
                3.4,
                3.8,
            )
        if state == "Done":
            return (
                QColor(16, 185, 129, 180),
                QColor(74, 222, 128, 235),
                QColor(236, 253, 245, 245),
                2.4,
                1.8,
            )
        if state == "Error":
            return (
                QColor(239, 68, 68, 170),
                QColor(248, 113, 113, 220),
                QColor(254, 226, 226, 235),
                2.2,
                3.2,
            )
        if state in ("Waiting", "Waiting for you", "Paused"):
            return (
                QColor(245, 158, 11, 150),
                QColor(251, 191, 36, 210),
                QColor(254, 243, 199, 230),
                2.0,
                1.5,
            )
        if state == "Asleep":
            # Dim slate halo: clearly resting, distinct from Idle emerald
            return (
                QColor(100, 116, 139, 70),
                QColor(100, 116, 139, 120),
                QColor(203, 213, 225, 150),
                0.7,
                0.4,
            )
        # Idle: calm, sleek emerald breathing glow
        return (
            QColor(34, 197, 94, 92),
            QColor(74, 222, 128, 155),
            QColor(220, 252, 231, 185),
            1.1,
            1.0,
        )

    def _cloud_path(
        self,
        cx: float,
        cy: float,
        base_r: float,
        lobe_amp: float,
        t: float,
        speed: float,
        lobes_a: int = 7,
        lobes_b: int = 5,
    ) -> QPainterPath:
        """Fluffy scalloped cloud halo (soft rounded petals, never pointy)."""
        steps = 96
        pts: list[QPointF] = []
        for i in range(steps):
            ang = (2.0 * math.pi * i) / steps
            # Scalloped rounded lobes: |sin| creates plump cloud puffs!
            p1 = abs(math.sin((lobes_a * 0.5) * ang + t * (speed * 0.55)))
            p2 = 0.5 + 0.5 * math.sin(lobes_b * ang - t * (speed * 0.65) + 1.1)
            r = base_r + lobe_amp * (0.72 * p1 + 0.28 * p2 - 0.35)
            pts.append(QPointF(cx + math.cos(ang) * r, cy + math.sin(ang) * r))
        path = QPainterPath()
        path.moveTo(pts[0])
        for pt in pts[1:]:
            path.lineTo(pt)
        path.closeSubpath()
        return path

    def _paint_halo(
        self,
        p: QPainter,
        cx: float,
        cy: float,
        t: float,
        st: float,
        state: str,
        mic: float,
    ) -> None:
        outer_col, mid_col, rim_col, lobe_amp, speed = self._halo_palette(state)
        breath = 0.5 + 0.5 * math.sin(t * 2.6)
        active = state in ("Listening", "Thinking", "Working", "Done", "Error")

        # Soft outer atmospheric bloom (fades cleanly to 0 before widget border)
        bloom_r = 54.0 + (2.5 * breath if active else 1.2 * breath) + mic * 3.0
        bloom = QRadialGradient(cx, cy, bloom_r)
        c0 = QColor(outer_col)
        c0.setAlpha(int(outer_col.alpha() * (0.72 + 0.28 * breath)))
        c1 = QColor(mid_col)
        c1.setAlpha(int(outer_col.alpha() * 0.36))
        c2 = QColor(outer_col)
        c2.setAlpha(0)
        bloom.setColorAt(0.42, c0)
        bloom.setColorAt(0.68, c1)
        bloom.setColorAt(1.0, c2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bloom)
        p.drawEllipse(QRectF(cx - bloom_r, cy - bloom_r, bloom_r * 2.0, bloom_r * 2.0))

        # Undulating luminous cloud halo (two slightly counter-phased layers for depth)
        base_r = 35.2 + (1.8 if active else 0.0) + mic * 3.6
        outer_cloud = self._cloud_path(cx, cy, base_r + 1.6, lobe_amp * 1.08, t, speed, 7, 5)
        soft_stroke = QColor(outer_col)
        soft_stroke.setAlpha(125 if active else 75)
        p.setPen(QPen(soft_stroke, 6.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(outer_cloud)

        cloud = self._cloud_path(cx, cy, base_r, lobe_amp, t, speed, 7, 5)
        fill_grad = QRadialGradient(cx - 5.0, cy - 6.0, base_r + lobe_amp + 4.0)
        f_inner = QColor(rim_col)
        f_inner.setAlpha(215 if active else 135)
        f_mid = QColor(mid_col)
        f_mid.setAlpha(225 if active else 135)
        f_edge = QColor(outer_col)
        f_edge.setAlpha(210 if active else 115)
        fill_grad.setColorAt(0.50, f_inner)
        fill_grad.setColorAt(0.82, f_mid)
        fill_grad.setColorAt(1.0, f_edge)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fill_grad)
        p.drawPath(cloud)

        # Crisp luminous white-tinted cloud rim (gives that electric glowing edge)
        p.setPen(QPen(rim_col, 2.3 if active else 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(cloud)

    def _paint_core_disc(self, p: QPainter, cx: float, cy: float, state: str, mic: float) -> None:
        r = 28.8
        # Subtle dark drop glow right inside the cloud
        grad = QRadialGradient(cx - 7.0, cy - 10.0, r * 2.0)
        grad.setColorAt(0.0, QColor(30, 44, 58, 250))
        grad.setColorAt(0.55, QColor(12, 18, 30, 252))
        grad.setColorAt(1.0, QColor(6, 10, 18, 255))
        p.setPen(QPen(QColor(134, 239, 172, 130 if state != "Error" else 160), 1.2))
        p.setBrush(grad)
        p.drawEllipse(QRectF(cx - r, cy - r, r * 2.0, r * 2.0))

        # Subtle emerald ambient floor reflection under the T
        floor = QRadialGradient(cx, cy + 19.0, 20.0)
        if state == "Error":
            floor.setColorAt(0.0, QColor(248, 113, 113, 55))
        elif state == "Thinking":
            floor.setColorAt(0.0, QColor(168, 85, 247, 58))
        else:
            floor.setColorAt(0.0, QColor(34, 197, 94, int(46 + mic * 45)))
        floor.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(floor)
        p.drawEllipse(QRectF(cx - 22.0, cy + 3.0, 44.0, 28.0))

    def _paint_glass_cap(self, p: QPainter, cx: float, cy: float) -> None:
        cap = QLinearGradient(cx, cy - 28.0, cx, cy - 4.0)
        cap.setColorAt(0.0, QColor(255, 255, 255, 42))
        cap.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(cap)
        p.drawEllipse(QRectF(cx - 21.0, cy - 26.5, 42.0, 18.0))

    # ------------------------------------------------------ animated 'T' mascot
    def _blink_factor(self, t: float) -> float:
        """Returns 1.0 when eyes are open, dropping smoothly to 0.12 during brief blinks."""
        cycle = t % 3.8
        if 3.55 < cycle < 3.73:
            u = (cycle - 3.55) / 0.18
            return 1.0 - 0.88 * math.sin(math.pi * u)
        return 1.0

    def _build_t_path(
        self,
        left_dy: float = 0.0,
        right_dy: float = 0.0,
        left_dx: float = 0.0,
        right_dx: float = 0.0,
        crown_lift: float = 0.0,
    ) -> QPainterPath:
        """Build the chunky curved-top Tandem 'T' with articulated left/right crossbar arms."""
        # Coordinates centered at (0, 0); full T roughly x in [-18, 18], y in [-17, 18]
        lx = -17.8 + left_dx
        rx = 17.8 + right_dx
        top_mid_y = -16.8 - crown_lift
        top_l_y = -13.6 + left_dy
        top_r_y = -13.6 + right_dy
        bot_l_y = -4.2 + left_dy
        bot_r_y = -4.2 + right_dy

        stem_l = -5.6
        stem_r = 5.6
        stem_bot = 17.2

        path = QPainterPath()
        # Start on top-left corner of left arm
        path.moveTo(lx + 2.6, top_l_y)
        # Smooth arched crown across the top of the T
        path.cubicTo(
            -7.5, top_mid_y - 0.5,
            7.5, top_mid_y - 0.5,
            rx - 2.6, top_r_y,
        )
        # Rounded right hand tip
        path.cubicTo(rx + 0.6, top_r_y + 0.5, rx + 0.8, top_r_y + 3.0, rx + 0.4, top_r_y + 5.2)
        path.cubicTo(rx + 0.1, bot_r_y - 0.4, rx - 1.2, bot_r_y + 0.4, rx - 3.0, bot_r_y + 0.2)
        # Underside of right arm curving into stem armpit
        path.cubicTo(10.0, bot_r_y * 0.45 - 2.3, stem_r + 1.8, -4.4, stem_r + 0.2, -1.8)
        # Right side of stem down to rounded foot
        path.lineTo(stem_r, stem_bot - 4.0)
        path.cubicTo(stem_r, stem_bot - 0.4, stem_r - 1.8, stem_bot + 0.4, 0.0, stem_bot + 0.4)
        path.cubicTo(stem_l + 1.8, stem_bot + 0.4, stem_l, stem_bot - 0.4, stem_l, stem_bot - 4.0)
        # Left side of stem up to left armpit
        path.lineTo(stem_l - 0.2, -1.8)
        # Underside of left arm out to left hand tip
        path.cubicTo(stem_l - 1.8, -4.4, -10.0, bot_l_y * 0.45 - 2.3, lx + 3.0, bot_l_y + 0.2)
        # Rounded left hand tip back to top-left start
        path.cubicTo(lx + 1.2, bot_l_y + 0.4, lx - 0.1, bot_l_y - 0.4, lx - 0.4, top_l_y + 5.2)
        path.cubicTo(lx - 0.8, top_l_y + 3.0, lx - 0.6, top_l_y + 0.5, lx + 2.6, top_l_y)
        path.closeSubpath()
        return path

    def _paint_mascot(
        self,
        p: QPainter,
        cx: float,
        cy: float,
        t: float,
        st: float,
        state: str,
        mic: float,
    ) -> None:
        # Compute character pose & mini-animation props per state
        body_dx = 0.0
        body_dy = 0.0
        tilt_deg = 0.0
        left_dy = 0.0
        right_dy = 0.0
        left_dx = 0.0
        right_dx = 0.0
        crown_lift = 0.0
        look_x = 0.0
        look_y = 0.0
        eye_scale_y = self._blink_factor(t)
        eye_mode = "pills"  # "pills" | "happy" | "squint"
        glasses_progress = 0.0  # 0..1 slide down onto eyes
        typing_mode = False
        typing_tap = 0.0  # -1 left tap, +1 right tap
        cursor_mode = False
        cursor_click = 0.0
        listen_waves = False

        if state == "Listening":
            # Attentive head tilt, gentle voice-reactive bounce, subtle listening arcs
            tilt_deg = -6.5 + 2.2 * math.sin(t * 2.4)
            body_dy = -1.2 * math.sin(t * 3.8) - mic * 3.0
            left_dy = -1.2 - mic * 2.2
            right_dy = -0.6 - mic * 1.4
            look_x = 0.9 * math.sin(t * 1.7)
            look_y = -0.8 - mic * 1.1
            eye_scale_y = min(1.16, eye_scale_y * (1.06 + mic * 0.14))
            listen_waves = True

        elif state == "Thinking":
            # Alternates every 4.2s between:
            #   Phase A: putting on smart glasses & scanning
            #   Phase B: looking around curiously with head leans
            phase_idx = int(st // 4.2) % 2
            u = (st % 4.2) / 4.2
            if phase_idx == 0:
                # Slide smart glasses smoothly down, hold, scan left-right, then lift off
                if u < 0.18:
                    glasses_progress = _smoothstep(u / 0.18)
                elif u < 0.84:
                    glasses_progress = 1.0
                else:
                    glasses_progress = 1.0 - _smoothstep((u - 0.84) / 0.16)
                scan = math.sin(u * math.pi * 4.0)
                look_x = 2.6 * scan
                look_y = -0.5 + 0.5 * math.cos(u * math.pi * 2.0)
                tilt_deg = 4.0 * scan
                body_dy = 0.8 * math.sin(t * 2.8)
                # Right arm gently raises as if adjusting glasses / pondering
                right_dy = -3.4 * glasses_progress
                left_dy = 1.2 * glasses_progress
            else:
                # Curious look-around vignette: top-left -> top-right -> down-right -> center
                if u < 0.28:
                    k = _smoothstep(u / 0.28)
                    look_x, look_y, tilt_deg = _lerp(0.0, -3.4, k), _lerp(0.0, -2.4, k), _lerp(0.0, -8.5, k)
                elif u < 0.60:
                    k = _smoothstep((u - 0.28) / 0.32)
                    look_x, look_y, tilt_deg = _lerp(-3.4, 3.6, k), _lerp(-2.4, -1.8, k), _lerp(-8.5, 8.5, k)
                elif u < 0.84:
                    k = _smoothstep((u - 0.60) / 0.24)
                    look_x, look_y, tilt_deg = _lerp(3.6, 1.5, k), _lerp(-1.8, 1.8, k), _lerp(8.5, 3.5, k)
                else:
                    k = _smoothstep((u - 0.84) / 0.16)
                    look_x, look_y, tilt_deg = _lerp(1.5, 0.0, k), _lerp(1.8, 0.0, k), _lerp(3.5, 0.0, k)
                body_dx = look_x * 0.45
                body_dy = 1.2 * math.sin(t * 3.1)
                left_dy = -1.6 * (look_x < 0)
                right_dy = -1.6 * (look_x > 0)

        elif state == "Working":
            # Alternates every 3.8s between:
            #   Phase A: Speed-typing with top-bar "hands" on holographic mini-keyboard!
            #   Phase B: Driving & clicking with glowing mini cursor!
            phase_idx = int(st // 3.8) % 2
            if phase_idx == 0:
                typing_mode = True
                # Rapid alternating left/right hand taps (~9.5 Hz)
                beat = math.sin(t * 21.0)
                left_tap = max(0.0, beat)
                right_tap = max(0.0, -beat)
                typing_tap = beat
                left_dy = 2.6 + 6.2 * left_tap
                right_dy = 2.6 + 6.2 * right_tap
                left_dx = 2.2 * left_tap
                right_dx = -2.2 * right_tap
                crown_lift = 1.0 + 0.6 * abs(beat)
                body_dy = -3.0 + 0.9 * math.sin(t * 21.0 * 2.0)
                tilt_deg = 2.8 * beat
                look_x = 2.0 * math.sin(t * 7.0)
                look_y = 1.8  # looking down at the keyboard
                glasses_progress = 0.85  # sleek focus glasses while coding/working!
            else:
                cursor_mode = True
                u = (st % 1.25) / 1.25
                # Right arm reaches & taps rhythmically while mini cursor clicks
                tap_env = math.sin(math.pi * _clamp((u - 0.35) / 0.22, 0.0, 1.0)) if 0.35 <= u <= 0.57 else 0.0
                cursor_click = _clamp((u - 0.42) / 0.45, 0.0, 1.0) if u >= 0.42 else 0.0
                right_dy = 3.2 * tap_env - 1.0
                right_dx = 1.2 * tap_env
                left_dy = -1.4
                tilt_deg = 4.5 + 3.0 * tap_env
                body_dy = -0.6 + 0.8 * math.sin(t * 4.5)
                look_x = 2.6
                look_y = 1.0 + 0.8 * tap_env

        elif state == "Done":
            # Joyful hop + arms up celebration + happy eyes
            hop = math.sin(min(st, 0.65) / 0.65 * math.pi) * 4.5
            body_dy = -hop - 0.8 * math.sin(t * 4.0)
            left_dy = -4.2 - 1.0 * math.sin(t * 6.0)
            right_dy = -4.2 - 1.0 * math.sin(t * 6.0)
            crown_lift = 1.2
            tilt_deg = 3.5 * math.sin(t * 5.0)
            eye_mode = "happy"

        elif state == "Error":
            # Playful dampened head-shake + bewildered eyes
            decay = math.exp(-st * 2.2)
            tilt_deg = 12.0 * math.sin(st * 24.0) * decay
            body_dx = 2.8 * math.sin(st * 24.0) * decay
            left_dy = 2.6
            right_dy = 2.6
            eye_mode = "squint"

        else:
            # Idle / Waiting / Paused: calm floating bob + periodic curious glances
            body_dy = 1.6 * math.sin(t * 2.1)
            tilt_deg = 1.6 * math.sin(t * 1.15)
            glance_cycle = t % 6.5
            if 2.2 < glance_cycle < 3.4:
                g = math.sin((glance_cycle - 2.2) / 1.2 * math.pi)
                look_x = 2.3 * g
                look_y = -0.7 * g
            elif 4.6 < glance_cycle < 5.7:
                g = math.sin((glance_cycle - 4.6) / 1.1 * math.pi)
                look_x = -2.1 * g
                look_y = -0.5 * g

        # Draw mini holographic keyboard right beneath the typing hands when typing
        if typing_mode:
            self._paint_mini_keyboard(p, cx, cy + 8.5, typing_tap)

        # Draw subtle listening sound-wave arcs beside the T when mic hears speech
        if listen_waves:
            self._paint_listen_arcs(p, cx, cy - 3.0, t, mic)

        # Paint the articulated green gradient 'T' (scaled slightly larger for bold readability!)
        p.save()
        p.translate(cx + body_dx, cy + 1.0 + body_dy)
        p.scale(1.12, 1.12)
        p.rotate(tilt_deg)

        t_path = self._build_t_path(
            left_dy=left_dy,
            right_dy=right_dy,
            left_dx=left_dx,
            right_dx=right_dx,
            crown_lift=crown_lift,
        )

        # Soft drop shadow under the T inside the orb
        p.save()
        p.translate(0.0, 2.2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(0, 0, 0, 95))
        p.drawPath(t_path)
        p.restore()

        # Rich bright-green to deep-emerald vertical gradient (matches Tandem icon!)
        t_grad = QLinearGradient(-6.0, -17.0, 8.0, 18.0)
        t_grad.setColorAt(0.0, QColor("#86efac"))
        t_grad.setColorAt(0.28, QColor("#4ade80"))
        t_grad.setColorAt(0.68, QColor("#16a34a"))
        t_grad.setColorAt(1.0, QColor("#065f46"))
        p.setPen(QPen(QColor("#052e16"), 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(t_grad)
        p.drawPath(t_path)

        # Glossy top-edge highlight crescent clipped inside the T
        p.save()
        p.setClipPath(t_path)
        gloss = QLinearGradient(0.0, -18.0, 0.0, -8.5)
        gloss.setColorAt(0.0, QColor(255, 255, 255, 115))
        gloss.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(gloss)
        p.drawEllipse(QRectF(-18.0, -19.5, 36.0, 11.5))
        p.restore()

        # Paint the tilted Grok-Bot pill eyes
        self._paint_eyes(p, look_x, look_y, eye_scale_y, eye_mode)

        # Paint smart cyber-glasses sliding down when Thinking / Working
        if glasses_progress > 0.02:
            self._paint_glasses(p, look_x * 0.45, glasses_progress, t)

        p.restore()

        # Paint glowing mini cursor arrow + click ripple when Working (click phase)
        if cursor_mode:
            self._paint_mini_cursor(p, cx + 13.5, cy + 9.5, cursor_click)

    def _paint_eyes(
        self,
        p: QPainter,
        look_x: float,
        look_y: float,
        scale_y: float,
        mode: str,
    ) -> None:
        # Eyes sit cleanly on the upper face of the T, slightly tilted like Grok Bot / Tandem icon
        ex = look_x * 0.85
        ey = -8.2 + look_y * 0.65

        p.save()
        p.translate(ex, ey)
        p.rotate(-10.5)

        if mode == "happy":
            # Joyful curved smiling crescent eyes (^ ^)
            pen = QPen(QColor("#0b1120"), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            for ox in (-3.4, 3.4):
                p.drawArc(QRectF(ox - 2.3, -1.8, 4.6, 4.2), 20 * 16, 140 * 16)
        elif mode == "squint":
            # Cute bewildered > < eyes
            pen = QPen(QColor("#0b1120"), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.drawLine(QPointF(-5.2, -1.8), QPointF(-2.2, 0.2))
            p.drawLine(QPointF(-5.2, 2.2), QPointF(-2.2, 0.2))
            p.drawLine(QPointF(5.2, -1.8), QPointF(2.2, 0.2))
            p.drawLine(QPointF(5.2, 2.2), QPointF(2.2, 0.2))
        else:
            # Iconic Grok-Bot dark pill eyes with tiny bright catchlight dots
            h = max(1.1, 6.2 * scale_y)
            w = 2.6
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#0b1120"))
            for ox in (-3.2, 3.2):
                p.drawRoundedRect(QRectF(ox - w / 2.0, -h / 2.0, w, h), w / 2.0, min(w / 2.0, h / 2.0))
                if h > 3.2:
                    p.setBrush(QColor(240, 253, 244, 195))
                    p.drawEllipse(QRectF(ox - 0.55, -h / 2.0 + 0.9, 1.05, 1.05))
                    p.setBrush(QColor("#0b1120"))

        p.restore()

    def _paint_glasses(self, p: QPainter, offset_x: float, progress: float, t: float) -> None:
        """Sleek round smart spectacles sliding onto the T's eyes with a lens glint sweep."""
        ey = _lerp(-20.0, -8.2, progress)
        alpha = int(245 * _clamp(progress * 1.4, 0.0, 1.0))

        p.save()
        p.translate(offset_x, ey)
        p.rotate(-10.5)

        # Translucent cyan-tinted smart lenses
        lens_fill = QColor(186, 230, 253, int(alpha * 0.34))
        frame_col = QColor(226, 232, 240, alpha)
        p.setBrush(lens_fill)
        p.setPen(QPen(frame_col, 1.35))
        p.drawEllipse(QRectF(-7.6, -4.0, 6.8, 6.8))
        p.drawEllipse(QRectF(0.8, -4.0, 6.8, 6.8))
        # Nose bridge + sleek temples
        p.drawLine(QPointF(-0.8, -0.8), QPointF(0.8, -0.8))
        p.drawLine(QPointF(-7.6, -1.0), QPointF(-10.2, -1.5))
        p.drawLine(QPointF(7.6, -1.0), QPointF(10.2, -1.5))

        # Diagonal animated reflection glint sweeping across both lenses
        glint_u = (t * 0.9) % 1.0
        if glint_u < 0.45:
            g_pos = _lerp(-6.5, 6.5, glint_u / 0.45)
            p.setPen(QPen(QColor(255, 255, 255, int(alpha * 0.8)), 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(g_pos - 1.2, -2.6), QPointF(g_pos + 1.0, 1.4))

        p.restore()

    def _paint_mini_keyboard(self, p: QPainter, cx: float, cy: float, tap_beat: float) -> None:
        """Tiny glowing holographic keyboard strip under the T's typing top-bar hands."""
        p.save()
        kb_rect = QRectF(cx - 19.5, cy - 3.5, 39.0, 7.5)
        p.setPen(QPen(QColor(56, 189, 248, 185), 1.0))
        p.setBrush(QColor(15, 23, 42, 210))
        p.drawRoundedRect(kb_rect, 3.0, 3.0)

        # Tiny glowing keys; left or right key flashes bright cyan/mint on tap!
        key_xs = (-15.0, -9.5, -4.0, 1.5, 7.0, 12.5)
        left_lit = tap_beat > 0.35
        right_lit = tap_beat < -0.35
        p.setPen(Qt.PenStyle.NoPen)
        for idx, kx in enumerate(key_xs):
            lit = (left_lit and idx in (0, 1)) or (right_lit and idx in (4, 5))
            if lit:
                p.setBrush(QColor("#67e8f9"))
            else:
                p.setBrush(QColor(148, 163, 184, 125))
            p.drawRoundedRect(QRectF(cx + kx, cy - 1.5, 3.6, 3.2), 1.0, 1.0)
        p.restore()

    def _paint_mini_cursor(self, p: QPainter, x: float, y: float, click_frac: float) -> None:
        """Crisp mini pointer arrow + expanding click ripple (nod to Tandem's logo!)."""
        p.save()
        if 0.01 < click_frac < 0.99:
            rr = 2.0 + click_frac * 9.5
            alpha = int((1.0 - click_frac) * 210)
            p.setPen(QPen(QColor(134, 239, 172, alpha), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(QRectF(x - rr, y - rr, rr * 2.0, rr * 2.0))

        # Mini crisp white-mint pointer arrow
        arrow = QPainterPath()
        arrow.moveTo(x, y)
        arrow.lineTo(x + 1.5, y + 9.2)
        arrow.lineTo(x + 4.0, y + 6.6)
        arrow.lineTo(x + 7.6, y + 6.8)
        arrow.closeSubpath()
        p.setPen(QPen(QColor("#16a34a"), 1.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.setBrush(QColor("#ecfdf5"))
        p.drawPath(arrow)
        p.restore()

    def _paint_listen_arcs(self, p: QPainter, cx: float, cy: float, t: float, mic: float) -> None:
        """Subtle glowing sound-wave arcs pulsing on both sides while listening."""
        intensity = _clamp(0.35 + mic * 2.2, 0.25, 1.0)
        p.save()
        p.setBrush(Qt.BrushStyle.NoBrush)
        for side in (-1, 1):
            for ring in (0, 1):
                phase = (t * 2.2 + ring * 0.45) % 1.0
                r = 18.5 + phase * 6.5
                alpha = int((1.0 - phase) * 165 * intensity)
                p.setPen(QPen(QColor(110, 231, 183, alpha), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                rect = QRectF(cx - r, cy - r * 0.72, r * 2.0, r * 1.44)
                start_deg = -26 if side > 0 else 154
                p.drawArc(rect, start_deg * 16, 52 * 16)
        p.restore()

    def _paint_done_sparkles(self, p: QPainter, cx: float, cy: float, st: float) -> None:
        """Crisp 4-point star sparkles twinkling around the halo on task completion."""
        coords = ((-34.0, -24.0, 0.0), (35.0, -20.0, 0.4), (30.0, 26.0, 0.8), (-31.0, 22.0, 1.1))
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        for dx, dy, off in coords:
            tw = 0.35 + 0.65 * abs(math.sin(st * 4.5 + off * 3.0))
            sz = 5.2 * tw
            sx, sy = cx + dx, cy + dy
            star = QPainterPath()
            star.moveTo(sx, sy - sz)
            star.quadTo(sx, sy, sx + sz, sy)
            star.quadTo(sx, sy, sx, sy + sz)
            star.quadTo(sx, sy, sx - sz, sy)
            star.quadTo(sx, sy, sx, sy - sz)
            p.setBrush(QColor(167, 243, 208, int(235 * tw)))
            p.drawPath(star)
        p.restore()

    def _paint_thought_bubbles(self, p: QPainter, cx: float, cy: float, st: float) -> None:
        """Three tiny glowing thought dots gently drifting up near the upper-right rim."""
        p.save()
        p.setPen(Qt.PenStyle.NoPen)
        dots = ((25.0, -25.0, 2.2, 0.0), (32.0, -32.0, 3.0, 0.3), (40.0, -39.0, 3.8, 0.6))
        for dx, dy, r, off in dots:
            bob = math.sin(st * 3.2 - off * 3.5) * 1.8
            alpha = int(165 + 75 * (0.5 + 0.5 * math.sin(st * 3.2 - off * 3.5)))
            p.setBrush(QColor(224, 242, 254, alpha))
            p.drawEllipse(QRectF(cx + dx - r, cy + dy + bob - r, r * 2.0, r * 2.0))
        p.restore()
