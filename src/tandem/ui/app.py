"""Tandem Linux Desktop App (Qt6).

A sleek floating animated Tandem mascot orb hovering above a compact frosted
liquid-glass control pill (Mic, live status / click-to-type input, Stop, Anchor),
with settings, model switching, and mode toggles tucked cleanly in the system tray.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
from typing import Any

from ..capture.displays import get_tandem_window_pos, list_displays, move_tandem_window, pick_display
from ..config import load_config
from ..handsfree import required_confirm_verb
from ..providers.discovery import CURATED_LIVE_MODELS, CURATED_PLANNER_MODELS
from .engine import TandemEngine
from .ipc import IPCServer
from .mascot import TandemMascotOrb
from .overlay import CompanionOverlay
from .qt import (
    QAction,
    QApplication,
    QCheckBox,
    QColor,
    QComboBox,
    QConicalGradient,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLinearGradient,
    QLineEdit,
    QMenu,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPlainTextEdit,
    QPushButton,
    QRadialGradient,
    QRectF,
    QSystemTrayIcon,
    Qt,
    QtCore,
    QtGui,
    QTabWidget,
    QTimer,
    QVBoxLayout,
    QWidget,
    QtWidgets,
    Signal,
    exclude_from_capture,
)
from .secrets import (
    MANAGED_KEY_ENVS,
    load_saved_keys_into_env,
    load_ui_prefs,
    save_key,
    save_ui_prefs,
)

PROVIDER_PRESETS = list(CURATED_PLANNER_MODELS)
LIVE_PRESETS = list(CURATED_LIVE_MODELS)

STT_PRESETS = [
    "auto",
    "openai:gpt-4o-transcribe",
    "openai:gpt-4o-mini-transcribe",
    "parakeet:local",
    "gemini:gemini-2.5-flash",
    "mistral:voxtral-mini-latest",
    "groq:whisper-large-v3-turbo",
]

DECIDER_PRESETS = [
    "local",
    "gemini-decision:gemini-decision-2",
    "openai:gpt-6-luna",
    "structured:openai:gpt-6-luna",
    "structured:gemini:gemini-4-neon-fast",
]

STATE_COLORS = {
    "Idle": "#94a3b8",
    "Listening": "#22c55e",
    "Asleep": "#64748b",
    "Thinking": "#a855f7",
    "Working": "#38bdf8",
    "Waiting": "#f59e0b",
    "Waiting for you": "#f59e0b",
    "Paused": "#f472b6",
    "Done": "#10b981",
    "Error": "#ef4444",
}

_QAccessible = getattr(QtGui, "QAccessible", None)
_QAccessibleEvent = getattr(QtGui, "QAccessibleEvent", None)
_QAccessibleAnnouncementEvent = getattr(QtGui, "QAccessibleAnnouncementEvent", None)


def _a11y_announce(obj: QWidget | None, message: str) -> None:
    """Speak `message` to a screen reader; silently does nothing without AT."""
    if _QAccessible is None or obj is None or not message:
        return
    try:
        if _QAccessibleAnnouncementEvent is not None:
            _QAccessible.updateAccessibility(_QAccessibleAnnouncementEvent(obj, message))
        elif _QAccessibleEvent is not None:
            _QAccessible.updateAccessibility(_QAccessibleEvent(obj, _QAccessible.Event.Alert))
    except Exception:
        pass


def _a11y_alert(obj: QWidget | None) -> None:
    if _QAccessible is None or _QAccessibleEvent is None or obj is None:
        return
    try:
        _QAccessible.updateAccessibility(_QAccessibleEvent(obj, _QAccessible.Event.Alert))
    except Exception:
        pass


def _a11y_name_changed(obj: QWidget | None) -> None:
    if _QAccessible is None or _QAccessibleEvent is None or obj is None:
        return
    try:
        _QAccessible.updateAccessibility(_QAccessibleEvent(obj, _QAccessible.Event.NameChanged))
    except Exception:
        pass


def _pill_qss(scale: float = 1.0) -> str:
    """Pill stylesheet; status text never below 13 px, confirm targets 44 px."""
    inp = round(14 * scale)
    sub = max(13, round(13 * scale))
    cfm_lbl = max(13, round(13 * scale))
    cfm_btn = max(14, round(14 * scale))
    cfm_min_h = max(44, round(44 * scale))
    return f"""
QLineEdit#PillInput {{
    background: transparent;
    border: none;
    color: #f8fafc;
    font-family: Inter, "Noto Sans", sans-serif;
    font-size: {inp}px;
    font-weight: 600;
    selection-background-color: rgba(56, 189, 248, 120);
}}
QLabel#SubStatus {{
    background-color: rgba(12, 18, 30, 215);
    border: 1px solid rgba(255, 255, 255, 34);
    border-radius: 10px;
    color: rgba(226, 232, 240, 235);
    font-family: Inter, "Noto Sans", sans-serif;
    font-size: {sub}px;
    font-weight: 500;
    padding: 3px 10px;
}}
QFrame#ConfirmPill {{
    background-color: rgba(120, 53, 15, 225);
    border: 1px solid rgba(251, 191, 36, 190);
    border-radius: 14px;
}}
QFrame#ConfirmPill QLabel {{
    color: #fef3c7;
    font-size: {cfm_lbl}px;
}}
QFrame#ConfirmPill QPushButton {{
    background-color: rgba(255, 255, 255, 26);
    border: 1px solid rgba(255, 255, 255, 50);
    border-radius: 9px;
    padding: 3px 12px;
    color: #ffffff;
    font-size: {cfm_btn}px;
    font-weight: 600;
    min-height: {cfm_min_h}px;
}}
QFrame#ConfirmPill QPushButton:hover {{
    background-color: rgba(255, 255, 255, 45);
}}
QFrame#ConfirmPill QPushButton:focus {{
    border: 2px solid #fde68a;
}}
QFrame#HelpPill {{
    background-color: rgba(12, 32, 48, 228);
    border: 1px solid rgba(56, 189, 248, 150);
    border-radius: 14px;
}}
QFrame#HelpPill QLabel {{
    color: #e0f2fe;
    font-size: {cfm_lbl}px;
}}
QFrame#HelpPill QPushButton {{
    background-color: rgba(255, 255, 255, 26);
    border: 1px solid rgba(255, 255, 255, 50);
    border-radius: 9px;
    padding: 3px 12px;
    color: #ffffff;
    font-size: {cfm_btn}px;
    font-weight: 600;
    min-height: {cfm_min_h}px;
}}
QFrame#HelpPill QPushButton:focus {{
    border: 2px solid #7dd3fc;
}}
"""


PILL_QSS = _pill_qss(1.0)

DIALOG_QSS = """
QDialog {
    background-color: #0f141e;
    color: #f1f5f9;
    font-family: Inter, "Noto Sans", sans-serif;
    font-size: 13px;
}
QTabWidget::pane {
    border: 1px solid rgba(148, 163, 184, 45);
    border-radius: 10px;
    background-color: #141b28;
}
QTabBar::tab {
    background-color: #0f141e;
    color: #94a3b8;
    padding: 7px 14px;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
}
QTabBar::tab:selected {
    background-color: #141b28;
    color: #f8fafc;
    font-weight: 600;
}
QLineEdit, QComboBox, QPlainTextEdit {
    background-color: #1e293b;
    border: 1px solid rgba(148, 163, 184, 65);
    border-radius: 8px;
    padding: 6px 10px;
    color: #f8fafc;
}
QPushButton {
    background-color: #263348;
    border: 1px solid rgba(148, 163, 184, 60);
    border-radius: 8px;
    padding: 6px 14px;
    color: #f8fafc;
    font-weight: 600;
}
QPushButton:hover {
    background-color: #334155;
}
QCheckBox {
    color: #e2e8f0;
    spacing: 8px;
}
"""


_TRAY_ASSET = Path(__file__).with_name("tandem-tray.png")


def _make_tray_icon(status_hex: str | None = None) -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    if _TRAY_ASSET.is_file():
        base = QPixmap(str(_TRAY_ASSET)).scaled(
            64, 64, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        p.drawPixmap(0, 0, base)
    else:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(status_hex or "#38bdf8"))
        p.drawEllipse(8, 8, 48, 48)
        p.setBrush(QColor("#0f172a"))
        p.drawEllipse(22, 22, 20, 20)
    # Crisp glowing state badge dot in bottom-right only when actively listening/thinking/acting/error
    if status_hex:
        p.setPen(QPen(QColor("#0b101b"), 3.0))
        p.setBrush(QColor(status_hex))
        p.drawEllipse(QRectF(42, 42, 18, 18))
    p.end()
    return QIcon(pm)


class StatusGlyph(QWidget):
    """Animated 32x32 living status indicator (equalizer, aurora spinner, sonar, check)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(32, 32)
        self._state = "Idle"
        self._phase = 0.0
        self._mic = 0.0
        self._smooth_mic = 0.0

    def set_state(self, state: str) -> None:
        self._state = state
        self.update()

    def set_mic(self, level: float) -> None:
        self._mic = max(0.0, min(1.0, level))

    def step(self, dt: float = 0.016) -> None:
        self._phase = (self._phase + dt) % 1000.0
        self._smooth_mic += (self._mic - self._smooth_mic) * 0.35
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        t = self._phase

        if self._state == "Listening":
            # Soft emerald halo + 5 reactive equalizer bars
            glow = QColor(34, 197, 94, int(35 + 45 * self._smooth_mic))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(QRectF(2, 2, 28, 28))

            bar_w = 2.6
            gap = 2.0
            total_w = 5 * bar_w + 4 * gap
            x0 = cx - total_w / 2.0
            weights = (0.55, 0.85, 1.0, 0.85, 0.55)
            for i, w_mul in enumerate(weights):
                wave = 0.32 + 0.22 * math.sin(t * 7.5 + i * 1.15)
                amp = min(1.0, wave + self._smooth_mic * 2.2 * w_mul)
                bh = max(4.0, 16.0 * amp)
                grad = QLinearGradient(0, cy - bh / 2.0, 0, cy + bh / 2.0)
                grad.setColorAt(0.0, QColor("#34d399"))
                grad.setColorAt(1.0, QColor("#22d3ee"))
                p.setBrush(grad)
                p.drawRoundedRect(QRectF(x0 + i * (bar_w + gap), cy - bh / 2.0, bar_w, bh), 1.3, 1.3)

        elif self._state == "Thinking":
            # Dual counter-rotating glowing aurora arcs + pulsing star core
            glow = QColor(168, 85, 247, 42)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(QRectF(2, 2, 28, 28))

            angle1 = int((-t * 280.0) % 360 * 16)
            angle2 = int((t * 190.0) % 360 * 16)
            p.setBrush(Qt.BrushStyle.NoBrush)

            pen1 = QPen(QColor("#c084fc"), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen1)
            p.drawArc(QRectF(4.5, 4.5, 23.0, 23.0), angle1, 130 * 16)

            pen2 = QPen(QColor("#38bdf8"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen2)
            p.drawArc(QRectF(8.5, 8.5, 15.0, 15.0), angle2, 115 * 16)

            pulse = 2.6 + 1.1 * math.sin(t * 6.0)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#f5d0fe"))
            p.drawEllipse(QRectF(cx - pulse, cy - pulse, pulse * 2, pulse * 2))

        elif self._state == "Working":
            # Radiating cyan sonar rings + crisp glowing core
            for k in range(2):
                frac = (t * 1.15 + k * 0.5) % 1.0
                r = 3.5 + frac * 11.0
                alpha = int((1.0 - frac) * 185)
                pen = QPen(QColor(56, 189, 248, alpha), 1.8)
                p.setPen(pen)
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor("#7dd3fc"))
            p.drawEllipse(QRectF(cx - 3.6, cy - 3.6, 7.2, 7.2))

        elif self._state == "Done":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(16, 185, 129, 48))
            p.drawEllipse(QRectF(3, 3, 26, 26))
            pen = QPen(QColor("#34d399"), 2.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.drawLine(int(cx - 5), int(cy + 0.5), int(cx - 1.5), int(cy + 4))
            p.drawLine(int(cx - 1.5), int(cy + 4), int(cx + 5.5), int(cy - 4))

        elif self._state == "Error":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(239, 68, 68, 52))
            p.drawEllipse(QRectF(3, 3, 26, 26))
            pen = QPen(QColor("#f87171"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawLine(int(cx - 4.5), int(cy - 4.5), int(cx + 4.5), int(cy + 4.5))
            p.drawLine(int(cx + 4.5), int(cy - 4.5), int(cx - 4.5), int(cy + 4.5))

        else:
            # Idle / Paused: breathing frosted glass orb
            color = QColor(STATE_COLORS.get(self._state, "#94a3b8"))
            breath = 0.5 + 0.5 * math.sin(t * 2.2)
            halo = QColor(color)
            halo.setAlpha(int(26 + 24 * breath))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(halo)
            r = 8.5 + 1.5 * breath
            p.drawEllipse(QRectF(cx - r, cy - r, r * 2, r * 2))

            p.setBrush(color)
            p.drawEllipse(QRectF(cx - 4.4, cy - 4.4, 8.8, 8.8))
            p.setBrush(QColor(255, 255, 255, 110))
            p.drawEllipse(QRectF(cx - 2.4, cy - 2.8, 2.4, 2.4))

        p.end()


class StateChip(QLabel):
    """Sleek frosted mini status pill shown inside the bar when active."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedHeight(24)
        self.hide()

    def set_badge(self, state: str, dots: int = 0) -> None:
        labels = {
            "Listening": "Listening",
            "Thinking": "Thinking" + "." * (dots % 4),
            "Working": "Acting" + "." * (dots % 4),
            "Waiting": "Confirm",
            "Waiting for you": "Confirm",
            "Done": "Done",
            "Error": "Error",
        }
        text = labels.get(state)
        if not text:
            self.hide()
            return
        hex_col = STATE_COLORS.get(state, "#94a3b8")
        c = QColor(hex_col)
        self.setText(text)
        self.setStyleSheet(
            f"QLabel {{"
            f"  background-color: rgba({c.red()}, {c.green()}, {c.blue()}, 38);"
            f"  border: 1px solid rgba({c.red()}, {c.green()}, {c.blue()}, 115);"
            f"  border-radius: 11px;"
            f"  padding: 0px 9px;"
            f"  color: #f8fafc;"
            f"  font-family: Inter, 'Noto Sans', sans-serif;"
            f"  font-size: 11px;"
            f"  font-weight: 600;"
            f"}}"
        )
        self.show()


class StateLineEdit(QLineEdit):
    """Command input whose state placeholder stays visible while focused.

    Some styles (notably Breeze) hide placeholder text on focus, which would
    erase Tandem's state text exactly when a keyboard user is driving it.
    """

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if not self.text() and self.hasFocus() and self.placeholderText():
            p = QPainter(self)
            p.setPen(self.palette().color(self.palette().ColorRole.PlaceholderText))
            p.setFont(self.font())
            p.drawText(self.rect().adjusted(2, 0, -2, 0), Qt.AlignmentFlag.AlignCenter, self.placeholderText())
            p.end()


class CircleIconButton(QPushButton):
    """Crisp custom-painted frosted glass circular icon button (mic | stop | more)."""

    def __init__(self, kind: str, size: int = 36, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.kind = kind
        self._active = False
        self._hovered = False
        self.setFixedSize(size, size)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFlat(True)

    def set_active(self, active: bool) -> None:
        if self._active != active:
            self._active = active
            self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        cx, cy = w / 2.0, h / 2.0

        border_col = QColor(255, 255, 255, 36)
        if self.kind == "mic":
            if self._active:
                bg = QColor(22, 163, 74, 235 if not self._hovered else 255)
                border_col = QColor(74, 222, 128, 180)
                fg = QColor("#ffffff")
            else:
                bg = QColor(255, 255, 255, 32 if self._hovered else 18)
                fg = QColor("#f1f5f9")
        elif self.kind == "stop":
            if self._active:
                bg = QColor(220, 38, 38, 235 if not self._hovered else 255)
                border_col = QColor(248, 113, 113, 190)
                fg = QColor("#ffffff")
            else:
                bg = QColor(239, 68, 68, 48 if self._hovered else 24)
                border_col = QColor(248, 113, 113, 75 if self._hovered else 42)
                fg = QColor("#fca5a5" if self._hovered else "#f87171")
        elif self.kind == "anchor":
            if self._active:
                bg = QColor(22, 163, 74, 215 if not self._hovered else 245)
                border_col = QColor(74, 222, 128, 195)
                fg = QColor("#ffffff")
            else:
                bg = QColor(255, 255, 255, 28 if self._hovered else 14)
                border_col = QColor(255, 255, 255, 42 if self._hovered else 24)
                fg = QColor("#e2e8f0" if self._hovered else "#94a3b8")
        else:
            bg = QColor(255, 255, 255, 26 if self._hovered else 0)
            border_col = QColor(255, 255, 255, 30 if self._hovered else 0)
            fg = QColor("#e2e8f0" if self._hovered else "#94a3b8")

        p.setPen(QPen(border_col, 1.0) if border_col.alpha() > 0 else Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawEllipse(QRectF(1.5, 1.5, w - 3.0, h - 3.0))

        if self.kind == "mic":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fg)
            p.drawRoundedRect(QRectF(cx - 3.1, cy - 8.0, 6.2, 10.4), 3.1, 3.1)
            pen = QPen(fg, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(cx - 5.8, cy - 5.0, 11.6, 10.0), 180 * 16, 180 * 16)
            p.drawLine(int(cx), int(cy + 5.0), int(cx), int(cy + 8.2))
            p.drawLine(int(cx - 3.0), int(cy + 8.2), int(cx + 3.0), int(cy + 8.2))
        elif self.kind == "stop":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fg)
            p.drawRoundedRect(QRectF(cx - 5.0, cy - 5.0, 10.0, 10.0), 2.6, 2.6)
        elif self.kind == "anchor":
            # Crisp minimalist vector anchor icon
            pen = QPen(fg, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            # Top ring
            p.drawEllipse(QRectF(cx - 2.2, cy - 7.5, 4.4, 4.4))
            # Vertical shank + horizontal stock
            p.drawLine(int(cx), int(cy - 3.0), int(cx), int(cy + 6.8))
            p.drawLine(int(cx - 3.8), int(cy - 0.6), int(cx + 3.8), int(cy - 0.6))
            # Curved fluke arc at bottom
            p.drawArc(QRectF(cx - 6.2, cy - 2.0, 12.4, 8.8), 195 * 16, 150 * 16)
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(fg)
            for dx in (-4.4, 0.0, 4.4):
                p.drawEllipse(QRectF(cx + dx - 1.3, cy - 1.3, 2.6, 2.6))

        p.end()


def _labeled_row(form: QFormLayout, text: str, field: QWidget) -> QLabel:
    """QFormLayout row whose visible label is also the field's AT buddy."""
    label = QLabel(text)
    label.setBuddy(field)
    form.addRow(label, field)
    return label


def _nearest_index(cb: QComboBox, value: int) -> int:
    best, best_dist = 0, None
    for i in range(cb.count()):
        try:
            dist = abs(int(cb.itemData(i)) - value)
        except (TypeError, ValueError):
            continue
        if best_dist is None or dist < best_dist:
            best, best_dist = i, dist
    return best


class SettingsDialog(QDialog):
    def __init__(
        self,
        prefs: dict[str, Any],
        parent: QWidget | None = None,
        *,
        planner_models: list[str] | None = None,
        live_models: list[str] | None = None,
        on_fetch=None,
        log_history: list[str] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Tandem Settings")
        self.setStyleSheet(DIALOG_QSS)
        self.resize(580, 500)
        self.prefs = dict(prefs)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs)

        t_models = QWidget()
        form = QFormLayout(t_models)
        form.setSpacing(10)

        p_row = QHBoxLayout()
        self.provider_cb = QComboBox()
        self.provider_cb.setEditable(True)
        self.provider_cb.addItems(planner_models or PROVIDER_PRESETS)
        self.provider_cb.setCurrentText(self.prefs.get("provider", "openai:gpt-6.3-astra"))
        p_row.addWidget(self.provider_cb, stretch=1)
        if on_fetch is not None:
            fetch_btn = QPushButton("Fetch API Models")
            fetch_btn.clicked.connect(lambda _checked=False: on_fetch(self.local_url_edit.text().strip()))
            p_row.addWidget(fetch_btn)
        _planner_lbl = QLabel("Planner model:")
        _planner_lbl.setBuddy(self.provider_cb)
        form.addRow(_planner_lbl, p_row)

        self.local_url_edit = QLineEdit()
        self.local_url_edit.setPlaceholderText("http://localhost:8000/v1 (llama.cpp / vLLM / LAN server)")
        cur_local_url = (self.prefs.get("openai_compatible_base_url") or "").strip()
        if not cur_local_url:
            cfg_url = load_config().base_url("openai-compatible")
            if cfg_url and cfg_url != "http://localhost:8000/v1":
                cur_local_url = cfg_url
        self.local_url_edit.setText(cur_local_url)
        _labeled_row(form, "OpenAI-compat URL:", self.local_url_edit)

        self.live_cb = QComboBox()
        self.live_cb.setEditable(True)
        self.live_cb.addItems(live_models or LIVE_PRESETS)
        self.live_cb.setCurrentText(self.prefs.get("live_provider", LIVE_PRESETS[0]))
        _labeled_row(form, "Live realtime model:", self.live_cb)

        self.stt_cb = QComboBox()
        self.stt_cb.setEditable(True)
        self.stt_cb.addItems(STT_PRESETS)
        self.stt_cb.setCurrentText(self.prefs.get("stt", "auto"))
        _labeled_row(form, "Speech-to-text:", self.stt_cb)

        self.decider_cb = QComboBox()
        self.decider_cb.setEditable(True)
        self.decider_cb.addItems(DECIDER_PRESETS)
        self.decider_cb.setCurrentText(self.prefs.get("decider", "local"))
        _labeled_row(form, "Safety decider:", self.decider_cb)

        self.mode_cb = QComboBox()
        self.mode_cb.addItem("Drive (real mouse & keyboard)", "drive")
        self.mode_cb.addItem("Background (pointer stays yours)", "background")
        self.mode_cb.addItem("Dry-run (safe preview)", "dry-run")
        idx_m = self.mode_cb.findData(self.prefs.get("mode", "drive"))
        if idx_m >= 0:
            self.mode_cb.setCurrentIndex(idx_m)
        _labeled_row(form, "Input mode:", self.mode_cb)

        self.display_cb = QComboBox()
        displays = list_displays()
        if len(displays) > 1:
            names = " + ".join(d.name or f"#{d.display_id}" for d in displays)
            self.display_cb.addItem(f"All Displays ({names})", -1)
        self.display_cb.addItem("Auto (active monitor)", 0)
        for i, d in enumerate(displays, 1):
            self.display_cb.addItem(f"{d.name or f'Display {i}'} ({d.width_pt:.0f}x{d.height_pt:.0f})", i)
        idx_d = self.display_cb.findData(int(self.prefs.get("display", 0)))
        if idx_d >= 0:
            self.display_cb.setCurrentIndex(idx_d)
        _labeled_row(form, "Screen capture:", self.display_cb)

        self.continuous_chk = QCheckBox("Hands-free continuous listening (stay listening between commands)")
        self.continuous_chk.setChecked(bool(self.prefs.get("continuous_voice", True)))
        form.addRow(self.continuous_chk)

        self.local_chk = QCheckBox("Instant offline commands (open X/YouTube/apps, scroll, click, copy, paste)")
        self.local_chk.setChecked(bool(self.prefs.get("local_commands", True)))
        form.addRow(self.local_chk)

        self.auto_tray_chk = QCheckBox("Auto-hide pill to system tray when idle (12s)")
        self.auto_tray_chk.setChecked(bool(self.prefs.get("auto_hide_tray", True)))
        form.addRow(self.auto_tray_chk)

        self.speak_chk = QCheckBox("Speak short replies aloud (local TTS)")
        self.speak_chk.setChecked(bool(self.prefs.get("speak_replies", False)))
        form.addRow(self.speak_chk)

        self.overlay_chk = QCheckBox("Show visual target overlay in Dry-run")
        self.overlay_chk.setChecked(bool(self.prefs.get("show_overlay", False)))
        form.addRow(self.overlay_chk)

        self.shield_chk = QCheckBox("Incognito & vault shield (skip private browsers & password managers)")
        self.shield_chk.setChecked(bool(self.prefs.get("incognito_shield", True)))
        form.addRow(self.shield_chk)

        tabs.addTab(t_models, "Models & Voice")

        t_a11y = QWidget()
        aform = QFormLayout(t_a11y)
        aform.setSpacing(10)

        self.patience_cb = QComboBox()
        self.patience_cb.addItem("Normal — ends after a 0.9 s pause", 900)
        self.patience_cb.addItem("Relaxed — ends after a 1.5 s pause", 1500)
        self.patience_cb.addItem("Slow — ends after a 2.5 s pause", 2500)
        try:
            patience_ms = int(self.prefs.get("end_silence_ms", 900))
        except (TypeError, ValueError):
            patience_ms = 900
        self.patience_cb.setCurrentIndex(_nearest_index(self.patience_cb, patience_ms))
        self.patience_cb.setAccessibleName("Speech patience")
        self.patience_cb.setAccessibleDescription(
            "How long a pause ends what you say. Pick Slow if your speech has pauses in it."
        )
        _labeled_row(aform, "Speech patience:", self.patience_cb)

        self.confirm_time_cb = QComboBox()
        self.confirm_time_cb.addItem("30 seconds", 30)
        self.confirm_time_cb.addItem("60 seconds", 60)
        self.confirm_time_cb.addItem("120 seconds", 120)
        try:
            confirm_s = int(self.prefs.get("confirm_timeout_s", 60))
        except (TypeError, ValueError):
            confirm_s = 60
        self.confirm_time_cb.setCurrentIndex(_nearest_index(self.confirm_time_cb, confirm_s))
        self.confirm_time_cb.setAccessibleName("Confirmation time")
        self.confirm_time_cb.setAccessibleDescription(
            "How long Tandem waits for your yes or no before it does nothing."
        )
        _labeled_row(aform, "Confirmation time:", self.confirm_time_cb)

        self.takeover_cb = QComboBox()
        self.takeover_cb.addItem("Normal (60 px movement pauses Tandem)", "normal")
        self.takeover_cb.addItem("Assistive (140 px, tremor-friendly)", "assistive")
        self.takeover_cb.addItem("Controller / Head-tracker (absorbs slow drift)", "controller")
        self.takeover_cb.addItem("Keys & clicks only (ignore pointer movement)", "keys_only")
        idx_t = self.takeover_cb.findData(str(self.prefs.get("pointer_takeover", "normal")))
        self.takeover_cb.setCurrentIndex(idx_t if idx_t >= 0 else 0)
        self.takeover_cb.setAccessibleName("Pointer takeover sensitivity")
        self.takeover_cb.setAccessibleDescription(
            "How much mouse or head-tracker movement pauses Tandem when you take over."
        )
        _labeled_row(aform, "Pointer takeover:", self.takeover_cb)

        self.strict_verb_chk = QCheckBox('Require action verb to confirm ("yes, send" / "yes, delete")')
        self.strict_verb_chk.setChecked(bool(self.prefs.get("strict_verb_confirm", False)))
        self.strict_verb_chk.setAccessibleDescription(
            "For high-risk actions like send, pay, or delete, require saying the action verb instead of just confirm."
        )
        aform.addRow(self.strict_verb_chk)

        self.agc_chk = QCheckBox("Auto-boost quiet microphone & warn if muted (AGC)")
        self.agc_chk.setChecked(bool(self.prefs.get("mic_agc", True)))
        self.agc_chk.setAccessibleDescription(
            "Smoothly boosts soft or far-field speech without amplifying background noise, and warns if the mic is muted."
        )
        aform.addRow(self.agc_chk)

        self.aec_chk = QCheckBox("Software echo cancellation (talk over Tandem's voice)")
        self.aec_chk.setChecked(bool(self.prefs.get("software_aec", True)))
        self.aec_chk.setAccessibleDescription(
            "Cancels Tandem's own spoken replies from your microphone on Linux, macOS, and Windows."
        )
        aform.addRow(self.aec_chk)

        corr_box = QWidget()
        corr_lay = QVBoxLayout(corr_box)
        corr_lay.setContentsMargins(0, 0, 0, 0)
        corr_lay.setSpacing(6)
        self.corrections_table = QtWidgets.QTableWidget(0, 2)
        self.corrections_table.setHorizontalHeaderLabels(["What it hears", "What you meant"])
        self.corrections_table.horizontalHeader().setStretchLastSection(True)
        self.corrections_table.verticalHeader().setVisible(False)
        self.corrections_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.corrections_table.setMinimumHeight(120)
        self.corrections_table.setAccessibleName("Fix words it mishears")
        self.corrections_table.setAccessibleDescription(
            "Word pairs. When Tandem hears the left word, it uses the right word instead."
        )
        for heard, meant in sorted((self.prefs.get("voice_corrections") or {}).items()):
            self._correction_add_row(str(heard), str(meant))
        corr_lay.addWidget(self.corrections_table)
        corr_btns = QHBoxLayout()
        corr_btns.setSpacing(6)
        corr_add = QPushButton("Add word")
        corr_add.setAccessibleName("Add a misheard word pair")
        corr_add.clicked.connect(lambda _c=False: self._correction_add_row())
        corr_del = QPushButton("Remove selected")
        corr_del.setAccessibleName("Remove the selected word pairs")
        corr_del.clicked.connect(self._correction_del_rows)
        corr_btns.addWidget(corr_add)
        corr_btns.addWidget(corr_del)
        corr_btns.addStretch()
        corr_lay.addLayout(corr_btns)
        _labeled_row(aform, "Fix words it mishears:", corr_box)
        # The buddy of a container row is useless; point the label at the table.
        aform.labelForField(corr_box).setBuddy(self.corrections_table)

        self.reduced_motion_chk = QCheckBox("Reduce motion (no animation)")
        self.reduced_motion_chk.setChecked(bool(self.prefs.get("reduced_motion", False)))
        self.reduced_motion_chk.setAccessibleDescription(
            "Stops the mascot and border animation. The picture only changes when Tandem's state changes."
        )
        aform.addRow(self.reduced_motion_chk)

        self.large_ui_chk = QCheckBox("Large controls (easier to see and hit)")
        self.large_ui_chk.setChecked(bool(self.prefs.get("large_ui", False)))
        self.large_ui_chk.setAccessibleDescription(
            "Makes the pill, buttons and text about one and a half times bigger."
        )
        aform.addRow(self.large_ui_chk)

        self.start_asleep_chk = QCheckBox("Start listening at login, asleep until I say wake up")
        self.start_asleep_chk.setChecked(bool(self.prefs.get("start_asleep", False)))
        self.start_asleep_chk.setAccessibleDescription(
            "Tandem listens from login but ignores everything until you say wake up."
        )
        aform.addRow(self.start_asleep_chk)

        tabs.addTab(t_a11y, "Access & Speech")

        t_keys = QWidget()
        kform = QFormLayout(t_keys)
        self._key_edits: dict[str, QLineEdit] = {}
        key_sources = load_saved_keys_into_env()
        for env_name, desc in MANAGED_KEY_ENVS:
            edit = QLineEdit()
            edit.setEchoMode(QLineEdit.EchoMode.Password)
            src = key_sources.get(env_name)
            edit.setPlaceholderText(f"Configured ({src}) — enter new key to replace" if src else f"Paste {env_name}...")
            self._key_edits[env_name] = edit
            edit.setAccessibleName(f"{env_name} API key")
            edit.setAccessibleDescription(desc)
            _labeled_row(kform, f"{env_name}:", edit)
            hint = QLabel(desc)
            hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
            kform.addRow("", hint)
        tabs.addTab(t_keys, "API Keys")

        t_log = QWidget()
        llay = QVBoxLayout(t_log)
        llay.setSpacing(8)
        perm_head = QHBoxLayout()
        perm_title = QLabel("System Permissions")
        perm_title.setStyleSheet("font-weight: 700;")
        perm_head.addWidget(perm_title)
        perm_head.addStretch()
        self.refresh_perms_btn = QPushButton("Refresh")
        self.refresh_perms_btn.setAccessibleName("Refresh system permissions")
        self.refresh_perms_btn.setAccessibleDescription("Re-check Screen Recording, Accessibility, Input Monitoring and Microphone.")
        self.refresh_perms_btn.clicked.connect(self._refresh_doctor_tab)
        perm_head.addWidget(self.refresh_perms_btn)
        llay.addLayout(perm_head)

        self._perm_container = QWidget()
        self._perm_layout = QVBoxLayout(self._perm_container)
        self._perm_layout.setContentsMargins(0, 0, 0, 0)
        self._perm_layout.setSpacing(4)
        llay.addWidget(self._perm_container)

        self._log_history_snap = list(log_history or [])
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setAccessibleName("Log and system check")
        self._log_view.setAccessibleDescription("Recent Tandem activity, system check, displays and API key status.")
        llay.addWidget(self._log_view, stretch=1)
        self._refresh_doctor_tab()
        tabs.addTab(t_log, "Log & Doctor")

        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save")
        save_btn.clicked.connect(self._save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)

    def _refresh_doctor_tab(self) -> None:
        import html

        from ..permissions import inspect_permissions, open_permission_settings

        while self._perm_layout.count():
            item = self._perm_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        for perm in inspect_permissions():
            row_w = QWidget()
            r_lay = QHBoxLayout(row_w)
            r_lay.setContentsMargins(0, 0, 0, 0)
            r_lay.setSpacing(8)
            color = "#f87171" if perm.needs_attention else "#34d399"
            lbl = QLabel(f"<b>{html.escape(perm.label)}:</b> <span style='color:{color}'>{html.escape(perm.status)}</span>")
            lbl.setToolTip(perm.detail)
            lbl.setAccessibleName(f"{perm.label}: {perm.status}")
            lbl.setAccessibleDescription(perm.detail)
            r_lay.addWidget(lbl, stretch=1)
            if perm.settings_url:
                btn = QPushButton("Open Settings…")
                btn.setAccessibleName(f"Open {perm.label} settings")
                btn.setAccessibleDescription(f"Opens System Settings for {perm.label}.")
                btn.clicked.connect(lambda _c=False, u=perm.settings_url: open_permission_settings(u))
                r_lay.addWidget(btn)
            if perm.reset_cmd and perm.needs_attention:
                cp = QPushButton("Copy reset cmd")
                cp.setAccessibleName(f"Copy reset command for {perm.label}")
                cp.setAccessibleDescription(f"Copies '{perm.reset_cmd}' to the clipboard.")
                cp.clicked.connect(
                    lambda _c=False, cmd=perm.reset_cmd: QApplication.clipboard().setText(cmd)
                )
                r_lay.addWidget(cp)
            self._perm_layout.addWidget(row_w)

        self._log_view.setPlainText("\n".join(self._log_history_snap) + "\n\n" + self._build_doctor_summary())

    def _build_doctor_summary(self) -> str:
        from ..cli import _perm_checks

        lines = ["--- System Check ---"]
        for name, status, why in _perm_checks():
            lines.append(f"  {name:<18} {status:<14} {why}")
        lines.append("\nDisplays:")
        for d in list_displays():
            main = " [main]" if d.is_main else ""
            lines.append(f"  {d.name or d.display_id}{main}: {d.width_pt:.0f}x{d.height_pt:.0f} at ({d.x:.0f},{d.y:.0f})")
        lines.append("\nAPI Keys:")
        cfg = load_config()
        for v in ("openai", "gemini", "openrouter", "anthropic", "mistral", "groq"):
            src = cfg.api_key_source(v)
            lines.append(f"  {v:<12} {'FOUND ($' + src + ')' if src else 'not set'}")
        return "\n".join(lines)

    def _correction_add_row(self, heard: str = "", meant: str = "") -> None:
        table = self.corrections_table
        row = table.rowCount()
        table.insertRow(row)
        table.setItem(row, 0, QtWidgets.QTableWidgetItem(heard))
        table.setItem(row, 1, QtWidgets.QTableWidgetItem(meant))
        if not heard and not meant:
            table.setCurrentCell(row, 0)
            table.editItem(table.item(row, 0))

    def _correction_del_rows(self) -> None:
        table = self.corrections_table
        for row in sorted({i.row() for i in table.selectedIndexes()}, reverse=True):
            table.removeRow(row)

    def update_discovered_models(self, planner: list[str], live: list[str]) -> None:
        cur_p = self.provider_cb.currentText()
        self.provider_cb.clear()
        self.provider_cb.addItems(planner)
        self.provider_cb.setCurrentText(cur_p)

        cur_l = self.live_cb.currentText()
        self.live_cb.clear()
        self.live_cb.addItems(live)
        self.live_cb.setCurrentText(cur_l)

    def _save(self) -> None:
        self.prefs["provider"] = self.provider_cb.currentText().strip()
        self.prefs["openai_compatible_base_url"] = self.local_url_edit.text().strip().rstrip("/")
        self.prefs["live_provider"] = self.live_cb.currentText().strip()
        self.prefs["stt"] = self.stt_cb.currentText().strip()
        self.prefs["decider"] = self.decider_cb.currentText().strip()
        self.prefs["mode"] = str(self.mode_cb.currentData() or "drive")
        d_val = self.display_cb.currentData()
        self.prefs["display"] = int(d_val) if d_val is not None else -1
        self.prefs["show_overlay"] = self.overlay_chk.isChecked()
        self.prefs["incognito_shield"] = self.shield_chk.isChecked()
        self.prefs["auto_hide_tray"] = self.auto_tray_chk.isChecked()
        self.prefs["continuous_voice"] = self.continuous_chk.isChecked()
        self.prefs["local_commands"] = self.local_chk.isChecked()
        self.prefs["speak_replies"] = self.speak_chk.isChecked()
        self.prefs["end_silence_ms"] = int(self.patience_cb.currentData() or 900)
        self.prefs["confirm_timeout_s"] = int(self.confirm_time_cb.currentData() or 60)
        self.prefs["pointer_takeover"] = str(self.takeover_cb.currentData() or "normal")
        self.prefs["strict_verb_confirm"] = self.strict_verb_chk.isChecked()
        self.prefs["mic_agc"] = self.agc_chk.isChecked()
        self.prefs["software_aec"] = self.aec_chk.isChecked()
        corrections: dict[str, str] = {}
        for row in range(self.corrections_table.rowCount()):
            heard_item = self.corrections_table.item(row, 0)
            meant_item = self.corrections_table.item(row, 1)
            heard = (heard_item.text() if heard_item else "").strip().lower()
            meant = (meant_item.text() if meant_item else "").strip()
            if heard and meant:
                corrections[heard] = meant
        self.prefs["voice_corrections"] = corrections
        self.prefs["reduced_motion"] = self.reduced_motion_chk.isChecked()
        self.prefs["large_ui"] = self.large_ui_chk.isChecked()
        self.prefs["start_asleep"] = self.start_asleep_chk.isChecked()
        for env_name, edit in self._key_edits.items():
            val = edit.text().strip()
            if val:
                save_key(env_name, val)
        save_ui_prefs(self.prefs)
        self.accept()


class TandemWindow(QWidget):
    """Floating animated Tandem mascot orb hovering above a sleek compact glass pill."""

    _ipc_signal = Signal(str, dict)
    _desktop_motion_signal = Signal(bool)

    # Compact floating layout geometry (window has transparent padding for soft shadows & orb glow)
    _WIN_W = 312
    _PILL_X = 14
    _PILL_Y = 86
    _PILL_W = 284
    _PILL_H = 48

    def __init__(self) -> None:
        super().__init__()
        load_saved_keys_into_env()
        self.prefs = load_ui_prefs()
        self.setWindowTitle("Tandem")
        self.setObjectName("TandemRoot")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._ui_scale = 1.6 if self.prefs.get("large_ui", False) else 1.0
        self.setStyleSheet(_pill_qss(self._ui_scale))
        self.setAccessibleName("Tandem voice control")
        self.setAccessibleDescription("Floating voice control. Microphone, command input, stop and anchor.")

        self._drag_pos = None
        self._drag_press_pos = None
        self._drag_moved = False
        self._pending_confirm_id: str | None = None
        self._confirm_remaining = 0
        self._confirm_summary = ""
        self._planner_models = list(PROVIDER_PRESETS)
        self._live_models = list(LIVE_PRESETS)
        self._active_settings_dlg: SettingsDialog | None = None
        self._current_state = "Idle"
        self._paused_will_continue = False
        self._mic_level = 0.0
        self._anim_phase = 0.0
        self._anim_last_t = time.monotonic()
        self._log_history: list[str] = []
        self._desktop_animations = True  # refined once by the background probe below
        self._reduced_motion = bool(self.prefs.get("reduced_motion", False))

        self.overlay = CompanionOverlay()
        self.engine = TandemEngine(self.prefs)

        self._build_ui()
        self._connect_signals()
        self._setup_tray()
        self._apply_ui_scale()
        self._position_top_center()

        # 60 FPS smooth animation loop for mascot character + halo + glass aura
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._tick_anim)
        self._anim_timer.start()
        self._apply_motion()
        self._desktop_motion_signal.connect(self._on_desktop_motion)
        self._probe_desktop_motion()

        # Fetch live models from configured APIs in background
        QTimer.singleShot(400, self.engine.fetch_models)

        # IPC server for Hyprland bindings (`Alt+Space` -> `tandem summon`)
        self._ipc_signal.connect(self._handle_ipc_on_ui)
        self.ipc = IPCServer(self._ipc_callback)
        self.ipc.start()

        self._confirm_timer = QTimer(self)
        self._confirm_timer.setInterval(1000)
        self._confirm_timer.timeout.connect(self._tick_confirm)

        self._sub_clear_timer = QTimer(self)
        self._sub_clear_timer.setSingleShot(True)
        self._sub_clear_timer.setInterval(4500)
        self._sub_clear_timer.timeout.connect(self._clear_substatus)

        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(12_000)
        self._idle_timer.timeout.connect(self._auto_hide_if_idle)

    def _build_ui(self) -> None:
        # Compact pill control row positioned inside the lower capsule (`_PILL_Y`)
        self._pill_bar = QWidget(self)
        self._pill_bar.setGeometry(self._PILL_X, self._PILL_Y, self._PILL_W, self._PILL_H)
        self._pill_bar.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        row = QHBoxLayout(self._pill_bar)
        row.setContentsMargins(8, 6, 8, 6)
        row.setSpacing(6)

        self.mic_btn = CircleIconButton("mic", size=34)
        self.mic_btn.setToolTip("Talk (Alt + Space)")
        self.mic_btn.setAccessibleName("Microphone")
        self.mic_btn.setAccessibleDescription("Turn listening on or off. Same as Alt+Space.")
        self.mic_btn.clicked.connect(lambda: self.engine.toggle_voice())
        row.addWidget(self.mic_btn)

        self.input_edit = StateLineEdit()
        self.input_edit.setObjectName("PillInput")
        self.input_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        pal = self.input_edit.palette()
        pal.setColor(pal.ColorRole.PlaceholderText, QColor("#e2e8f0"))
        self.input_edit.setPalette(pal)
        self.input_edit.setPlaceholderText("Ready")
        self.input_edit.setAccessibleName("Command input — Ready")
        self.input_edit.setAccessibleDescription("Type a command and press Enter. This also shows what Tandem is doing.")
        self.input_edit.returnPressed.connect(self._submit_text)
        self.input_edit.textEdited.connect(lambda _: self._bump_idle_timer())
        row.addWidget(self.input_edit, stretch=1)

        self.stop_btn = CircleIconButton("stop", size=34)
        self.stop_btn.setToolTip("Stop (Esc twice anywhere)")
        self.stop_btn.setAccessibleName("Stop")
        self.stop_btn.setAccessibleDescription("Stop what Tandem is doing. Saying stop works too.")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        row.addWidget(self.stop_btn)

        self.anchor_btn = CircleIconButton("anchor", size=32)
        self.anchor_btn.set_active(bool(self.prefs.get("anchor_enabled", False)))
        self.anchor_btn.setAccessibleName("Anchor position")
        self._refresh_anchor_tooltip()
        self.anchor_btn.clicked.connect(self._toggle_anchor)
        row.addWidget(self.anchor_btn)

        # Optional compact toast status label tucked cleanly beneath the pill
        self.sub_lbl = QLabel("", self)
        self.sub_lbl.setObjectName("SubStatus")
        self.sub_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.sub_lbl.setWordWrap(True)
        self.sub_lbl.setAccessibleName("Status message")
        self.sub_lbl.hide()

        # Optional safety confirmation pill beneath the bar
        self.confirm_frame = QFrame(self)
        self.confirm_frame.setObjectName("ConfirmPill")
        self.confirm_frame.setAccessibleName("Confirmation")
        self.confirm_frame.setAccessibleDescription("Tandem is asking permission to do something risky.")
        c_lay = QVBoxLayout(self.confirm_frame)
        c_lay.setContentsMargins(10, 8, 10, 8)
        c_lay.setSpacing(8)
        self.confirm_lbl = QLabel("")
        self.confirm_lbl.setWordWrap(True)
        self.confirm_lbl.setAccessibleName("What Tandem wants to do")
        c_lay.addWidget(self.confirm_lbl)
        c_btns = QHBoxLayout()
        c_btns.setSpacing(8)
        self.confirm_no_btn = QPushButton("Don't do it")
        self.confirm_no_btn.setMinimumHeight(44)
        self.confirm_no_btn.setAccessibleName("Don't do it")
        self.confirm_no_btn.setAccessibleDescription("Say no. Tandem will not do it. This is the safe choice.")
        self.confirm_no_btn.clicked.connect(lambda: self._reply_confirm(False))
        self.confirm_yes_btn = QPushButton("Confirm")
        self.confirm_yes_btn.setMinimumHeight(44)
        self.confirm_yes_btn.setAccessibleName("Confirm")
        self.confirm_yes_btn.setAccessibleDescription("Say yes. Tandem will go ahead and do it.")
        self.confirm_yes_btn.clicked.connect(lambda: self._reply_confirm(True))
        c_btns.addWidget(self.confirm_no_btn, stretch=1)
        c_btns.addWidget(self.confirm_yes_btn, stretch=1)
        c_lay.addLayout(c_btns)
        QWidget.setTabOrder(self.confirm_no_btn, self.confirm_yes_btn)
        self.confirm_no_btn.installEventFilter(self)
        self.confirm_yes_btn.installEventFilter(self)
        self.confirm_frame.hide()

        # Optional spoken-commands help panel beneath the bar
        self.help_frame = QFrame(self)
        self.help_frame.setObjectName("HelpPill")
        self.help_frame.setAccessibleName("What you can say")
        h_lay = QVBoxLayout(self.help_frame)
        h_lay.setContentsMargins(12, 8, 12, 8)
        h_lay.setSpacing(4)
        self.help_body = QLabel("")
        self.help_body.setWordWrap(True)
        self.help_body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.help_body.setAccessibleName("Spoken commands")
        h_lay.addWidget(self.help_body)
        self.help_hide_btn = QPushButton("Hide")
        self.help_hide_btn.setMinimumHeight(44)
        self.help_hide_btn.setAccessibleName("Hide help")
        self.help_hide_btn.setAccessibleDescription("Close this list of spoken commands.")
        self.help_hide_btn.clicked.connect(self._hide_help)
        self.help_hide_btn.installEventFilter(self)
        h_lay.addWidget(self.help_hide_btn)
        self.help_frame.hide()
        self._help_page = 0

        # Floating animated Tandem Mascot Orb overlapping the top center of the pill!
        self.orb = TandemMascotOrb(self)
        self.orb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.orb.setAccessibleName("Tandem mascot")
        self.orb.setAccessibleDescription("Decorative picture. Tandem's state is announced as text.")
        self.orb.move((self._WIN_W - self.orb.width()) // 2, 0)
        self.orb.raise_()

    def _apply_ui_scale(self) -> None:
        """Resize pill, buttons and text from the large_ui pref (live)."""
        s = 1.6 if self.prefs.get("large_ui", False) else 1.0
        self._ui_scale = s
        self._WIN_W = round(312 * s)
        self._PILL_X = round(14 * s)
        self._PILL_W = round(284 * s)
        self._PILL_H = round(48 * s)
        self.setStyleSheet(_pill_qss(s))
        self._pill_bar.setGeometry(self._PILL_X, self._PILL_Y, self._PILL_W, self._PILL_H)
        btn = round(34 * s)
        self.mic_btn.setFixedSize(btn, btn)
        self.stop_btn.setFixedSize(btn, btn)
        anchor = max(32, round(32 * s))
        self.anchor_btn.setFixedSize(anchor, anchor)
        target = max(44, round(44 * s))
        self.confirm_no_btn.setMinimumHeight(target)
        self.confirm_yes_btn.setMinimumHeight(target)
        self.help_hide_btn.setMinimumHeight(target)
        self.orb.move((self._WIN_W - self.orb.width()) // 2, 0)
        self._update_pill_size()

    def _apply_motion(self) -> None:
        self._reduced_motion = bool(self.prefs.get("reduced_motion", False)) or not self._desktop_animations
        self.orb.set_reduced_motion(self._reduced_motion)
        self._update_anim_timer()

    def _update_anim_timer(self) -> None:
        """Run the 16 ms loop only while something on screen actually moves."""
        if self._reduced_motion or self._current_state in ("Idle", "Asleep"):
            if self._anim_timer.isActive():
                self._anim_timer.stop()
            return
        if not self._anim_timer.isActive():
            self._anim_last_t = time.monotonic()
            self._anim_timer.start()

    def _probe_desktop_motion(self) -> None:
        """Read GNOME's enable-animations once, off the UI thread."""
        def probe() -> None:
            enabled = True
            try:
                r = subprocess.run(
                    ["gsettings", "get", "org.gnome.desktop.interface", "enable-animations"],
                    capture_output=True, text=True, timeout=8.0,
                )
                if r.returncode == 0 and r.stdout.strip().lower() == "false":
                    enabled = False
            except Exception:
                pass
            self._desktop_motion_signal.emit(enabled)

        threading.Thread(target=probe, name="tandem-motion-probe", daemon=True).start()

    def _on_desktop_motion(self, enabled: bool) -> None:
        self._desktop_animations = bool(enabled)
        self._apply_motion()

    def _state_text(self, state: str) -> str:
        if state == "Paused":
            return "Paused — will continue" if self._paused_will_continue else "Paused — Tandem stopped"
        return {
            "Idle": "Ready",
            "Listening": "Listening",
            "Asleep": "Asleep — say wake up",
            "Thinking": "Thinking",
            "Working": "Working",
            "Waiting": "Confirm",
            "Waiting for you": "Confirm",
            "Done": "Done",
            "Error": "Error",
        }.get(state, state)

    def _help_topics(self) -> list[tuple[str, list[str]]]:
        try:
            from ..handsfree import HELP_TOPICS

            return [(str(title), [str(p) for p in phrases]) for title, phrases in HELP_TOPICS]
        except Exception:
            return []

    def _help_pages(self) -> list[str]:
        """The spoken commands, split so each page fits on this screen."""
        lines = [
            "%s: %s" % (title, ", ".join('"%s"' % p for p in phrases)) for title, phrases in self._help_topics()
        ] or ['Try "what can I say", "stop", "go to sleep", "wake up", "confirm" or "no".']
        screen = self.screen() or QApplication.primaryScreen()
        room = screen.availableGeometry().height() - self._PILL_Y - self._PILL_H - 80 if screen else 600

        def fits(page: list[str]) -> bool:
            self.help_body.setText(self._help_text(page, 1, 2))
            self.help_frame.layout().invalidate()
            return self._fitted_height(self.help_frame, self._PILL_W, 60) <= room

        pages: list[list[str]] = [[]]
        for line in lines:
            if pages[-1] and not fits([*pages[-1], line]):
                pages.append([])
            pages[-1].append(line)
        return [self._help_text(page, n, len(pages)) for n, page in enumerate(pages, 1)]

    @staticmethod
    def _help_text(page: list[str], n: int, of: int) -> str:
        head = "What you can say" + (f" ({n} of {of})" if of > 1 else "")
        more = '\n\nFor the next page, say "what can I say" again.' if of > 1 else ""
        return f"{head}:\n\n" + "\n\n".join(page) + more

    def _show_help(self) -> None:
        pages = self._help_pages()
        self._help_page = (self._help_page + 1) % len(pages) if self.help_frame.isVisible() else 0
        body = pages[self._help_page]
        self.help_body.setText(body)
        self.help_frame.show()
        self._update_pill_size()
        self.show()
        self.raise_()
        self.help_hide_btn.setFocus()
        _a11y_alert(self.help_frame)
        _a11y_announce(self.help_frame, " ".join(body.split()))

    def _hide_help(self) -> None:
        if self.help_frame.isVisible():
            self.help_frame.hide()
            self._update_pill_size()
            self.input_edit.setFocus()

    def _confirm_text(self) -> str:
        verb = required_confirm_verb(self._confirm_summary) if self.prefs.get("strict_verb_confirm", False) else None
        prompt = f'Say "yes, {verb}" or "no"' if verb else 'Say "confirm" or "no"'
        return f"{self._confirm_summary} ({self._confirm_remaining}s)\n{prompt}"

    def _tick_anim(self) -> None:
        if not self.isVisible():
            return
        now = time.monotonic()
        dt = min(0.05, max(0.004, now - self._anim_last_t))
        self._anim_last_t = now
        self._anim_phase = (self._anim_phase + dt) % 1000.0
        self.orb.step(dt)
        if self._current_state in ("Thinking", "Working") and not self.input_edit.text():
            dots = "." * (int(self._anim_phase * 2.4) % 4)
            base = "Thinking" if self._current_state == "Thinking" else "Working"
            self.input_edit.setPlaceholderText(f"{base}{dots}")
        if self._current_state in ("Listening", "Thinking", "Working"):
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        px = float(self._PILL_X)
        py = float(self._PILL_Y)
        pw = float(self._PILL_W)
        ph = float(self._PILL_H)
        radius = ph / 2.0
        rect = QRectF(px, py, pw, ph)

        # 1. Soft multi-layered floating drop shadow under the compact pill
        p.setPen(Qt.PenStyle.NoPen)
        for spread, y_off, alpha in ((10.0, 5.0, 38), (6.0, 3.0, 62), (2.5, 1.5, 88)):
            p.setBrush(QColor(2, 6, 16, alpha))
            s_rect = QRectF(px - spread * 0.5, py + y_off - spread * 0.25, pw + spread, ph + spread * 0.65)
            p.drawRoundedRect(s_rect, radius + spread * 0.3, radius + spread * 0.3)

        clip = QPainterPath()
        clip.addRoundedRect(rect, radius, radius)

        # 2. Translucent obsidian liquid-glass capsule fill
        bg_grad = QLinearGradient(px, py, px, py + ph)
        bg_grad.setColorAt(0.0, QColor(32, 42, 60, 232))
        bg_grad.setColorAt(0.48, QColor(15, 22, 35, 240))
        bg_grad.setColorAt(1.0, QColor(9, 13, 24, 246))
        p.fillPath(clip, bg_grad)

        # 3. Specular top sheen + soft emerald/state glow reflecting down from the floating orb
        p.save()
        p.setClipPath(clip)
        sheen = QLinearGradient(px, py, px, py + ph * 0.52)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 34))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(QRectF(px, py, pw, ph * 0.52), sheen)

        orb_tint = QColor(STATE_COLORS.get(self._current_state, "#22c55e"))
        if self._current_state == "Idle":
            orb_tint = QColor("#22c55e")
        top_reflect = QRadialGradient(px + pw / 2.0, py - 2.0, pw * 0.42)
        top_reflect.setColorAt(0.0, QColor(orb_tint.red(), orb_tint.green(), orb_tint.blue(), 82 if self._current_state != "Idle" else 34))
        top_reflect.setColorAt(0.55, QColor(orb_tint.red(), orb_tint.green(), orb_tint.blue(), 28 if self._current_state != "Idle" else 10))
        top_reflect.setColorAt(1.0, QColor(orb_tint.red(), orb_tint.green(), orb_tint.blue(), 0))
        p.fillRect(rect, top_reflect)
        p.restore()

        # 4. Crisp animated glass border around the compact capsule
        if self._current_state == "Thinking":
            conic = QConicalGradient(px + pw / 2.0, py + ph / 2.0, (-self._anim_phase * 150.0) % 360.0)
            conic.setColorAt(0.0, QColor(192, 132, 252, 235))
            conic.setColorAt(0.28, QColor(56, 189, 248, 225))
            conic.setColorAt(0.58, QColor(255, 255, 255, 48))
            conic.setColorAt(1.0, QColor(192, 132, 252, 235))
            p.setPen(QPen(conic, 1.7))
        elif self._current_state == "Working":
            conic = QConicalGradient(px + pw / 2.0, py + ph / 2.0, (-self._anim_phase * 190.0) % 360.0)
            conic.setColorAt(0.0, QColor(74, 222, 128, 235))
            conic.setColorAt(0.32, QColor(56, 189, 248, 225))
            conic.setColorAt(0.66, QColor(255, 255, 255, 44))
            conic.setColorAt(1.0, QColor(74, 222, 128, 235))
            p.setPen(QPen(conic, 1.7))
        elif self._current_state == "Listening":
            pulse = 0.68 + 0.32 * math.sin(self._anim_phase * 4.0)
            rim = QLinearGradient(px, py, px + pw, py)
            rim.setColorAt(0.0, QColor(52, 211, 153, int(205 * pulse)))
            rim.setColorAt(0.5, QColor(56, 189, 248, int(215 * pulse)))
            rim.setColorAt(1.0, QColor(52, 211, 153, int(205 * pulse)))
            p.setPen(QPen(rim, 1.6))
        elif self._current_state == "Error":
            p.setPen(QPen(QColor(248, 113, 113, 200), 1.5))
        else:
            rim = QLinearGradient(px, py, px, py + ph)
            rim.setColorAt(0.0, QColor(255, 255, 255, 92))
            rim.setColorAt(0.5, QColor(148, 163, 184, 42))
            rim.setColorAt(1.0, QColor(255, 255, 255, 24))
            p.setPen(QPen(rim, 1.2))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, radius, radius)

        # 5. Subtle bottom voice/activity light ribbon inside capsule
        if self._current_state == "Listening" and self._mic_level > 0.01:
            bar_w = max(24.0, min(pw - 86.0, (pw - 86.0) * min(1.0, self._mic_level * 3.0)))
            bar_x = px + (pw - bar_w) / 2.0
            rib = QLinearGradient(bar_x, 0, bar_x + bar_w, 0)
            rib.setColorAt(0.0, QColor(52, 211, 153, 0))
            rib.setColorAt(0.5, QColor(103, 232, 249, 225))
            rib.setColorAt(1.0, QColor(52, 211, 153, 0))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(rib)
            p.drawRoundedRect(QRectF(bar_x, py + ph - 3.6, bar_w, 2.2), 1.1, 1.1)

        p.end()

    def _fitted_height(self, widget: QWidget, width: int, minimum: int, maximum: int | None = None) -> int:
        h = widget.heightForWidth(width)
        if h is None or h <= 0:
            h = widget.sizeHint().height()
        h = max(minimum, h)
        if maximum is not None:
            h = min(maximum, h)
        return h

    def _update_pill_size(self) -> None:
        y = self._PILL_Y + self._PILL_H + 6
        if self.sub_lbl.isVisible():
            line = self.sub_lbl.fontMetrics().lineSpacing()
            w = self._PILL_W - 20
            h = self._fitted_height(self.sub_lbl, w, line + 14, line * 3 + 14)
            self.sub_lbl.setGeometry(self._PILL_X + 10, y, w, h)
            y += h + 4
        if self.confirm_frame.isVisible():
            h = self._fitted_height(self.confirm_frame, self._PILL_W, max(44, round(44 * self._ui_scale)) + 12)
            self.confirm_frame.setGeometry(self._PILL_X, y, self._PILL_W, h)
            y += h + 4
        if self.help_frame.isVisible():
            h = self._fitted_height(self.help_frame, self._PILL_W, 60)
            self.help_frame.setGeometry(self._PILL_X, y, self._PILL_W, h)
            y += h + 4
        self.setFixedSize(self._WIN_W, max(self._PILL_Y + self._PILL_H + 12, y + 6))
        self.orb.raise_()
        self.update()

    def _connect_signals(self) -> None:
        self.engine.state_changed.connect(self._on_state)
        self.engine.log_line.connect(self._on_log)
        self.engine.transcript_updated.connect(self._on_transcript)
        self.engine.partial_transcript.connect(self._on_partial_transcript)
        self.engine.mic_level.connect(self._on_mic_level)
        self.engine.speech_started.connect(self._on_speech_started)
        self.engine.overlay_target.connect(lambda gx, gy, lbl, col: self.overlay.show_target(gx, gy, lbl, color=col))
        self.engine.confirm_needed.connect(self._show_confirm)
        self.engine.confirm_cleared.connect(self._hide_confirm)
        self.engine.voice_toggled.connect(self._on_voice_toggled)
        self.engine.live_toggled.connect(self._on_live_toggled)
        self.engine.models_discovered.connect(self._on_models_discovered)
        self.engine.help_requested.connect(self._show_help)
        self.engine.say_received.connect(self._on_say)
        self.engine.error_occurred.connect(self._on_error_text)

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(_make_tray_icon(None), self)
        self._tray_menu = QMenu()
        self._rebuild_tray_menu()
        self.tray.setContextMenu(self._tray_menu)
        self.tray.setToolTip("Tandem — Alt+Space to talk")
        self.tray.activated.connect(lambda reason: self._toggle_visible() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.show()

    def _rebuild_tray_menu(self) -> None:
        menu = self._tray_menu
        menu.clear()

        a_talk = QAction("Talk (Alt + Space)", self)
        a_talk.triggered.connect(lambda: self._summon_and_talk("voice"))
        menu.addAction(a_talk)

        a_show = QAction("Show / Hide Tandem", self)
        a_show.triggered.connect(self._toggle_visible)
        menu.addAction(a_show)

        a_live = QAction("Live Realtime Mode" + (" ✓" if self.engine._live_on else ""), self)
        a_live.triggered.connect(lambda: self._summon_and_talk("live"))
        menu.addAction(a_live)

        anchored = bool(self.prefs.get("anchor_enabled", False))
        a_anchor = QAction("Anchored Position ✓ (click to unanchor)" if anchored else "Anchor Current Spot", self)
        a_anchor.triggered.connect(self._toggle_anchor)
        menu.addAction(a_anchor)

        menu.addSeparator()

        mode = self.prefs.get("mode", "drive")
        mode_labels = {"drive": "Drive", "background": "Background", "dry-run": "Dry-run"}
        mode_sub = menu.addMenu(f"Mode: {mode_labels.get(mode, mode)}")
        for key, label in (
            ("drive", "Drive (mouse & keyboard)"),
            ("background", "Background (pointer stays yours)"),
            ("dry-run", "Dry-run (safe preview)"),
        ):
            act = QAction(("✓ " if key == mode else "   ") + label, self)
            act.triggered.connect(lambda _c=False, m=key: self._set_mode(m))
            mode_sub.addAction(act)

        m_sub = menu.addMenu(f"Model: {self.prefs.get('provider', '')}")
        for spec in self._planner_models[:16]:
            act = QAction(("✓ " if spec == self.prefs.get("provider") else "   ") + spec, self)
            act.triggered.connect(lambda checked=False, s=spec: self._pick_model(s))
            m_sub.addAction(act)

        menu.addSeparator()

        a_stop = QAction("Stop", self)
        a_stop.triggered.connect(self._on_stop_clicked)
        menu.addAction(a_stop)

        a_settings = QAction("Settings & API Keys...", self)
        a_settings.triggered.connect(self._open_settings)
        menu.addAction(a_settings)

        a_quit = QAction("Quit Tandem", self)
        a_quit.triggered.connect(self._quit_app)
        menu.addAction(a_quit)

    def _show_more_menu(self, global_pos=None) -> None:
        self._idle_timer.stop()
        self._rebuild_tray_menu()
        target_pos = global_pos if global_pos is not None else self.mapToGlobal(self._pill_bar.geometry().bottomRight())
        self._tray_menu.exec(target_pos)
        self._bump_idle_timer()

    def _pick_model(self, spec: str) -> None:
        self.prefs["provider"] = spec
        save_ui_prefs(self.prefs)
        self.engine.update_prefs(self.prefs)
        self._rebuild_tray_menu()
        self._set_substatus(f"Model: {spec}")

    def _set_mode(self, mode: str) -> None:
        self.prefs["mode"] = mode
        save_ui_prefs(self.prefs)
        self.engine.update_prefs(self.prefs)
        self._rebuild_tray_menu()
        labels = {
            "drive": "Mode: Drive",
            "background": "Mode: Background (pointer stays yours)",
            "dry-run": "Mode: Dry-run (preview)",
        }
        self._set_substatus(labels.get(mode, f"Mode: {mode}"))

    def _refresh_anchor_tooltip(self) -> None:
        if self.prefs.get("anchor_enabled"):
            ax, ay = self.prefs.get("anchor_x"), self.prefs.get("anchor_y")
            tip = f"Anchored at ({ax}, {ay}) — click to unanchor"
        else:
            tip = "Anchor Tandem here (always open in this spot)"
        self.anchor_btn.setToolTip(tip)
        self.anchor_btn.setAccessibleDescription(tip)

    def _toggle_anchor(self) -> None:
        if self.prefs.get("anchor_enabled"):
            self.prefs["anchor_enabled"] = False
            self.anchor_btn.set_active(False)
            save_ui_prefs(self.prefs)
            self._refresh_anchor_tooltip()
            self._rebuild_tray_menu()
            self._set_substatus("Unanchored (opens top-center)")
            return
        pos = get_tandem_window_pos()
        if pos is not None:
            ax, ay = pos
        else:
            p = self.pos()
            ax, ay = p.x(), p.y()
        self.prefs["anchor_enabled"] = True
        self.prefs["anchor_x"] = int(ax)
        self.prefs["anchor_y"] = int(ay)
        self.anchor_btn.set_active(True)
        save_ui_prefs(self.prefs)
        self._refresh_anchor_tooltip()
        self._rebuild_tray_menu()
        self._set_substatus(f"Anchored at ({ax}, {ay})")

    def _apply_saved_or_default_position(self) -> None:
        if self.prefs.get("anchor_enabled") and self.prefs.get("anchor_x") is not None and self.prefs.get("anchor_y") is not None:
            ax, ay = int(self.prefs["anchor_x"]), int(self.prefs["anchor_y"])
            if not move_tandem_window(ax, ay):
                self.move(ax, ay)
            return
        # Default: top-center of the active display
        try:
            d = pick_display(0)
            tx = int(round(d.x + (d.width_pt - self.width()) / 2.0))
            ty = int(round(d.y + 18))
            if not move_tandem_window(tx, ty):
                self.move(tx, ty)
            return
        except Exception:
            pass
        self._position_top_center()

    def _show_and_position(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()
        # Schedule right after Hyprland maps the floating window so exact move lands cleanly
        QTimer.singleShot(35, self._apply_saved_or_default_position)

    def _position_top_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 18)

    # ------------------------------------------------------------ UI handlers
    def _submit_text(self) -> None:
        text = self.input_edit.text().strip()
        if not text:
            return
        self.input_edit.clear()
        self._set_substatus(text, persist=True)
        self.engine.run_text(text)

    def _on_stop_clicked(self) -> None:
        self._paused_will_continue = False
        self.engine.stop_all()
        self.input_edit.clear()
        self._clear_substatus()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        exclude_from_capture(self)

    def _on_mic_level(self, lvl: float) -> None:
        self._mic_level = lvl
        self.orb.set_mic(lvl)

    def _on_speech_started(self) -> None:
        self.orb.set_mic(max(self._mic_level, 0.45))
        if self._current_state in ("Listening", "Dictating") and not self.input_edit.text():
            self.input_edit.setPlaceholderText("Hearing you…")
        self.update()

    def _on_transcript(self, text: str) -> None:
        self.input_edit.clear()
        self._set_substatus(f"Heard: {text}", persist=True)

    def _on_partial_transcript(self, text: str) -> None:
        clean_t = (text or "").strip()
        if clean_t:
            self._set_substatus(f"Hearing: {clean_t}…", persist=False)

    def _on_log(self, line: str) -> None:
        self._log_history.append(line)
        if len(self._log_history) > 200:
            del self._log_history[:-200]
        if line.startswith("Paused: you took over"):
            self._paused_will_continue = True
        elif line.startswith(("KILL SWITCH", "Stopped:", "Result (stopped", "Result (interrupted")):
            self._paused_will_continue = False
        if line.startswith(("Instant:", "Stopped:", "Result (", "Live act:", "Error:", "Live error:", "Local error:", "Tandem:", "cmd ")):
            clean = line.replace("Instant: ", "").replace("Live act: ", "")
            is_error = line.startswith(("Error:", "Live error:", "Local error:"))
            self._set_substatus(clean, persist=is_error)
            if is_error:
                self._announce_status(clean)

    def _on_say(self, text: str) -> None:
        if text in ("Stopped.", "Nothing is running."):
            self._paused_will_continue = False
        self._set_substatus(text, persist=False)

    def _on_error_text(self, text: str) -> None:
        self._paused_will_continue = False
        self._set_substatus(text, persist=True)
        self._announce_status(text)

    def _announce_status(self, text: str) -> None:
        _a11y_alert(self.sub_lbl)
        _a11y_announce(self.sub_lbl, text)

    def _set_substatus(self, text: str, *, persist: bool = False) -> None:
        clean = (text or "").strip()
        if not clean:
            self._clear_substatus()
            return
        self.sub_lbl.setText(clean)
        self.sub_lbl.setAccessibleDescription(clean)
        if not self.sub_lbl.isVisible():
            self.sub_lbl.show()
            self._update_pill_size()
        else:
            self._update_pill_size()
        if persist:
            self._sub_clear_timer.stop()
        else:
            self._sub_clear_timer.start()

    def _clear_substatus(self) -> None:
        if self.sub_lbl.isVisible():
            self.sub_lbl.hide()
            self.sub_lbl.setText("")
            self._update_pill_size()

    def _on_state(self, state: str) -> None:
        if self._current_state == "Asleep" and state == "Listening" and not self.isVisible():
            self.show()  # woken by voice after starting in the tray
            self.raise_()
            QTimer.singleShot(35, self._apply_saved_or_default_position)
        self._current_state = state
        self.orb.set_state(state)
        badge = STATE_COLORS.get(state) if state in ("Listening", "Thinking", "Working", "Error", "Done") else None
        self.tray.setIcon(_make_tray_icon(badge))
        active_job = state in ("Listening", "Thinking", "Working", "Waiting", "Waiting for you")
        self.stop_btn.set_active(active_job)
        text = self._state_text(state)
        self.input_edit.setPlaceholderText(text)
        self.input_edit.setAccessibleName(f"Command input — {text}")
        self.orb.setAccessibleDescription(f"Tandem is {text}. The state is also shown as text.")
        _a11y_name_changed(self.input_edit)
        _a11y_announce(self.input_edit, text)
        self.update()
        self._update_anim_timer()
        if state in ("Idle", "Done", "Paused", "Asleep"):
            self._bump_idle_timer()
        else:
            self._idle_timer.stop()

    def _on_voice_toggled(self, active: bool) -> None:
        self.mic_btn.set_active(active or self.engine._live_on)
        self.stop_btn.set_active(active or self.engine._live_on)
        if not active:
            self._mic_level = 0.0
            self.orb.set_mic(0.0)
            self.update()

    def _on_live_toggled(self, active: bool) -> None:
        self.mic_btn.set_active(active or self.engine._voice_on)
        self.stop_btn.set_active(active or self.engine._voice_on)
        self._rebuild_tray_menu()
        if active:
            self._set_substatus("Live realtime active", persist=True)
        else:
            self._mic_level = 0.0
            self.orb.set_mic(0.0)
            self.update()

    def _bump_idle_timer(self) -> None:
        if (
            self.prefs.get("auto_hide_tray", True)
            and self.isVisible()
            and not self.engine._voice_on
            and not self.engine._live_on
            and self._pending_confirm_id is None
            and self._active_settings_dlg is None
            and not self.help_frame.isVisible()
            and self._current_state in ("Idle", "Done", "Paused", "Asleep")
        ):
            self._idle_timer.start()
        else:
            self._idle_timer.stop()

    def _auto_hide_if_idle(self) -> None:
        if (
            self.prefs.get("auto_hide_tray", True)
            and self.isVisible()
            and not self.engine._voice_on
            and not self.engine._live_on
            and self._pending_confirm_id is None
            and self._active_settings_dlg is None
            and not self.help_frame.isVisible()
            and self._current_state in ("Idle", "Done", "Paused", "Asleep")
            and not self.input_edit.text().strip()
        ):
            self.hide()

    def _on_models_discovered(self, planner: list[str], live: list[str]) -> None:
        self._planner_models = list(planner)
        self._live_models = list(live)
        self._rebuild_tray_menu()
        if self._active_settings_dlg is not None:
            self._active_settings_dlg.update_discovered_models(self._planner_models, self._live_models)

    def _show_confirm(self, cid: str, summary: str, countdown: int) -> None:
        self._pending_confirm_id = cid
        self._confirm_remaining = max(1, int(countdown))
        self._confirm_summary = summary
        self.confirm_lbl.setText(self._confirm_text())
        if not self.confirm_frame.isVisible():
            self.confirm_frame.show()
        self._update_pill_size()
        self._confirm_timer.start()
        self.show()
        self.raise_()
        self.confirm_no_btn.setFocus()
        _a11y_alert(self.confirm_frame)
        _a11y_announce(self.confirm_frame, "Confirmation needed. " + " ".join(self._confirm_text().split()))

    def _tick_confirm(self) -> None:
        self._confirm_remaining -= 1
        if self._confirm_remaining <= 0:
            self._reply_confirm(False)
            return
        self.confirm_lbl.setText(self._confirm_text())

    def _hide_confirm(self) -> None:
        self._confirm_timer.stop()
        self._pending_confirm_id = None
        if self.confirm_frame.isVisible():
            self.confirm_frame.hide()
            self._update_pill_size()
            self.input_edit.setFocus()

    def _reply_confirm(self, approved: bool) -> None:
        cid = self._pending_confirm_id
        if cid is not None:
            self.engine.reply_confirm(cid, approved)

    def _fetch_models_from_settings(self, local_url: str = "") -> None:
        url = (local_url or "").strip().rstrip("/")
        if url != (self.prefs.get("openai_compatible_base_url") or ""):
            self.prefs["openai_compatible_base_url"] = url
            self.engine.update_prefs({"openai_compatible_base_url": url})
        self.engine.fetch_models()

    def _open_settings(self) -> None:
        self._idle_timer.stop()
        dlg = SettingsDialog(
            self.prefs,
            self,
            planner_models=self._planner_models,
            live_models=self._live_models,
            on_fetch=self._fetch_models_from_settings,
            log_history=self._log_history[-80:],
        )
        self._active_settings_dlg = dlg
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.prefs = dict(dlg.prefs)
                self.engine.update_prefs(self.prefs)
                self._rebuild_tray_menu()
                self._apply_ui_scale()
                self._apply_motion()
                self._set_substatus(f"Saved: {self.prefs['provider']}")
                self.engine.fetch_models()
        finally:
            self._active_settings_dlg = None
            self._bump_idle_timer()

    def _toggle_visible(self) -> None:
        if self.isVisible():
            self._idle_timer.stop()
            self.hide()
        else:
            self._show_and_position()
            self.input_edit.setFocus()
            self._bump_idle_timer()

    def _summon_and_talk(self, prefer: str = "voice") -> None:
        """Always bring Tandem up and start listening (never minimizes — use Esc / Alt+Esc to stop & hide)."""
        self._idle_timer.stop()
        self.input_edit.clear()
        self._show_and_position()
        if prefer == "live":
            if not self.engine._live_on:
                self.engine.toggle_live(True)
        else:
            if not self.engine._voice_on:
                self.engine.toggle_voice(True)

    # ------------------------------------------------------------- IPC bridge
    def _ipc_callback(self, req: dict) -> dict:
        action = str(req.get("action", ""))
        self._ipc_signal.emit(action, req)
        return {"ok": True, "action": action}

    def _handle_ipc_on_ui(self, action: str, req: dict) -> None:
        if action == "toggle":
            self._toggle_visible()
        elif action in {"summon", "summon_voice"}:
            on = self.engine._live_on if action == "summon" else self.engine._voice_on
            if on and self.isVisible() and not self.engine._handsfree.asleep:
                self.engine.stop_all()  # the same key again: stop and tuck away
                self._idle_timer.stop()
                self.hide()
            else:
                self.engine.wake()
                self._summon_and_talk("live" if action == "summon" else "voice")
        elif action == "show":
            self._show_and_position()
            self.input_edit.setFocus()
            self._bump_idle_timer()
        elif action == "hide":
            self._idle_timer.stop()
            self.hide()
        elif action == "voice":
            self._show_and_position()
            self.engine.toggle_voice()
        elif action == "live":
            self._show_and_position()
            self.engine.toggle_live()
        elif action == "stop":
            self.engine.stop_all()
            self._idle_timer.stop()
            self.hide()
        elif action == "run" and req.get("text"):
            self.engine.run_text(str(req["text"]))
        elif action == "quit":
            self._quit_app()

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        # A plain QWidget is not a dialog, so Enter would do nothing on a
        # focused button; make Enter activate exactly like Space does.
        if (
            watched in (self.confirm_no_btn, self.confirm_yes_btn, self.help_hide_btn)
            and event.type() == QtCore.QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
        ):
            watched.click()
            return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            if self.help_frame.isVisible():
                self._hide_help()
                event.accept()
                return
            if self.engine._live_on or self.engine._voice_on:
                self.engine.stop_all()
            self._idle_timer.stop()
            self.hide()
            event.accept()
            return
        self._bump_idle_timer()
        super().keyPressEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            self._drag_press_pos = event.globalPosition().toPoint()
            self._drag_moved = False
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_more_menu(event.globalPosition().toPoint())
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            if not self._drag_moved and self._drag_press_pos is not None:
                dist = (event.globalPosition().toPoint() - self._drag_press_pos).manhattanLength()
                if dist >= QApplication.startDragDistance() * 3:
                    self._drag_moved = True
            if self._drag_moved:
                self.move(event.globalPosition().toPoint() - self._drag_pos)
                event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        was_dragging = self._drag_moved
        self._drag_pos = None
        self._drag_press_pos = None
        self._drag_moved = False
        # If already anchored, a real drag to a new spot updates the anchor;
        # a tremor bump that never crossed the threshold leaves it alone.
        if was_dragging and self.prefs.get("anchor_enabled"):
            pos = get_tandem_window_pos()
            if pos is not None:
                self.prefs["anchor_x"], self.prefs["anchor_y"] = pos
            else:
                self.prefs["anchor_x"], self.prefs["anchor_y"] = self.pos().x(), self.pos().y()
            save_ui_prefs(self.prefs)
            self._refresh_anchor_tooltip()

    def _quit_app(self) -> None:
        self._anim_timer.stop()
        self.ipc.stop()
        self.overlay.close()
        self.engine.shutdown()
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._quit_app()
        event.accept()


def main(argv: list[str] | None = None) -> int:
    app = QApplication(argv or sys.argv)
    app.setApplicationName("tandem")
    app.setDesktopFileName("tandem")
    app.setWindowIcon(_make_tray_icon(None))
    app.setQuitOnLastWindowClosed(False)

    signal.signal(signal.SIGINT, lambda *_: app.quit())
    tick = QTimer()
    tick.start(250)
    tick.timeout.connect(lambda: None)

    win = TandemWindow()
    start_tray = os.environ.get("TANDEM_START_TRAY") == "1"
    start_live = os.environ.get("TANDEM_START_LIVE") == "1"
    start_voice = os.environ.get("TANDEM_START_VOICE") == "1"
    if not start_tray:
        win.show()
        win._bump_idle_timer()
    if start_live:
        win._summon_and_talk("live")
    elif start_voice:
        win._summon_and_talk("voice")
    elif os.environ.get("TANDEM_START_ASLEEP") == "1":
        win.engine.toggle_voice(True)  # no window: it opens on "wake up"
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
