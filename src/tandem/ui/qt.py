"""Qt6 compatibility shim supporting both PySide6 (preferred) and PyQt6."""
from __future__ import annotations

import os
import sys

try:
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
    from PySide6.QtGui import (
        QAction,
        QColor,
        QConicalGradient,
        QFont,
        QIcon,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
        QRadialGradient,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QFormLayout,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMenu,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QSystemTrayIcon,
        QTabWidget,
        QVBoxLayout,
        QWidget,
    )

    QT_BINDING = "PySide6"
except ImportError:
    from PyQt6 import QtCore, QtGui, QtWidgets
    from PyQt6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, pyqtSignal as Signal
    from PyQt6.QtGui import (
        QAction,
        QColor,
        QConicalGradient,
        QFont,
        QIcon,
        QLinearGradient,
        QPainter,
        QPainterPath,
        QPen,
        QPixmap,
        QRadialGradient,
    )
    from PyQt6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QDialog,
        QFormLayout,
        QFrame,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMenu,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QSystemTrayIcon,
        QTabWidget,
        QVBoxLayout,
        QWidget,
    )

    QT_BINDING = "PyQt6"

def _exclude_win32(widget) -> bool:
    import ctypes
    from ctypes import wintypes

    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return False
    hwnd = int(widget.winId())
    if not hwnd:
        return False
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    GA_ROOT = 2
    WDA_EXCLUDEFROMCAPTURE = 0x11
    u32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    u32.GetAncestor.restype = wintypes.HWND
    u32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    u32.SetWindowDisplayAffinity.restype = wintypes.BOOL
    u32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u32.GetWindowDisplayAffinity.restype = wintypes.BOOL
    root = u32.GetAncestor(hwnd, GA_ROOT) or hwnd
    if not u32.SetWindowDisplayAffinity(root, WDA_EXCLUDEFROMCAPTURE):
        return False
    actual = wintypes.DWORD(0)
    return bool(u32.GetWindowDisplayAffinity(root, ctypes.byref(actual)) and actual.value == WDA_EXCLUDEFROMCAPTURE)


def _exclude_darwin(widget) -> bool:
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return False
    wid = int(widget.winId())
    if not wid:
        return False
    import objc

    ns_view = objc.objc_object(c_void_p=wid)
    ns_win = ns_view.window() if hasattr(ns_view, "window") else None
    if ns_win is None or not hasattr(ns_win, "setSharingType_"):
        return False
    # NSWindowSharingNone = 0
    ns_win.setSharingType_(0)
    return True


def exclude_from_capture(widget) -> bool:
    """Ask the OS to exclude a Tandem window from screenshots and screen capture.

    Prevents Tandem's floating orb, confirmation pill, reticle overlay, and voice
    number marks from appearing in frames sent to the vision model or tripping
    ChangeGate. Always fails soft (returns False on Linux or headless tests).
    """
    if widget is None:
        return False
    try:
        if sys.platform == "win32":
            return _exclude_win32(widget)
        if sys.platform == "darwin":
            return _exclude_darwin(widget)
    except Exception:
        return False
    return False


__all__ = [
    "QT_BINDING",
    "exclude_from_capture",
    "QtCore",
    "QtGui",
    "QtWidgets",
    "QObject",
    "QPointF",
    "QRectF",
    "Qt",
    "QTimer",
    "Signal",
    "QAction",
    "QColor",
    "QConicalGradient",
    "QFont",
    "QIcon",
    "QLinearGradient",
    "QPainter",
    "QPainterPath",
    "QPen",
    "QPixmap",
    "QRadialGradient",
    "QApplication",
    "QCheckBox",
    "QComboBox",
    "QDialog",
    "QFormLayout",
    "QFrame",
    "QHBoxLayout",
    "QLabel",
    "QLineEdit",
    "QMenu",
    "QPlainTextEdit",
    "QProgressBar",
    "QPushButton",
    "QSystemTrayIcon",
    "QTabWidget",
    "QVBoxLayout",
    "QWidget",
]
