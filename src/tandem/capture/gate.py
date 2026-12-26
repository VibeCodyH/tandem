"""Pure-Pillow image helpers: downscale, JPEG encode and change gating."""
from __future__ import annotations

import io
import math
import re

from PIL import Image, ImageChops, ImageStat

THUMB = (96, 60)


def align_for_model(model: str) -> int:
    """Vision patch-merge stride (32 px for Qwen3-VL / Holo / Tandem-4B, else 1)."""
    low = (model or "").lower().replace("_", "-")
    if re.search(r"qwen3|holo-?[34]|tandem-?(?:holo|4b|9b|35b|cu|computer-?use)|northcua", low):
        return 32
    return 1


def _snap_dim(v: int, align: int, limit: int) -> int:
    if limit < align:
        return max(1, min(v, limit))
    cap = (limit // align) * align
    snapped = max(align, round(v / align) * align)
    return min(cap, snapped)


def fit_size(width: int, height: int, max_edge: int, *, align: int = 1) -> tuple[int, int]:
    """Size with the long edge capped at max_edge, aspect kept, never upscaled.

    When `align > 1` (e.g. 32 for Qwen3-VL / Holo / Tandem-4B vision patch
    stride), snap both dimensions to multiples of `align` <= `max_edge` while
    minimizing aspect-ratio distortion.
    """
    long_edge = max(width, height)
    if long_edge <= max_edge:
        w, h = width, height
    else:
        s = max_edge / long_edge
        w, h = max(1, round(width * s)), max(1, round(height * s))
    if align > 1 and min(width, height) >= align and max_edge >= align:
        target_ratio = width / max(1, height)
        cap = (max_edge // align) * align
        if w >= h:
            w = _snap_dim(w, align, max_edge)
            lo = max(align, (h // align) * align)
            hi = min(cap, lo + align)
            h = min((lo, hi), key=lambda c: abs(math.log((w / c) / target_ratio)))
        else:
            h = _snap_dim(h, align, max_edge)
            lo = max(align, (w // align) * align)
            hi = min(cap, lo + align)
            w = min((lo, hi), key=lambda c: abs(math.log((c / h) / target_ratio)))
    return w, h


def downscale(img: Image.Image, max_edge: int, *, align: int = 1) -> Image.Image:
    size = fit_size(img.width, img.height, max_edge, align=align)
    if size == img.size:
        return img
    return img.resize(size, Image.Resampling.BILINEAR)


def encode_jpeg(img: Image.Image, quality: int = 70) -> bytes:
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def thumbnail(img: Image.Image) -> Image.Image:
    return img.convert("L").resize(THUMB, Image.Resampling.BILINEAR)


def diff_score(a: Image.Image | None, b: Image.Image) -> float:
    """Mean absolute difference of two gray thumbnails, 0..255. None -> 255."""
    if a is None:
        return 255.0
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


INK = 24  # gray levels a pixel must differ by; resizing alone stays under this
MIN_PIXELS = 12  # fewer is noise
CARET_W = 4  # a blinking text cursor is a line this thin at most


def changed_box(a: Image.Image | None, b: Image.Image) -> tuple[int, int, int, int] | None:
    """Where two gray pictures differ, or None if nothing worth noticing does.

    A thumbnail cannot show a ticked checkbox or a typed word, and an agent that
    does not see those believes its click missed.
    """
    if a is None or a.size != b.size:
        return (0, 0, *b.size)
    ink = ImageChops.difference(a, b).point(lambda v: 255 if v > INK else 0)
    box = ink.getbbox()
    if box is None or box[2] - box[0] <= CARET_W or ink.histogram()[255] < MIN_PIXELS:
        return None
    return box


class ChangeGate:
    """Keep a frame when anything on it changed since the last kept frame, or when
    `heartbeat_s` has passed so the model never works from a stale view.

    `box` is where it changed. `big` says the whole picture looks different
    (a page, a dialog), not just one control."""

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0):
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self.reset()

    def reset(self) -> None:
        self.last: Image.Image | None = None
        self.last_kept_t: float | None = None
        self.box: tuple[int, int, int, int] | None = None
        self.big = False

    def check(self, img: Image.Image, t: float) -> tuple[bool, bool, float]:
        """Return (keep, changed, score)."""
        gray = img.convert("L")
        score = diff_score(thumbnail(self.last) if self.last is not None else None, thumbnail(gray))
        self.big = score >= self.threshold
        self.box = changed_box(self.last, gray)
        changed = self.big or self.box is not None
        heartbeat = self.last_kept_t is None or (t - self.last_kept_t) >= self.heartbeat_s
        keep = changed or heartbeat
        if keep:
            self.last = gray
            self.last_kept_t = t
        return keep, changed, score
