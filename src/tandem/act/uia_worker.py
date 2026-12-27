"""Job-Object-supervised out-of-process Windows UIA worker (`1.1 s` watchdog).

Hung COM / Chromium / Electron UI Automation trees can stall `IUIAutomation`
calls for 10+ seconds inside an in-process thread. Running the tree read in a
dedicated child process attached to a Win32 Job Object (`KILL_ON_JOB_CLOSE`)
guarantees:
- Any read exceeding `timeout_s` (default `1.1 s`) kills the worker cleanly
  (`TerminateJobObject` / `proc.kill()`), respawns a fresh worker on the next
  request, and returns an empty `Reading` instead of freezing Tandem.
- If Tandem exits or crashes, Windows automatically terminates the worker.

Can also be executed directly as `python -m tandem.act.uia_worker`.
"""
from __future__ import annotations

import ctypes
import json
import queue
import subprocess
import sys
import threading
from typing import Any

from ..capture.displays import WindowInfo

DEFAULT_TIMEOUT_S = 1.1


def _attach_win32_job(pid: int) -> Any | None:
    if sys.platform != "win32":
        return None
    try:
        from ..model_setup import _attach_win32_kill_job

        return _attach_win32_kill_job(pid)
    except Exception:
        return None


def _terminate_win32_job(job: Any) -> None:
    if job is None or sys.platform != "win32":
        return
    try:
        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        k32.TerminateJobObject(job, 1)
        k32.CloseHandle(job)
    except Exception:
        pass


class SupervisedUIAWorker:
    """Persistent out-of-process worker with strict watchdog kill-and-respawn."""

    def __init__(
        self,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        worker_cmd: list[str] | None = None,
    ) -> None:
        self.timeout_s = max(0.1, float(timeout_s))
        self._worker_cmd = worker_cmd or [sys.executable, "-m", "tandem.act.uia_worker"]
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._job: Any = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self.restarts: int = 0
        self.timeouts: int = 0

    def _spawn(self) -> None:
        self._kill()
        self._lines = queue.Queue()
        self._proc = subprocess.Popen(
            self._worker_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self._job = _attach_win32_job(self._proc.pid)
        proc = self._proc
        q = self._lines

        def _read_stdout() -> None:
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    q.put(line)
            except Exception:
                pass
            finally:
                q.put(None)

        self._reader = threading.Thread(target=_read_stdout, name="tandem-uia-worker-io", daemon=True)
        self._reader.start()

    def _kill(self) -> None:
        proc, self._proc = self._proc, None
        job, self._job = self._job, None
        if job is not None:
            _terminate_win32_job(job)
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def _ensure(self) -> None:
        if self._proc is None or self._proc.poll() is not None:
            self._spawn()

    def request(self, payload: dict[str, Any], *, timeout_s: float | None = None) -> dict[str, Any] | None:
        """Send one JSON-RPC request; kill & mark for respawn on timeout or broken pipe."""
        wait = self.timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        with self._lock:
            self._ensure()
            assert self._proc is not None and self._proc.stdin is not None
            try:
                self._proc.stdin.write(json.dumps(payload) + "\n")
                self._proc.stdin.flush()
            except Exception:
                self.restarts += 1
                self._kill()
                return None
            try:
                raw = self._lines.get(timeout=wait)
            except queue.Empty:
                self.timeouts += 1
                self.restarts += 1
                self._kill()
                return None
            if raw is None:
                self.restarts += 1
                self._kill()
                return None
            try:
                return json.loads(raw)
            except Exception:
                self.restarts += 1
                self._kill()
                return None

    def read_window(self, win: WindowInfo, *, budget_s: float = 0.6) -> list[Any]:
        from .atspi import Target

        resp = self.request(
            {
                "op": "read_window",
                "win": {
                    "pid": win.pid,
                    "app": win.app,
                    "title": win.title,
                    "x": win.x,
                    "y": win.y,
                    "w": win.w,
                    "h": win.h,
                },
                "budget_s": budget_s,
            },
            timeout_s=max(self.timeout_s, budget_s + 0.5),
        )
        if not resp or not resp.get("ok"):
            return []
        out: list[Target] = []
        for item in resp.get("targets") or ():
            out.append(
                Target(
                    role=str(item["role"]),
                    name=str(item["name"]),
                    x=float(item["x"]),
                    y=float(item["y"]),
                    w=float(item["w"]),
                    h=float(item["h"]),
                    read_only=bool(item.get("read_only", False)),
                    ticked=item.get("ticked"),
                    focused=bool(item.get("focused", False)),
                    empty=bool(item.get("empty", False)),
                )
            )
        return out

    def close(self) -> None:
        with self._lock:
            self._kill()


def _serve_stdio() -> int:
    """Child-process JSON-RPC loop reading one UIA request per stdin line."""
    from .uia_win32 import read_window

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            op = req.get("op")
            if op == "ping":
                sys.stdout.write(json.dumps({"ok": True, "pong": True}) + "\n")
                sys.stdout.flush()
                continue
            if op == "read_window":
                w = req["win"]
                win = WindowInfo(
                    pid=int(w["pid"]),
                    app=str(w["app"]),
                    title=str(w["title"]),
                    x=float(w["x"]),
                    y=float(w["y"]),
                    w=float(w["w"]),
                    h=float(w["h"]),
                )
                reading = read_window(win, budget_s=float(req.get("budget_s", 0.6)))
                targets = [
                    {
                        "role": t.role,
                        "name": t.name,
                        "x": t.x,
                        "y": t.y,
                        "w": t.w,
                        "h": t.h,
                        "read_only": t.read_only,
                        "ticked": t.ticked,
                        "focused": t.focused,
                        "empty": t.empty,
                    }
                    for t in reading.targets
                ]
                sys.stdout.write(json.dumps({"ok": True, "targets": targets, "problem": reading.problem}) + "\n")
                sys.stdout.flush()
                continue
            sys.stdout.write(json.dumps({"ok": False, "error": f"unknown op {op!r}"}) + "\n")
            sys.stdout.flush()
        except Exception as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(_serve_stdio())
