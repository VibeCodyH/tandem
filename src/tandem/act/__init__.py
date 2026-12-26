"""OS input execution backends and helpers."""
from __future__ import annotations

import sys

from .quartz import DryRunBackend


def make_live_backend():
    if sys.platform == "darwin":
        from .quartz import QuartzBackend

        return QuartzBackend()
    if sys.platform == "win32":
        from .win32 import Win32Backend

        return Win32Backend()
    from .linux import LinuxBackend

    return LinuxBackend()


__all__ = ["DryRunBackend", "make_live_backend"]
