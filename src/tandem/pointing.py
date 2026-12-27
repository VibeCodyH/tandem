"""Point at things by voice, with no model and no network.

    show numbers -> "7", "click 7", "right click 7", "drag 3 to 7"
    click save            the control called Save in the active window
    show grid -> "5"      zoom into a square until it covers the target, then "click"
    mark ... drag         pick up at one place, drop at another

Numbers and names come from the accessibility tree. The grid needs nothing from
the app, so it works in games, remote desktops and anything drawn by hand.

`Pointing.plan()` only looks and decides. The caller checks the risk, then
runs `events()`.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import re
from typing import Callable

from .act.atspi import Reading, Target, read_window, still_there
from .act.events import OSEvent
from .brain.route import classify_intent_mode
from .capture.displays import WindowInfo, active_window_info, pick_display
from .handsfree import clean, digits, parse_number

Rect = tuple[float, float, float, float]  # x, y, w, h

SHOW_NUMBERS = {
    "show numbers", "show number", "show the numbers", "shownumbers", "show labels", "numbers", "show numbers here",
}
KEEP_NUMBERS = {"always show numbers", "keep showing numbers", "keep numbers", "show numbers all the time"}
SHOW_GRID = {"show grid", "showgrid", "show the grid", "show a grid", "mouse grid", "grid", "show mouse grid"}
HIDE = {
    "hide numbers", "hide the numbers", "hidenumbers", "hide number", "hide labels", "hide grid", "hide the grid",
    "hidegrid", "hide", "close grid", "close numbers",
}
ZOOM_OUT = {"zoom out", "back", "go back", "grid back", "undo", "undo that"}  # only while the grid shows
MARK = {"mark", "mark this", "mark that", "mark here"}
DROP = {"drag", "drag here", "drop", "drop here", "drag to here"}
CLICK = re.compile(
    r"^(?P<how>double|right|middle|left|triple)?[ -]?(?:click|tap|press)(?: on)?(?: the)?(?: number)? (?P<what>.+)$"
)
PLAIN_CLICK = re.compile(r"^(?P<how>double|right|middle|left|triple)?[ -]?click$")
KIND_WORDS = re.compile(r" (?:button|link|tab|icon|checkbox|check box|field|box|menu|item|option|entry)$")
MIN_CELL = 6.0


@dataclass
class Plan:
    summary: str
    say: str = ""  # spoken as well as shown
    clicks: tuple[float, float, str, int] | None = None  # x, y, button, count
    drag: tuple[tuple[float, float], tuple[float, float]] | None = None
    about: str = ""  # what the click lands on, for the risk check
    ok: bool = True
    target: Target | None = None  # known when the click came from a number or a name
    highlight: Rect | None = None  # Show-Me guidance highlight (never clicks)

    def events(self) -> list[OSEvent]:
        if self.clicks:
            x, y, button, count = self.clicks
            out = [OSEvent("mouse_move", x, y)]
            for n in range(1, count + 1):
                out += [
                    OSEvent("mouse_down", x, y, button=button, click_state=n),
                    OSEvent("mouse_up", x, y, button=button, click_state=n),
                ]
            return out
        if self.drag:
            (x0, y0), (x1, y1) = self.drag
            steps = 12
            out = [OSEvent("mouse_move", x0, y0), OSEvent("mouse_down", x0, y0), OSEvent("sleep", ms=80)]
            for i in range(1, steps + 1):
                out += [
                    OSEvent("mouse_drag", x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps),
                    OSEvent("sleep", ms=15),
                ]
            return out + [OSEvent("sleep", ms=80), OSEvent("mouse_up", x1, y1)]
        return []


def _how(word: str | None) -> tuple[str, int]:
    return {"right": ("right", 1), "middle": ("middle", 1), "double": ("left", 2), "triple": ("left", 3)}.get(
        word or "", ("left", 1)
    )


def _plain(name: str) -> str:
    return digits(re.sub(r"[^\w\s]+", " ", clean(name)))


NEGATION = re.compile(r"\b(?:do not|don't|dont|not|never|without|no)\b")
_ORDINAL_MAP = {
    "first": 0, "1st": 0,
    "second": 1, "2nd": 1,
    "third": 2, "3rd": 2,
    "fourth": 3, "4th": 3,
    "fifth": 4, "5th": 4,
    "last": -1,
}
_ORDINAL_PREFIX = re.compile(
    r"^(?:the\s+)?(?P<ord>first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last)\s+(?P<rest>.+)$",
    re.I,
)
_SPATIAL_SUFFIX = re.compile(
    r"^(?P<rest>.+?)\s+(?:in|on|at)\s+(?:the\s+)?(?P<loc>top\s+left|top\s+right|bottom\s+left|bottom\s+right|top|bottom|left|right)(?:\s+(?:corner|side|half))?$",
    re.I,
)
_SPATIAL_PREFIX = re.compile(
    r"^(?:the\s+)?(?P<loc>top\s+left|top\s+right|bottom\s+left|bottom\s+right|top|bottom|left|right)\s+(?P<rest>.+)$",
    re.I,
)


def _apply_spatial_filter(matches: list[Target], loc: str | None) -> list[Target]:
    if not loc or len(matches) <= 1:
        return matches
    tokens = set(loc.lower().split())
    xs = [t.center[0] for t in matches]
    ys = [t.center[1] for t in matches]
    mid_x = (min(xs) + max(xs)) / 2.0
    mid_y = (min(ys) + max(ys)) / 2.0
    filtered = matches
    if "left" in tokens and min(xs) != max(xs):
        cand = [t for t in filtered if t.center[0] <= mid_x]
        if cand:
            filtered = cand
    elif "right" in tokens and min(xs) != max(xs):
        cand = [t for t in filtered if t.center[0] >= mid_x]
        if cand:
            filtered = cand
    if "top" in tokens and min(ys) != max(ys):
        cand = [t for t in filtered if t.center[1] <= mid_y]
        if cand:
            filtered = cand
    elif "bottom" in tokens and min(ys) != max(ys):
        cand = [t for t in filtered if t.center[1] >= mid_y]
        if cand:
            filtered = cand
    return filtered


def _match_plain_name(targets: list[Target], what: str) -> list[Target]:
    said = _plain(what)
    tries = [said]
    if KIND_WORDS.search(said):
        tries.append(KIND_WORDS.sub("", said))
    # "click save" must never press "Don't save".
    negated = bool(NEGATION.search(clean(what)))
    named = [(_plain(t.name), t) for t in targets if t.name and (negated or not NEGATION.search(clean(t.name)))]
    for want in tries:
        if not want:
            continue
        exact = [t for n, t in named if n == want]
        if exact:
            return exact
        starts = [t for n, t in named if n.startswith(want + " ")]
        if starts:
            return starts
    for want in tries:
        words = set(want.split())
        # One short word inside a long label ("to" in "Go to settings") proves nothing.
        if words and (len(words) > 1 or len(want) >= 4):
            inside = [t for n, t in named if words <= set(n.split())]
            if inside:
                return inside
    return []


def match_name(targets: list[Target], what: str) -> list[Target]:
    """The targets a spoken name can mean, best kind of match only.

    Supports ordinal & spatial disambiguation (e.g. "second Delete in top left",
    "last Save", "top right Close") when the literal label isn't an exact match.
    """
    direct = _match_plain_name(targets, what)
    if direct:
        return direct

    raw = clean(what)
    ordinal_idx: int | None = None
    loc: str | None = None

    m_suf = _SPATIAL_SUFFIX.match(raw)
    if m_suf:
        loc = m_suf.group("loc")
        raw = m_suf.group("rest").strip()
    m_ord = _ORDINAL_PREFIX.match(raw)
    if m_ord:
        ordinal_idx = _ORDINAL_MAP[m_ord.group("ord").lower()]
        raw = m_ord.group("rest").strip()
    if loc is None:
        m_pre = _SPATIAL_PREFIX.match(raw)
        if m_pre:
            loc = m_pre.group("loc")
            raw = m_pre.group("rest").strip()
    if ordinal_idx is None and loc is None:
        return []

    found = _match_plain_name(targets, raw)
    if not found:
        return []
    found = sorted(found, key=lambda t: (round(t.center[1] / 24), t.center[0]))
    found = _apply_spatial_filter(found, loc)
    if ordinal_idx is not None:
        if ordinal_idx == -1:
            return [found[-1]]
        if 0 <= ordinal_idx < len(found):
            return [found[ordinal_idx]]
        return []
    return found


def cells(rect: Rect) -> list[Rect]:
    """Nine squares, numbered like a phone keypad."""
    x, y, w, h = rect
    return [(x + w / 3 * (i % 3), y + h / 3 * (i // 3), w / 3, h / 3) for i in range(9)]


def _middle(r: Rect) -> tuple[float, float]:
    return r[0] + r[2] / 2, r[1] + r[3] / 2


@dataclass
class Pointing:
    # Draws numbered boxes; an empty list clears them. (style, [(number, rect)])
    show: Callable[[str, list[tuple[int, Rect]]], None]
    read: Callable[[], Reading] = read_window
    refind: Callable[[Target, WindowInfo], Target | None] = still_there
    window: Callable[[], WindowInfo | None] = active_window_info
    ocr_read: Callable[[], list[Target]] | None = None
    keep: bool = False  # number the window again after every click
    numbers: list[Target] = field(default_factory=list)
    _numbers_pid: int | None = None
    grid: list[Rect] = field(default_factory=list)  # zoom history, newest last
    marked: tuple[float, float] | None = None

    @property
    def showing(self) -> bool:
        return bool(self.numbers or self.grid)

    def hide(self) -> None:
        if self.showing:
            self.show("", [])
        self.numbers, self.grid = [], []

    def number(self, targets: list[Target]) -> None:
        self.grid = []
        self.numbers = targets
        if any(t.role == "ocr" for t in targets):
            win = self.window()
            self._numbers_pid = win.pid if win is not None else None
        else:
            self._numbers_pid = None
        self.show("numbers", [(i, (t.x, t.y, t.w, t.h)) for i, t in enumerate(targets, 1)])

    def refresh(self) -> None:
        self.number(self.read().targets)

    def _show_grid(self) -> None:
        self.numbers = []
        self.show("grid", list(enumerate(cells(self.grid[-1]), 1)))

    # --------------------------------------------------------------- phrases
    def plan(self, text: str) -> Plan | None:
        """What `text` asks for, or None if it is not about pointing. May take a
        moment: it reads the active window."""
        said = clean(text)
        if said in KEEP_NUMBERS:
            self.keep = True
            return self._numbers()
        if said in SHOW_NUMBERS:
            return self._numbers()
        if said in SHOW_GRID:
            d = pick_display(0)
            self.grid = [(d.x, d.y, d.width_pt, d.height_pt)]
            self._show_grid()
            return Plan("grid", say="Say a number to zoom in, then say click.")
        if said in HIDE and (self.showing or said != "hide"):
            self.keep = False
            self.hide()
            return Plan("hidden")

        if self.grid:
            found = self._in_grid(said)
            if found:
                return found
        if self.numbers:
            found = self._in_numbers(said)
            if found:
                return found

        if not self.showing and re.fullmatch(r"(?:number )?\w+(?:[ -]\w+)?", said):
            if parse_number(said.removeprefix("number ")) is not None:
                return Plan("no numbers", say='No numbers are showing. Say "show numbers" or "show grid".', ok=False)
        m = CLICK.match(said)
        if m and not (m["how"] is None and said.startswith("press ")):
            return self._by_name(m["what"], m["how"])
        route = classify_intent_mode(text)
        if route.mode == "show" and route.target:
            return self._show_me(route.target)
        return None

    def _read_with_ocr_fallback(self) -> Reading:
        r = self.read()
        if not r.targets and self.ocr_read is not None:
            try:
                ocr_targets = self.ocr_read() or []
            except Exception:
                ocr_targets = []
            if ocr_targets:
                return Reading(ocr_targets, r.window, "")
        return r

    def _numbers(self) -> Plan:
        r = self._read_with_ocr_fallback()
        if not r.targets:
            self.hide()
            return Plan(r.problem, say=f'{r.problem or "I found nothing to click"}. Say "show grid" instead.', ok=False)
        self.number(r.targets)
        return Plan(f"{len(r.targets)} numbers")

    def _show_me(self, what: str) -> Plan | None:
        """Guide / Show-Me mode: highlight matching control(s) without ever clicking."""
        r = self._read_with_ocr_fallback()
        found = match_name(r.targets, what)
        if not found and r.targets and self.ocr_read is not None:
            try:
                ocr_targets = self.ocr_read() or []
            except Exception:
                ocr_targets = []
            found = match_name(ocr_targets, what)
        if not found:
            return None
        self.number(found)
        if len(found) == 1:
            t = found[0]
            return Plan(
                f"showing {t.name or what}",
                say=f'{t.name or what} is highlighted as number 1. Say "1" to click it or "hide" to clear.',
                target=t,
                highlight=(t.x, t.y, t.w, t.h),
            )
        return Plan(
            f"showing {len(found)} matches for {what}",
            say=f'Highlighted {len(found)} matches for {what}. Say a number to click one or "hide" to clear.',
            highlight=(found[0].x, found[0].y, found[0].w, found[0].h),
        )

    def _in_grid(self, said: str) -> Plan | None:
        here = self.grid[-1]
        if said in ZOOM_OUT:
            if len(self.grid) > 1:
                self.grid.pop()
            self._show_grid()
            return Plan("zoomed out")
        n = parse_number(said.removeprefix("number ").removeprefix("grid "))
        if n is not None:
            if not 1 <= n <= 9:
                return Plan(f"no square {n}", say="The squares go from one to nine.", ok=False)
            cell = cells(here)[n - 1]
            if min(cell[2], cell[3]) >= MIN_CELL:
                self.grid.append(cell)
                self._show_grid()
            return Plan(f"square {n}")
        if said in MARK:
            self.marked = _middle(here)
            self.grid = self.grid[:1]
            self._show_grid()
            return Plan("marked", say='Marked. Zoom to where it goes, then say "drag".')
        if said in DROP:
            return self._drop(_middle(here))
        m = PLAIN_CLICK.match(said)
        if m:
            return self._click_at(_middle(here), m["how"], "that spot")
        m = CLICK.match(said)
        n = parse_number(m["what"]) if m else None
        if m and n is not None and 1 <= n <= 9:
            return self._click_at(_middle(cells(here)[n - 1]), m["how"], "that spot")
        return None

    def _in_numbers(self, said: str) -> Plan | None:
        m = re.fullmatch(r"drag (?:number )?(.+?) (?:on)?to (?:number )?(.+)", said)
        if m:
            a, b = parse_number(m[1]), parse_number(m[2])
            if a is not None and b is not None:
                one, other = self._numbered(a), self._numbered(b)
                if isinstance(one, Plan) or isinstance(other, Plan):
                    return one if isinstance(one, Plan) else other
                self.hide()
                return Plan(f"dragged {a} to {b}", drag=(one.center, other.center), about=f"{one.name} {other.name}")
        m = re.fullmatch(r"mark (?:number )?(.+)", said)
        n = parse_number(m[1]) if m else None
        if n is not None:
            t = self._numbered(n)
            if isinstance(t, Plan):
                return t
            self.marked = t.center
            return Plan(f"marked {n}", say='Marked. Say "drag to" and a number.')
        m = re.fullmatch(r"(?:drag|drop) (?:on|to|onto) (?:number )?(.+)", said)
        n = parse_number(m[1]) if m else None
        if n is not None:
            t = self._numbered(n)
            return t if isinstance(t, Plan) else self._drop(t.center, t.name)
        # Numbers that are always on screen must not turn a stray "for" into a click.
        n, how = parse_number(said.removeprefix("number "), sounds_like=not self.keep or said.startswith("number ")), None
        if n is None:
            m = CLICK.match(said)
            if m:
                n, how = parse_number(m["what"]), m["how"]
        if n is None:
            return None
        t = self._numbered(n)
        return t if isinstance(t, Plan) else self._click_target(t, how, f"{n}")

    # --------------------------------------------------------------- actions
    def _numbered(self, n: int) -> Target | Plan:
        """Target `n` where it is now. The screen may have changed since the numbers were drawn."""
        if not 1 <= n <= len(self.numbers):
            return Plan(f"no number {n}", say=f"There is no number {n}.", ok=False)
        t = self.numbers[n - 1]
        win = self.window()
        if t.role == "ocr":
            if win is not None and (self._numbers_pid is None or win.pid == self._numbers_pid):
                return t
        else:
            now = self.refind(t, win) if win is not None else None
            if now is not None:
                return now
        self.refresh()
        return Plan("the screen changed", say="The screen changed. Here are new numbers.", ok=False)

    def _drop(self, at: tuple[float, float], about: str = "") -> Plan:
        if self.marked is None:
            return Plan("nothing marked", say='Say "mark" on the thing to pick up first.', ok=False)
        start, self.marked = self.marked, None
        self.hide()
        return Plan("dragged", drag=(start, at), about=about)

    def again(self, plan: Plan) -> Plan:
        """`plan` for the screen as it is now."""
        if plan.target is None or plan.clicks is None:
            return plan
        if plan.target.role == "ocr":
            return plan
        win = self.window()
        now = self.refind(plan.target, win) if win is not None else None
        if now is None:
            return Plan("the screen changed", say=f"{plan.about or 'That control'} is not there any more.", ok=False)
        return replace(plan, clicks=(*now.center, *plan.clicks[2:]), target=now)

    def _click_at(self, at: tuple[float, float], how: str | None, label: str, about: str = "") -> Plan:
        button, count = _how(how)
        self.hide()
        verb = f"{how} clicked" if how else "clicked"
        return Plan(f"{verb} {label}", clicks=(*at, button, count), about=about)

    def _click_target(self, t: Target, how: str | None, label: str) -> Plan:
        return replace(self._click_at(t.center, how, t.name or f"number {label}", t.name), target=t)

    def _by_name(self, what: str, how: str | None) -> Plan | None:
        r = self._read_with_ocr_fallback()
        found = match_name(r.targets, what)
        if not found and r.targets and self.ocr_read is not None:
            try:
                ocr_targets = self.ocr_read() or []
            except Exception:
                ocr_targets = []
            found = match_name(ocr_targets, what)
        if len(found) == 1:
            return self._click_target(found[0], how, what)
        if found:
            self.number(found)
            return Plan(f"{len(found)} matches", say="Which one? Say its number.")
        if parse_number(what) is not None and re.fullmatch(r"[\w -]+", what):
            if r.targets:
                self.number(r.targets)
                return Plan("numbers", say="Here are the numbers. Say the one you want.")
            return Plan(r.problem, say=f'{r.problem}. Say "show grid" instead.', ok=False)
        return None  # let the model look at the screen
