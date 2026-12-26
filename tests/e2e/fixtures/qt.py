"""PySide6 rig fixture: same widgets as gtk3/gtk4/page, real events as JSONL.

Same protocol as gtk3.py. Click coordinates come from mousePressEvent
mapped into window space; the delayed button holds its line for 700 ms.
"""

import json
import os
import sys

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtWidgets import (QApplication, QCheckBox, QGridLayout,
                               QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QPushButton, QStyle, QVBoxLayout, QWidget)

LOG_PATH = os.environ.get("TANDEM_E2E_LOG")
if not LOG_PATH:
    sys.stderr.write("qt fixture: TANDEM_E2E_LOG is not set\n")
    sys.exit(2)
GEOM_PATH = os.environ.get("TANDEM_E2E_GEOM")
APP = os.environ.get("TANDEM_E2E_APP", "qt")
POS = os.environ.get("TANDEM_E2E_POS", "150,100")

_log_fh = open(LOG_PATH, "a", buffering=1)


def log(widget, event, x=None, y=None, button=None, text=None):
    _log_fh.write(json.dumps({"app": APP, "widget": widget, "event": event,
                              "x": x, "y": y, "button": button,
                              "text": text}) + "\n")


QT_BUTTON = {Qt.LeftButton: 1, Qt.MiddleButton: 2, Qt.RightButton: 3}


def win_pos(widget, point):
    mapped = widget.mapTo(widget.window(), point.toPoint())
    return mapped.x(), mapped.y()


class LogButton(QPushButton):
    def __init__(self, wid, *args, delay_ms=0, **kwargs):
        super().__init__(*args, **kwargs)
        self.wid = wid
        self.delay_ms = delay_ms

    def mousePressEvent(self, event):  # noqa: N802 - Qt naming
        x, y = win_pos(self, event.position())
        button = QT_BUTTON.get(event.button(), 0)
        if self.delay_ms:
            QTimer.singleShot(self.delay_ms,
                              lambda: log(self.wid, "clicked", x, y,
                                          button, None))
        else:
            log(self.wid, "clicked", x, y, button, None)
        super().mousePressEvent(event)


class RowList(QListWidget):
    def mousePressEvent(self, event):  # noqa: N802 - Qt naming
        item = self.itemAt(event.pos())
        if item is not None:
            x, y = win_pos(self, event.position())
            button = QT_BUTTON.get(event.button(), 0)
            log(f"row-{self.row(item):02d}", "clicked", x, y, button, None)
        super().mousePressEvent(event)


TRACKED = {}
LIST = None


def write_geom():
    if not GEOM_PATH:
        return
    window = next(iter(TRACKED.values())).window()
    geom = {}
    for wid, widget in TRACKED.items():
        top = widget.mapTo(window, QPoint(0, 0))
        geom[wid] = [top.x(), top.y(), widget.width(), widget.height()]
    if LIST is not None:
        for i in range(LIST.count()):
            rect = LIST.visualItemRect(LIST.item(i))
            top = LIST.viewport().mapTo(window, rect.topLeft())
            geom[f"row-{i:02d}"] = [top.x(), top.y(), rect.width(),
                                   rect.height()]
    tmp = GEOM_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(geom, fh)
    os.replace(tmp, GEOM_PATH)


def schedule_geom(*args):
    QTimer.singleShot(0, write_geom)


def main():
    global LIST
    app = QApplication(sys.argv)
    win = QWidget()
    win.setWindowTitle(f"Tandem e2e {APP}")
    win.resize(760, 600)
    try:
        px, py = (int(v) for v in POS.split(","))
    except ValueError:
        px, py = 150, 100
    win.move(px, py)

    root = QVBoxLayout(win)
    root.setContentsMargins(12, 12, 12, 12)

    grid = QGridLayout()
    grid.setSpacing(8)
    root.addLayout(grid)
    for i in range(12):
        wid = f"btn-{i + 1:02d}"
        btn = LogButton(wid, f"Button {i + 1}")
        TRACKED[wid] = btn
        grid.addWidget(btn, i // 4, i % 4)

    mid = QHBoxLayout()
    root.addLayout(mid)
    icon_btn = LogButton("icon-btn", "")
    icon_btn.setIcon(win.style().standardIcon(QStyle.SP_BrowserReload))
    icon_btn.setAccessibleName("Refresh view")
    icon_btn.setToolTip("Refresh view")
    TRACKED["icon-btn"] = icon_btn
    mid.addWidget(icon_btn)

    entry = QLineEdit()
    entry.setPlaceholderText("Type here")
    entry.textChanged.connect(lambda text: log("text-field", "changed",
                                               None, None, None, text))
    TRACKED["text-field"] = entry
    mid.addWidget(entry, 1)

    check = QCheckBox("Enable option")
    check.toggled.connect(lambda on: log("checkbox", "toggled", None, None,
                                          None, "checked" if on
                                          else "unchecked"))
    TRACKED["checkbox"] = check
    mid.addWidget(check)

    row3 = QHBoxLayout()
    root.addLayout(row3)
    dis = LogButton("disabled-btn", "Disabled")
    dis.setEnabled(False)
    TRACKED["disabled-btn"] = dis
    row3.addWidget(dis)
    delayed = LogButton("delayed-btn", "Delayed", delay_ms=700)
    TRACKED["delayed-btn"] = delayed
    row3.addWidget(delayed)
    row3.addStretch(1)

    root.addWidget(QLabel("Items:"))
    lst = RowList()
    lst.setMinimumHeight(150)
    TRACKED["list"] = lst.viewport()
    for i in range(60):
        lst.addItem(f"Row {i}")
    lst.verticalScrollBar().valueChanged.connect(schedule_geom)
    LIST = lst
    root.addWidget(lst, 1)

    orig_resize = win.resizeEvent

    def on_resize(event):
        orig_resize(event)
        schedule_geom()

    win.resizeEvent = on_resize

    win.show()
    QTimer.singleShot(400, write_geom)
    QTimer.singleShot(1500, write_geom)
    app.exec()


main()
