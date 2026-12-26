"""Local Unix domain socket IPC so Hyprland keybindings & `tandem ctl` can
control the running Tandem Linux desktop app instantaneously."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile
import threading
from typing import Callable


def socket_path() -> Path:
    if sys.platform == "win32":
        runtime = os.environ.get("XDG_RUNTIME_DIR") or os.environ.get("LOCALAPPDATA") or tempfile.gettempdir()
        return Path(runtime) / "tandem-ipc.json"
    runtime = os.environ.get("XDG_RUNTIME_DIR") or f"/tmp/tandem-{os.getuid()}"
    path = Path(runtime) / "tandem.sock"
    # macOS AF_UNIX sun_path is capped at 104 bytes; hash long paths into /tmp.
    if len(str(path).encode("utf-8")) >= 100:
        tag = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
        return Path("/tmp") / f"tnd-{os.getuid()}-{tag}.sock"
    return path


def send_ctl(action: str, payload: dict | None = None, timeout: float = 1.5) -> dict:
    """Send a control command to the running desktop app."""
    path = socket_path()
    if not path.exists():
        return {"ok": False, "error": "Tandem app is not running (start it with: tandem app)"}
    body = {"action": action, **(payload or {})}
    if sys.platform == "win32":
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
            port = int(info["port"])
            body["_token"] = str(info.get("token", ""))
        except Exception as exc:
            return {"ok": False, "error": f"invalid IPC endpoint: {exc}"}
        msg = json.dumps(body) + "\n"
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            try:
                s.connect(("127.0.0.1", port))
                s.sendall(msg.encode("utf-8"))
                data = s.recv(4096)
                return json.loads(data.decode("utf-8")) if data else {"ok": True}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
    msg = json.dumps(body) + "\n"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        try:
            s.connect(str(path))
            s.sendall(msg.encode("utf-8"))
            data = s.recv(4096)
            return json.loads(data.decode("utf-8")) if data else {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


class IPCServer:
    """Lightweight daemon thread accepting newline-delimited JSON commands."""

    def __init__(self, handler: Callable[[dict], dict]) -> None:
        self.handler = handler
        self.path = socket_path()
        self._sock: socket.socket | None = None
        self._token: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                self.path.unlink()
            except OSError:
                pass
        if sys.platform == "win32":
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            self._token = secrets.token_hex(16)
            self.path.write_text(json.dumps({"port": port, "token": self._token}), encoding="utf-8")
        else:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(str(self.path))
            os.chmod(self.path, 0o600)
        s.listen(8)
        s.settimeout(0.5)
        self._sock = s
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, name="tandem-ipc", daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                try:
                    conn.settimeout(1.0)
                    raw = conn.recv(4096).decode("utf-8", "replace").strip()
                    req = json.loads(raw) if raw else {}
                    if self._token is not None:
                        if req.pop("_token", None) != self._token:
                            conn.sendall((json.dumps({"ok": False, "error": "unauthorized"}) + "\n").encode("utf-8"))
                            continue
                    resp = self.handler(req) or {"ok": True}
                    conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                except Exception as exc:
                    try:
                        conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
                    except OSError:
                        pass

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self.path.exists():
            try:
                self.path.unlink()
            except OSError:
                pass
