"""GTK3 rig fixture: same widgets as gtk4/qt/page, logs real events as JSONL.

Every widget appends {"app","widget","event","x","y","button","text"} to
$TANDEM_E2E_LOG. x/y are client-area coordinates. Geometry snapshots
(widget -> [x,y,w,h]) go to $TANDEM_E2E_GEOM when set.
"""

import json
import math
import os
import sys

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Atk", "1.0")
from gi.repository import Atk, GLib, Gtk  # noqa: E402

LOG_PATH = os.environ.get("TANDEM_E2E_LOG")
if not LOG_PATH:
    sys.stderr.write("gtk3 fixture: TANDEM_E2E_LOG is not set\n")
    sys.exit(2)
GEOM_PATH = os.environ.get("TANDEM_E2E_GEOM")
APP = os.environ.get("TANDEM_E2E_APP", "gtk3")
POS = os.environ.get("TANDEM_E2E_POS", "150,100")

_log_fh = open(LOG_PATH, "a", buffering=1)


def log(widget, event, x=None, y=None, button=None, text=None):
    _log_fh.write(json.dumps({"app": APP, "widget": widget, "event": event,
                              "x": x, "y": y, "button": button,
                              "text": text}) + "\n")


WIN = None
TRACKED = {}
ROWS = []


def event_pos(event):
    """Event coords -> client-area coords via screen-origin difference."""
    ox, oy = event.window.get_origin()[-2:]
    tx, ty = WIN.get_window().get_origin()[-2:]
    return int(event.x + ox - tx), int(event.y + oy - ty)


def on_press(widget, event, wid):
    x, y = event_pos(event)
    log(wid, "clicked", x, y, int(event.button), None)
    return False


def on_delayed_press(widget, event, wid):
    x, y = event_pos(event)
    button = int(event.button)

    def fire():
        log(wid, "clicked", x, y, button, None)
        return False

    GLib.timeout_add(700, fire)
    return False


def on_draw_glyph(widget, cr):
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
    return False


def on_list_press(widget, event):
    row = widget.get_row_at_y(int(event.y))
    if row is None:
        return False
    x, y = event_pos(event)
    log(f"row-{row.get_index():02d}", "clicked", x, y, int(event.button),
        None)
    return False


def write_geom():
    if not GEOM_PATH or WIN.get_window() is None:
        return False
    def origin(widget):
        try:
            x, y = widget.translate_coordinates(WIN, 0, 0)
        except (TypeError, ValueError):
            return None
        if x is None or y is None:
            return None
        return int(x), int(y)

    geom = {}
    for wid, widget in TRACKED.items():
        if widget is None:
            continue
        pos = origin(widget)
        if pos is None:
            continue
        geom[wid] = [pos[0], pos[1], widget.get_allocated_width(),
                     widget.get_allocated_height()]
    for row in ROWS:
        pos = origin(row)
        if pos is None:
            continue
        geom[f"row-{row.get_index():02d}"] = [
            pos[0], pos[1], row.get_allocated_width(),
            row.get_allocated_height()]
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
    try:
        px, py = (int(v) for v in POS.split(","))
    except ValueError:
        px, py = 150, 100
    win.move(px, py)
    win.connect("destroy", Gtk.main_quit)
    win.connect("size-allocate", schedule_geom)

    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    root.set_border_width(12)
    win.add(root)

    grid = Gtk.Grid(column_spacing=8, row_spacing=8)
    root.pack_start(grid, False, False, 0)
    for i in range(12):
        wid = f"btn-{i + 1:02d}"
        btn = track(wid, Gtk.Button(label=f"Button {i + 1}"))
        btn.connect("button-press-event", on_press, wid)
        grid.attach(btn, i % 4, i // 4, 1, 1)

    mid = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    root.pack_start(mid, False, False, 0)

    # Cairo-drawn glyph, not a themed icon: glycin's bwrap sandbox cannot
    # run nested inside this rootless container, so image loading aborts.
    glyph = Gtk.DrawingArea()
    glyph.set_size_request(22, 22)
    glyph.connect("draw", on_draw_glyph)
    icon_btn = track("icon-btn", Gtk.Button())
    icon_btn.set_image(glyph)
    icon_btn.connect("button-press-event", on_press, "icon-btn")
    icon_btn.set_tooltip_text("Refresh view")
    icon_btn.get_accessible().set_name("Refresh view")
    mid.pack_start(icon_btn, False, False, 0)

    entry = track("text-field", Gtk.Entry())
    entry.set_placeholder_text("Type here")
    entry.set_hexpand(True)
    entry.connect("changed", lambda e: log("text-field", "changed", None,
                                           None, None, e.get_text()))
    mid.pack_start(entry, True, True, 0)

    check = track("checkbox", Gtk.CheckButton(label="Enable option"))
    check.connect("toggled", lambda c: log(
        "checkbox", "toggled", None, None, None,
        "checked" if c.get_active() else "unchecked"))
    mid.pack_start(check, False, False, 0)

    row3 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    root.pack_start(row3, False, False, 0)
    dis = track("disabled-btn", Gtk.Button(label="Disabled"))
    dis.set_sensitive(False)
    dis.connect("button-press-event", on_press, "disabled-btn")
    row3.pack_start(dis, False, False, 0)
    delayed = track("delayed-btn", Gtk.Button(label="Delayed"))
    delayed.connect("button-press-event", on_delayed_press, "delayed-btn")
    row3.pack_start(delayed, False, False, 0)

    root.pack_start(Gtk.Label(label="Items:", xalign=0), False, False, 0)
    scrolled = Gtk.ScrolledWindow()
    scrolled.set_min_content_height(150)
    scrolled.set_vexpand(True)
    scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    root.pack_start(scrolled, True, True, 0)
    lst = Gtk.ListBox()
    lst.connect("button-press-event", on_list_press)
    scrolled.get_vadjustment().connect("value-changed", schedule_geom)
    for i in range(60):
        r = Gtk.ListBoxRow()
        r.add(Gtk.Label(label=f"Row {i}", xalign=0))
        lst.add(r)
        ROWS.append(r)
    scrolled.add(lst)
    track("list", scrolled.get_child())

    win.show_all()
    GLib.timeout_add(400, write_geom)
    GLib.timeout_add(1500, write_geom)
    Gtk.main()


main()
