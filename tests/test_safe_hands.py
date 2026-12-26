"""Taking over, near misses, risky buttons, spoken app names, and the installer."""
import asyncio
import hashlib
import http.server
import io
import math
import tarfile
import threading

import pytest

from tandem.act import DryRunBackend
from tandem.act.aim import nearest_missed
from tandem.act.atspi import Target, placement
from tandem.act.events import OSEvent
from tandem.act.executor import Executor
from tandem.act.interrupt import PointerTravel
from tandem.capture.displays import WindowInfo, parse_hyprland_window, parse_sway_tree
from tandem.clock import SessionClock
from tandem.commands import parse_line
from tandem.pointing import match_name
from tandem.safety.gate import SafetyGate, risky_control
from tandem.types import Frame


# ----------------------------------------------------------- whose hand is it
def shake(hz, reach, seconds=4.0, rate=125):
    """Mouse reports from a hand that oscillates `reach` counts either side of rest."""
    travel, last = PointerTravel(), 0
    for i in range(int(seconds * rate)):
        t = i / rate
        x = round(reach * math.sin(2 * math.pi * hz * t))
        if travel.moved(x - last, 0, t):
            return True
        last = x
    return False


@pytest.mark.parametrize("hz", [4, 6, 8, 12])  # Parkinsonian and essential tremor are 4 to 12 Hz
def test_a_tremor_is_not_taken_for_a_takeover(hz):
    assert not shake(hz, reach=25)


def test_a_real_movement_is():
    travel = PointerTravel()
    assert any(travel.moved(6, 2, i / 125) for i in range(30))  # a quarter of a second of ordinary mousing


def test_taking_over_cuts_off_a_drag_and_lets_go_of_the_button():
    backend = DryRunBackend()
    ex = Executor(backend, SessionClock())
    drag = [OSEvent("mouse_move", 0, 0), OSEvent("mouse_down", 0, 0)]
    drag += [OSEvent("mouse_drag", i, i) for i in range(50)] + [OSEvent("mouse_up", 50, 50)]
    ex.user_took_over = lambda: len(backend.posted) >= 10
    error = asyncio.run(ex.post(drag))
    assert "you took over" in error
    assert backend.posted[-1].kind == "mouse_up" and len(backend.posted) < 15


# --------------------------------------------------------------------- aiming
def row(*names, gap=20):
    return [Target("button", n, 100 + i * (80 + gap), 100, 80, 24) for i, n in enumerate(names)]


def test_near_miss_goes_to_the_only_control_beside_it():
    t = row("Back", "Next")
    assert nearest_missed(t, 140, 94).name == "Back"  # 6 px above it
    assert nearest_missed(t, 140, 110) is None  # a hit stays where the model put it
    assert nearest_missed(t, 140, 70) is None  # too far to tell
    assert nearest_missed(t, 190, 110) is None  # halfway between the two


def test_names_match_the_way_people_say_them():
    t = row("Save", "Save as…", "Don't save", "Sign in to GitHub", "Compose")
    names = lambda said: [x.name for x in match_name(t, said)]
    assert names("save") == ["Save"]
    assert names("the save button") in ([], ["Save"]) and names("save button") == ["Save"]
    assert names("save as") == ["Save as…"]
    assert names("sign in") == ["Sign in to GitHub"]
    assert names("compost") == [] and names("to") == []


@pytest.mark.parametrize("name", ["Send", "Delete account", "Place order", "Pay now", "Empty Trash", "Buy $19.99"])
def test_risky_buttons_are_asked_about(name):
    assert risky_control(name)


@pytest.mark.parametrize("name", ["Save", "Format", "Sign in", "Reply", "How to delete a file on Linux and get it back", ""])
def test_ordinary_ones_are_not(name):
    assert not risky_control(name)


def test_the_gate_looks_at_what_is_under_the_click():
    frame = Frame(b"", 100, 100, 0.0)
    for name, action in [("Delete account", "deny"), ("Next", "allow")]:
        asked = []

        async def confirm(cmd, verdict):
            asked.append(verdict.reason)
            return False

        gate = SafetyGate(None, live=True, confirm=confirm, control_at=lambda cmd, f, name=name: name)
        verdict = asyncio.run(gate.check(parse_line("click 40 50", width=100, height=100), frame))
        assert (verdict.action, bool(asked)) == (action, action == "deny")


# -------------------------------------------------------------------- windows
def test_window_geometry_from_each_compositor():
    hypr = parse_hyprland_window('{"at":[10,20],"size":[300,200],"title":"T","class":"c","pid":7}')
    assert (hypr.x, hypr.y, hypr.w, hypr.h, hypr.pid) == (10, 20, 300, 200, 7)
    assert parse_hyprland_window("{}") is None
    sway = parse_sway_tree(
        '{"nodes":[{"pid":9,"focused":true,"name":"T","app_id":"a","rect":{"x":100,"y":50,"width":400,"height":300},'
        '"window_rect":{"x":2,"y":24,"width":396,"height":274}}],"floating_nodes":[]}'
    )
    assert (sway.x, sway.y, sway.w, sway.h) == (102, 74, 396, 274)


def test_placement_handles_scaling_and_shadows():
    win = WindowInfo(1, "", "", 100, 50, 800, 600)
    assert placement(800, 600, win) == (1.0, 100, 50)
    assert placement(400, 300, win) == (2.0, 100, 50)
    assert placement(1000, 750, win) == (0.8, 100, 50)
    assert placement(852, 652, win) == (1.0, 74, 24)  # GTK counts a 26 px shadow on every side


# ------------------------------------------------------------------ installer
@pytest.fixture
def server():
    """Serves one file, with Range support, and can cut the first answer short."""

    class Handler(http.server.BaseHTTPRequestHandler):
        body, cut, ranges = b"", 0, []

        def do_GET(self):  # noqa: N802
            cls = type(self)
            start = int((self.headers.get("Range") or "bytes=0-")[6:].rstrip("-"))
            cls.ranges.append(start)
            part = cls.body[start:]
            self.send_response(206 if start else 200)
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            self.wfile.write(part[: cls.cut] if cls.cut else part)
            cls.cut = 0

        def log_message(self, *args):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    Handler.url = f"http://127.0.0.1:{httpd.server_port}/f"
    yield Handler
    httpd.shutdown()


def test_download_continues_where_it_was_cut_off(server, tmp_path):
    import httpx
    from tandem.voice_setup import download

    server.body, server.cut = bytes(range(256)) * 20000, 3_000_000
    sha = hashlib.sha256(server.body).hexdigest()
    with pytest.raises(httpx.HTTPError):
        download(server.url, tmp_path / "m", sha, lambda s: None)
    assert not (tmp_path / "m").exists()
    download(server.url, tmp_path / "m", sha, lambda s: None)
    assert (tmp_path / "m").read_bytes() == server.body
    assert server.ranges[1] > 0, "started over instead of continuing"


def test_damaged_download_is_refused_and_not_kept(server, tmp_path):
    from tandem.voice_setup import SetupError, download

    server.body = b"not the model"
    with pytest.raises(SetupError):
        download(server.url, tmp_path / "m", "0" * 64, lambda s: None)
    assert list(tmp_path.iterdir()) == []


def test_unpack_is_all_or_nothing(tmp_path):
    from tandem.voice_setup import MODEL_FILES, unpack

    def archive(files):
        with tarfile.open(tmp_path / "a.tar", "w") as tar:
            for name in files:
                info = tarfile.TarInfo(f"model/{name}")
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
        return tmp_path / "a.tar"

    with pytest.raises(KeyError):
        unpack(archive(MODEL_FILES[:2]), tmp_path / "model")
    assert not (tmp_path / "model").exists()
    unpack(archive([*MODEL_FILES, "../evil"]), tmp_path / "model")
    assert sorted(p.name for p in (tmp_path / "model").iterdir()) == sorted(MODEL_FILES)


def test_autostart_needs_offline_speech_and_can_be_undone(monkeypatch):
    from tandem import voice_setup

    said = []
    monkeypatch.setattr(voice_setup.ParakeetLocalTranscription, "is_available", classmethod(lambda cls: False))
    with pytest.raises(voice_setup.SetupError):
        voice_setup.set_autostart(True, said.append)
    assert not voice_setup.autostart_file().exists()
    monkeypatch.setattr(voice_setup.ParakeetLocalTranscription, "is_available", classmethod(lambda cls: True))
    voice_setup.set_autostart(True, said.append)
    content = voice_setup.autostart_file().read_text()
    assert all(tok in content for tok in ("app", "--tray", "--asleep"))
    voice_setup.set_autostart(False, said.append)
    assert not voice_setup.autostart_file().exists()
