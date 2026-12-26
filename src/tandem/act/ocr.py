"""Instant offline local OCR clicking (<100 ms, zero LLM, cross-platform).

Unlocks voice clicking ("click Play", "show numbers", "where is Export") inside
apps that expose empty accessibility trees (Canvas web apps, Electron apps with
a11y off, PDFs, games, RDP/VNC) while respecting Tandem's privacy shield.

Backends (all optional, fail-soft []):
- macOS: Apple Vision `VNRecognizeTextRequest` (hardware-accelerated)
- Windows: `rapidocr-onnxruntime` or `tesseract` CLI (WinRT OCR if installed)
- Linux: `rapidocr-onnxruntime` or `tesseract --psm 11 tsv` CLI
- Pure-Pillow white-on-color local-contrast binarizer recovers light text on
  colored CTA buttons that single-pass OCR often misses.
"""
from __future__ import annotations

from io import BytesIO
import shutil
import subprocess
import sys
from typing import Callable

from PIL import Image, ImageOps

from ..capture.displays import WindowInfo, active_window_info, display_at
from ..safety.shield import blocked_window_reason, sanitize_untrusted
from .atspi import Target

MAX_OCR_TARGETS = 120


def enhance_for_ocr(img: Image.Image) -> tuple[Image.Image, Image.Image]:
    """Return `(normal_gray, inverted_high_contrast_gray)` for white-on-color button text.

    Standard OCR handles dark text on light backgrounds well, but frequently
    drops crisp white text on saturated blue/red/green CTA buttons. Running a
    second inverted autocontrast pass recovers those labels cleanly in Pillow.
    """
    gray = img.convert("L")
    normal = ImageOps.autocontrast(gray, cutoff=1)
    inverted = ImageOps.autocontrast(ImageOps.invert(gray), cutoff=2)
    return normal, inverted


def parse_tesseract_tsv(
    tsv: str,
    *,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    sx: float = 1.0,
    sy: float = 1.0,
    min_conf: float = 40.0,
) -> list[Target]:
    """Group Tesseract TSV word boxes into clickable phrase `Target(role="ocr", ...)`."""
    lines: dict[tuple[str, str, str], list[tuple[int, int, int, int, str]]] = {}
    for row in (tsv or "").splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        text = cols[11].strip()
        if not text:
            continue
        try:
            conf = float(cols[10])
            left, top, width, height = int(cols[6]), int(cols[7]), int(cols[8]), int(cols[9])
        except ValueError:
            continue
        if conf < min_conf or width < 4 or height < 4:
            continue
        key = (cols[2], cols[3], cols[4])  # (block_num, par_num, line_num)
        lines.setdefault(key, []).append((left, top, width, height, text))

    out: list[Target] = []
    for words in lines.values():
        words.sort(key=lambda w: w[0])
        groups: list[list[tuple[int, int, int, int, str]]] = []
        for w in words:
            if not groups:
                groups.append([w])
                continue
            prev = groups[-1][-1]
            gap = w[0] - (prev[0] + prev[2])
            line_h = max(prev[3], w[3], 8)
            if gap <= 1.35 * line_h:
                groups[-1].append(w)
            else:
                groups.append([w])
        for g in groups:
            x0 = min(w[0] for w in g)
            y0 = min(w[1] for w in g)
            x1 = max(w[0] + w[2] for w in g)
            y1 = max(w[1] + w[3] for w in g)
            phrase = sanitize_untrusted(" ".join(w[4] for w in g))[:80].strip()
            if not phrase:
                continue
            out.append(
                Target(
                    role="ocr",
                    name=phrase,
                    x=origin_x + x0 * sx,
                    y=origin_y + y0 * sy,
                    w=(x1 - x0) * sx,
                    h=(y1 - y0) * sy,
                )
            )
    return out


def _dedup_targets(targets: list[Target]) -> list[Target]:
    kept: list[Target] = []
    for t in sorted(targets, key=lambda t: (-len(t.name), t.w * t.h)):
        cx, cy = t.center
        if not any(abs(cx - k.center[0]) < 12 and abs(cy - k.center[1]) < 12 for k in kept):
            kept.append(t)
    kept.sort(key=lambda t: (round(t.center[1] / 16), t.x))
    return kept[:MAX_OCR_TARGETS]


def _ocr_tesseract(img: Image.Image, origin_x: float, origin_y: float, sx: float, sy: float) -> list[Target]:
    if not shutil.which("tesseract"):
        return []
    normal, inverted = enhance_for_ocr(img)
    found: list[Target] = []
    for variant in (normal, inverted):
        buf = BytesIO()
        variant.save(buf, format="PNG")
        try:
            r = subprocess.run(
                ["tesseract", "stdin", "stdout", "--psm", "11", "tsv"],
                input=buf.getvalue(),
                capture_output=True,
                timeout=2.5,
                check=False,
            )
            if r.returncode == 0 and r.stdout:
                found.extend(
                    parse_tesseract_tsv(
                        r.stdout.decode("utf-8", "replace"),
                        origin_x=origin_x,
                        origin_y=origin_y,
                        sx=sx,
                        sy=sy,
                    )
                )
        except Exception:
            continue
    return _dedup_targets(found)


def _ocr_rapidocr(img: Image.Image, origin_x: float, origin_y: float, sx: float, sy: float) -> list[Target] | None:
    try:
        import numpy as np  # type: ignore[import-not-found]
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        engine = getattr(_ocr_rapidocr, "_engine", None)
        if engine is None:
            engine = RapidOCR()
            setattr(_ocr_rapidocr, "_engine", engine)
        res, _ = engine(np.asarray(img.convert("RGB")))
        out: list[Target] = []
        for box, text, conf in res or ():
            if float(conf) < 0.45 or not str(text).strip():
                continue
            xs = [float(pt[0]) for pt in box]
            ys = [float(pt[1]) for pt in box]
            x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
            if x1 - x0 < 4 or y1 - y0 < 4:
                continue
            out.append(
                Target(
                    role="ocr",
                    name=sanitize_untrusted(str(text).strip())[:80],
                    x=origin_x + x0 * sx,
                    y=origin_y + y0 * sy,
                    w=(x1 - x0) * sx,
                    h=(y1 - y0) * sy,
                )
            )
        return _dedup_targets(out)
    except Exception:
        return None


def _ocr_darwin_vision(img: Image.Image, origin_x: float, origin_y: float, sx: float, sy: float) -> list[Target] | None:
    if sys.platform != "darwin":
        return None
    try:
        import Foundation  # type: ignore[import-not-found]
        import Vision  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        buf = BytesIO()
        img.convert("RGB").save(buf, format="PNG")
        data = Foundation.NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
        req = Vision.VNRecognizeTextRequest.alloc().init()
        if hasattr(Vision, "VNRequestTextRecognitionLevelFast"):
            req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelFast)
        ok, _err = handler.performRequests_error_([req], None)
        if not ok:
            return []
        w_img, h_img = float(img.width), float(img.height)
        out: list[Target] = []
        for obs in req.results() or ():
            cands = obs.topCandidates_(1)
            if not cands:
                continue
            text = sanitize_untrusted(str(cands[0].string() or "").strip())[:80]
            if not text:
                continue
            bb = obs.boundingBox()  # normalized, origin bottom-left
            x0 = float(bb.origin.x) * w_img
            bw = float(bb.size.width) * w_img
            bh = float(bb.size.height) * h_img
            y0 = (1.0 - float(bb.origin.y) - float(bb.size.height)) * h_img
            if bw < 4 or bh < 4:
                continue
            out.append(
                Target(
                    role="ocr",
                    name=text,
                    x=origin_x + x0 * sx,
                    y=origin_y + y0 * sy,
                    w=bw * sx,
                    h=bh * sy,
                )
            )
        return _dedup_targets(out)
    except Exception:
        return None


def ocr_image(
    img: Image.Image,
    *,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
    sx: float = 1.0,
    sy: float = 1.0,
    backend: Callable[..., list[Target]] | None = None,
) -> list[Target]:
    """Run the fastest available offline local OCR backend on `img`."""
    if backend is not None:
        return _dedup_targets(backend(img, origin_x, origin_y, sx, sy))
    if sys.platform == "darwin":
        res = _ocr_darwin_vision(img, origin_x, origin_y, sx, sy)
        if res is not None:
            return res
    res = _ocr_rapidocr(img, origin_x, origin_y, sx, sy)
    if res is not None:
        return res
    return _ocr_tesseract(img, origin_x, origin_y, sx, sy)


def read_window_ocr(
    win: WindowInfo | None = None,
    *,
    incognito_shield: bool = True,
    grab_fn: Callable | None = None,
    ocr_fn: Callable[..., list[Target]] | None = None,
) -> list[Target]:
    """Capture the active window and locate clickable text labels offline via OCR.

    Privacy rule: returns [] immediately on password-vault or incognito windows.
    """
    win = win or active_window_info()
    if win is None:
        return []
    label = f"{win.app} {win.title}".strip()
    if blocked_window_reason(label, incognito_shield=incognito_shield):
        return []
    try:
        if grab_fn is not None:
            img, origin_x, origin_y, sx, sy = grab_fn(win)
        else:
            from ..capture.backends import make_backend

            disp = display_at(win.x + win.w / 2.0, win.y + win.h / 2.0)
            if disp is None:
                return []
            full = make_backend("auto").grab(disp, max_edge=1920)
            px_per_pt_x = full.width / max(1.0, disp.width_pt)
            px_per_pt_y = full.height / max(1.0, disp.height_pt)
            x0 = max(0, int((win.x - disp.x) * px_per_pt_x))
            y0 = max(0, int((win.y - disp.y) * px_per_pt_y))
            x1 = min(full.width, int((win.x + win.w - disp.x) * px_per_pt_x))
            y1 = min(full.height, int((win.y + win.h - disp.y) * px_per_pt_y))
            if x1 - x0 < 16 or y1 - y0 < 16:
                return []
            img = full.crop((x0, y0, x1, y1))
            origin_x = disp.x + x0 / px_per_pt_x
            origin_y = disp.y + y0 / px_per_pt_y
            sx = 1.0 / px_per_pt_x
            sy = 1.0 / px_per_pt_y
        return ocr_image(img, origin_x=origin_x, origin_y=origin_y, sx=sx, sy=sy, backend=ocr_fn)
    except Exception:
        return []
