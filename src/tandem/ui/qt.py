"""Qt6 compatibility shim supporting both PySide6 (preferred) and PyQt6."""
from __future__ import annotations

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

__all__ = [
    "QT_BINDING",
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
