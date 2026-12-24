"""Sway-half smoke: session boots, fixtures map, Wayland input lands.

Runs only with TANDEM_E2E_SESSION=sway. Mirrors a slice of test_rig.py
through the Wayland path: one persistent wl-inject connection for pointer
(stock wlrctl is one-shot per invocation, so its move and click never
share pointer focus), wtype for keys, grim for pixels.
"""

import os
import subprocess
import time

import pytest

from session import LOG_DIR

KINDS = ("gtk3", "gtk4", "qt", "chromium")
COORD_TOL = 2

pytestmark = pytest.mark.skipif(
    os.environ.get("TANDEM_E2E_SESSION", "x11") != "sway",
    reason="sway smoke needs the sway session")


def wlr(session, script):
    session.wlr(script)


def click(session, x, y):
    wlr(session, f"move {int(x)} {int(y)}\n")
    time.sleep(0.1)  # GTK 3 loses a press that comes with the pointer's arrival
    wlr(session, "click left\n")


def centers(app, wid):
    x, y, w, h = app.geom()[wid]
    assert w > 0 and h > 0, f"{app.kind} {wid} has empty rect"
    wx, wy = app.window_pos()
    return (wx + x + w // 2, wy + y + h // 2), (x + w // 2, y + h // 2)


def clicked(app, wid, since=0):
    return [e for e in app.log()[since:]
            if e["widget"] == wid and e["event"] == "clicked"]


def test_uinput_absent():
    assert not os.path.exists("/dev/uinput")


@pytest.mark.parametrize("kind", KINDS)
def test_fixture_maps(launch, kind):
    app = launch(kind)
    assert app.window_pos() != (0, 0)
    assert app.proc.poll() is None


def test_click_and_type(launch, e2e_session):
    app = launch("gtk3")
    mark = len(app.log())
    (sx, sy), (cx, cy) = centers(app, "btn-01")
    click(e2e_session, sx, sy)
    hits = app.wait_for(lambda: clicked(app, "btn-01", mark), timeout=5)
    assert len(hits) == 1
    assert abs(hits[0]["x"] - cx) <= COORD_TOL
    assert abs(hits[0]["y"] - cy) <= COORD_TOL

    (sx, sy), _ = centers(app, "text-field")
    click(e2e_session, sx, sy)
    time.sleep(1.0)
    # Leading sacrificial char: one-shot wtype sometimes loses its first
    # key while the virtual keyboard attaches to the seat.
    proc = subprocess.run(["wtype", "Xhi-wayland"], env=e2e_session.env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"wtype: {proc.stderr.strip()}"
    changed = app.wait_for(
        lambda: [e for e in app.log()[mark:]
                 if e["widget"] == "text-field"
                 and (e["text"] or "").endswith("hi-wayland")],
        timeout=5)
    assert changed


def test_scroll_reaches_far_row(launch, e2e_session):
    app = launch("gtk3")
    (sx, sy), _ = centers(app, "row-00")
    mark = len(app.log())
    click(e2e_session, sx, sy)
    app.wait_for(lambda: clicked(app, "row-00", mark), timeout=5)

    (lx, ly), _ = centers(app, "list")

    def row55_visible():
        g = app.geom()
        row = g.get("row-55")
        band = g.get("list")
        if not row or not band:
            return False
        cx, cy = row[0] + row[2] // 2, row[1] + row[3] // 2
        return (band[0] <= cx <= band[0] + band[2]
                and band[1] <= cy <= band[1] + band[3])

    for _ in range(30):
        if row55_visible():
            break
        wlr(e2e_session, f"move {lx} {ly}\nscroll 0 60\n")
        time.sleep(0.1)
    assert row55_visible(), "row-55 never scrolled into view"
    mark = len(app.log())
    (sx, sy), _ = centers(app, "row-55")
    click(e2e_session, sx, sy)
    hits = app.wait_for(lambda: clicked(app, "row-55", mark), timeout=5)
    assert len(hits) == 1


def test_grim_captures_window(launch, e2e_session):
    launch("gtk3")
    shot = LOG_DIR / "sway-smoke.png"
    proc = subprocess.run(["grim", str(shot)], env=e2e_session.env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, f"grim: {proc.stderr.strip()}"
    assert shot.stat().st_size > 10_000, "screenshot suspiciously small"
