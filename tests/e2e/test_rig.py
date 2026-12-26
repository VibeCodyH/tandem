"""Rig self-proof: raw xdotool input reaches real fixture windows.

These tests prove the harness itself, with no Tandem code involved: real
XTest clicks at computed screen positions land in real GTK3/GTK4/Qt/Chromium
windows and show up in each app's event log, typing reaches the text field,
and clicks on empty space (or the disabled button) log nothing.

Lead API for the Tandem-on-top tests (all in the `launch` fixture, which
closes every app it opened when the test ends):

  app = launch(kind)          # kind: "gtk3" | "gtk4" | "qt" | "chromium"
  app.pid                     # fixture process id (int)
  app.window_id               # xdotool id (X11) or sway con id (str)
  app.log()                   # parsed JSONL events, oldest first
  app.geom()                  # widget id -> [x, y, w, h], client-area coords
  app.window_pos()            # client-area top-left in screen coords
  app.move(x, y)              # reposition; raises if the WM refused
  app.wait_for(pred, timeout) # poll pred() until truthy; TimeoutError if not

Event lines always carry {"app","widget","event","x","y","button","text"}.
Clicks log client-area x/y and X11 button numbers (1/2/3); "changed" carries
the field's full text; "toggled" carries "checked"/"unchecked". Screen
position of a logged click = window_pos() + (x, y).
"""

import os
import subprocess
import time

import pytest

KINDS = ("gtk3", "gtk4", "qt", "chromium")
COORD_TOL = 2  # px: int truncation + rounding across toolkits

pytestmark = pytest.mark.skipif(
    os.environ.get("TANDEM_E2E_SESSION", "x11") != "x11",
    reason="xdotool rig tests need the X11 session")


def xdotool(session, *args):
    proc = subprocess.run(["xdotool", *args], env=session.env,
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, f"xdotool {args}: {proc.stderr.strip()}"
    return proc.stdout.strip()


def click(session, x, y, button=1):
    xdotool(session, "mousemove", "--sync", str(int(x)), str(int(y)),
            "click", str(button))


def centers(app, wid):
    """(screen_xy, client_xy) centers of a widget from its live geometry."""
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
def test_window_opens_off_origin(launch, kind):
    app = launch(kind)
    assert app.window_pos() != (0, 0)
    assert app.proc.poll() is None


@pytest.mark.parametrize("kind", KINDS)
def test_click_all_buttons(launch, e2e_session, kind):
    app = launch(kind)
    wids = [f"btn-{i:02d}" for i in range(1, 13)] + ["icon-btn"]
    for wid in wids:
        mark = len(app.log())
        (sx, sy), (cx, cy) = centers(app, wid)
        click(e2e_session, sx, sy)
        hits = app.wait_for(lambda: clicked(app, wid, mark), timeout=5)
        assert len(hits) == 1, f"{kind} {wid}: {hits}"
        hit = hits[0]
        assert hit["app"] == kind
        assert hit["button"] == 1
        assert abs(hit["x"] - cx) <= COORD_TOL, f"{kind} {wid}: {hit}"
        assert abs(hit["y"] - cy) <= COORD_TOL, f"{kind} {wid}: {hit}"


@pytest.mark.parametrize("kind", KINDS)
def test_typing_reaches_text_field(launch, e2e_session, kind):
    app = launch(kind)
    mark = len(app.log())
    (sx, sy), _ = centers(app, "text-field")
    click(e2e_session, sx, sy)
    time.sleep(0.3)  # let the real click move focus
    xdotool(e2e_session, "type", "--delay", "20", "hello")
    changed = app.wait_for(
        lambda: [e for e in app.log()[mark:]
                 if e["widget"] == "text-field"
                 and e["event"] == "changed"
                 and (e["text"] or "").endswith("hello")],
        timeout=5)
    assert changed, app.log()[mark:]


@pytest.mark.parametrize("kind", KINDS)
def test_checkbox_and_disabled(launch, e2e_session, kind):
    app = launch(kind)
    (sx, sy), _ = centers(app, "checkbox")
    mark = len(app.log())
    click(e2e_session, sx, sy)
    first = app.wait_for(
        lambda: [e for e in app.log()[mark:]
                 if e["widget"] == "checkbox"], timeout=5)
    assert first[-1]["text"] == "checked"
    mark = len(app.log())
    click(e2e_session, sx, sy)
    second = app.wait_for(
        lambda: [e for e in app.log()[mark:]
                 if e["widget"] == "checkbox"], timeout=5)
    assert second[-1]["text"] == "unchecked"

    mark = len(app.log())
    (sx, sy), _ = centers(app, "disabled-btn")
    click(e2e_session, sx, sy)
    time.sleep(0.6)
    assert [e for e in app.log()[mark:]
            if e["widget"] == "disabled-btn"] == []


@pytest.mark.parametrize("kind", KINDS)
def test_delayed_button(launch, e2e_session, kind):
    app = launch(kind)
    mark = len(app.log())
    (sx, sy), _ = centers(app, "delayed-btn")
    click(e2e_session, sx, sy)
    time.sleep(0.3)
    assert clicked(app, "delayed-btn", mark) == []
    hits = app.wait_for(lambda: clicked(app, "delayed-btn", mark),
                        timeout=5)
    assert len(hits) == 1


@pytest.mark.parametrize("kind", KINDS)
def test_list_scroll(launch, e2e_session, kind):
    app = launch(kind)
    (sx, sy), _ = centers(app, "row-00")
    mark = len(app.log())
    click(e2e_session, sx, sy)
    app.wait_for(lambda: clicked(app, "row-00", mark), timeout=5)

    (lx, ly), _ = centers(app, "list")
    xdotool(e2e_session, "mousemove", "--sync", str(lx), str(ly))

    def row55_visible():
        g = app.geom()
        row = g.get("row-55")
        band = g.get("list")
        if not row or not band:
            return False
        cx, cy = row[0] + row[2] // 2, row[1] + row[3] // 2
        return (band[0] <= cx <= band[0] + band[2]
                and band[1] <= cy <= band[1] + band[3])

    for _ in range(40):
        if row55_visible():
            break
        xdotool(e2e_session, "click", "5")
        time.sleep(0.1)
    assert row55_visible(), "row-55 never scrolled into view"

    mark = len(app.log())
    (sx, sy), _ = centers(app, "row-55")
    click(e2e_session, sx, sy)
    hits = app.wait_for(lambda: clicked(app, "row-55", mark), timeout=5)
    assert len(hits) == 1, f"{kind}: {hits}"


@pytest.mark.parametrize("kind", KINDS)
def test_empty_space_logs_nothing(launch, e2e_session, kind):
    app = launch(kind)
    wx, wy = app.window_pos()
    assert wx > 20 and wy > 20  # root pixel (10,10) is outside the window
    mark = len(app.log())
    click(e2e_session, 10, 10)
    time.sleep(0.6)
    assert len(app.log()) == mark


@pytest.mark.parametrize("kind", KINDS)
def test_click_after_move(launch, e2e_session, kind):
    app = launch(kind)
    app.move(400, 250)
    assert app.window_pos() == (400, 250)
    mark = len(app.log())
    (sx, sy), (cx, cy) = centers(app, "btn-07")
    click(e2e_session, sx, sy)
    hits = app.wait_for(lambda: clicked(app, "btn-07", mark), timeout=5)
    assert abs(hits[0]["x"] - cx) <= COORD_TOL
    assert abs(hits[0]["y"] - cy) <= COORD_TOL
