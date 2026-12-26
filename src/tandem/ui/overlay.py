"""Transparent click-through visual companion overlay (PyQt6).

Shows a glowing reticle and short action label where Tandem is acting (or
would act in Dry-run mode), so you always see the agent's target at a glance.
"""
from __future__ import annotations

from .qt import QColor, QFont, QPainter, QPen, QRectF, Qt, QTimer, QWidget, exclude_from_capture


class CompanionOverlay(QWidget):
    """Frameless, transparent, click-through indicator pill + target ring."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Tandem Overlay")
        self.setObjectName("TandemOverlay")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._label = ""
        self._color = QColor("#38bdf8")
        self._ring_radius = 22
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)
        self.resize(260, 68)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        exclude_from_capture(self)

    def show_target(self, gx: float, gy: float, label: str, *, color: str = "#38bdf8", ttl_ms: int = 1800) -> None:
        self._label = label[:42]
        self._color = QColor(color)
        w = max(180, min(320, 76 + len(self._label) * 8))
        h = 64
        self.resize(w, h)
        # Place ring center (32, 32) directly over (gx, gy)
        self.move(int(round(gx - 32)), int(round(gy - 32)))
        self.update()
        self.show()
        self._hide_timer.start(ttl_ms)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        cx, cy = 32, 32
        # Outer glow ring
        glow = QColor(self._color)
        glow.setAlpha(60)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(cx - 24, cy - 24, 48, 48)

        # Crisp target ring
        pen = QPen(self._color, 2.5)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(cx - 15, cy - 15, 30, 30)

        # Center dot
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(cx - 3, cy - 3, 6, 6)

        # Label pill to the right of the reticle
        if self._label:
            pill = QRectF(56, 16, self.width() - 62, 32)
            bg = QColor(15, 23, 42, 225)
            border = QColor(self._color)
            border.setAlpha(180)
            p.setBrush(bg)
            p.setPen(QPen(border, 1.2))
            p.drawRoundedRect(pill, 10, 10)

            p.setPen(QColor("#f8fafc"))
            font = QFont("Inter", 9)
            font.setBold(True)
            p.setFont(font)
            p.drawText(pill.adjusted(10, 0, -8, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self._label)
        p.end()
