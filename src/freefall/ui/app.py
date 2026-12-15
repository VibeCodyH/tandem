"""Freefall Linux Desktop App (Qt6).

An ultra-clean, compact hovering glass pill (text box + mic + stop + subtle menu)
that floats pinned over your windows when summoned via Alt+Space and parks
quietly in the system tray when idle.
"""
from __future__ import annotations

import os
import signal
import sys
from typing import Any

from ..capture.displays import list_displays
from ..config import load_config
from ..providers.discovery import CURATED_LIVE_MODELS, CURATED_PLANNER_MODELS
from .qt import (
    QAction,
    QApplication,
    QCheckBox,
    QColor,
    QComboBox,
    QDialog,
    QFont,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLineEdit,
    QMenu,
    QPainter,
    QPen,
    QPixmap,
    QPlainTextEdit,
    QPushButton,
    QRectF,
    QSystemTrayIcon,
    Qt,
    QTabWidget,
    QTimer,
    QVBoxLayout,
    QWidget,
    Signal,
)
from .engine import FreefallEngine
from .ipc import IPCServer
from .overlay import CompanionOverlay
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
    "openai:gpt-4o-mini-transcribe",
    "gemini:gemini-2.5-flash",
    "mistral:voxtral-mini-latest",
    "groq:whisper-large-v3-turbo",
]

DECIDER_PRESETS = [
    "local",
    "openai:gpt-6-luna",
    "structured:openai:gpt-6-luna",
    "structured:gemini:gemini-4-neon-fast",
]

STATE_COLORS = {
    "Idle": "#64748b",
    "Listening": "#22c55e",
    "Thinking": "#a855f7",
    "Working": "#38bdf8",
    "Waiting": "#f59e0b",
    "Waiting for you": "#f59e0b",
    "Paused": "#f59e0b",
    "Done": "#10b981",
    "Error": "#ef4444",
}

PILL_QSS = """
QLineEdit#PillInput {
    background: transparent;
    border: none;
    color: #f8fafc;
    font-family: Inter, "Noto Sans", sans-serif;
    font-size: 14px;
    selection-background-color: rgba(56, 189, 248, 120);
}
QLabel#SubStatus {
    color: #94a3b8;
    font-family: Inter, "Noto Sans", sans-serif;
    font-size: 11px;
    padding-left: 22px;
}
QFrame#ConfirmPill {
    background-color: rgba(120, 53, 15, 225);
    border: 1px solid rgba(245, 158, 11, 200);
    border-radius: 12px;
}
QFrame#ConfirmPill QLabel {
    color: #fef3c7;
    font-size: 12px;
}
QFrame#ConfirmPill QPushButton {
    background-color: rgba(255, 255, 255, 24);
    border: 1px solid rgba(255, 255, 255, 45);
    border-radius: 8px;
    padding: 4px 10px;
    color: #ffffff;
    font-size: 11px;
    font-weight: 600;
}
QFrame#ConfirmPill QPushButton:hover {
    background-color: rgba(255, 255, 255, 42);
}
"""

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


def _make_tray_icon(color_hex: str = "#38bdf8") -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color_hex))
    p.drawEllipse(8, 8, 48, 48)
    p.setBrush(QColor("#0f172a"))
    p.drawEllipse(22, 22, 20, 20)
    p.end()
    return QIcon(pm)


class CircleIconButton(QPushButton):
    """Crisp custom-painted circular vector icon button (mic | stop | more)."""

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

        # Circular pill background
        if self.kind == "mic":
            if self._active:
                bg = QColor("#16a34a" if not self._hovered else "#22c55e")
                fg = QColor("#ffffff")
            else:
                bg = QColor(255, 255, 255, 26 if self._hovered else 15)
                fg = QColor("#e2e8f0")
        elif self.kind == "stop":
            if self._active:
                bg = QColor("#dc2626" if not self._hovered else "#ef4444")
                fg = QColor("#ffffff")
            else:
                bg = QColor(239, 68, 68, 44 if self._hovered else 24)
                fg = QColor("#fca5a5" if self._hovered else "#f87171")
        else:  # "more"
            bg = QColor(255, 255, 255, 24 if self._hovered else 0)
            fg = QColor("#cbd5e1" if self._hovered else "#64748b")

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(bg)
        p.drawEllipse(QRectF(1.5, 1.5, w - 3.0, h - 3.0))

        # Vector glyph
        if self.kind == "mic":
            # Capsule
            p.setBrush(fg)
            p.drawRoundedRect(QRectF(cx - 3.2, cy - 8.2, 6.4, 10.6), 3.2, 3.2)
            # U-arc + stem
            pen = QPen(fg, 1.7, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawArc(QRectF(cx - 6.0, cy - 5.2, 12.0, 10.4), 180 * 16, 180 * 16)
            p.drawLine(int(cx), int(cy + 5.2), int(cx), int(cy + 8.4))
            p.drawLine(int(cx - 3.2), int(cy + 8.4), int(cx + 3.2), int(cy + 8.4))
        elif self.kind == "stop":
            p.setBrush(fg)
            p.drawRoundedRect(QRectF(cx - 5.2, cy - 5.2, 10.4, 10.4), 2.4, 2.4)
        else:
            p.setBrush(fg)
            for dx in (-4.5, 0.0, 4.5):
                p.drawEllipse(QRectF(cx + dx - 1.35, cy - 1.35, 2.7, 2.7))

        p.end()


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
        self.setWindowTitle("Freefall Settings")
        self.setStyleSheet(DIALOG_QSS)
        self.resize(580, 500)
        self.prefs = dict(prefs)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs)

        # ---- Tab 1: Models & Voice ----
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
            fetch_btn.clicked.connect(on_fetch)
            p_row.addWidget(fetch_btn)
        form.addRow("Planner model:", p_row)

        self.live_cb = QComboBox()
        self.live_cb.setEditable(True)
        self.live_cb.addItems(live_models or LIVE_PRESETS)
        self.live_cb.setCurrentText(self.prefs.get("live_provider", LIVE_PRESETS[0]))
        form.addRow("Live realtime model:", self.live_cb)

        self.stt_cb = QComboBox()
        self.stt_cb.setEditable(True)
        self.stt_cb.addItems(STT_PRESETS)
        self.stt_cb.setCurrentText(self.prefs.get("stt", "auto"))
        form.addRow("Speech-to-text:", self.stt_cb)

        self.decider_cb = QComboBox()
        self.decider_cb.setEditable(True)
        self.decider_cb.addItems(DECIDER_PRESETS)
        self.decider_cb.setCurrentText(self.prefs.get("decider", "local"))
        form.addRow("Safety decider:", self.decider_cb)

        self.mode_cb = QComboBox()
        self.mode_cb.addItem("Drive (real mouse & keyboard)", "drive")
        self.mode_cb.addItem("Dry-run (safe preview)", "dry-run")
        idx_m = self.mode_cb.findData(self.prefs.get("mode", "drive"))
        if idx_m >= 0:
            self.mode_cb.setCurrentIndex(idx_m)
        form.addRow("Input mode:", self.mode_cb)

        self.display_cb = QComboBox()
        displays = list_displays()
        if len(displays) > 1:
            names = " + ".join(d.name or f"#{d.display_id}" for d in displays)
            self.display_cb.addItem(f"All Displays ({names})", -1)
        self.display_cb.addItem("Auto (active monitor)", 0)
        for i, d in enumerate(displays, 1):
            self.display_cb.addItem(f"{d.name or f'Display {i}'} ({d.width_pt:.0f}x{d.height_pt:.0f})", i)
        idx_d = self.display_cb.findData(int(self.prefs.get("display", -1 if len(displays) > 1 else 0)))
        if idx_d >= 0:
            self.display_cb.setCurrentIndex(idx_d)
        form.addRow("Screen capture:", self.display_cb)

        self.continuous_chk = QCheckBox("Hands-free continuous listening (stay listening between commands)")
        self.continuous_chk.setChecked(bool(self.prefs.get("continuous_voice", True)))
        form.addRow(self.continuous_chk)

        self.local_chk = QCheckBox("Instant offline commands (open X/YouTube/apps, scroll, click, copy, paste)")
        self.local_chk.setChecked(bool(self.prefs.get("local_commands", True)))
        form.addRow(self.local_chk)

        self.hide_drive_chk = QCheckBox("Hide bar while clicking/typing in Drive mode")
        self.hide_drive_chk.setChecked(bool(self.prefs.get("hide_while_driving", True)))
        form.addRow(self.hide_drive_chk)

        self.auto_tray_chk = QCheckBox("Auto-hide bar to system tray when idle (12s)")
        self.auto_tray_chk.setChecked(bool(self.prefs.get("auto_hide_tray", True)))
        form.addRow(self.auto_tray_chk)

        self.speak_chk = QCheckBox("Speak short replies aloud (local TTS)")
        self.speak_chk.setChecked(bool(self.prefs.get("speak_replies", False)))
        form.addRow(self.speak_chk)

        self.overlay_chk = QCheckBox("Show visual target overlay in Dry-run")
        self.overlay_chk.setChecked(bool(self.prefs.get("show_overlay", False)))
        form.addRow(self.overlay_chk)

        tabs.addTab(t_models, "Models & Voice")

        # ---- Tab 2: API Keys ----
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
            kform.addRow(f"{env_name}:", edit)
            hint = QLabel(desc)
            hint.setStyleSheet("color: #94a3b8; font-size: 11px;")
            kform.addRow("", hint)
        tabs.addTab(t_keys, "API Keys")

        # ---- Tab 3: Activity Log & System Check ----
        t_log = QWidget()
        llay = QVBoxLayout(t_log)
        log_view = QPlainTextEdit()
        log_view.setReadOnly(True)
        log_view.setPlainText("\n".join(log_history or []) + "\n\n" + self._build_doctor_summary())
        llay.addWidget(log_view)
        tabs.addTab(t_log, "Log & Doctor")

        # ---- Buttons ----
        btns = QHBoxLayout()
        btns.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        save_btn = QPushButton("Save")
        save_btn.clicked.connect(self._save)
        btns.addWidget(cancel_btn)
        btns.addWidget(save_btn)
        layout.addLayout(btns)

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
        self.prefs["live_provider"] = self.live_cb.currentText().strip()
        self.prefs["stt"] = self.stt_cb.currentText().strip()
        self.prefs["decider"] = self.decider_cb.currentText().strip()
        self.prefs["mode"] = str(self.mode_cb.currentData() or "drive")
        d_val = self.display_cb.currentData()
        self.prefs["display"] = int(d_val) if d_val is not None else -1
        self.prefs["hide_while_driving"] = self.hide_drive_chk.isChecked()
        self.prefs["show_overlay"] = self.overlay_chk.isChecked()
        self.prefs["auto_hide_tray"] = self.auto_tray_chk.isChecked()
        self.prefs["continuous_voice"] = self.continuous_chk.isChecked()
        self.prefs["local_commands"] = self.local_chk.isChecked()
        self.prefs["speak_replies"] = self.speak_chk.isChecked()
        for env_name, edit in self._key_edits.items():
            val = edit.text().strip()
            if val:
                save_key(env_name, val)
        save_ui_prefs(self.prefs)
        self.accept()


class FreefallWindow(QWidget):
    """Sleek minimal hovering pill: status dot + text box + mic + stop + subtle menu."""

    _ipc_signal = Signal(str, dict)

    def __init__(self) -> None:
        super().__init__()
        load_saved_keys_into_env()
        self.prefs = load_ui_prefs()
        self.setWindowTitle("Freefall")
        self.setObjectName("FreefallRoot")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(PILL_QSS)

        self._drag_pos = None
        self._pending_confirm_id: str | None = None
        self._confirm_remaining = 0
        self._confirm_summary = ""
        self._planner_models = list(PROVIDER_PRESETS)
        self._live_models = list(LIVE_PRESETS)
        self._active_settings_dlg: SettingsDialog | None = None
        self._was_visible_before_drive = True
        self._current_state = "Idle"
        self._mic_level = 0.0
        self._log_history: list[str] = []

        self.overlay = CompanionOverlay()
        self.engine = FreefallEngine(self.prefs)

        self._build_ui()
        self._connect_signals()
        self._setup_tray()
        self._update_pill_size()
        self._position_top_center()

        # Fetch live models from configured APIs in background
        QTimer.singleShot(400, self.engine.fetch_models)

        # IPC server for Hyprland bindings (`Alt+Space` -> `freefall summon`)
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

        # Auto-hide to system tray after 12s idle
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(12_000)
        self._idle_timer.timeout.connect(self._auto_hide_if_idle)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 10, 12, 10)
        lay.setSpacing(6)

        # ---- Single sleek primary row: dot + input + mic + stop + menu ----
        row = QHBoxLayout()
        row.setSpacing(8)

        # Spacer for painted status dot + halo on left
        row.addSpacing(22)

        self.input_edit = QLineEdit()
        self.input_edit.setObjectName("PillInput")
        self.input_edit.setPlaceholderText("Ask Freefall anything...")
        self.input_edit.returnPressed.connect(self._submit_text)
        self.input_edit.textEdited.connect(lambda _: self._bump_idle_timer())
        row.addWidget(self.input_edit, stretch=1)

        self.mic_btn = CircleIconButton("mic", size=36)
        self.mic_btn.setToolTip("Talk (Alt + Space)")
        self.mic_btn.clicked.connect(lambda: self.engine.toggle_voice())
        row.addWidget(self.mic_btn)

        self.stop_btn = CircleIconButton("stop", size=36)
        self.stop_btn.setToolTip("Stop (Esc twice anywhere)")
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        row.addWidget(self.stop_btn)

        self.more_btn = CircleIconButton("more", size=28)
        self.more_btn.setToolTip("Model, Mode & Settings")
        self.more_btn.clicked.connect(self._show_more_menu)
        row.addWidget(self.more_btn)

        lay.addLayout(row)

        # ---- Subtle 1-line subtitle (hidden when idle so pill stays 58px!) ----
        self.sub_lbl = QLabel("")
        self.sub_lbl.setObjectName("SubStatus")
        self.sub_lbl.hide()
        lay.addWidget(self.sub_lbl)

        # ---- Confirmation pill (only appears for risky actions) ----
        self.confirm_frame = QFrame()
        self.confirm_frame.setObjectName("ConfirmPill")
        c_lay = QHBoxLayout(self.confirm_frame)
        c_lay.setContentsMargins(10, 6, 10, 6)
        c_lay.setSpacing(8)
        self.confirm_lbl = QLabel("")
        self.confirm_lbl.setWordWrap(True)
        c_lay.addWidget(self.confirm_lbl, stretch=1)
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(lambda: self._reply_confirm(False))
        ok_btn = QPushButton("Allow")
        ok_btn.clicked.connect(lambda: self._reply_confirm(True))
        c_lay.addWidget(cancel_btn)
        c_lay.addWidget(ok_btn)
        self.confirm_frame.hide()
        lay.addWidget(self.confirm_frame)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        radius = min(28.0, h / 2.0)
        rect = QRectF(1.0, 1.0, w - 2.0, h - 2.0)

        accent = QColor(STATE_COLORS.get(self._current_state, "#64748b"))

        # Frosted dark pill surface
        p.setBrush(QColor(15, 20, 30, 240))
        border = QColor(accent) if self._current_state in ("Listening", "Thinking", "Working", "Error") else QColor(255, 255, 255)
        border.setAlpha(140 if self._current_state in ("Listening", "Thinking", "Working", "Error") else 34)
        p.setPen(QPen(border, 1.2))
        p.drawRoundedRect(rect, radius, radius)

        # Subtle glowing status dot on the left (aligned to top row center y=29)
        dot_x, dot_y = 20.0, 29.0
        if self._current_state in ("Listening", "Thinking", "Working"):
            halo = QColor(accent)
            halo.setAlpha(75)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(halo)
            r_halo = 8.0 + min(4.0, self._mic_level * 12.0)
            p.drawEllipse(QRectF(dot_x - r_halo, dot_y - r_halo, r_halo * 2, r_halo * 2))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(accent)
        p.drawEllipse(QRectF(dot_x - 4.2, dot_y - 4.2, 8.4, 8.4))

        # Subtle live mic energy underline along bottom edge while listening
        if self._mic_level > 0.01 and (self.engine._voice_on or self.engine._live_on):
            bar_w = max(24.0, min(w - 60.0, (w - 60.0) * min(1.0, self._mic_level * 3.0)))
            bar_x = (w - bar_w) / 2.0
            glow_bar = QColor("#22c55e")
            glow_bar.setAlpha(200)
            p.setBrush(glow_bar)
            p.drawRoundedRect(QRectF(bar_x, h - 4.0, bar_w, 2.2), 1.1, 1.1)

        p.end()

    def _update_pill_size(self) -> None:
        h = 58
        if self.sub_lbl.isVisible():
            h += 22
        if self.confirm_frame.isVisible():
            h += 48
        self.setFixedSize(520, h)
        self.update()

    def _connect_signals(self) -> None:
        self.engine.state_changed.connect(self._on_state)
        self.engine.log_line.connect(self._on_log)
        self.engine.transcript_updated.connect(self._on_transcript)
        self.engine.mic_level.connect(self._on_mic_level)
        self.engine.overlay_target.connect(lambda gx, gy, lbl, col: self.overlay.show_target(gx, gy, lbl, color=col))
        self.engine.confirm_needed.connect(self._show_confirm)
        self.engine.confirm_cleared.connect(self._hide_confirm)
        self.engine.voice_toggled.connect(self._on_voice_toggled)
        self.engine.live_toggled.connect(self._on_live_toggled)
        self.engine.task_driving.connect(self._on_task_driving)
        self.engine.models_discovered.connect(self._on_models_discovered)
        self.engine.say_received.connect(lambda s: self._set_substatus(s, persist=False))
        self.engine.error_occurred.connect(lambda e: self._set_substatus(e[:90], persist=False))

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(_make_tray_icon("#38bdf8"), self)
        menu = QMenu()
        a_talk = QAction("Talk (Alt + Space)", self)
        a_talk.triggered.connect(lambda: self._summon_and_talk("voice"))
        a_show = QAction("Show / Hide Bar", self)
        a_show.triggered.connect(self._toggle_visible)
        a_live = QAction("Toggle Live Realtime Mode", self)
        a_live.triggered.connect(lambda: self._summon_and_talk("live"))
        a_stop = QAction("Stop", self)
        a_stop.triggered.connect(self._on_stop_clicked)
        a_settings = QAction("Settings...", self)
        a_settings.triggered.connect(self._open_settings)
        a_quit = QAction("Quit Freefall", self)
        a_quit.triggered.connect(self._quit_app)
        for act in (a_talk, a_show, a_live, a_stop, a_settings, a_quit):
            menu.addAction(act)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip("Freefall — Alt+Space to talk")
        self.tray.activated.connect(lambda reason: self._toggle_visible() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.show()

    def _show_more_menu(self) -> None:
        self._idle_timer.stop()
        menu = QMenu(self)
        mode = self.prefs.get("mode", "drive")
        a_mode = QAction(f"Mode: {'Drive ✓' if mode == 'drive' else 'Dry-run'} (click to switch)", self)
        a_mode.triggered.connect(lambda: self._set_mode("dry-run" if mode == "drive" else "drive"))
        menu.addAction(a_mode)

        a_live = QAction("Live Realtime Mode" + (" ✓" if self.engine._live_on else ""), self)
        a_live.triggered.connect(lambda: self.engine.toggle_live())
        menu.addAction(a_live)

        menu.addSeparator()
        m_sub = menu.addMenu(f"Model: {self.prefs.get('provider', '')}")
        for spec in self._planner_models[:12]:
            act = QAction(("✓ " if spec == self.prefs.get("provider") else "   ") + spec, self)
            act.triggered.connect(lambda checked=False, s=spec: self._pick_model(s))
            m_sub.addAction(act)

        menu.addSeparator()
        a_settings = QAction("Settings & API Keys...", self)
        a_settings.triggered.connect(self._open_settings)
        menu.addAction(a_settings)

        a_hide = QAction("Hide to Tray", self)
        a_hide.triggered.connect(self.hide)
        menu.addAction(a_hide)

        a_quit = QAction("Quit Freefall", self)
        a_quit.triggered.connect(self._quit_app)
        menu.addAction(a_quit)

        menu.exec(self.more_btn.mapToGlobal(self.more_btn.rect().bottomLeft()))
        self._bump_idle_timer()

    def _pick_model(self, spec: str) -> None:
        self.prefs["provider"] = spec
        save_ui_prefs(self.prefs)
        self.engine.update_prefs(self.prefs)
        self._set_substatus(f"Model: {spec}")

    def _set_mode(self, mode: str) -> None:
        self.prefs["mode"] = mode
        save_ui_prefs(self.prefs)
        self.engine.update_prefs(self.prefs)
        self._set_substatus("Mode: Drive" if mode == "drive" else "Mode: Dry-run (preview)")

    def _position_top_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 28)

    # ------------------------------------------------------------ UI handlers
    def _submit_text(self) -> None:
        text = self.input_edit.text().strip()
        if not text:
            return
        self.input_edit.clear()
        self._set_substatus(text, persist=True)
        self.engine.run_text(text)

    def _on_stop_clicked(self) -> None:
        self.engine.stop_all()
        self._clear_substatus()

    def _on_mic_level(self, lvl: float) -> None:
        self._mic_level = lvl
        if self.isVisible():
            self.update()

    def _on_transcript(self, text: str) -> None:
        self.input_edit.setText(text)
        self._set_substatus(f"Heard: {text}", persist=True)

    def _on_log(self, line: str) -> None:
        self._log_history.append(line)
        if len(self._log_history) > 200:
            del self._log_history[:-200]
        # Only show concise, user-relevant status lines in the minimal pill
        if line.startswith(("Instant:", "Result (", "Live act:", "Error:", "Live error:", "Freefall:")):
            clean = line.replace("Instant: ", "").replace("Live act: ", "")
            self._set_substatus(clean[:90], persist=False)

    def _set_substatus(self, text: str, *, persist: bool = False) -> None:
        clean = (text or "").strip()
        if not clean:
            self._clear_substatus()
            return
        self.sub_lbl.setText(clean)
        if not self.sub_lbl.isVisible():
            self.sub_lbl.show()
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
        self._current_state = state
        color = STATE_COLORS.get(state, "#64748b")
        self.tray.setIcon(_make_tray_icon(color))
        active_job = state in ("Listening", "Thinking", "Working", "Waiting", "Waiting for you")
        self.stop_btn.set_active(active_job)
        if state == "Listening":
            self.input_edit.setPlaceholderText("Listening... speak naturally")
        elif state == "Thinking":
            self.input_edit.setPlaceholderText("Thinking...")
        elif state == "Working":
            self.input_edit.setPlaceholderText("Acting...")
        else:
            self.input_edit.setPlaceholderText("Ask Freefall anything...")
        self.update()
        if state in ("Idle", "Done", "Paused"):
            self._bump_idle_timer()
        else:
            self._idle_timer.stop()

    def _on_voice_toggled(self, active: bool) -> None:
        self.mic_btn.set_active(active or self.engine._live_on)
        self.stop_btn.set_active(active or self.engine._live_on)
        if not active:
            self._mic_level = 0.0
            self.update()

    def _on_live_toggled(self, active: bool) -> None:
        self.mic_btn.set_active(active or self.engine._voice_on)
        self.stop_btn.set_active(active or self.engine._voice_on)
        if active:
            self._set_substatus("Live mode active", persist=True)
        else:
            self._mic_level = 0.0
            self.update()

    def _bump_idle_timer(self) -> None:
        if (
            self.prefs.get("auto_hide_tray", True)
            and self.isVisible()
            and not self.engine._voice_on
            and not self.engine._live_on
            and self._pending_confirm_id is None
            and self._active_settings_dlg is None
            and self._current_state in ("Idle", "Done", "Paused")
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
            and self._current_state in ("Idle", "Done", "Paused")
            and not self.input_edit.text().strip()
        ):
            self.hide()

    def _on_models_discovered(self, planner: list[str], live: list[str]) -> None:
        self._planner_models = list(planner)
        self._live_models = list(live)
        if self._active_settings_dlg is not None:
            self._active_settings_dlg.update_discovered_models(self._planner_models, self._live_models)

    def _on_task_driving(self, driving: bool) -> None:
        if driving:
            self._was_visible_before_drive = self.isVisible()
            if self._was_visible_before_drive:
                self.hide()
        else:
            if self._was_visible_before_drive:
                self.show()

    def _show_confirm(self, cid: str, summary: str, countdown: int) -> None:
        self._pending_confirm_id = cid
        self._confirm_remaining = countdown
        self._confirm_summary = summary
        self.confirm_lbl.setText(f"Confirm ({countdown}s): {summary}")
        self.confirm_frame.show()
        self._update_pill_size()
        self._confirm_timer.start()
        self.show()
        self.raise_()

    def _tick_confirm(self) -> None:
        self._confirm_remaining -= 1
        if self._confirm_remaining <= 0:
            self._reply_confirm(False)
            return
        self.confirm_lbl.setText(f"Confirm ({self._confirm_remaining}s): {self._confirm_summary}")

    def _hide_confirm(self) -> None:
        self._confirm_timer.stop()
        self._pending_confirm_id = None
        if self.confirm_frame.isVisible():
            self.confirm_frame.hide()
            self._update_pill_size()

    def _reply_confirm(self, approved: bool) -> None:
        cid = self._pending_confirm_id
        if cid is not None:
            self.engine.reply_confirm(cid, approved)

    def _open_settings(self) -> None:
        self._idle_timer.stop()
        dlg = SettingsDialog(
            self.prefs,
            self,
            planner_models=self._planner_models,
            live_models=self._live_models,
            on_fetch=self.engine.fetch_models,
            log_history=self._log_history[-80:],
        )
        self._active_settings_dlg = dlg
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.prefs = dict(dlg.prefs)
                self.engine.update_prefs(self.prefs)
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
            self.show()
            self.raise_()
            self.activateWindow()
            self.input_edit.setFocus()
            self._bump_idle_timer()

    def _summon_and_talk(self, prefer: str = "voice") -> None:
        """One-shortcut toggle: bring pill up & start listening, or stop & tuck to tray."""
        if self.engine._live_on or self.engine._voice_on:
            self.engine.stop_all()
            self._idle_timer.stop()
            self.hide()
            return
        self._idle_timer.stop()
        self.show()
        self.raise_()
        self.activateWindow()
        if prefer == "live":
            self.engine.toggle_live(True)
        else:
            self.engine.toggle_voice(True)

    # ------------------------------------------------------------- IPC bridge
    def _ipc_callback(self, req: dict) -> dict:
        action = str(req.get("action", ""))
        self._ipc_signal.emit(action, req)
        return {"ok": True, "action": action}

    def _handle_ipc_on_ui(self, action: str, req: dict) -> None:
        if action == "toggle":
            self._toggle_visible()
        elif action == "summon":
            self._summon_and_talk("live")
        elif action == "summon_voice":
            self._summon_and_talk("voice")
        elif action == "show":
            self.show()
            self.raise_()
            self.activateWindow()
            self.input_edit.setFocus()
            self._bump_idle_timer()
        elif action == "hide":
            self._idle_timer.stop()
            self.hide()
        elif action == "voice":
            self.show()
            self.engine.toggle_voice()
        elif action == "live":
            self.show()
            self.engine.toggle_live()
        elif action == "stop":
            self.engine.stop_all()
            self._idle_timer.stop()
            self.hide()
        elif action == "run" and req.get("text"):
            self.engine.run_text(str(req["text"]))
        elif action == "quit":
            self._quit_app()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.key() == Qt.Key.Key_Escape:
            if self.engine._live_on or self.engine._voice_on:
                self.engine.stop_all()
            self._idle_timer.stop()
            self.hide()
            event.accept()
            return
        self._bump_idle_timer()
        super().keyPressEvent(event)

    # ------------------------------------------------------- drag frameless pill
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self._show_more_menu()
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_pos = None

    def _quit_app(self) -> None:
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
    app.setApplicationName("freefall")
    app.setDesktopFileName("freefall")
    app.setQuitOnLastWindowClosed(False)

    signal.signal(signal.SIGINT, lambda *_: app.quit())
    tick = QTimer()
    tick.start(250)
    tick.timeout.connect(lambda: None)

    win = FreefallWindow()
    start_tray = os.environ.get("FREEFALL_START_TRAY") == "1"
    start_live = os.environ.get("FREEFALL_START_LIVE") == "1"
    start_voice = os.environ.get("FREEFALL_START_VOICE") == "1"
    if not start_tray:
        win.show()
        win._bump_idle_timer()
    if start_live:
        win._summon_and_talk("live")
    elif start_voice:
        win._summon_and_talk("voice")
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
