"""Draws numbers and the grid over the whole screen.

Runs as its own process on X11 or XWayland. A Wayland client may not choose
where its window goes, while an X11 override-redirect window may, on every
compositor that has XWayland, and it neither takes focus nor gets tiled.

One JSON object per line on stdin: {"style": "numbers"|"grid"|"", "marks": [[n, x, y, w, h], ...]}
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

PAD = 14


def place_labels(boxes: list[tuple[float, float, float, float]], sizes: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Put each label at its box's top left corner, moved off labels already placed."""
    placed: list[tuple[float, float, float, float]] = []
    out = []
    for (x, y, w, h), (lw, lh) in zip(boxes, sizes):
        spots = [(x, y), (x + w - lw, y), (x, y + h - lh), (x + w - lw, y + h - lh), (x - lw, y), (x + w, y), (x, y - lh), (x, y + h)]
        best = next(
            (s for s in spots if not any(s[0] < px + pw and px < s[0] + lw and s[1] < py + ph and py < s[1] + lh for px, py, pw, ph in placed)),
            spots[0],
        )
        placed.append((*best, lw, lh))
        out.append(best)
    return out


class Marks:
    """The app's side: starts the drawing process and feeds it."""

    def __init__(self, large: bool = False) -> None:
        self.large = large
        self._proc: subprocess.Popen | None = None

    def show(self, style: str, marks: list) -> None:
        if not marks and (self._proc is None or self._proc.poll() is not None):
            return
        line = json.dumps({"style": style, "large": self.large, "marks": [[n, *map(float, r)] for n, r in marks]}) + "\n"
        for _ in range(2):
            if self._proc is None or self._proc.poll() is not None:
                self._start()
            try:
                self._proc.stdin.write(line.encode())
                self._proc.stdin.flush()
                return
            except (BrokenPipeError, OSError):
                self._proc = None

    def _start(self) -> None:
        env = {**os.environ, "QT_ENABLE_HIGHDPI_SCALING": "0", "QT_SCALE_FACTOR": "1"}
        if sys.platform.startswith("linux"):
            env["QT_QPA_PLATFORM"] = "xcb"
        self._proc = subprocess.Popen(
            [sys.executable, "-m", "tandem.ui.marks"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        )

    def close(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.stdin.close()
            try:
                self._proc.wait(1.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None


def main() -> int:
    import threading

    from .qt import QApplication, QColor, QFont, QObject, QPainter, QPen, QRectF, Qt, QtGui, QWidget, Signal, exclude_from_capture

    class Reader(QObject):
        got = Signal(dict)
        ended = Signal()

        def run(self) -> None:
            for line in sys.stdin:
                try:
                    self.got.emit(json.loads(line))
                except ValueError:
                    continue
            self.ended.emit()

    class Canvas(QWidget):
        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("Tandem Overlay")
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.BypassWindowManagerHint
                | Qt.WindowType.WindowTransparentForInput
                | Qt.WindowType.WindowDoesNotAcceptFocus
                | Qt.WindowType.Tool
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.style, self.marks, self.large = "", [], False

        def showEvent(self, event) -> None:  # noqa: N802
            super().showEvent(event)
            exclude_from_capture(self)

        def update_marks(self, msg: dict) -> None:
            self.style, self.marks, self.large = msg.get("style", ""), msg.get("marks", []), bool(msg.get("large"))
            if not self.marks:
                self.hide()
                return
            x0 = min(m[1] for m in self.marks) - PAD * 3
            y0 = min(m[2] for m in self.marks) - PAD * 3
            x1 = max(m[1] + m[3] for m in self.marks) + PAD * 3
            y1 = max(m[2] + m[4] for m in self.marks) + PAD * 3
            self.setGeometry(int(x0), int(y0), int(x1 - x0), int(y1 - y0))
            self._cut_out()
            self.show()
            self.raise_()
            self.update()

        def _layout(self):
            """(font, boxes, labels) in window coordinates."""
            ox, oy = self.x(), self.y()
            boxes = [QRectF(m[1] - ox, m[2] - oy, m[3], m[4]) for m in self.marks]
            font = QFont("Sans")
            font.setBold(True)
            if self.style == "grid":
                small = min(min(b.width(), b.height()) for b in boxes)
                font.setPixelSize(int(max(13, min(96 if self.large else 64, small * 0.34))))
            else:
                font.setPixelSize(22 if self.large else 15)
            fm = QtGui.QFontMetricsF(font)
            sizes = [(fm.horizontalAdvance(str(m[0])) + 10, fm.height() + 2) for m in self.marks]
            if self.style == "grid":
                spots = [(b.center().x() - w / 2, b.center().y() - h / 2) for b, (w, h) in zip(boxes, sizes)]
            else:
                spots = place_labels([b.getRect() for b in boxes], sizes)
            return font, boxes, [QRectF(*spot, *size) for spot, size in zip(spots, sizes)]

        def _cut_out(self) -> None:
            """Make the window exactly the shape of what it draws. Without a
            compositor a see-through window is painted black."""
            _, boxes, labels = self._layout()
            region = QtGui.QRegion()
            for r in labels:
                region += QtGui.QRegion(r.adjusted(-1, -1, 1, 1).toAlignedRect())
            if self.style == "grid":
                for b in boxes:
                    outer, inner = b.adjusted(-2, -2, 2, 2).toAlignedRect(), b.adjusted(2, 2, -2, -2).toAlignedRect()
                    region += QtGui.QRegion(outer).subtracted(QtGui.QRegion(inner))
            self.setMask(region)

        def paintEvent(self, _event) -> None:  # noqa: N802
            if not self.marks:
                return
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            font, boxes, labels = self._layout()
            p.setFont(font)
            if self.style == "grid":
                # Black under yellow stays visible on any background.
                for colour, width in ((QColor(0, 0, 0), 4.0), (QColor("#ffd60a"), 1.6)):
                    p.setPen(QPen(colour, width))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    for b in boxes:
                        p.drawRect(b)
            for mark, r in zip(self.marks, labels):
                p.setPen(QPen(QColor(0, 0, 0), 1.5))
                p.setBrush(QColor(255, 214, 10))
                p.drawRoundedRect(r, 4, 4)
                p.setPen(QColor(0, 0, 0))
                p.drawText(r, Qt.AlignmentFlag.AlignCenter, str(mark[0]))
            p.end()

    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    canvas, reader = Canvas(), Reader()
    reader.got.connect(canvas.update_marks)
    reader.ended.connect(app.quit)
    threading.Thread(target=reader.run, daemon=True).start()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
