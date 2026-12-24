"""GTK4 rig fixture: same widgets as gtk3/qt/page, logs real events as JSONL.

Same protocol as gtk3.py. GTK4 has no window.move(), so placement is left
to the harness (App.move); presses arrive via Gtk.GestureClick.
"""

import json
import math
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import GLib, Graphene, Gtk  # noqa: E402

LOG_PATH = os.environ.get("TANDEM_E2E_LOG")
if not LOG_PATH:
    sys.stderr.write("gtk4 fixture: TANDEM_E2E_LOG is not set\n")
    sys.exit(2)
GEOM_PATH = os.environ.get("TANDEM_E2E_GEOM")
APP = os.environ.get("TANDEM_E2E_APP", "gtk4")

_log_fh = open(LOG_PATH, "a", buffering=1)


def log(widget, event, x=None, y=None, button=None, text=None):
    _log_fh.write(json.dumps({"app": APP, "widget": widget, "event": event,
                              "x": x, "y": y, "button": button,
                              "text": text}) + "\n")


WIN = None
TRACKED = {}
ROWS = []


def _point(x, y):
    # Boxed __init__ ignores arguments; init() sets the fields.
    return Graphene.Point().init(float(x), float(y))


def to_win(widget, x, y):
    ok, pt = widget.compute_point(WIN, _point(x, y))
    if not ok:
        return None, None
    return int(pt.x), int(pt.y)


def on_pressed(gesture, _n, x, y, wid):
    button = int(gesture.get_current_button())
    px, py = to_win(gesture.get_widget(), x, y)
    log(wid, "clicked", px, py, button, None)


def on_delayed_pressed(gesture, _n, x, y, wid):
    button = int(gesture.get_current_button())
    px, py = to_win(gesture.get_widget(), x, y)

    def fire():
        log(wid, "clicked", px, py, button, None)
        return False

    GLib.timeout_add(700, fire)


def on_draw_glyph(area, cr, width, height):
    cr.set_source_rgb(0.25, 0.25, 0.25)
    cr.set_line_width(2.5)
    cr.set_line_cap(1)  # round
    start, end = 0.7, 5.4
    cr.arc(11, 12, 7, start, end)
    cr.stroke()
    tip_x, tip_y = 11 + 7 * math.cos(end), 12 + 7 * math.sin(end)
    cr.move_to(tip_x, tip_y - 5)
    cr.line_to(tip_x + 5, tip_y + 1)
    cr.line_to(tip_x - 2, tip_y + 4)
    cr.close_path()
    cr.fill()


def press(widget, wid, delayed=False):
    gesture = Gtk.GestureClick()
    gesture.connect("pressed", on_delayed_pressed if delayed else on_pressed,
                    wid)
    widget.add_controller(gesture)
    return widget


def write_geom():
    if not GEOM_PATH:
        return False
    geom = {}
    for wid, widget in TRACKED.items():
        if widget is None:
            continue
        ok, pt = widget.compute_point(WIN, _point(0, 0))
        if not ok:
            continue
        geom[wid] = [int(pt.x), int(pt.y), widget.get_width(),
                     widget.get_height()]
    for row in ROWS:
        ok, pt = row.compute_point(WIN, _point(0, 0))
        if not ok:
            continue
        geom[f"row-{row.get_index():02d}"] = [
            int(pt.x), int(pt.y), row.get_width(), row.get_height()]
    tmp = GEOM_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(geom, fh)
    os.replace(tmp, GEOM_PATH)
    return False


_geom_pending = False


def schedule_geom(*args):
    global _geom_pending
    if _geom_pending:
        return
    _geom_pending = True

    def fire():
        global _geom_pending
        _geom_pending = False
        write_geom()
        return False

    GLib.idle_add(fire)


def track(wid, widget):
    TRACKED[wid] = widget
    return widget


def main():
    global WIN
    win = Gtk.Window(title=f"Tandem e2e {APP}")
    WIN = win
    win.set_default_size(760, 600)
    # No size-allocate signal in GTK4; the timed snapshots below cover the
    # static layout, and the vadjustment hook covers scrolling.

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    root.set_margin_start(12)
    root.set_margin_end(12)
    root.set_margin_top(12)
    root.set_margin_bottom(12)
    win.set_child(root)

    grid = Gtk.Grid(column_spacing=8, row_spacing=8)
    root.append(grid)
    for i in range(12):
        wid = f"btn-{i + 1:02d}"
        btn = track(wid, press(Gtk.Button(label=f"Button {i + 1}"), wid))
        grid.attach(btn, i % 4, i // 4, 1, 1)

    mid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    root.append(mid)

    # Cairo-drawn glyph, not a themed icon: glycin's bwrap sandbox cannot
    # run nested inside this rootless container, so image loading aborts.
    glyph = Gtk.DrawingArea()
    glyph.set_size_request(22, 22)
    glyph.set_draw_func(on_draw_glyph)
    icon_btn = track("icon-btn", Gtk.Button(child=glyph))
    press(icon_btn, "icon-btn")
    icon_btn.set_tooltip_text("Refresh view")
    try:
        icon_btn.update_property([Gtk.AccessibleProperty.LABEL],
                                 ["Refresh view"])
    except Exception as exc:  # noqa: BLE001 - tooltip still names it
        print(f"accessible label unset: {exc}", file=sys.stderr)
    mid.append(icon_btn)

    entry = track("text-field", Gtk.Entry())
    entry.set_placeholder_text("Type here")
    entry.set_hexpand(True)
    entry.connect("changed", lambda e: log("text-field", "changed", None,
                                           None, None, e.get_text()))
    mid.append(entry)

    check = track("checkbox", Gtk.CheckButton(label="Enable option"))
    check.connect("toggled", lambda c: log(
        "checkbox", "toggled", None, None, None,
        "checked" if c.get_active() else "unchecked"))
    mid.append(check)

    row3 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    root.append(row3)
    dis = track("disabled-btn", Gtk.Button(label="Disabled"))
    dis.set_sensitive(False)
    press(dis, "disabled-btn")
    row3.append(dis)
    delayed = track("delayed-btn", Gtk.Button(label="Delayed"))
    press(delayed, "delayed-btn", delayed=True)
    row3.append(delayed)

    label = Gtk.Label(label="Items:", xalign=0)
    root.append(label)
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_min_content_height(150)
    scrolled.set_vexpand(True)
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    root.append(scrolled)
    lst = Gtk.ListBox()
    scrolled.get_vadjustment().connect("value-changed", schedule_geom)
    for i in range(60):
        r = Gtk.ListBoxRow(child=Gtk.Label(label=f"Row {i}", xalign=0))
        press(r, f"row-{i:02d}")
        lst.append(r)
        ROWS.append(r)
    scrolled.set_child(lst)
    track("list", scrolled.get_child())

    loop = GLib.MainLoop()
    win.connect("close-request", lambda *a: loop.quit())
    win.show()
    GLib.timeout_add(400, write_geom)
    GLib.timeout_add(1500, write_geom)
    GLib.timeout_add(3000, write_geom)
    loop.run()


main()
