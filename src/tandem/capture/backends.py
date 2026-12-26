"""Screen grab backends. Each returns a PIL image already at the target size.

- GrimBackend (Linux Wayland / Hyprland / Sway): captures one output via `grim`
  directly in PPM (fast, uncompressed, zero temp files) or PNG.
- SCKBackend (macOS 14+): ScreenCaptureKit GPU-scaled capture.
- MSSBackend (X11 / portable fallback): captures via mss.
"""
from __future__ import annotations

from io import BytesIO
import os
import shutil
import subprocess
import sys
import threading
import time

from PIL import Image

from ..types import DisplayGeometry
from .gate import downscale, fit_size


class CaptureError(RuntimeError):
    pass


# ----------------------------------------------------------------------- Linux
class GrimBackend:
    """Wayland wlroots capture via `grim` (Hyprland, Sway, River, etc.)."""

    name = "grim"

    def __init__(self, shows_cursor: bool = False, fmt: str = "ppm") -> None:
        if not shutil.which("grim"):
            raise CaptureError("grim not found in PATH (install grim for Wayland capture)")
        if not os.environ.get("WAYLAND_DISPLAY"):
            raise CaptureError("WAYLAND_DISPLAY is not set")
        self.shows_cursor = shows_cursor
        self.fmt = fmt  # "ppm" is ~4-5x faster than png (no zlib compression)

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        cmd = ["grim"]
        if self.shows_cursor:
            cmd.append("-c")
        if display.name == "ALL":
            # Capture the full multi-monitor virtual desktop; give it extra
            # horizontal resolution so each monitor stays crisp and readable.
            max_edge = max(max_edge, 2048)
        elif display.name:
            cmd.extend(["-o", display.name])
        else:
            cmd.extend(["-g", f"{int(display.x)},{int(display.y)} {int(display.width_pt)}x{int(display.height_pt)}"])
        if self.fmt == "ppm":
            cmd.extend(["-t", "ppm", "-"])
        else:
            cmd.extend(["-t", "png", "-l", "1", "-"])
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=5.0, check=False)
        except Exception as exc:
            raise CaptureError(f"grim failed: {exc}") from exc
        if proc.returncode != 0 or not proc.stdout:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip()
            raise CaptureError(f"grim exit {proc.returncode}: {err or 'empty output'}")
        img = Image.open(BytesIO(proc.stdout))
        img.load()
        if img.mode != "RGB":
            img = img.convert("RGB")
        return downscale(img, max_edge)


# ----------------------------------------------------------------------- macOS
def _cgimage_to_pil(cgimage) -> Image.Image:
    import Quartz as Q

    w = Q.CGImageGetWidth(cgimage)
    h = Q.CGImageGetHeight(cgimage)
    bpr = Q.CGImageGetBytesPerRow(cgimage)
    data = Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(cgimage))
    img = Image.frombuffer("RGBA", (w, h), bytes(data), "raw", "BGRA", bpr, 1)
    return img.convert("RGB")


def _wait(fn, timeout: float = 5.0):
    """Call an ObjC API that takes a completion handler; block for its result."""
    done = threading.Event()
    box: dict = {}

    def handler(*args):
        box["args"] = args
        done.set()

    fn(handler)
    if not done.wait(timeout):
        raise CaptureError("ScreenCaptureKit timed out")
    return box["args"]


class SCKBackend:
    name = "screencapturekit"

    def __init__(self, exclude_bundle_ids: list[str] | None = None, shows_cursor: bool = False):
        import ScreenCaptureKit  # noqa: F401  (import check)

        self.exclude = set(exclude_bundle_ids or [])
        self.shows_cursor = shows_cursor
        self._filter = None
        self._filter_display: int | None = None
        self._filter_at = 0.0

    def _content(self):
        import ScreenCaptureKit as SCK

        content, error = _wait(
            lambda h: SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                False, True, h
            )
        )
        if content is None:
            raise CaptureError(f"no shareable content (Screen Recording permission?): {error}")
        return content

    def _get_filter(self, display: DisplayGeometry):
        import ScreenCaptureKit as SCK

        now = time.monotonic()
        if self._filter is not None and self._filter_display == display.display_id and now - self._filter_at < 5.0:
            return self._filter
        content = self._content()
        sc_display = next((d for d in content.displays() if int(d.displayID()) == display.display_id), None)
        if sc_display is None:
            raise CaptureError(f"display {display.display_id} not shareable")
        my_pid = os.getpid()
        apps = []
        seen_self = False
        for a in content.applications():
            pid = int(a.processID()) if hasattr(a, "processID") else -1
            if pid == my_pid:
                seen_self = True
                apps.append(a)
            elif a.bundleIdentifier() in self.exclude:
                apps.append(a)
        if not seen_self:
            cur = getattr(content, "currentProcess", None)
            own = cur() if callable(cur) else cur
            if own is not None:
                apps.append(own)
        self._filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
            sc_display, apps, []
        )
        self._filter_display = display.display_id
        self._filter_at = now
        return self._filter

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        import ScreenCaptureKit as SCK

        filt = self._get_filter(display)
        w, h = fit_size(int(display.width_pt * display.scale), int(display.height_pt * display.scale), max_edge)
        cfg = SCK.SCStreamConfiguration.alloc().init()
        cfg.setWidth_(w)
        cfg.setHeight_(h)
        cfg.setShowsCursor_(self.shows_cursor)
        cfg.setScalesToFit_(True)
        image, error = _wait(
            lambda hnd: SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(filt, cfg, hnd)
        )
        if image is None:
            raise CaptureError(f"capture failed: {error}")
        return _cgimage_to_pil(image)


# -------------------------------------------------------------------- portable
class MSSBackend:
    name = "mss"

    def __init__(self) -> None:
        import mss

        if sys.platform == "win32":
            from .displays import ensure_win32_dpi_awareness

            ensure_win32_dpi_awareness()
        self._mss = mss.mss()

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        region = {
            "left": int(display.x),
            "top": int(display.y),
            "width": int(display.width_pt),
            "height": int(display.height_pt),
        }
        shot = self._mss.grab(region)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        return downscale(img, max_edge)


def make_backend(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
    errors = []
    if sys.platform == "darwin":
        if prefer in ("auto", "sck", "screencapturekit"):
            try:
                return SCKBackend(exclude_bundle_ids)
            except Exception as exc:
                errors.append(f"sck: {exc}")
        if prefer in ("auto", "mss"):
            try:
                return MSSBackend()
            except Exception as exc:
                errors.append(f"mss: {exc}")
    else:
        if prefer in ("auto", "grim"):
            try:
                return GrimBackend()
            except Exception as exc:
                errors.append(f"grim: {exc}")
        if prefer in ("auto", "mss"):
            try:
                return MSSBackend()
            except Exception as exc:
                errors.append(f"mss: {exc}")
    raise CaptureError("; ".join(errors) or f"unknown capture backend {prefer}")
