"""Freefall Linux Desktop App (PyQt6).

A sleek, hands-free floating command & voice bar for Linux (Wayland/Hyprland &
X11) with a transparent visual companion overlay, confirmation pill, system
tray, settings dialog, and instant IPC control for global Hyprland keybindings.
"""
from __future__ import annotations

import os
import signal
import sys
from typing import Any

from .qt import (
    QAction,
    QApplication,
    QCheckBox,
    QColor,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLineEdit,
    QMenu,
    QPainter,
    QPixmap,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSystemTrayIcon,
    Qt,
    QTabWidget,
    QTimer,
    QVBoxLayout,
    QWidget,
    Signal,
)

from ..capture.displays import list_displays
from ..config import load_config
from ..providers.discovery import CURATED_LIVE_MODELS, CURATED_PLANNER_MODELS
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

DARK_QSS = """
QWidget#FreefallRoot {
    background-color: rgba(15, 20, 32, 242);
    border: 1px solid rgba(148, 163, 184, 55);
    border-radius: 16px;
    color: #f1f5f9;
    font-family: Inter, "Noto Sans", sans-serif;
    font-size: 13px;
}
QLineEdit {
    background-color: rgba(30, 41, 59, 220);
    border: 1px solid rgba(148, 163, 184, 70);
    border-radius: 10px;
    padding: 8px 12px;
    color: #f8fafc;
    font-size: 14px;
}
QLineEdit:focus {
    border: 1px solid #38bdf8;
}
QPushButton {
    background-color: rgba(51, 65, 85, 210);
    border: 1px solid rgba(148, 163, 184, 55);
    border-radius: 10px;
    padding: 7px 12px;
    color: #f1f5f9;
    font-weight: 600;
}
QPushButton:hover {
    background-color: rgba(71, 85, 105, 230);
}
QPushButton#VoiceBtn[active="true"] {
    background-color: #16a34a;
    border-color: #4ade80;
    color: #ffffff;
}
QPushButton#LiveBtn[active="true"] {
    background-color: #7c3aed;
    border-color: #c084fc;
    color: #ffffff;
}
QPushButton#StopBtn {
    background-color: rgba(220, 38, 38, 210);
    border-color: rgba(248, 113, 113, 140);
    color: #ffffff;
}
QPushButton#StopBtn:hover {
    background-color: #dc2626;
}
QPushButton#ModeBtn[active="true"] {
    background-color: #0284c7;
    border-color: #38bdf8;
    color: #ffffff;
}
QPushButton#DriveBtn[active="true"] {
    background-color: #15803d;
    border-color: #4ade80;
    color: #ffffff;
}
QComboBox {
    background-color: rgba(30, 41, 59, 220);
    border: 1px solid rgba(148, 163, 184, 60);
    border-radius: 8px;
    padding: 4px 8px;
    color: #e2e8f0;
}
QPlainTextEdit {
    background-color: rgba(10, 14, 24, 210);
    border: 1px solid rgba(148, 163, 184, 40);
    border-radius: 10px;
    padding: 6px;
    color: #cbd5e1;
    font-family: "JetBrains Mono", monospace;
    font-size: 11px;
}
QProgressBar {
    background-color: rgba(30, 41, 59, 180);
    border: none;
    border-radius: 3px;
    max-height: 5px;
}
QProgressBar::chunk {
    background-color: #22c55e;
    border-radius: 3px;
}
QFrame#ConfirmBanner {
    background-color: rgba(120, 53, 15, 235);
    border: 1px solid #f59e0b;
    border-radius: 10px;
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


class SettingsDialog(QDialog):
    def __init__(
        self,
        prefs: dict[str, Any],
        parent: QWidget | None = None,
        *,
        planner_models: list[str] | None = None,
        live_models: list[str] | None = None,
        on_fetch=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Freefall Settings")
        self.resize(580, 480)
        self.prefs = dict(prefs)

        layout = QVBoxLayout(self)
        tabs = QTabWidget()
        layout.addWidget(tabs)

        # ---- Tab 1: Models & Voice ----
        t_models = QWidget()
        form = QFormLayout(t_models)

        p_row = QHBoxLayout()
        self.provider_cb = QComboBox()
        self.provider_cb.setEditable(True)
        self.provider_cb.addItems(planner_models or PROVIDER_PRESETS)
        self.provider_cb.setCurrentText(self.prefs.get("provider", "fake:demo"))
        p_row.addWidget(self.provider_cb, stretch=1)
        if on_fetch is not None:
            fetch_btn = QPushButton("↻ Fetch API Models")
            fetch_btn.setToolTip("Query your configured OpenAI / Gemini / OpenRouter / Anthropic / Ollama accounts")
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

        self.hide_drive_chk = QCheckBox("Hide bar while acting in Drive mode (only when floating)")
        self.hide_drive_chk.setChecked(bool(self.prefs.get("hide_while_driving", True)))
        form.addRow(self.hide_drive_chk)

        self.overlay_chk = QCheckBox("Show visual target overlay in Dry-run (needs float window rule on Hyprland)")
        self.overlay_chk.setChecked(bool(self.prefs.get("show_overlay", False)))
        form.addRow(self.overlay_chk)

        self.auto_tray_chk = QCheckBox("Auto-hide bar to system tray when idle (12s)")
        self.auto_tray_chk.setChecked(bool(self.prefs.get("auto_hide_tray", True)))
        form.addRow(self.auto_tray_chk)

        self.continuous_chk = QCheckBox("Hands-free continuous listening (keep mic on between commands)")
        self.continuous_chk.setChecked(bool(self.prefs.get("continuous_voice", True)))
        form.addRow(self.continuous_chk)

        self.local_chk = QCheckBox("Instant offline local commands (scroll, click, copy, paste, open apps)")
        self.local_chk.setChecked(bool(self.prefs.get("local_commands", True)))
        form.addRow(self.local_chk)

        self.speak_chk = QCheckBox("Speak short agent replies aloud (via local TTS)")
        self.speak_chk.setChecked(bool(self.prefs.get("speak_replies", False)))
        form.addRow(self.speak_chk)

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

        # ---- Tab 3: System Doctor ----
        t_doc = QWidget()
        dlay = QVBoxLayout(t_doc)
        doc_text = QPlainTextEdit()
        doc_text.setReadOnly(True)
        doc_text.setPlainText(self._build_doctor_summary())
        dlay.addWidget(doc_text)
        tabs.addTab(t_doc, "System Check")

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

        lines = ["Linux Permissions & Tools:"]
        for name, status, why in _perm_checks():
            lines.append(f"  {name:<18} {status:<14} {why}")
        lines.append("\nDisplays:")
        for d in list_displays():
            main = " [main]" if d.is_main else ""
            lines.append(f"  {d.name or d.display_id}{main}: {d.width_pt:.0f}x{d.height_pt:.0f} at ({d.x:.0f},{d.y:.0f})")
        lines.append("\nAPI Keys detected:")
        cfg = load_config()
        for v in ("gemini", "openai", "openrouter", "anthropic", "mistral", "groq"):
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
    """Floating command & hands-free voice bar."""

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
        self.setStyleSheet(DARK_QSS)
        self.resize(840, 220)
        self._drag_pos = None
        self._pending_confirm_id: str | None = None
        self._confirm_remaining = 0
        self._planner_models = list(PROVIDER_PRESETS)
        self._live_models = list(LIVE_PRESETS)
        self._active_settings_dlg: SettingsDialog | None = None
        self._was_visible_before_drive = True

        self.overlay = CompanionOverlay()
        self.engine = FreefallEngine(self.prefs)

        self._build_ui()
        self._connect_signals()
        self._setup_tray()
        self._position_top_center()

        # Fetch real available models from user's configured APIs in background
        QTimer.singleShot(300, self.engine.fetch_models)

        # IPC server for Hyprland bindings (`freefall ctl voice|toggle|live|stop`)
        self._ipc_signal.connect(self._handle_ipc_on_ui)
        self.ipc = IPCServer(self._ipc_callback)
        self.ipc.start()

        self._confirm_timer = QTimer(self)
        self._confirm_timer.setInterval(1000)
        self._confirm_timer.timeout.connect(self._tick_confirm)

        # Auto-hide to system tray when idle so the floating bar stays out of your way
        self._current_state = "Idle"
        self._idle_timer = QTimer(self)
        self._idle_timer.setSingleShot(True)
        self._idle_timer.setInterval(12_000)
        self._idle_timer.timeout.connect(self._auto_hide_if_idle)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        root = QWidget()
        root.setObjectName("FreefallRoot")
        outer.addWidget(root)
        lay = QVBoxLayout(root)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        # ---- Top header row ----
        hdr = QHBoxLayout()
        hdr.setSpacing(8)

        self.orb = QLabel("●")
        self.orb.setStyleSheet("color: #64748b; font-size: 15px;")
        hdr.addWidget(self.orb)

        self.status_lbl = QLabel("Idle")
        self.status_lbl.setStyleSheet("font-weight: 700; color: #f8fafc;")
        hdr.addWidget(self.status_lbl)

        # Quick interactive model selector right in the bar
        self.model_cb = QComboBox()
        self.model_cb.setEditable(True)
        self.model_cb.setMinimumWidth(220)
        self.model_cb.setMaximumWidth(290)
        self.model_cb.addItems(self._planner_models)
        self.model_cb.setCurrentText(self.prefs.get("provider", ""))
        self.model_cb.currentTextChanged.connect(self._on_quick_model_changed)
        hdr.addWidget(self.model_cb)

        refresh_btn = QPushButton("↻")
        refresh_btn.setToolTip("Fetch available models from your configured API keys")
        refresh_btn.setFixedWidth(30)
        refresh_btn.clicked.connect(self.engine.fetch_models)
        hdr.addWidget(refresh_btn)

        hdr.addStretch()

        # Mode switch: Dry-run | Drive
        self.dry_btn = QPushButton("Dry-run")
        self.dry_btn.setObjectName("ModeBtn")
        self.dry_btn.clicked.connect(lambda: self._set_mode("dry-run"))
        self.drive_btn = QPushButton("Drive")
        self.drive_btn.setObjectName("DriveBtn")
        self.drive_btn.clicked.connect(lambda: self._set_mode("drive"))
        hdr.addWidget(self.dry_btn)
        hdr.addWidget(self.drive_btn)

        # Display selector
        self.display_cb = QComboBox()
        displays = list_displays()
        if len(displays) > 1:
            names = " + ".join(d.name or f"#{d.display_id}" for d in displays)
            self.display_cb.addItem(f"All Displays ({names})", -1)
        self.display_cb.addItem("Auto (active monitor)", 0)
        for i, d in enumerate(displays, 1):
            label = f"{d.name or f'Display {i}'} ({d.width_pt:.0f}x{d.height_pt:.0f})"
            self.display_cb.addItem(label, i)
        idx = self.display_cb.findData(int(self.prefs.get("display", -1 if len(displays) > 1 else 0)))
        if idx >= 0:
            self.display_cb.setCurrentIndex(idx)
        self.display_cb.currentIndexChanged.connect(self._on_display_changed)
        hdr.addWidget(self.display_cb)

        settings_btn = QPushButton("⚙")
        settings_btn.setToolTip("Settings & API Keys")
        settings_btn.setFixedWidth(34)
        settings_btn.clicked.connect(self._open_settings)
        hdr.addWidget(settings_btn)

        hide_btn = QPushButton("—")
        hide_btn.setToolTip("Hide to tray (keep running)")
        hide_btn.setFixedWidth(34)
        hide_btn.clicked.connect(self.hide)
        hdr.addWidget(hide_btn)

        lay.addLayout(hdr)

        # ---- Command + Voice row ----
        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(8)

        self.voice_btn = QPushButton("🎤 Voice")
        self.voice_btn.setObjectName("VoiceBtn")
        self.voice_btn.setToolTip("Toggle hands-free voice control (PipeWire mic + VAD)")
        self.voice_btn.setProperty("active", False)
        self.voice_btn.clicked.connect(lambda: self.engine.toggle_voice())
        cmd_row.addWidget(self.voice_btn)

        self.live_btn = QPushButton("⚡ Live")
        self.live_btn.setObjectName("LiveBtn")
        self.live_btn.setToolTip("Toggle always-on Gemini Live / OpenAI Realtime session")
        self.live_btn.setProperty("active", False)
        self.live_btn.clicked.connect(lambda: self.engine.toggle_live())
        cmd_row.addWidget(self.live_btn)

        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("Ask Freefall anything, or type 'scroll down', 'open X'...")
        self.input_edit.returnPressed.connect(self._submit_text)
        self.input_edit.textEdited.connect(lambda _: self._bump_idle_timer())
        cmd_row.addWidget(self.input_edit, stretch=1)

        run_btn = QPushButton("Run")
        run_btn.clicked.connect(self._submit_text)
        cmd_row.addWidget(run_btn)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setToolTip("Stop immediately (Esc twice anywhere also stops)")
        self.stop_btn.clicked.connect(self.engine.stop_all)
        cmd_row.addWidget(self.stop_btn)

        lay.addLayout(cmd_row)

        # ---- Mic level meter ----
        self.mic_bar = QProgressBar()
        self.mic_bar.setRange(0, 100)
        self.mic_bar.setTextVisible(False)
        self.mic_bar.setValue(0)
        lay.addWidget(self.mic_bar)

        # ---- Confirmation pill (shown only when SafetyGate asks) ----
        self.confirm_frame = QFrame()
        self.confirm_frame.setObjectName("ConfirmBanner")
        c_lay = QHBoxLayout(self.confirm_frame)
        c_lay.setContentsMargins(10, 6, 10, 6)
        self.confirm_lbl = QLabel("")
        self.confirm_lbl.setWordWrap(True)
        c_lay.addWidget(self.confirm_lbl, stretch=1)
        self.confirm_cancel_btn = QPushButton("Cancel")
        self.confirm_cancel_btn.clicked.connect(lambda: self._reply_confirm(False))
        self.confirm_ok_btn = QPushButton("Allow Now")
        self.confirm_ok_btn.clicked.connect(lambda: self._reply_confirm(True))
        c_lay.addWidget(self.confirm_cancel_btn)
        c_lay.addWidget(self.confirm_ok_btn)
        self.confirm_frame.hide()
        lay.addWidget(self.confirm_frame)

        # ---- Activity log ----
        self.log_box = QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumHeight(92)
        self.log_box.setPlaceholderText("Ready. Press Voice for hands-free control, or type a command. Esc twice anywhere stops everything.")
        lay.addWidget(self.log_box)

        self._refresh_mode_buttons()

    def _connect_signals(self) -> None:
        self.engine.state_changed.connect(self._on_state)
        self.engine.log_line.connect(self._append_log)
        self.engine.transcript_updated.connect(lambda t: self.input_edit.setText(t))
        self.engine.mic_level.connect(lambda lvl: self.mic_bar.setValue(int(min(100, lvl * 220))))
        self.engine.overlay_target.connect(lambda gx, gy, lbl, col: self.overlay.show_target(gx, gy, lbl, color=col))
        self.engine.confirm_needed.connect(self._show_confirm)
        self.engine.confirm_cleared.connect(self._hide_confirm)
        self.engine.voice_toggled.connect(self._on_voice_toggled)
        self.engine.live_toggled.connect(self._on_live_toggled)
        self.engine.task_driving.connect(self._on_task_driving)
        self.engine.models_discovered.connect(self._on_models_discovered)
        self.engine.say_received.connect(lambda s: self._append_log(f"💬 {s}"))

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(_make_tray_icon("#38bdf8"), self)
        menu = QMenu()
        a_show = QAction("Show / Hide Bar", self)
        a_show.triggered.connect(self._toggle_visible)
        a_voice = QAction("Toggle Hands-Free Voice", self)
        a_voice.triggered.connect(lambda: self.engine.toggle_voice())
        a_live = QAction("Toggle Live Mode", self)
        a_live.triggered.connect(lambda: self.engine.toggle_live())
        a_stop = QAction("Emergency Stop", self)
        a_stop.triggered.connect(self.engine.stop_all)
        a_settings = QAction("Settings...", self)
        a_settings.triggered.connect(self._open_settings)
        a_quit = QAction("Quit Freefall", self)
        a_quit.triggered.connect(self._quit_app)
        for act in (a_show, a_voice, a_live, a_stop, a_settings, a_quit):
            menu.addAction(act)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip("Freefall — Voice & Screen Agent")
        self.tray.activated.connect(lambda reason: self._toggle_visible() if reason == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.show()

    def _position_top_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.availableGeometry()
            self.move(geo.x() + (geo.width() - self.width()) // 2, geo.y() + 28)

    # ------------------------------------------------------------ UI handlers
    def _set_mode(self, mode: str) -> None:
        self.prefs["mode"] = mode
        save_ui_prefs(self.prefs)
        self.engine.update_prefs(self.prefs)
        self._refresh_mode_buttons()
        self._append_log(f"Mode switched to {'Drive (real mouse & keyboard)' if mode == 'drive' else 'Dry-run (preview only)'}")

    def _refresh_mode_buttons(self) -> None:
        is_drive = self.prefs.get("mode", "dry-run") == "drive"
        self.dry_btn.setProperty("active", not is_drive)
        self.drive_btn.setProperty("active", is_drive)
        for btn in (self.dry_btn, self.drive_btn):
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _on_display_changed(self) -> None:
        data = self.display_cb.currentData()
        val = int(data) if data is not None else 0
        self.prefs["display"] = val
        save_ui_prefs(self.prefs)
        self.engine.update_prefs(self.prefs)

    def _on_quick_model_changed(self, text: str) -> None:
        spec = text.strip()
        if not spec or ":" not in spec:
            return
        if spec != self.prefs.get("provider"):
            self.prefs["provider"] = spec
            save_ui_prefs(self.prefs)
            self.engine.update_prefs(self.prefs)

    def _on_models_discovered(self, planner: list[str], live: list[str]) -> None:
        self._planner_models = list(planner)
        self._live_models = list(live)
        cur = self.model_cb.currentText()
        self.model_cb.blockSignals(True)
        self.model_cb.clear()
        self.model_cb.addItems(self._planner_models)
        self.model_cb.setCurrentText(cur)
        self.model_cb.blockSignals(False)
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

    def _submit_text(self) -> None:
        text = self.input_edit.text().strip()
        if not text:
            return
        self.input_edit.clear()
        self.engine.run_text(text)

    def _on_state(self, state: str) -> None:
        self._current_state = state
        self.status_lbl.setText(state)
        color = STATE_COLORS.get(state, "#64748b")
        self.orb.setStyleSheet(f"color: {color}; font-size: 15px;")
        self.tray.setIcon(_make_tray_icon(color))
        if state in ("Idle", "Done", "Paused"):
            self._bump_idle_timer()
        else:
            self._idle_timer.stop()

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

    def _on_voice_toggled(self, active: bool) -> None:
        self.voice_btn.setProperty("active", active)
        self.voice_btn.setText("🎤 Listening..." if active else "🎤 Voice")
        self.voice_btn.style().unpolish(self.voice_btn)
        self.voice_btn.style().polish(self.voice_btn)

    def _on_live_toggled(self, active: bool) -> None:
        self.live_btn.setProperty("active", active)
        self.live_btn.setText("⚡ Live ON" if active else "⚡ Live")
        self.live_btn.style().unpolish(self.live_btn)
        self.live_btn.style().polish(self.live_btn)

    def _append_log(self, line: str) -> None:
        self.log_box.appendPlainText(line)
        sb = self.log_box.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _show_confirm(self, cid: str, summary: str, countdown: int) -> None:
        self._pending_confirm_id = cid
        self._confirm_remaining = countdown
        self._confirm_summary = summary
        self.confirm_lbl.setText(f"Confirm ({countdown}s): {summary}")
        self.confirm_frame.show()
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
        self.confirm_frame.hide()

    def _reply_confirm(self, approved: bool) -> None:
        cid = self._pending_confirm_id
        if cid is not None:
            self.engine.reply_confirm(cid, approved)

    def _open_settings(self) -> None:
        dlg = SettingsDialog(
            self.prefs,
            self,
            planner_models=self._planner_models,
            live_models=self._live_models,
            on_fetch=self.engine.fetch_models,
        )
        self._active_settings_dlg = dlg
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                self.prefs = dict(dlg.prefs)
                self.engine.update_prefs(self.prefs)
                self.model_cb.blockSignals(True)
                self.model_cb.setCurrentText(self.prefs.get("provider", ""))
                self.model_cb.blockSignals(False)
                self._append_log(f"Settings saved: provider={self.prefs['provider']} stt={self.prefs['stt']}")
                # Refresh models in case a new API key was just added
                self.engine.fetch_models()
        finally:
            self._active_settings_dlg = None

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

    def _summon_and_talk(self, prefer: str = "live") -> None:
        """One-shortcut toggle: bring bar up & start talking, or stop & tuck to tray."""
        if self.engine._live_on or self.engine._voice_on:
            self.engine.stop_all()
            self._idle_timer.stop()
            self.hide()
            return
        self._idle_timer.stop()
        self.show()
        self.raise_()
        self.activateWindow()
        if prefer == "voice":
            self.engine.toggle_voice(True)
            return
        # Prefer Live mode when its API key is present; otherwise use hands-free Voice
        cfg = self.engine._make_config()
        live_spec = cfg.live_provider or ""
        live_vendor = live_spec.partition(":")[0].strip().lower()
        has_live_key = (
            (live_vendor in {"openai-realtime", "realtime", "openai"} and bool(cfg.api_key("openai")))
            or (live_vendor in {"gemini-live", "gemini"} and bool(cfg.api_key("gemini")))
        )
        if has_live_key:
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

    # ------------------------------------------------------- drag frameless bar
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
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

    # Allow clean Ctrl+C shutdown from terminal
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
