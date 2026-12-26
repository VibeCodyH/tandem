"""Screenshot pixels <-> global display points. Pure math, unit tested.

The model sees a downscaled screenshot of one display (W x H pixels). CGEvent
wants Quartz global points: origin at the main display's top-left, Y down,
secondary displays offset by their bounds origin (which can be negative).
Retina is handled by mapping to points, never backing pixels. No Y flip is
needed because Quartz global space is already top-left based (AppKit's
NSScreen space is the bottom-left one).
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Sequence

from ..types import DisplayGeometry, Frame


def _in_display(x: float, y: float, d: DisplayGeometry) -> bool:
    return d.x <= x <= d.x + d.width_pt and d.y <= y <= d.y + d.height_pt


def point_in_monitor_gap(gx: float, gy: float, displays: Sequence[DisplayGeometry]) -> bool:
    """True when `displays` has >= 2 monitors and `(gx, gy)` sits in a dead zone between them."""
    if len(displays) < 2:
        return False
    return not any(_in_display(gx, gy, d) for d in displays)


def _shared_border_point(
    a: DisplayGeometry,
    b: DisplayGeometry,
    pref_x: float,
    pref_y: float,
    tol: float = 2.0,
) -> tuple[float, float] | None:
    """Point on the shared edge between monitors `a` and `b`, closest to `(pref_x, pref_y)`."""
    ax0, ay0, ax1, ay1 = a.x, a.y, a.x + a.width_pt, a.y + a.height_pt
    bx0, by0, bx1, by1 = b.x, b.y, b.x + b.width_pt, b.y + b.height_pt
    # Vertical shared edge (a left of b or b left of a)
    if abs(ax1 - bx0) <= tol or abs(bx1 - ax0) <= tol:
        lo_y, hi_y = max(ay0, by0), min(ay1, by1)
        if hi_y - lo_y >= 1.0:
            edge_x = (ax1 + bx0) / 2.0 if abs(ax1 - bx0) <= tol else (bx1 + ax0) / 2.0
            return edge_x, min(max(pref_y, lo_y + 1.0), hi_y - 1.0)
    # Horizontal shared edge (a above b or b above a)
    if abs(ay1 - by0) <= tol or abs(by1 - ay0) <= tol:
        lo_x, hi_x = max(ax0, bx0), min(ax1, bx1)
        if hi_x - lo_x >= 1.0:
            edge_y = (ay1 + by0) / 2.0 if abs(ay1 - by0) <= tol else (by1 + ay0) / 2.0
            return min(max(pref_x, lo_x + 1.0), hi_x - 1.0), edge_y
    return None


def _sample_polyline(waypoints: list[tuple[float, float]], steps: int) -> list[tuple[float, float]]:
    if len(waypoints) < 2 or steps <= 1:
        return [waypoints[-1]]
    segs: list[tuple[tuple[float, float], tuple[float, float], float]] = []
    total = 0.0
    for p0, p1 in zip(waypoints, waypoints[1:]):
        dist = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if dist > 0:
            segs.append((p0, p1, dist))
            total += dist
    if total <= 0:
        return [waypoints[-1]] * steps
    out: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        target = total * i / steps
        acc = 0.0
        pt = waypoints[-1]
        for p0, p1, dist in segs:
            if acc + dist >= target - 1e-9:
                frac = min(1.0, max(0.0, (target - acc) / dist))
                pt = (p0[0] + (p1[0] - p0[0]) * frac, p0[1] + (p1[1] - p0[1]) * frac)
                break
            acc += dist
        out.append(pt)
    return out


def route_drag_points(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    displays: Sequence[DisplayGeometry] = (),
    steps: int = 8,
) -> list[tuple[float, float]]:
    """Interpolate a drag in `steps` points, BFS-routing around multi-monitor dead zones."""
    straight = [(x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps) for i in range(1, steps + 1)]
    if len(displays) < 2:
        return straight
    if not any(point_in_monitor_gap(px, py, displays) for px, py in straight):
        return straight

    start_idx = next((i for i, d in enumerate(displays) if _in_display(x1, y1, d)), None)
    end_idx = next((i for i, d in enumerate(displays) if _in_display(x2, y2, d)), None)
    if start_idx is None or end_idx is None or start_idx == end_idx:
        return straight

    # BFS over adjacent monitors sharing a real edge
    q: deque[list[int]] = deque([[start_idx]])
    seen = {start_idx}
    chain: list[int] | None = None
    while q:
        path = q.popleft()
        cur = path[-1]
        if cur == end_idx:
            chain = path
            break
        for nxt, d_nxt in enumerate(displays):
            if nxt not in seen and _shared_border_point(displays[cur], d_nxt, x2, y2) is not None:
                seen.add(nxt)
                q.append([*path, nxt])
    if chain is None:
        return straight

    waypoints: list[tuple[float, float]] = [(x1, y1)]
    for i, j in zip(chain, chain[1:]):
        prev_x, prev_y = waypoints[-1]
        pref_x, pref_y = (prev_x + x2) / 2.0, (prev_y + y2) / 2.0
        cross = _shared_border_point(displays[i], displays[j], pref_x, pref_y)
        if cross is not None:
            waypoints.append(cross)
    waypoints.append((x2, y2))
    return _sample_polyline(waypoints, steps)


@dataclass(frozen=True)
class Mapping:
    shot_w: int
    shot_h: int
    origin_x: float
    origin_y: float
    width_pt: float
    height_pt: float
    display_id: int = 0
    displays: tuple[DisplayGeometry, ...] = ()

    @classmethod
    def for_frame(cls, frame: Frame) -> "Mapping":
        d = frame.display or DisplayGeometry(0, 0.0, 0.0, float(frame.width), float(frame.height), 1.0)
        return cls(frame.width, frame.height, d.x, d.y, d.width_pt, d.height_pt, d.display_id)

    def to_global(self, x: float, y: float) -> tuple[float, float]:
        x = min(max(x, 0), self.shot_w - 1)
        y = min(max(y, 0), self.shot_h - 1)
        gx = self.origin_x + (x + 0.5) * self.width_pt / self.shot_w
        gy = self.origin_y + (y + 0.5) * self.height_pt / self.shot_h
        return round(gx, 1), round(gy, 1)

    def to_shot(self, gx: float, gy: float) -> tuple[int, int] | None:
        """Global point -> screenshot pixel, or None if not on this display."""
        lx, ly = gx - self.origin_x, gy - self.origin_y
        if not (0 <= lx < self.width_pt and 0 <= ly < self.height_pt):
            return None
        return int(lx * self.shot_w / self.width_pt), int(ly * self.shot_h / self.height_pt)

    def scale_delta(self, dx: float, dy: float) -> tuple[float, float]:
        return dx * self.width_pt / self.shot_w, dy * self.height_pt / self.shot_h
