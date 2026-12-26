"""Unit tests for macOS AXUIElement control-tree reading and refinding."""
from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace

from tandem.act import ax_darwin
from tandem.capture.displays import WindowInfo
from tandem.types import DisplayGeometry


@dataclass
class FakeAXNode:
    attrs: dict = field(default_factory=dict)
    settable: dict = field(default_factory=dict)


class FakeAS:
    kAXValueCGPointType = 1
    kAXValueCGSizeType = 2

    def __init__(self, app_node: FakeAXNode, trusted: bool = True):
        self.app_node = app_node
        self.trusted = trusted
        self.set_calls: list[tuple[FakeAXNode, str, object]] = []

    def AXIsProcessTrusted(self) -> bool:
        return self.trusted

    def AXUIElementCreateApplication(self, pid: int) -> FakeAXNode:
        return self.app_node

    def AXUIElementSetAttributeValue(self, elem: FakeAXNode, attr: str, value: object) -> int:
        self.set_calls.append((elem, attr, value))
        elem.attrs[attr] = value
        return 0

    def AXUIElementCopyAttributeValue(self, elem: FakeAXNode, attr: str, _unused):
        if attr in elem.attrs:
            return 0, elem.attrs[attr]
        return -25212, None

    def AXUIElementIsAttributeSettable(self, elem: FakeAXNode, attr: str, _unused):
        if attr in elem.settable:
            return 0, elem.settable[attr]
        return 0, True

    def AXValueGetValue(self, val, typ: int, _unused):
        if typ == self.kAXValueCGPointType and isinstance(val, tuple) and len(val) == 2:
            return True, SimpleNamespace(x=val[0], y=val[1])
        if typ == self.kAXValueCGSizeType and isinstance(val, tuple) and len(val) == 2:
            return True, SimpleNamespace(width=val[0], height=val[1])
        return False, None


WIN = WindowInfo(pid=42, title="Settings", app="Browser", x=100, y=50, w=800, h=600)
DISPLAY = DisplayGeometry(display_id=1, x=0, y=0, width_pt=1440, height_pt=900, scale=2.0, is_main=True)


def test_read_window_extracts_controls_and_preserves_privacy(monkeypatch):
    monkeypatch.setattr(ax_darwin, "list_displays", lambda: [DISPLAY])

    save_btn = FakeAXNode({
        "AXRole": "AXButton", "AXTitle": "Save", "AXEnabled": True,
        "AXPosition": (120, 80), "AXSize": (80, 30),
    })
    checkbox = FakeAXNode({
        "AXRole": "AXCheckBox", "AXTitle": "Dark mode", "AXEnabled": True, "AXValue": 1,
        "AXPosition": (120, 130), "AXSize": (120, 22),
    })
    tab = FakeAXNode({
        "AXRole": "AXRadioButton", "AXSubrole": "AXTabButton", "AXTitle": "General", "AXEnabled": True, "AXValue": 0,
        "AXPosition": (220, 80), "AXSize": (90, 28),
    })
    popup = FakeAXNode({
        "AXRole": "AXPopUpButton", "AXTitle": "Language", "AXEnabled": True,
        "AXPosition": (120, 170), "AXSize": (140, 26),
    })
    # Typed secrets in AXTextField / AXSecureTextField MUST NEVER leak into Target.name!
    text_field = FakeAXNode({
        "AXRole": "AXTextField", "AXPlaceholderValue": "Email", "AXValue": "secret@example.com",
        "AXEnabled": True, "AXFocused": True,
        "AXPosition": (120, 210), "AXSize": (220, 28),
    })
    pw_field = FakeAXNode({
        "AXRole": "AXSecureTextField", "AXDescription": "Password", "AXValue": "hunter2",
        "AXNumberOfCharacters": 7, "AXEnabled": True, "AXFocused": False,
        "AXPosition": (120, 250), "AXSize": (220, 28),
    })
    # Link whose label lives on a nested AXStaticText child (Chrome/Electron pattern)
    link_child = FakeAXNode({"AXRole": "AXStaticText", "AXValue": "Learn more"})
    link = FakeAXNode({
        "AXRole": "AXLink", "AXEnabled": True, "AXChildren": [link_child],
        "AXPosition": (120, 300), "AXSize": (100, 20),
    })
    # Disabled and hidden elements must be ignored
    disabled = FakeAXNode({
        "AXRole": "AXButton", "AXTitle": "Disabled", "AXEnabled": False,
        "AXPosition": (320, 80), "AXSize": (80, 30),
    })
    hidden = FakeAXNode({
        "AXRole": "AXButton", "AXTitle": "Ghost", "AXEnabled": True, "AXHidden": True,
        "AXPosition": (420, 80), "AXSize": (80, 30),
    })

    window_node = FakeAXNode({
        "AXRole": "AXWindow", "AXTitle": "Settings",
        "AXChildren": [save_btn, checkbox, tab, popup, text_field, pw_field, link, disabled, hidden],
    })
    app_node = FakeAXNode({"AXFocusedWindow": window_node})
    fake_as = FakeAS(app_node)

    reading = ax_darwin.read_window(WIN, _as_mod=fake_as)
    assert reading.problem == ""
    by_name = {t.name: t for t in reading.targets}

    assert set(by_name) == {"Save", "Dark mode", "General", "Language", "Email", "Password", "Learn more"}
    assert by_name["Save"].role == "button"
    assert by_name["Dark mode"].role == "check box" and by_name["Dark mode"].ticked is True
    assert by_name["General"].role == "page tab"
    assert by_name["Language"].role == "combo box" and by_name["Language"].read_only is True
    assert by_name["Email"].role == "entry" and by_name["Email"].focused is True and by_name["Email"].empty is False
    assert "secret@example.com" not in str(reading.targets)
    assert "hunter2" not in str(reading.targets)
    assert by_name["Learn more"].role == "link"

    # Chromium/Electron accessibility wake-up attribute was requested on the app
    woke = {attr for _, attr, val in fake_as.set_calls if val is True}
    assert "AXManualAccessibility" in woke


def test_read_window_reports_missing_accessibility_permission():
    fake_as = FakeAS(FakeAXNode(), trusted=False)
    reading = ax_darwin.read_window(WIN, _as_mod=fake_as)
    assert reading.targets == []
    assert "Accessibility permission" in reading.problem


def test_still_there_follows_moved_control_and_rejects_gone_or_renamed(monkeypatch):
    monkeypatch.setattr(ax_darwin, "list_displays", lambda: [DISPLAY])

    btn = FakeAXNode({
        "AXRole": "AXButton", "AXTitle": "Submit", "AXEnabled": True,
        "AXPosition": (140, 100), "AXSize": (90, 30),
    })
    app_node = FakeAXNode({"AXFocusedWindow": FakeAXNode({"AXRole": "AXWindow", "AXChildren": [btn]})})
    fake_as = FakeAS(app_node)

    reading = ax_darwin.read_window(WIN, _as_mod=fake_as)
    (target,) = reading.targets
    assert (target.x, target.y) == (140, 100)

    # Control moves inside the window -> still_there tracks its new position
    btn.attrs["AXPosition"] = (200, 160)
    moved = ax_darwin.still_there(target, WIN, _as_mod=fake_as)
    assert moved is not None and (moved.x, moved.y) == (200, 160)

    # Control gets renamed -> refused
    btn.attrs["AXTitle"] = "Delete Everything"
    assert ax_darwin.still_there(target, WIN, _as_mod=fake_as) is None

    # Control gets disabled -> refused
    btn.attrs["AXTitle"] = "Submit"
    btn.attrs["AXEnabled"] = False
    assert ax_darwin.still_there(target, WIN, _as_mod=fake_as) is None
