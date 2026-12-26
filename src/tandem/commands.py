"""Line-command grammar, incremental parser and validation.

One command per line; a line is executed as soon as its newline arrives.

    move X Y            click X Y [left|right|middle] [xN]     double X Y
    drag X1 Y1 X2 Y2    scroll X Y DX DY                        type "text"
    press KEY[+KEY]     hold KEY | release KEY                  wait MS
    hold mouse [left|right|middle] | release mouse
    inspect X Y W H     say "short spoken reply"                done "summary"
    task add "..." | task activate ID | task done ID | note "..."
    point "Click the Apply button"   (hand one mouse step to the pointer lane)
    click #7 | double #7 | move #7 | scroll #7 DX DY | drag #7 #9 | type #7 "text"
                         (a control from this turn's numbered list, see brain/controls.py)

Coordinates are screenshot pixels. The parser is lenient with what models
actually write: bullets, numbering, backticks, code fences, commas between
numbers, `click(10, 20)` and smart quotes are accepted. Prose lines that do
not start with a verb are ignored (kept in `LineParser.prose`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Union

from .act.keys import MODIFIERS, normalize_key, parse_combo

VERBS = {
    "move", "click", "double", "drag", "scroll", "type", "press", "hold", "release",
    "wait", "inspect", "say", "done", "task", "note", "point", "open",
}
VERB_ALIASES = {
    "doubleclick": "double", "double_click": "double", "dblclick": "double",
    "rightclick": "click", "right_click": "click", "mouse_move": "move", "hover": "move",
    "key": "press", "hotkey": "press", "keypress": "press", "sleep": "wait",
    "finish": "done", "write": "type", "launch": "open", "browse": "open", "goto": "open",
}
# Commands that change the outside world (used by safety and timing).
MUTATING = {"click", "double", "drag", "type", "press", "hold", "scroll", "open"}
POINTER = {"move", "click", "double", "drag", "scroll", "inspect"}
STRING_VERBS = {"type", "say", "done", "note", "point", "open"}
MAX_WAIT_MS = 10_000
MAX_TYPE_CHARS = 2_000
MAX_POINT_CHARS = 200


@dataclass
class Command:
    verb: str
    args: dict[str, Any]
    raw: str
    index: int = 0
    # The line as the model wrote it, when `raw` was rewritten (coordinates
    # converted from the model's grid). Shown back to that model.
    source: str | None = None
    # The numbered controls this points at (drag has two points; None = plain
    # coordinates), and the name of the one it presses.
    on: tuple[int | None, ...] = ()
    control: str = ""
    target: Any = field(default=None, repr=False, compare=False)

    def summary(self) -> str:
        return self.raw

    @property
    def as_written(self) -> str:
        return self.source or self.raw


@dataclass(frozen=True)
class Spot:
    """A numbered control, in screenshot pixels."""

    x: int
    y: int
    role: str = ""
    name: str = ""
    is_field: bool = False  # text can be typed into it
    read_only: bool = False
    ticked: bool | None = None  # None: not something that can be ticked
    focused: bool = False
    empty: bool = False

    @property
    def label(self) -> str:
        return f'{self.role or "control"} "{self.name}"'


@dataclass
class Rejected:
    raw: str
    reason: str
    index: int = 0


Parsed = Union[Command, Rejected]

_PREFIX = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?")
_NUM = r"-?\d+(?:\.\d+)?"
_SMART = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})


def _unquote(text: str) -> str:
    s = text.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
        out, i = [], 0
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}.get(nxt, "\\" + nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def _clean(line: str) -> str:
    s = line.translate(_SMART).strip()
    s = _PREFIX.sub("", s, count=1)
    s = s.rstrip("`").strip()
    # click(10, 20) / click 10,20 -> click 10 20
    s = re.sub(r"^([A-Za-z_]+)\((.*)\)\s*;?$", r"\1 \2", s)
    return s


def _click_options(words: str, spot: "Spot") -> str | None:
    """The real options in what follows `click #7`. Small models copy the whole
    list line (`click #7 "Save" at 640,312`), and the number already says it
    all. None when a word is neither an option nor part of that line."""
    tokens = [t for t in re.split(r"[\s,:;]+", words.lower()) if t]
    options = [t for t in tokens if re.fullmatch(r"left|right|middle|x[1-3]", t)]
    label = set(re.findall(r"\w+", spot.label.lower()))
    extra = [t for t in tokens if t not in options]
    if any(t != "at" and t not in label and not re.fullmatch(_NUM, t) for t in extra):
        return None
    if extra:  # `click #7 right arrow` names the "Right arrow" button
        options = [t for t in options if t not in label]
    return " ".join(options)


def _nums(tokens: list[str], n: int) -> list[int] | None:
    if len(tokens) < n:
        return None
    out = []
    for t in tokens[:n]:
        if not re.fullmatch(_NUM, t):
            return None
        value = float(t)
        if not -(2**31) <= value <= 2**31 - 1:
            return None
        out.append(round(value))
    return out


def parse_line(line: str, *, width: int | None = None, height: int | None = None, index: int = 0) -> Parsed | None:
    """Parse one line. Returns None for blank lines and prose."""
    s = _clean(line)
    if not s or s.startswith("#") or s.startswith("//"):
        return None
    m = re.match(r"([A-Za-z_]+)\b(.*)$", s)
    if not m:
        return None
    verb = m.group(1).lower()
    rest = m.group(2).strip()
    verb_raw = verb
    verb = VERB_ALIASES.get(verb, verb)
    if verb not in VERBS:
        return None
    # A capitalised prose sentence like "Move the mouse to..." has no numbers;
    # treat verb lines that clearly aren't commands as prose, not errors.
    raw = s

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    def in_bounds(x: int, y: int) -> bool:
        if width is None or height is None:
            return x >= 0 and y >= 0
        return 0 <= x < width and 0 <= y < height

    if verb in STRING_VERBS:
        quoted = len(rest) >= 2 and rest[0] in "\"'" and rest[-1] == rest[0]
        if not quoted and m.group(1)[0].isupper():
            return None  # "Type the query into..." is prose, not a command
        if rest.startswith(":"):
            rest = rest[1:].strip()
        text = _unquote(rest)
        if verb in {"type", "open"} and not text:
            return bad(f"{verb} needs text")
        if verb == "type" and len(text) > MAX_TYPE_CHARS:
            return bad(f"type text longer than {MAX_TYPE_CHARS} chars")
        if verb == "point" and not (text.strip() and len(text) <= MAX_POINT_CHARS and text.isprintable()):
            return bad(f"point needs one short instruction (1-{MAX_POINT_CHARS} printable chars)")
        return Command(verb, {"text": text}, raw, index)

    tokens = [t for t in re.split(r"[\s,]+", rest) if t]

    if verb in {"move", "double"}:
        xy = _nums(tokens, 2)
        if xy is None:
            return bad(f"{verb} needs X Y") if tokens and re.match(_NUM, tokens[0]) else None
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        return Command(verb, {"x": xy[0], "y": xy[1]}, raw, index)

    if verb == "click":
        xy = _nums(tokens, 2)
        if xy is None:
            return bad("click needs X Y") if tokens and re.match(_NUM, tokens[0]) else None
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        button = "right" if verb_raw in {"rightclick", "right_click"} else "left"
        count = 1
        for t in tokens[2:]:
            tl = t.lower().strip("[]")
            if tl in {"left", "right", "middle"}:
                button = tl
            elif re.fullmatch(r"x[1-3]", tl):
                count = int(tl[1:])
            else:
                return bad(f"unknown click option {t!r}")
        if not 1 <= count <= 3:
            return bad("click count must be 1-3")
        return Command("click", {"x": xy[0], "y": xy[1], "button": button, "count": count}, raw, index)

    if verb == "drag":
        v = _nums(tokens, 4)
        if v is None:
            return bad("drag needs X1 Y1 X2 Y2")
        if not (in_bounds(v[0], v[1]) and in_bounds(v[2], v[3])):
            return bad("drag point outside screenshot")
        return Command("drag", {"x1": v[0], "y1": v[1], "x2": v[2], "y2": v[3]}, raw, index)

    if verb == "scroll":
        v = _nums(tokens, 4)
        if v is None:
            return bad("scroll needs X Y DX DY")
        if not in_bounds(v[0], v[1]):
            return bad("scroll point outside screenshot")
        return Command("scroll", {"x": v[0], "y": v[1], "dx": v[2], "dy": v[3]}, raw, index)

    if verb == "inspect":
        v = _nums(tokens, 4)
        if v is None:
            return bad("inspect needs X Y W H")
        if v[2] <= 0 or v[3] <= 0:
            return bad("inspect needs positive W H")
        return Command("inspect", {"x": v[0], "y": v[1], "w": v[2], "h": v[3]}, raw, index)

    if verb == "press":
        if not tokens:
            return bad("press needs KEY[+KEY]")
        combo = parse_combo(rest.replace(" ", "")) if "+" in rest else parse_combo(tokens[0])
        if combo is None:
            return bad(f"unknown key in {rest!r}")
        return Command("press", {"keys": combo}, raw, index)

    if verb in {"hold", "release"}:
        if not tokens:
            return bad(f"{verb} needs KEY")
        if tokens[0].lower() == "mouse":
            # hold mouse [left|right|middle] / release mouse: press or release a
            # button at the current pointer (pair with move for drags).
            button = tokens[1].lower() if len(tokens) > 1 else "left"
            if button not in {"left", "right", "middle"}:
                return bad(f"unknown mouse button {tokens[1]!r}")
            return Command(verb, {"key": "mouse", "button": button, "modifier": False}, raw, index)
        key = normalize_key(tokens[0])
        if key is None:
            if verb == "release" and tokens[0].lower() == "all":
                return Command("release", {"key": "all"}, raw, index)
            return bad(f"unknown key {tokens[0]!r}")
        return Command(verb, {"key": key, "modifier": key in MODIFIERS}, raw, index)

    if verb == "wait":
        v = _nums(tokens, 1)
        if v is None:
            return bad("wait needs MS")
        if not 0 <= v[0] <= MAX_WAIT_MS:
            return bad(f"wait must be 0-{MAX_WAIT_MS} ms")
        return Command("wait", {"ms": v[0]}, raw, index)

    if verb == "task":
        sub, _, tail = rest.partition(" ")
        sub = sub.lower()
        if sub == "add":
            text = _unquote(tail)
            if not text:
                return bad("task add needs text")
            return Command("task", {"op": "add", "text": text}, raw, index)
        if sub in {"activate", "done"}:
            tid = tail.strip().strip('"')
            if not re.fullmatch(r"[0-9]{1,18}", tid):
                return bad(f"task {sub} needs a numeric ID")
            return Command("task", {"op": sub, "id": int(tid)}, raw, index)
        return bad("task needs add|activate|done")

    return None


# --------------------------------------------------------------- coordinates
# How a model writes X and Y. "pixels": screenshot pixels (the grammar's
# native space). "norm1000": a 0-1000 grid over the screenshot, x then y,
# which Gemini models use whatever the prompt says. Lines in "norm1000" are
# validated on the grid, then converted to the frame's pixels (the whole
# display or the app crop, whichever the frame is) and rewritten, so the
# safety gate, the logs and the client only ever see pixels.
PIXELS, NORM1000 = "pixels", "norm1000"
COORDINATE_SPACES = (PIXELS, NORM1000)
GRID = 1000


def grid_to_px(value: int, size: int) -> int:
    """0-1000 grid -> [0, size - 1] pixels (same rule as Gemini computer use)."""
    v = max(0, min(GRID - 1, value))
    return max(0, min(size - 1, int(v / GRID * size)))


def grid_len_to_px(value: int, size: int) -> int:
    """A width or height on the grid -> pixels, at least 1."""
    return max(1, round(max(0, min(GRID, value)) / GRID * size))


def format_command(cmd: Command) -> str:
    """Canonical line for a pointer command (used after a coordinate change)."""
    a = cmd.args
    if cmd.verb in {"move", "double"}:
        return f"{cmd.verb} {a['x']} {a['y']}"
    if cmd.verb == "click":
        tail = f" {a['button']}" + (f" x{a['count']}" if a["count"] > 1 else "")
        return f"click {a['x']} {a['y']}{tail}"
    if cmd.verb == "drag":
        return f"drag {a['x1']} {a['y1']} {a['x2']} {a['y2']}"
    if cmd.verb == "scroll":
        return f"scroll {a['x']} {a['y']} {a['dx']} {a['dy']}"
    if cmd.verb == "inspect":
        return f"inspect {a['x']} {a['y']} {a['w']} {a['h']}"
    return cmd.raw


def grid_to_frame(cmd: Command, width: int, height: int) -> Command:
    """Convert a command written on the 0-1000 grid to frame pixels.

    Points and inspect sizes are scaled; scroll amounts (DX DY) stay as they
    are, since the grammar defines them as an amount to scroll, not a place.
    """
    if cmd.verb not in POINTER:
        return cmd
    a = dict(cmd.args)
    for kx, ky in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if kx in a:
            a[kx], a[ky] = grid_to_px(a[kx], width), grid_to_px(a[ky], height)
    if cmd.verb == "inspect":
        a["w"], a["h"] = grid_len_to_px(a["w"], width), grid_len_to_px(a["h"], height)
    out = Command(cmd.verb, a, cmd.raw, cmd.index, source=cmd.raw)
    out.raw = format_command(out)
    return out


@dataclass
class LineParser:
    """Feed streamed text; get complete, validated commands back immediately.

    `width`/`height` are the frame's pixel size. With `space="norm1000"` the
    model's numbers are read on a 0-1000 grid and converted to that size.
    """

    width: int | None = None
    height: int | None = None
    buffer: str = ""
    count: int = 0
    in_fence: bool = False
    in_think: bool = False
    prose: list[str] = field(default_factory=list)
    space: str = PIXELS
    controls: dict[int, Spot] = field(default_factory=dict)  # what `#7` means this turn
    clicked: int | None = None  # the control the last click landed on

    def __post_init__(self) -> None:
        if self.space not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space {self.space!r}; use one of {COORDINATE_SPACES}")
        if self.space == NORM1000 and not (self.width and self.height and self.width > 0 and self.height > 0):
            # Without the frame size, grid points cannot be converted and
            # would reach the client as if they were pixels.
            raise ValueError(f"{NORM1000} needs the frame width and height, got {self.width}x{self.height}")

    def feed(self, chunk: str) -> list[Parsed]:
        self.buffer += chunk
        out: list[Parsed] = []
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            out.extend(self._line(line))
        return out

    def flush(self) -> list[Parsed]:
        line, self.buffer = self.buffer, ""
        return self._line(line) if line.strip() else []

    def _line(self, line: str) -> list[Parsed]:
        # Ignore <think>...</think> reasoning blocks emitted by local thinking models.
        while True:
            if self.in_think:
                end = line.lower().find("</think>")
                if end == -1:
                    if line.strip():
                        self.prose.append(line.strip())
                    return []
                line = line[end + len("</think>"):]
                self.in_think = False
            start = line.lower().find("<think>")
            if start == -1:
                break
            before = line[:start]
            after = line[start + len("<think>"):]
            end = after.lower().find("</think>")
            if end != -1:
                line = before + after[end + len("</think>"):]
                continue
            self.in_think = True
            line = before
            break
        stripped = line.strip()
        if not stripped:
            return []
        if stripped.startswith("```"):
            self.in_fence = not self.in_fence
            rest = stripped.lstrip("`").strip()
            # ```text  -> language tag, ignore; ```click 1 2``` -> command
            if not rest or re.fullmatch(r"[A-Za-z0-9_-]+", rest) and rest.lower() not in VERBS:
                return []
            line = rest
        numbered = self._numbered(line)
        if numbered is not None:
            return numbered
        if self.space == NORM1000:
            # Validate on the grid (0..1000 inclusive), then convert.
            p = parse_line(line, width=GRID + 1, height=GRID + 1, index=self.count)
            if isinstance(p, Command):
                p = grid_to_frame(p, self.width, self.height)
        else:
            p = parse_line(line, width=self.width, height=self.height, index=self.count)
        if isinstance(p, Command) and p.verb in {"click", "double", "move"}:
            self._recognize(p)
        if p is None:
            if stripped:
                self.prose.append(stripped)
            return []
        return self._emit(p)


    def _recognize(self, cmd: Command) -> None:
        """Models often copy a control's place from the list instead of its
        number. They mean the control, so it gets the same care."""
        for n, spot in self.controls.items():
            x, y = spot.x, spot.y
            if self.space == NORM1000:
                x, y = (grid_to_px(round(v * GRID / size), size) for v, size in ((x, self.width), (y, self.height)))
            if (cmd.args["x"], cmd.args["y"]) == (x, y):
                cmd.args["x"], cmd.args["y"] = spot.x, spot.y
                cmd.on, cmd.control = (n,), spot.name
                cmd.source = cmd.as_written
                return

    def _numbered(self, line: str) -> list[Parsed] | None:
        """`click #7` and friends. None when the line names no control."""
        s = _clean(line)
        m = re.match(r"([A-Za-z_]+)\s*(#\d.*)$", s, re.S)
        verb = m and VERB_ALIASES.get(m.group(1).lower(), m.group(1).lower())
        if verb == "press":
            verb = "click"
        if verb not in {"click", "double", "move", "scroll", "drag", "type"}:
            return self._numbered_drag(s) if re.match(r"drag\b.*#\d", s, re.I) else None
        text = None
        rest = m.group(2)
        if verb == "type":
            t = re.match(r"(#\d+)[\s,:]*([\"'].*)$", rest, re.S)
            if t is None:
                return None  # `type #1 fan` types that text
            rest, text = t.groups()
        elif verb == "drag":
            return self._numbered_drag(s)
        # A name written after the number is only a reminder: click #7 [button "Save"]
        rest = re.sub(r"\[(left|right|middle|x[1-3])\]", r"\1", rest, flags=re.I)
        rest = re.sub(r"\s*(\[.*\]|\".*\"|\(.*\))\s*", " ", rest).strip()
        number, _, options = rest.partition(" ")
        n = int(re.match(r"#(\d+)", number).group(1)[:9])
        spot = self.controls.get(n)
        if spot is None:
            return self._emit(Rejected(s, self._unknown(n)))
        if verb == "click":
            options = _click_options(options, spot)
            if options is None:
                return self._emit(Rejected(s, f"write only: click #{n}"))
        head = "click" if m.group(1).lower() == "press" else m.group(1).lower()  # keeps "rightclick"
        cmd = parse_line(f"{head} {spot.x} {spot.y} {options}", width=self.width, height=self.height)
        if text is not None and spot.read_only:
            return self._emit(Rejected(s, f"#{n} cannot be typed in: click it and choose"))
        if text is not None:
            typed = parse_line(f"type {text}")
            if not isinstance(typed, Command):
                return self._emit(typed or Rejected(s, 'type #N needs "text"'))
            cmd = parse_line(f"click {spot.x} {spot.y}", width=self.width, height=self.height)
        if not isinstance(cmd, Command):
            return self._emit(Rejected(s, cmd.reason if cmd else f"cannot read {options!r}"))
        cmd.raw = format_command(cmd)
        cmd.source = f"{head if text is None else 'click'} #{n} [{spot.label}]" + (f" {options}" if options else "")
        cmd.on, cmd.control = (n,), spot.name
        if text is None:
            return self._emit(cmd)
        # A click in a filled field puts the caret in the middle of what is there.
        end = [parse_line("press end")] if spot.is_field else []
        return self._emit(cmd, *end, typed)

    def _numbered_drag(self, s: str) -> list[Parsed]:
        tokens = [t for t in re.split(r"[\s,]+", re.sub(r"\[[^\]]*\]", " ", s))[1:] if t and t.lower() != "to"]
        points: list[tuple[int, int]] = []
        on: list[int | None] = []
        while tokens and len(points) < 2:
            m = re.fullmatch(r"#(\d{1,9})", tokens[0])
            if m:
                spot = self.controls.get(int(m.group(1)))
                if spot is None:
                    return self._emit(Rejected(s, self._unknown(int(m.group(1)))))
                points.append((spot.x, spot.y))
                on.append(int(m.group(1)))
                tokens = tokens[1:]
                continue
            xy = _nums(tokens, 2)
            if xy is None:
                break
            if self.space == NORM1000:
                if not all(0 <= v <= GRID for v in xy):
                    return self._emit(Rejected(s, "drag point outside screenshot"))
                xy = [grid_to_px(xy[0], self.width), grid_to_px(xy[1], self.height)]
            points.append((xy[0], xy[1]))
            on.append(None)
            tokens = tokens[2:]
        if len(points) < 2 or tokens:
            return self._emit(Rejected(s, "drag needs two places: #A #B, or #A X Y"))
        (x1, y1), (x2, y2) = points
        cmd = parse_line(f"drag {x1} {y1} {x2} {y2}", width=self.width, height=self.height)
        if isinstance(cmd, Command):
            cmd.source, cmd.on = s, tuple(on)
            return self._emit(cmd)
        return self._emit(Rejected(s, cmd.reason))

    def _unknown(self, n: int) -> str:
        return f"no control #{n} in this turn's list" if self.controls else "there is no list of controls this turn; use X Y"

    def _emit(self, *parsed: Parsed) -> list[Parsed]:
        out = list(parsed)
        for i, p in enumerate(out):
            if isinstance(p, Command):
                if p.verb == "type" and self.clicked is not None and self.controls[self.clicked].read_only:
                    p = out[i] = Rejected(p.raw, f"#{self.clicked} cannot be typed in: click it and choose")
                elif p.verb in {"click", "double", "drag", "key"}:
                    self.clicked = p.on[0] if p.on and p.verb in {"click", "double"} else None
            p.index = self.count
            self.count += 1
        return out


def parse_all(text: str, *, width: int | None = None, height: int | None = None, space: str = PIXELS) -> list[Parsed]:
    p = LineParser(width=width, height=height, space=space)
    return p.feed(text) + p.flush()


def coordinate_space(provider, override: str | None = None) -> str:
    """The space a planner writes coordinates in: `override` (config) when it
    names a space, else the provider's own `coordinate_space`, else pixels."""
    if override and override != "auto":
        if override not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space {override!r}; use auto or one of {COORDINATE_SPACES}")
        return override
    space = getattr(provider, "coordinate_space", PIXELS)
    return space if space in COORDINATE_SPACES else PIXELS


def model_space(model: str) -> str:
    """Convention by model id, for adapters that serve many vendors' models."""
    return NORM1000 if "gemini" in model.lower() else PIXELS
