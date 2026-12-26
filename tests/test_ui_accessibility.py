"""Accessibility of Tandem's own window: names, roles, keyboard, motion, scale.

Runs headless (QT_QPA_PLATFORM=offscreen). Reads controls the way assistive
tech does, through QAccessible.queryAccessibleInterface, and drives the UI
with real QTest key/mouse events.
"""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest

pytest.importorskip("PySide6", reason="PyQt6 cannot read back what a screen reader is told")

from PySide6 import QtCore, QtWidgets
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QAccessible
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

import tandem.ui.app as appmod
from tandem.ui.app import SettingsDialog, TandemWindow
from tandem.ui.engine import TandemEngine

SHOTS = os.environ.get("TANDEM_SHOTS")


def _iface(widget):
    return QAccessible.queryAccessibleInterface(widget)


def _name(widget):
    return _iface(widget).text(QAccessible.Text.Name)


def _desc(widget):
    return _iface(widget).text(QAccessible.Text.Description)


def _font_px(widget):
    """Rendered font size in px; QFontInfo returns -1 under Windows offscreen Qt."""
    for px in (widget.fontInfo().pixelSize(), widget.font().pixelSize()):
        if px > 0:
            return px
    return widget.fontMetrics().height()


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app
    app.processEvents()


@pytest.fixture(autouse=True)
def _no_network_or_disk(monkeypatch):
    monkeypatch.setattr(TandemEngine, "fetch_models", lambda self: None)
    monkeypatch.setattr(appmod, "save_ui_prefs", lambda prefs: None)


@pytest.fixture()
def win(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    w = TandemWindow()
    w.show()
    qapp.processEvents()
    yield w
    w._anim_timer.stop()
    w._confirm_timer.stop()
    w._sub_clear_timer.stop()
    w._idle_timer.stop()
    w.ipc.stop()
    w.engine.shutdown()
    w.hide()
    w.deleteLater()
    qapp.processEvents()


class _A11yRecorder:
    """Stands in for QAccessible to capture the events the UI fires."""

    Event = QAccessible.Event

    def __init__(self):
        self.events = []

    def updateAccessibility(self, event):
        message = ""
        if hasattr(event, "message"):
            try:
                message = event.message()
            except Exception:
                message = ""
        self.events.append((event.type(), event.object(), message))


@pytest.fixture()
def a11y(monkeypatch):
    rec = _A11yRecorder()
    monkeypatch.setattr(appmod, "_QAccessible", rec)
    return rec


# ------------------------------------------------- 1. names, roles, events


def test_main_controls_have_names_descriptions_and_roles(win):
    roles = {
        "mic_btn": QAccessible.Role.Button,
        "input_edit": QAccessible.Role.EditableText,
        "stop_btn": QAccessible.Role.Button,
        "anchor_btn": QAccessible.Role.Button,
    }
    for attr, role in roles.items():
        widget = getattr(win, attr)
        assert _iface(widget).role() == role, attr
        assert _name(widget).strip(), attr
        assert _desc(widget).strip(), attr


def test_state_change_updates_state_text_and_fires_events(win, a11y):
    win._on_state("Listening")
    QApplication.processEvents()
    assert "Listening" in _name(win.input_edit)
    assert "Listening" in win.input_edit.placeholderText()
    kinds = [t for t, _o, _m in a11y.events]
    assert QAccessible.Event.NameChanged in kinds
    assert any("Listening" in m for _t, _o, m in a11y.events)


def test_confirm_buttons_have_names_and_roles(win):
    win._show_confirm("c1", "Delete 3 files", 60)
    QApplication.processEvents()
    for btn in (win.confirm_no_btn, win.confirm_yes_btn):
        assert _iface(btn).role() == QAccessible.Role.Button
        assert _name(btn).strip()
        assert _desc(btn).strip()
    assert win.confirm_lbl.wordWrap()


def test_state_is_text_not_colour_alone(win):
    seen = {}
    for state in ("Listening", "Asleep", "Thinking", "Working", "Waiting", "Paused", "Done", "Error"):
        win._on_state(state)
        seen[state] = win.input_edit.placeholderText()
    assert seen["Asleep"] != seen["Listening"]
    assert seen["Paused"] != seen["Waiting"]
    assert all(text.strip() for text in seen.values())


# ------------------------------------------------- 2. confirmation panel

def test_confirm_buttons_are_tall_and_focus_safe_choice(win):
    win._show_confirm("c1", "Delete 3 files", 60)
    QApplication.processEvents()
    for btn in (win.confirm_no_btn, win.confirm_yes_btn):
        assert _iface(btn).rect().height() >= 44
        assert btn.text().strip()
    assert QApplication.focusWidget() is win.confirm_no_btn
    assert win.confirm_no_btn.text() == "Don't do it"


def test_confirm_keyboard_enter_space_and_tab(win):
    replies = []
    win.engine.reply_confirm = lambda cid, ok: replies.append(ok) or win._hide_confirm()
    win._show_confirm("c1", "Delete 3 files", 60)
    QApplication.processEvents()
    QTest.keyClick(win.confirm_no_btn, Qt.Key.Key_Tab)
    assert QApplication.focusWidget() is win.confirm_yes_btn
    QTest.keyClick(win.confirm_yes_btn, Qt.Key.Key_Space)
    assert replies == [True]
    assert not win.confirm_frame.isVisible()

    win._show_confirm("c2", "Delete 3 files", 60)
    QApplication.processEvents()
    assert QApplication.focusWidget() is win.confirm_no_btn
    QTest.keyClick(win.confirm_no_btn, Qt.Key.Key_Return)
    assert replies == [True, False]
    assert not win.confirm_frame.isVisible()


def test_confirm_text_names_voice_reply_wraps_and_grows(win):
    short = "Delete 3 files"
    long = "Run the updater, which will close every open window and restart the computer right now"
    win._show_confirm("c1", short, 60)
    QApplication.processEvents()
    short_h = win.height()
    assert 'Say "confirm" or "no"' in win.confirm_lbl.text()
    win._show_confirm("c2", long, 60)
    QApplication.processEvents()
    assert 'Say "confirm" or "no"' in win.confirm_lbl.text()
    assert win.height() > short_h


def test_confirm_announces_to_screen_reader(win, a11y):
    win._show_confirm("c1", "Delete 3 files", 60)
    QApplication.processEvents()
    kinds = [t for t, _o, _m in a11y.events]
    assert QAccessible.Event.Alert in kinds
    assert any("confirm" in m.lower() for _t, _o, m in a11y.events)


# ------------------------------------------------- 3. reduced motion

def test_idle_and_asleep_stop_anim_timer_even_with_motion_on(win):
    assert not win.prefs.get("reduced_motion", False)
    assert not win._anim_timer.isActive()
    win._on_state("Listening")
    assert win._anim_timer.isActive()
    win._on_state("Asleep")
    assert not win._anim_timer.isActive()
    win._on_state("Working")
    assert win._anim_timer.isActive()
    win._on_state("Idle")
    assert not win._anim_timer.isActive()


def test_reduced_motion_freezes_orb_and_timer(win):
    win.prefs["reduced_motion"] = True
    win._apply_motion()
    win._on_state("Working")
    QApplication.processEvents()
    assert not win._anim_timer.isActive()
    before = win.orb._phase
    win.orb.step(0.016)
    assert win.orb._phase == before
    win._on_state("Done")
    QApplication.processEvents()
    assert not win._anim_timer.isActive()


def test_desktop_no_animations_setting_disables_motion(win):
    win._desktop_motion_signal.disconnect()
    win._on_desktop_motion(False)
    win._on_state("Working")
    assert win._reduced_motion
    assert not win._anim_timer.isActive()
    win._on_desktop_motion(True)
    win._on_state("Working")
    assert not win._reduced_motion
    assert win._anim_timer.isActive()


# ------------------------------------------------- 4. large UI

def test_large_ui_scales_pill_and_targets(win):
    win.prefs["large_ui"] = True
    win._apply_ui_scale()
    QApplication.processEvents()
    assert win._PILL_W == round(284 * 1.6)
    assert win._PILL_H == round(48 * 1.6)
    for widget in (win.mic_btn, win.stop_btn, win.anchor_btn):
        rect = _iface(widget).rect()
        assert rect.height() >= 44, widget
        assert rect.width() >= 44, widget
    win._show_confirm("c1", "Delete 3 files", 60)
    QApplication.processEvents()
    for btn in (win.confirm_no_btn, win.confirm_yes_btn):
        assert _iface(btn).rect().height() >= 44
    assert _font_px(win.input_edit) >= round(14 * 1.6) - 1


def test_normal_size_targets_meet_minimums(win):
    assert not win.prefs.get("large_ui", False)
    for widget in (win.mic_btn, win.stop_btn, win.anchor_btn):
        rect = _iface(widget).rect()
        assert rect.height() >= 24, widget
        assert rect.width() >= 24, widget
    assert _iface(win.anchor_btn).rect().width() >= 32


# ------------------------------------------------- 5. status text

def test_errors_stay_until_next_command(win):
    win._on_error_text("Microphone failed to start")
    QApplication.processEvents()
    assert win.sub_lbl.isVisible()
    assert not win._sub_clear_timer.isActive()
    win._set_substatus("Heard: scroll down", persist=True)
    assert win.sub_lbl.text() == "Heard: scroll down"


def test_transient_status_still_clears(win):
    win._on_say("Stopped.")
    assert win._sub_clear_timer.isActive()


def test_status_text_size_wrap_and_no_truncation(win):
    assert _font_px(win.sub_lbl) >= 13
    assert win.sub_lbl.wordWrap()
    long = "The quick brown fox jumps over the lazy dog while Tandem keeps listening carefully"
    win._set_substatus(long, persist=True)
    QApplication.processEvents()
    assert win.sub_lbl.text() == long
    line = win.sub_lbl.fontMetrics().lineSpacing()
    assert win.sub_lbl.height() <= line * 3 + 14
    short_h = win.height()
    win._set_substatus("Done", persist=True)
    QApplication.processEvents()
    assert win.height() <= short_h


def test_paused_says_stopped_or_continuing(win):
    win._on_log("Paused: you took over (mouse)")
    win._on_state("Paused")
    assert "continue" in win.input_edit.placeholderText().lower()
    assert "continue" in _name(win.input_edit).lower()
    win._on_say("Stopped.")
    win._on_state("Paused")
    assert "stopped" in win.input_edit.placeholderText().lower()


def test_error_announces_to_screen_reader(win, a11y):
    win._on_error_text("Microphone failed to start")
    QApplication.processEvents()
    kinds = [t for t, _o, _m in a11y.events]
    assert QAccessible.Event.Alert in kinds
    assert any("Microphone failed" in m for _t, _o, m in a11y.events)


# ------------------------------------------------- 6. drag threshold

def _press_center(win):
    return win.rect().center()


def test_tremor_bump_does_not_move_or_reanchor(win, monkeypatch):
    saved = []
    monkeypatch.setattr(appmod, "save_ui_prefs", saved.append)
    win.prefs["anchor_enabled"] = True
    win.prefs["anchor_x"], win.prefs["anchor_y"] = 111, 222
    start = win.pos()
    at = _press_center(win)
    QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
    QTest.mouseMove(win, at + QPoint(2, 0))
    QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at + QPoint(2, 0))
    assert win.pos() == start
    assert (win.prefs["anchor_x"], win.prefs["anchor_y"]) == (111, 222)
    assert saved == []


def test_real_drag_moves_and_reanchors(win, monkeypatch):
    saved = []
    monkeypatch.setattr(appmod, "save_ui_prefs", saved.append)
    win.prefs["anchor_enabled"] = True
    win.prefs["anchor_x"], win.prefs["anchor_y"] = 111, 222
    threshold = QApplication.startDragDistance() * 3
    start = win.pos()
    at = _press_center(win)
    QTest.mousePress(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at)
    QTest.mouseMove(win, at + QPoint(threshold + 40, 0))
    QTest.mouseRelease(win, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, at + QPoint(threshold + 40, 0))
    assert win.pos() != start
    assert (win.prefs["anchor_x"], win.prefs["anchor_y"]) != (111, 222)
    assert len(saved) == 1


# ------------------------------------------------- 7. settings

def _make_dialog(qapp, prefs):
    dlg = SettingsDialog(dict(prefs))
    qapp.processEvents()
    return dlg


def test_settings_speech_patience_confirm_time_and_toggles(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    prefs = {
        "provider": "fake:demo",
        "end_silence_ms": 900,
        "confirm_timeout_s": 60,
        "voice_corrections": {},
        "reduced_motion": False,
        "large_ui": False,
        "start_asleep": False,
    }
    dlg = _make_dialog(qapp, prefs)
    try:
        dlg.patience_cb.setCurrentIndex(2)
        dlg.confirm_time_cb.setCurrentIndex(2)
        dlg.reduced_motion_chk.setChecked(True)
        dlg.large_ui_chk.setChecked(True)
        dlg.start_asleep_chk.setChecked(True)
        dlg._save()
        assert dlg.prefs["end_silence_ms"] == 2500
        assert dlg.prefs["confirm_timeout_s"] == 120
        assert dlg.prefs["reduced_motion"] is True
        assert dlg.prefs["large_ui"] is True
        assert dlg.prefs["start_asleep"] is True
    finally:
        dlg.deleteLater()


def test_settings_corrections_table_round_trips(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    QTableWidgetItem = QtWidgets.QTableWidgetItem

    prefs = {"provider": "fake:demo", "voice_corrections": {"there": "their"}}
    dlg = _make_dialog(qapp, prefs)
    try:
        assert dlg.corrections_table.rowCount() == 1
        row = dlg.corrections_table.rowCount()
        dlg.corrections_table.insertRow(row)
        dlg.corrections_table.setItem(row, 0, QTableWidgetItem("write"))
        dlg.corrections_table.setItem(row, 1, QTableWidgetItem("right"))
        dlg._save()
        assert dlg.prefs["voice_corrections"] == {"there": "their", "write": "right"}
    finally:
        dlg.deleteLater()


def test_settings_fields_have_buddies_names_and_roles(qapp, tmp_path, monkeypatch):

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    prefs = {"provider": "fake:demo", "voice_corrections": {}}
    dlg = _make_dialog(qapp, prefs)
    try:
        for field in (dlg.patience_cb, dlg.confirm_time_cb, dlg.corrections_table):
            assert _name(field).strip()
            assert _desc(field).strip()
        assert _iface(dlg.patience_cb).role() == QAccessible.Role.ComboBox
        assert _iface(dlg.corrections_table).role() == QAccessible.Role.Table
        assert _iface(dlg.reduced_motion_chk).role() == QAccessible.Role.CheckBox
        buddies = {lbl.buddy() for lbl in dlg.findChildren(QLabel)}
        assert dlg.patience_cb in buddies
        assert dlg.confirm_time_cb in buddies
        assert dlg.corrections_table in buddies
        assert dlg.provider_cb in buddies
    finally:
        dlg.deleteLater()


# ------------------------------------------------- 8. help panel

def test_help_panel_lists_grouped_topics_and_closes(win, monkeypatch):
    monkeypatch.setattr(
        "tandem.handsfree.HELP_TOPICS",
        [("Control", ["stop", "go to sleep"]), ("Answer", ["confirm", "no"])],
        raising=False,
    )
    win._show_help()
    QApplication.processEvents()
    assert win.help_frame.isVisible()
    body = win.help_body.text()
    assert "Control" in body and "Answer" in body
    assert "stop" in body and "confirm" in body
    assert QApplication.focusWidget() is win.help_hide_btn
    QTest.mouseClick(win.help_hide_btn, Qt.MouseButton.LeftButton)
    assert not win.help_frame.isVisible()

    win._show_help()
    QApplication.processEvents()
    assert win.help_frame.isVisible()
    QTest.keyClick(win, Qt.Key.Key_Escape)
    assert not win.help_frame.isVisible()


def test_help_fits_a_short_screen_and_turns_pages_when_asked_again(win, monkeypatch):
    class Short:
        def availableGeometry(self):
            return QtCore.QRect(0, 0, 1366, 700)

    monkeypatch.setattr(win, "screen", lambda: Short())
    seen = ""
    win._show_help()
    first = win.help_body.text()
    for _ in range(6):
        assert win.height() <= 700
        assert win.help_frame.height() >= win._fitted_height(win.help_frame, win._PILL_W, 60), "text is cut off"
        seen += win.help_body.text()
        win._show_help()
        if win.help_body.text() == first:
            break
    else:
        raise AssertionError("never came back to the first page")
    from tandem.handsfree import HELP_TOPICS

    assert seen.count("What you can say") > 1
    assert all(title in seen and all(p in seen for p in phrases) for title, phrases in HELP_TOPICS)


def test_help_panel_without_topics_still_readable(win, monkeypatch):
    monkeypatch.setattr("tandem.handsfree.HELP_TOPICS", [], raising=False)
    win._show_help()
    QApplication.processEvents()
    assert win.help_frame.isVisible()
    assert win.help_body.text().strip()


# ------------------------------------------------- screenshots

def _grab(widget, name):
    if not SHOTS:
        return  # set TANDEM_SHOTS to a folder to look at the pictures
    path = Path(SHOTS) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    widget.grab().save(str(path))
    assert path.is_file() and path.stat().st_size > 0


def test_screenshots_capture_states(win):
    _grab(win, "normal.png")
    win._on_error_text("Microphone failed to start — check Settings")
    QApplication.processEvents()
    _grab(win, "error.png")
    win._clear_substatus()
    win._show_confirm("shot", "Delete 12 old screenshots in Pictures", 60)
    QApplication.processEvents()
    _grab(win, "confirm.png")
    win._hide_confirm()
    win._show_help()
    QApplication.processEvents()
    _grab(win, "help.png")
    win._hide_help()
    win.prefs["large_ui"] = True
    win._apply_ui_scale()
    QApplication.processEvents()
    _grab(win, "large.png")
