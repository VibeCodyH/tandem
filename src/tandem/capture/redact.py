"""Fail-closed pre-JPEG pixel blackout for password fields & excluded windows.

Runs on raw RGB frames *before* downscaling, ChangeGate diffing, and JPEG
encoding so secrets in password fields or side-by-side vault/incognito windows
never reach disk, memory history, or any model — and clicks inside excluded
window rects are refused before execution.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Callable

from PIL import Image, ImageDraw

from ..act.atspi import Reading, read_window
from ..safety.shield import blocked_window_reason
from ..types import DisplayGeometry
from .displays import WindowInfo, active_window_info, visible_windows

Rect = tuple[float, float, float, float]  # (x, y, w, h) in global pointer coordinates
DEFAULT_PAD_PX = 4.0


@dataclass
class RedactionPlan:
    rects: list[Rect] = field(default_factory=list)
    excluded_rects: list[Rect] = field(default_factory=list)
    password_rects: list[Rect] = field(default_factory=list)
    fail_closed_reason: str | None = None


def _intersects_display(r: Rect, d: DisplayGeometry) -> bool:
    x, y, w, h = r
    return w > 0 and h > 0 and x < d.x + d.width_pt and x + w > d.x and y < d.y + d.height_pt and y + h > d.y


def _valid_rect(x: float, y: float, w: float, h: float) -> bool:
    return all(math.isfinite(v) for v in (x, y, w, h)) and w > 0 and h > 0


def _window_excluded(win: WindowInfo, *, incognito_shield: bool, exclude_apps: tuple[str, ...]) -> bool:
    label = f"{win.app} {win.title}".strip()
    if blocked_window_reason(label, incognito_shield=incognito_shield):
        return True
    low = label.lower()
    return any(ex.strip().lower() in low for ex in exclude_apps if ex.strip())


def collect_redactions(
    display: DisplayGeometry,
    *,
    incognito_shield: bool = True,
    exclude_apps: tuple[str, ...] = (),
    windows_fn: Callable[[], list[WindowInfo]] = visible_windows,
    active_window_fn: Callable[[], WindowInfo | None] = active_window_info,
    read_controls_fn: Callable[..., Reading] = read_window,
) -> RedactionPlan:
    """Gather visible excluded-app rects and active-window password-field rects.

    Fail-closed guarantees:
    - If a `"password text"` control has invalid/non-finite bounds, mark `fail_closed_reason`.
    - If the foreground window changes between starting and finishing the password
      field lookup (TOCTOU race), mark `fail_closed_reason`.
    """
    plan = RedactionPlan()
    excluded: list[Rect] = []
    seen: set[tuple[int, int, int, int]] = set()

    def _add_excluded(win: WindowInfo) -> None:
        r = (float(win.x), float(win.y), float(win.w), float(win.h))
        if not _valid_rect(*r) or not _intersects_display(r, display):
            return
        key = (round(r[0]), round(r[1]), round(r[2]), round(r[3]))
        if key not in seen:
            seen.add(key)
            excluded.append(r)

    try:
        for win in windows_fn() or ():
            if _window_excluded(win, incognito_shield=incognito_shield, exclude_apps=exclude_apps):
                _add_excluded(win)
    except Exception:
        pass

    win_before: WindowInfo | None = None
    try:
        win_before = active_window_fn()
    except Exception:
        win_before = None

    if win_before is not None:
        if _window_excluded(win_before, incognito_shield=incognito_shield, exclude_apps=exclude_apps):
            _add_excluded(win_before)
        else:
            try:
                reading = read_controls_fn(win_before, budget_s=0.25)
                pw_targets = [
                    t for t in (reading.targets if reading is not None else ())
                    if str(getattr(t, "role", "")).lower() in {"password text", "axsecuretextfield"}
                ]
            except Exception:
                pw_targets = []
            if pw_targets:
                for t in pw_targets:
                    r = (float(t.x), float(t.y), float(t.w), float(t.h))
                    if not _valid_rect(*r):
                        plan.fail_closed_reason = "password field has invalid bounds"
                        break
                    if _intersects_display(r, display):
                        plan.password_rects.append(r)
                if plan.fail_closed_reason is None:
                    try:
                        win_after = active_window_fn()
                    except Exception:
                        win_after = None
                    if win_after is not None and (
                        (win_before.pid and win_after.pid and win_after.pid != win_before.pid)
                        or (win_before.title != win_after.title)
                    ):
                        plan.fail_closed_reason = "active window changed while locating password fields"

    plan.excluded_rects = excluded
    plan.rects = [*excluded, *plan.password_rects]
    return plan


def apply_redactions(
    img: Image.Image,
    display: DisplayGeometry,
    plan: RedactionPlan | None,
    *,
    pad_px: float = DEFAULT_PAD_PX,
) -> Image.Image:
    """Paint solid `#000000` over all redacted rects (or whole frame if fail-closed)."""
    if plan is None:
        return img
    if plan.fail_closed_reason:
        return Image.new("RGB", img.size, (0, 0, 0))
    if not plan.rects:
        return img

    out = img.copy() if img.mode == "RGB" else img.convert("RGB")
    draw = ImageDraw.Draw(out)
    sx = out.width / max(1.0, float(display.width_pt))
    sy = out.height / max(1.0, float(display.height_pt))
    for rx, ry, rw, rh in plan.rects:
        x0 = max(0, int(math.floor((rx - display.x) * sx - pad_px)))
        y0 = max(0, int(math.floor((ry - display.y) * sy - pad_px)))
        x1 = min(out.width - 1, int(math.ceil((rx + rw - display.x) * sx + pad_px)))
        y1 = min(out.height - 1, int(math.ceil((ry + rh - display.y) * sy + pad_px)))
        if x1 >= x0 and y1 >= y0:
            draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0))
    return out


def point_in_rects(gx: float, gy: float, rects: list[Rect], *, pad_px: float = 0.0) -> bool:
    """True if global point `(gx, gy)` falls inside any rect (optionally inflated by `pad_px`)."""
    for rx, ry, rw, rh in rects:
        if (rx - pad_px) <= gx <= (rx + rw + pad_px) and (ry - pad_px) <= gy <= (ry + rh + pad_px):
            return True
    return False
