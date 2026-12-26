"""Local-only JSONL log of timings and events. Nothing ever leaves the machine.

One file per session under `runs/`. Each line is a JSON object with `t`
(session seconds), `type` and fields. Frames are not stored, only their
sizes and timestamps. Typed text is stored, so treat runs/ as private.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from .clock import SessionClock
from .safety.shield import redact_secrets, scrub_home_path


def _scrub(value: Any, home: str) -> Any:
    if isinstance(value, str):
        return scrub_home_path(redact_secrets(value), home)
    if isinstance(value, dict):
        return {k: _scrub(v, home) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v, home) for v in value]
    if isinstance(value, tuple):
        return [_scrub(v, home) for v in value]
    return value


class Telemetry:
    def __init__(self, runs_dir: str | Path, clock: SessionClock, session_id: str | None = None, enabled: bool = True):
        self.clock = clock
        self.session_id = session_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.enabled = enabled
        self.path: Path | None = None
        self._fh = None
        self._home = str(Path.home())
        if enabled:
            d = Path(runs_dir)
            d.mkdir(parents=True, exist_ok=True)
            self.path = d / f"{self.session_id}.jsonl"
            self._fh = self.path.open("a", encoding="utf-8")

    def event(self, type_: str, **fields: Any) -> None:
        if not self._fh:
            return
        safe_fields = _scrub(fields, self._home)
        rec = {"t": round(self.clock.now(), 4), "type": type_, **safe_fields}
        self._fh.write(json.dumps(rec, default=str) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh:
            self._fh.close()
            self._fh = None


def read_run(path: str | Path) -> list[dict[str, Any]]:
    out = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out
