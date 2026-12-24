"""Private desktop sessions for the Tandem e2e rig (container only).

A Session owns one throwaway desktop: its own D-Bus session bus, its own
AT-SPI bus with org.a11y.Status.IsEnabled=true, and either Xvfb+openbox
(mode "x11") or headless sway (mode "sway"). Fixture apps launched through
Session.launch() see only this desktop, never any host display.

Realism rules, enforced here and in run.sh/inner.sh:
  * no /dev/uinput (inner.sh refuses to start if it exists),
  * no --device / --privileged / host sockets (run.sh never passes them),
  * Chromium starts with NO accessibility flags so the wake-the-tree path
    stays under test; CHROME_HEADLESS and NO_AT_BRIDGE are scrubbed.
"""

import itertools
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

E2E_DIR = Path(__file__).resolve().parent
FIXTURES_DIR = E2E_DIR / "fixtures"
LOG_DIR = Path(os.environ.get("TANDEM_E2E_LOG_DIR", ""))
if not str(LOG_DIR):
    LOG_DIR = Path(tempfile.mkdtemp(prefix="tandem-e2e-"))
LOG_DIR.mkdir(parents=True, exist_ok=True)

KINDS = ("gtk3", "gtk4", "qt", "chromium")
DEFAULT_POS = (150, 100)
GEOM_CORE = {"btn-01", "text-field", "checkbox", "delayed-btn", "row-00"}


class RigError(RuntimeError):
    pass


def _run(cmd, env=None, timeout=30, check=True, capture=True):
    try:
        proc = subprocess.run(
            cmd, env=env, timeout=timeout,
            capture_output=capture, text=True,
        )
    except subprocess.TimeoutExpired as exc:
        raise RigError(f"timed out after {timeout}s: {' '.join(cmd)}") from exc
    if check and proc.returncode != 0:
        raise RigError(
            f"{' '.join(cmd)} exited {proc.returncode}: {proc.stderr.strip()}")
    return proc


def _poll(deadline, interval=0.1):
    while True:
        yield
        if time.monotonic() >= deadline:
            return
        time.sleep(interval)


def _which(*names):
    """First executable found; absolute-path candidates allowed."""
    for name in names:
        path = shutil.which(name)
        if path:
            return path
    raise RigError(f"none of {', '.join(names)} found on PATH")


def _chrome_offset(snapshot, client=None):
    """Viewport-to-client translation from the page's __window entry.

    client() is the window size the compositor reports. On Wayland the page's
    outer size also counts the shadow Chromium draws around itself, which is
    not part of the window, so the compositor's figure wins.
    """
    try:
        outer_w, outer_h, inner_w, inner_h = snapshot.get("__window", [])
    except (TypeError, ValueError):
        return (0, 0)
    if client is not None:
        outer_w, outer_h = client()  # asked each time: it settles late
    # Side borders are symmetric; the bottom border matches them, so only
    # the remainder of the vertical gap is top chrome (tabs + toolbar).
    dx = round((outer_w - inner_w) / 2)
    dy = (outer_h - inner_h) - round((outer_w - inner_w) / 2)
    return (dx, dy)


class _LogHandler(BaseHTTPRequestHandler):
    server_version = "TandemE2E/1"

    def log_message(self, *args):
        pass

    def _send(self, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/":
            self._send(self.server.page_html, "text/html")
        elif route == "/geom":
            with self.server.lock:
                snap = self.server.geom_snapshot
            self._send(json.dumps(snap))
        elif route == "/health":
            self._send("ok", "text/plain")
        else:
            self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        if urlsplit(self.path).path == "/log":
            line = body.decode().strip()
            with self.server.lock:
                # Report clicks in client-area coords like the native
                # fixtures: the page only knows viewport coords.
                try:
                    event = json.loads(line)
                except ValueError:
                    event = None
                if (isinstance(event, dict)
                        and isinstance(event.get("x"), (int, float))
                        and isinstance(event.get("y"), (int, float))):
                    dx, dy = _chrome_offset(self.server.geom_snapshot,
                                            self.server.client)
                    event["x"] = round(event["x"] + dx)
                    event["y"] = round(event["y"] + dy)
                    line = json.dumps(event)
                with open(self.server.log_path, "a") as fh:
                    fh.write(line + "\n")
                    fh.flush()
            self._send("{}")
        elif urlsplit(self.path).path == "/geom":
            try:
                snap = json.loads(body.decode())
            except ValueError:
                self.send_error(400)
                return
            with self.server.lock:
                self.server.geom_snapshot = snap
            self._send("{}")
        else:
            self.send_error(404)


class LogServer:
    """Loopback HTTP helper for the Chromium fixture.

    The page is a real page in real Chromium; it just cannot append to a
    file, so it POSTs each event line here and the server appends it to the
    same JSONL log the native fixtures write. It also serves the page and
    holds the latest client-rect snapshot the page reports.
    """

    def __init__(self, log_path, page_path):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _LogHandler)
        # Handler reads mutable state off the server object.
        self.httpd.lock = threading.Lock()
        self.httpd.geom_snapshot = {}
        self.httpd.client = None
        self.httpd.log_path = str(log_path)
        self.httpd.page_html = Path(page_path).read_bytes()
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/"

    def start(self):
        self.thread.start()
        deadline = time.monotonic() + 5
        for _ in _poll(deadline, 0.05):
            try:
                with socket.create_connection(("127.0.0.1", self.port),
                                              timeout=1):
                    return
            except OSError:
                continue
        raise RigError("log server never accepted connections")

    @property
    def snapshot(self):
        with self.httpd.lock:
            snap = dict(self.httpd.geom_snapshot)
        dx, dy = _chrome_offset(snap, self.httpd.client)
        shifted = {}
        for wid, rect in snap.items():
            if wid == "__window":
                shifted[wid] = rect
                continue
            x, y, w, h = rect
            shifted[wid] = [x + dx, y + dy, w, h]
        return shifted

    def close(self):
        self.httpd.shutdown()
        self.thread.join(timeout=5)
        self.httpd.server_close()


class App:
    """One running fixture app. Created by Session.launch(), not directly."""

    def __init__(self, kind, proc, window_id, log_path, geom_path,
                 session, server=None):
        self.kind = kind
        self.proc = proc
        self.window_id = window_id
        self.log_path = Path(log_path)
        self.geom_path = Path(geom_path)
        self.session = session
        self.server = server

    def __repr__(self):
        return (f"App({self.kind} pid={self.pid} "
                f"window={self.window_id})")

    @property
    def pid(self):
        return self.proc.pid

    def log(self):
        """Parsed event lines so far (list of dicts, in file order)."""
        if not self.log_path.exists():
            return []
        text = self.log_path.read_text()
        events = []
        for line in text.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except ValueError:
                continue  # torn write mid-flush; next call re-reads
        return events

    def geom(self):
        """Widget id -> [x, y, w, h] in client-area coordinates."""
        if self.server is not None:
            return self.server.snapshot
        for _ in range(5):
            try:
                return json.loads(self.geom_path.read_text())
            except (OSError, ValueError):
                time.sleep(0.05)
        return {}

    def wait_for(self, predicate, timeout=5.0):
        """Poll predicate() until truthy; return its value or raise."""
        deadline = time.monotonic() + timeout
        last = None
        for _ in _poll(deadline, 0.05):
            last = predicate()
            if last:
                return last
            if self.proc.poll() is not None:
                raise RigError(
                    f"{self.kind} exited ({self.proc.returncode}) while "
                    f"waiting; stderr tail: {self._stderr_tail()}")
        raise TimeoutError(
            f"{self.kind}: condition not met within {timeout}s")

    def window_pos(self):
        """Client-area top-left in screen coordinates, (x, y)."""
        return self.session.window_pos(self.window_id)

    def move(self, x, y):
        """Move the window so its client area lands near (x, y)."""
        self.session.move_window(self.window_id, x, y)
        actual = self.window_pos()
        if abs(actual[0] - x) > 50 or abs(actual[1] - y) > 50:
            raise RigError(
                f"{self.kind}: move to {(x, y)} landed at {actual}")

    def _stderr_tail(self):
        try:
            lines = self.session.child_stderr(self).read_text().splitlines()
        except OSError:
            return "<no stderr>"
        return "\n".join(lines[-15:])

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.server is not None:
            self.server.close()
            self.server = None


class Session:
    """One throwaway desktop. Use as a context manager or start/stop."""

    def __init__(self, mode="x11"):
        if mode not in ("x11", "sway"):
            raise RigError(f"unknown session mode {mode!r}")
        self.mode = mode
        self.tmpdir = None
        self.env = None
        self._procs = []  # session daemons, oldest first
        self._dbus_pid = None
        self._counter = itertools.count()
        self._floated = set()
        self._stderr_files = {}
        self._injector = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    # -- lifecycle ----------------------------------------------------

    def start(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="tandem-e2e-"))
        run = self.tmpdir / "run"
        run.mkdir(mode=0o700)

        self.env = dict(os.environ)
        self.env["XDG_RUNTIME_DIR"] = str(run)
        for var in ("NO_AT_BRIDGE", "CHROME_HEADLESS", "WAYLAND_DISPLAY",
                    "DISPLAY", "QT_QPA_PLATFORM", "GDK_BACKEND",
                    "SWAYSOCK", "XDG_SESSION_TYPE"):
            self.env.pop(var, None)

        self._start_dbus()
        self._start_atspi()
        if self.mode == "x11":
            self._start_x11()
        else:
            self._start_sway()
        self.ensure_a11y()

    def wlr(self, script):
        """Feed wl-inject commands to the session's persistent injector.

        The injector stays alive for the whole session on purpose: each
        one-shot connection's disconnect races the next connection's
        enter, randomly dropping clicks.
        """
        if self.mode != "sway":
            raise RigError("wlr() needs the sway session")
        if self._injector is not None and self._injector.poll() is not None:
            raise RigError("wl-inject died mid-session; see "
                           "session-wl-inject.stderr.log")
        if self._injector is None:
            err_path = LOG_DIR / "session-wl-inject.stderr.log"
            err_fh = open(err_path, "w")
            self._injector = subprocess.Popen(
                ["wl-inject"], env=self.env, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=err_fh, text=True,
                bufsize=1)
            # The first commands would race device creation; wait until
            # the seat lists the virtual pointer.
            deadline = time.monotonic() + 10
            for _ in _poll(deadline, 0.1):
                if self._injector.poll() is not None:
                    raise RigError("wl-inject exited during startup; see "
                                   "session-wl-inject.stderr.log")
                try:
                    inputs = json.loads(_run(["swaymsg", "-t", "get_inputs"],
                                             env=self.env).stdout)
                except (RigError, ValueError):
                    continue
                if any("virtual_pointer" in i.get("identifier", "")
                       for i in inputs):
                    break
            else:
                raise RigError("virtual pointer never attached to the seat")
        try:
            self._injector.stdin.write(script)
            if not script.endswith("\n"):
                self._injector.stdin.write("\n")
            self._injector.stdin.flush()
        except BrokenPipeError as exc:
            raise RigError("wl-inject died mid-session; see "
                           "session-wl-inject.stderr.log") from exc

    def stop(self):
        if self._injector is not None and self._injector.poll() is None:
            try:
                self._injector.stdin.close()
                self._injector.wait(timeout=5)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self._injector.kill()
            self._injector = None
        for proc in reversed(self._procs):
            if proc.poll() is None:
                proc.terminate()
        deadline = time.monotonic() + 5
        for proc in reversed(self._procs):
            remaining = max(0.1, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._procs = []
        if self._dbus_pid is not None:
            try:
                os.kill(self._dbus_pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            self._dbus_pid = None
        if self.tmpdir is not None:
            shutil.rmtree(self.tmpdir, ignore_errors=True)
            self.tmpdir = None

    def _spawn(self, cmd, name, extra_env=None):
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        err_path = LOG_DIR / f"session-{name}.stderr.log"
        err_fh = open(err_path, "w")
        proc = subprocess.Popen(cmd, env=env, stdout=err_fh,
                                stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL,
                                start_new_session=True)
        self._procs.append(proc)
        return proc

    def _start_dbus(self):
        out = _run(["dbus-daemon", "--session", "--fork",
                    "--print-address=1", "--print-pid=1"], env=self.env)
        lines = out.stdout.split()
        if len(lines) < 2:
            raise RigError(f"dbus-daemon printed {out.stdout!r}")
        self.env["DBUS_SESSION_BUS_ADDRESS"] = lines[0]
        try:
            self._dbus_pid = int(lines[1])
        except ValueError as exc:
            raise RigError(f"bad dbus pid {lines[1]!r}") from exc

    def _start_atspi(self):
        launcher = _which("at-spi-bus-launcher",
                          "/usr/libexec/at-spi-bus-launcher")
        self._spawn([launcher, "--launch-immediately"], "atspi")

    def ensure_a11y(self, timeout=15):
        """Wait for org.a11y.Bus, set IsEnabled=true, verify it stuck."""
        base = ["gdbus", "call", "--session", "--dest", "org.a11y.Bus",
                "--object-path", "/org/a11y/bus"]
        deadline = time.monotonic() + timeout
        for _ in _poll(deadline, 0.1):
            proc = _run(base + ["--method",
                                "org.freedesktop.DBus.Properties.Get",
                                "org.a11y.Status", "IsEnabled"],
                        env=self.env, check=False)
            if proc.returncode == 0:
                break
        else:
            raise RigError("org.a11y.Bus never appeared on the session bus")
        _run(base + ["--method", "org.freedesktop.DBus.Properties.Set",
                     "org.a11y.Status", "IsEnabled", "<true>"],
             env=self.env)
        proc = _run(base + ["--method",
                            "org.freedesktop.DBus.Properties.Get",
                            "org.a11y.Status", "IsEnabled"],
                    env=self.env)
        if "true" not in proc.stdout:
            raise RigError(f"IsEnabled did not stick: {proc.stdout!r}")

    def _start_x11(self):
        self.env["DISPLAY"] = ":99"
        self.env["XDG_SESSION_TYPE"] = "x11"
        self.env["QT_QPA_PLATFORM"] = "xcb"
        self.env["GDK_BACKEND"] = "x11"
        self._spawn(["Xvfb", ":99", "-screen", "0", "1920x1080x24",
                     "-nolisten", "tcp"], "xvfb")
        deadline = time.monotonic() + 20
        for _ in _poll(deadline, 0.1):
            proc = _run(["xdotool", "getdisplaygeometry"], env=self.env,
                        check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                break
        else:
            raise RigError("Xvfb never answered xdotool")
        proc = self._spawn(["openbox"], "openbox")
        time.sleep(1.0)
        if proc.poll() is not None:
            raise RigError("openbox exited during startup")

    def _start_sway(self):
        self.env["XDG_SESSION_TYPE"] = "wayland"
        self.env["QT_QPA_PLATFORM"] = "wayland"
        self.env["GDK_BACKEND"] = "wayland"
        self.env["WLR_BACKENDS"] = "headless"
        self.env["WLR_RENDERER"] = "pixman"
        self.env["WLR_LIBINPUT_NO_DEVICES"] = "1"
        conf = self.tmpdir / "sway.conf"
        conf.write_text("output HEADLESS-1 mode 1920x1080\n"
                        "font pango:DejaVu Sans 8\n"
                        "bar { mode hide; }\n")
        self._spawn(["sway", "-c", str(conf)], "sway")
        run = Path(self.env["XDG_RUNTIME_DIR"])
        deadline = time.monotonic() + 20
        for _ in _poll(deadline, 0.2):
            socks = sorted(run.glob("sway-ipc.*.sock"))
            if socks:
                self.env["SWAYSOCK"] = str(socks[0])
                proc = _run(["swaymsg", "-t", "get_outputs"], env=self.env,
                            check=False)
                if proc.returncode == 0:
                    wl = sorted(p for p in run.glob("wayland-*")
                                if not p.name.endswith(".lock"))
                    self.env["WAYLAND_DISPLAY"] = (
                        wl[0].name if wl else "wayland-1")
                    return
            if self._procs[-1].poll() is not None:
                raise RigError("sway exited during startup")
        raise RigError("sway never produced a working SWAYSOCK")

    # -- launching fixtures --------------------------------------------

    def launch(self, kind, *, pos=DEFAULT_POS):
        """Start one fixture app, wait until it is mapped and laid out."""
        if kind not in KINDS:
            raise RigError(f"unknown fixture {kind!r} (want one of {KINDS})")
        if self.env is None:
            raise RigError("session not started")
        n = next(self._counter)
        log_path = LOG_DIR / f"{kind}-{n}.jsonl"
        geom_path = LOG_DIR / f"{kind}-{n}.geom.json"
        err_path = LOG_DIR / f"{kind}-{n}.stderr.log"

        env = dict(self.env)
        env["TANDEM_E2E_LOG"] = str(log_path)
        env["TANDEM_E2E_GEOM"] = str(geom_path)
        env["TANDEM_E2E_APP"] = kind
        env["TANDEM_E2E_POS"] = f"{pos[0]},{pos[1]}"

        server = None
        if kind == "chromium":
            server = LogServer(log_path, FIXTURES_DIR / "page.html")
            server.start()
            profile = self.tmpdir / f"chromium-profile-{n}"
            browser = _which("chromium", "chromium-browser")
            cmd = [browser,
                   "--no-first-run", "--no-default-browser-check",
                   "--disable-dev-shm-usage", "--no-sandbox",
                   "--disable-extensions", "--disable-background-mode",
                   f"--window-size=760,600",
                   f"--window-position={pos[0]},{pos[1]}",
                   f"--user-data-dir={profile}",
                   f"{server.url}?app={kind}"]
        else:
            script = {"gtk3": "gtk3.py", "gtk4": "gtk4.py",
                      "qt": "qt.py"}[kind]
            cmd = [sys.executable, str(FIXTURES_DIR / script)]

        with open(err_path, "w") as err_fh:
            proc = subprocess.Popen(cmd, env=env, stdout=err_fh,
                                    stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL,
                                    start_new_session=True)
        try:
            window_id = self._wait_window(kind, proc)
        except Exception:
            if server is not None:
                server.close()
            if proc.poll() is None:
                proc.kill()
            raise
        app = App(kind, proc, window_id, log_path, geom_path, self,
                  server=server)
        self._stderr_files[id(app)] = err_path
        app.move(*pos)
        if app.window_pos() == (0, 0):
            raise RigError(f"{kind}: window stuck at origin")
        if self.mode == "sway" and server is not None:
            server.httpd.client = lambda: self._sway_size(window_id)
        self.ensure_a11y(timeout=5)
        try:
            app.wait_for(lambda: GEOM_CORE <= set(app.geom()), timeout=20)
        except Exception:
            app.close()
            raise RigError(f"{kind}: fixture never laid out "
                           f"(geom keys: {sorted(app.geom())})")
        if kind == "chromium":
            try:
                self._wait_chrome_stable(app, timeout=15)
            except Exception:
                app.close()
                raise
        if self.mode == "sway":
            self._wait_sway_stable(app, pos)
        return app

    def _wait_sway_stable(self, app, pos, timeout=15):
        """Wait until the window has its size and the app has drawn at that size.

        A slow app can answer Sway's first, tiled size after the window was
        floated, and then stays that big with controls off the screen.
        """
        last = None
        for _ in _poll(time.monotonic() + timeout, 0.25):
            now = (self._sway_size(app.window_id), app.window_pos(), app.geom())
            width = now[0][0]
            if abs(width - 760) > 8:
                self._floated.discard(app.window_id)
                app.move(*pos)
            elif now == last and all(g[0] + g[2] <= width for w, g in now[2].items() if w in GEOM_CORE):
                return
            last = now
        app.close()
        raise RigError(f"{app.kind}: window never settled (last: {last})")

    def _wait_chrome_stable(self, app, timeout=15, steady=1.5):
        """Wait until the browser chrome stops resizing the viewport.

        Fresh-profile Chromium grows async UI (bookmark/infobars) about a
        second after first paint; clicks aimed before it settles miss.
        """
        deadline = time.monotonic() + timeout
        last_key = None
        steady_since = time.monotonic()
        for _ in _poll(deadline, 0.25):
            key = tuple(app.server.snapshot.get("__window", []))
            now = time.monotonic()
            if key and key == last_key:
                if now - steady_since >= steady:
                    return
            else:
                last_key = key
                steady_since = now
        raise RigError("chromium: viewport never settled "
                       f"(last __window: {list(last_key)})")

    def child_stderr(self, app):
        return self._stderr_files.get(id(app), Path("/dev/null"))

    # -- windows --------------------------------------------------------

    def _wait_window(self, kind, proc, timeout=25):
        deadline = time.monotonic() + timeout
        for _ in _poll(deadline, 0.2):
            if proc.poll() is not None:
                raise RigError(f"{kind} exited ({proc.returncode}) before "
                               f"mapping a window")
            try:
                if self.mode == "x11":
                    return self._find_x11_window(kind, proc.pid)
                return self._find_sway_window(kind, proc.pid)
            except RigError:
                continue
        raise RigError(f"{kind}: no window appeared within {timeout}s")

    def _find_x11_window(self, kind, pid):
        proc = _run(["xdotool", "search", "--onlyvisible", "--pid",
                     str(pid)], env=self.env, check=False)
        ids = [i for i in proc.stdout.split() if i.strip()]
        if not ids and kind == "chromium":
            # Regex on purpose: the class is Chromium/chromium-browser
            # depending on the distributor.
            proc = _run(["xdotool", "search", "--onlyvisible", "--class",
                         "hromium"], env=self.env, check=False)
            ids = [i for i in proc.stdout.split() if i.strip()]
        if not ids:
            raise RigError("no visible window yet")
        return ids[0]

    def _sway_tree(self):
        proc = _run(["swaymsg", "-t", "get_tree"], env=self.env)
        return json.loads(proc.stdout)

    def _sway_nodes(self, tree):
        stack = [tree]
        while stack:
            node = stack.pop()
            yield node
            stack.extend(node.get("nodes", []))
            stack.extend(node.get("floating_nodes", []))

    def _find_sway_window(self, kind, pid):
        for node in self._sway_nodes(self._sway_tree()):
            if node.get("pid") == pid and node.get("visible"):
                return str(node["id"])
        if kind == "chromium":
            for node in self._sway_nodes(self._sway_tree()):
                if node.get("app_id") == "chromium" and node.get("visible"):
                    return str(node["id"])
        raise RigError("no visible node yet")

    def window_pos(self, window_id):
        if self.mode == "x11":
            proc = _run(["xdotool", "getwindowgeometry", "--shell",
                         str(window_id)], env=self.env)
            vals = {}
            for line in proc.stdout.splitlines():
                if "=" in line:
                    key, _, val = line.partition("=")
                    vals[key.strip()] = val.strip()
            return (int(vals["X"]), int(vals["Y"]))
        for node in self._sway_nodes(self._sway_tree()):
            if str(node.get("id")) == str(window_id):
                rect = node["rect"]
                # Content starts at window_rect inside the frame rect
                # (borders; the titlebar sits above rect, not inside it).
                wrect = node.get("window_rect") or {"x": 0, "y": 0}
                return (int(rect["x"] + wrect["x"]),
                        int(rect["y"] + wrect["y"]))
        raise RigError(f"sway node {window_id} vanished")

    def _sway_size(self, window_id):
        for node in self._sway_nodes(self._sway_tree()):
            if str(node.get("id")) == str(window_id):
                return (node["rect"]["width"], node["rect"]["height"])
        raise RigError(f"sway node {window_id} vanished")

    def move_window(self, window_id, x, y):
        if self.mode == "x11":
            # windowmove aims the frame while window_pos reads the client
            # area, so re-aim by the miss until the client lands exact.
            tx, ty = x, y
            for _ in range(3):
                _run(["xdotool", "windowmove", "--sync", str(window_id),
                      str(tx), str(ty)], env=self.env)
                px, py = self.window_pos(window_id)
                if (px, py) == (x, y):
                    break
                tx += x - px
                ty += y - py
        else:
            # move aims the frame while window_pos reads the content, so
            # re-aim by the miss like the X11 branch.
            # Sway may have tiled the window first, and it keeps that size.
            size = [] if window_id in self._floated else ["resize", "set", "760", "600,"]
            self._floated.add(window_id)
            tx, ty = x, y
            for _ in range(3):
                _run(["swaymsg", f"[con_id={window_id}]", "floating",
                      "enable,", *size, "move", "position", str(tx), str(ty)],
                     env=self.env)
                size = []
                px, py = self.window_pos(window_id)
                if (px, py) == (x, y):
                    break
                tx += x - px
                ty += y - py
