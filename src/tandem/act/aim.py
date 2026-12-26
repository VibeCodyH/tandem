"""Use the controls the app reports to check and correct a model's clicks.

A vision model that means a button is often a few pixels off it. When its point
hits nothing and one control is right next to it, that control is what it meant.
"""
from __future__ import annotations

from .atspi import Target, read_window

NEAR = 12.0  # how far outside a control a miss may be
CLEAR_BY = 8.0  # the next nearest control must be this much further away
SMALL = (400.0, 120.0)  # a miss next to a big area says nothing about what was meant
# In these the exact point matters, so they are never moved to.
POINT_MATTERS = {"slider", "scroll bar", "text", "entry", "canvas", "spin button"}


def _gap(t: Target, x: float, y: float) -> float:
    dx = max(t.x - x, 0.0, x - (t.x + t.w))
    dy = max(t.y - y, 0.0, y - (t.y + t.h))
    return (dx * dx + dy * dy) ** 0.5


def control_at(targets: list[Target], x: float, y: float) -> Target | None:
    """The innermost control that contains the point."""
    return min((t for t in targets if _gap(t, x, y) == 0), key=lambda t: t.w * t.h, default=None)


def nearest_missed(targets: list[Target], x: float, y: float) -> Target | None:
    """The control a click at (x, y) just missed, if there is only one candidate."""
    if control_at(targets, x, y) is not None:
        return None
    by_gap = sorted(((_gap(t, x, y), i) for i, t in enumerate(targets)), key=lambda g: g[0])
    if not by_gap or by_gap[0][0] > NEAR:
        return None
    if len(by_gap) > 1 and by_gap[1][0] - by_gap[0][0] < CLEAR_BY:
        return None
    t = targets[by_gap[0][1]]
    if t.w > SMALL[0] or t.h > SMALL[1] or t.role in POINT_MATTERS:
        return None
    return t


def _targets() -> list[Target]:
    return read_window(budget_s=0.4).targets


def intended_control(x: float, y: float) -> Target | None:
    """What a click at this global point hits, or just misses."""
    targets = _targets()
    return control_at(targets, x, y) or nearest_missed(targets, x, y)


def aim(x: float, y: float) -> tuple[float, float]:
    """Where to click for a model that asked for (x, y)."""
    t = nearest_missed(_targets(), x, y)
    return t.center if t is not None else (x, y)
