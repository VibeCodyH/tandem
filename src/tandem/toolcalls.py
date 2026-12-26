"""Tool calls for models that were trained to act through them.

Some small computer-use models point well when they answer with tool calls and
badly when asked to write `click 412 300`. For those, Tandem offers its commands
as tools and turns every call back into a command line, so the parser, the
safety gate and the logs are the same for every model.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterator

from .types import ToolSpec


def _tool(name: str, about: str, need: tuple[str, ...] = (), **props: dict) -> ToolSpec:
    return ToolSpec(name, about, {"type": "object", "properties": props, "required": list(need)})


def _int(about: str) -> dict:
    return {"type": "integer", "description": about}


def _str(about: str) -> dict:
    return {"type": "string", "description": about}


_X, _Y = _int("0-1000 across the screenshot"), _int("0-1000 down the screenshot")
_CONTROL = _int("number of a listed control, without the #; when given, x and y are not needed")

TOOLS: tuple[ToolSpec, ...] = (
    _tool("click", "Click a listed control by its number, or a point.", ("element",),
          element=_str("the target in a few words: its text, what it is, where it is"), control=_CONTROL, x=_X, y=_Y,
          button={"type": "string", "enum": ["left", "right", "middle"]},
          count=_int("2 for a double click, 3 selects all text in a field")),
    _tool("type", "Type text. With control, clicks that field first.", ("text",), text=_str("the text"), control=_CONTROL),
    _tool("press", "Press a key or shortcut.", ("keys",), keys=_str("for example return, ctrl+a, tab")),
    _tool("scroll", "Scroll at a point.", ("x", "y", "amount"), x=_X, y=_Y, amount=_int("pixels, positive scrolls down")),
    _tool("drag", "Drag from one point to another.", ("x1", "y1", "x2", "y2"), x1=_X, y1=_Y, x2=_X, y2=_Y),
    _tool("move", "Move the pointer.", ("x", "y"), x=_X, y=_Y),
    _tool("open", "Open a website, a site by name, or an app.", ("target",), target=_str("a URL or a name")),
    _tool("wait", "Wait.", ("ms",), ms=_int("milliseconds")),
    _tool("say", "Say something short to the user. Only when you need them.", ("text",), text=_str("one short sentence")),
    _tool("done", "The whole task is complete.", ("summary",), summary=_str("one short sentence")),
)
_NAMES = {t.name for t in TOOLS}
NO_SUCH_TOOL = "There is no tool"


def use_tools(provider, setting: str = "auto") -> bool:
    """Whether this planner answers with tool calls: `setting` (config) when it
    is on or off, else what the provider says suits its model."""
    if setting not in {"auto", "on", "off"}:
        raise ValueError(f"unknown tool_calls setting {setting!r}; use auto, on or off")
    able = getattr(provider, "can_call_tools", False)
    return able and (setting == "on" or (setting == "auto" and getattr(provider, "wants_tools", False)))


def model_wants_tools(model: str) -> bool:
    """Measured on Tandem's own click test: these aim well with tool calls and
    miss most targets when they write command lines."""
    return bool(re.search(r"northcua|qwen3\.?5|holo-?[34]|tandem-?(?:holo|4b|9b|35b|cu|computer-?use)", model.lower().replace("_", "-")))


def as_line(name: str, args: dict[str, Any]) -> str | None:
    """A tool call as a command line, or None for a tool that does not exist.

    What is missing or wrong is left for the parser to refuse, which also keeps
    the commands after it from running.
    """

    def word(key: str, default: str = "") -> str:
        value = args.get(key)
        return default if value is None else " ".join(str(value).split())

    def text(key: str) -> str:
        return json.dumps(str(args.get(key) or ""), ensure_ascii=False)

    number = word("control").lstrip("#")
    if number == word("x") and word("y"):
        number = ""  # Holo4 fills in x twice when it means a point
    if not number and not word("x"):
        named = re.match(r"#?(\d{1,3})$|#(\d{1,3})\b", word("element"))  # NorthCUA puts the number there
        number = named[1] or named[2] if named else ""
    on = f"#{number}" if number and number != "0" else ""
    if name == "click":
        line = f"click {on or _point(word('x'), word('y'))} {word('button', 'left')}"
        return line + (f" x{word('count')}" if word("count", "1") != "1" else "")
    if name == "type":
        return f"type {on} {text('text')}" if on else f"type {text('text')}"
    if name == "press":
        return f"press {_chord(args.get('keys'))}"
    if name == "scroll":
        return f"scroll {_point(word('x'), word('y'))} 0 {word('amount')}"
    if name == "drag":
        return f"drag {_point(word('x1'), word('y1'))} {_point(word('x2'), word('y2'))}"
    if name == "move":
        return f"move {_point(word('x'), word('y'))}"
    if name == "open":
        return f"open {text('target')}"
    if name == "wait":
        return f"wait {word('ms')}"
    if name == "say":
        return f"say {text('text')}"
    if name == "done":
        return f"done {text('summary')}"
    return None


def _chord(keys: Any) -> str:
    """`ctrl+a`, also from a list of keys, which is what Holo4 was trained to write."""
    if isinstance(keys, str) and keys.lstrip().startswith("["):
        try:
            keys = json.loads(keys)
        except ValueError:
            pass
    parts = keys if isinstance(keys, list) else [keys or ""]
    return " ".join("+".join(str(k) for k in parts).split())


def _point(x: str, y: str) -> str:
    return f"{x} {y}" if x and y else "0"  # half a point is refused, never guessed


def _is_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


class CallReader:
    """Puts streamed tool calls back together, one command line per call.

    A line comes out the moment its call is complete, while the model is still
    writing the next one.
    """

    def __init__(self) -> None:
        self._calls: dict[int, dict[str, Any]] = {}
        self.stopped = False  # after a call nobody understands, nothing else may run
        self.seen = False
        self.bad_json: list[str] = []

    def feed(self, deltas: list[dict]) -> Iterator[str]:
        for d in deltas:
            self.seen = True
            index = d.get("index")
            again = self._calls.get(index)
            if index is None or (again and again["sent"] and (d.get("function") or {}).get("name")):
                index = len(self._calls)  # some servers send whole calls and do not number them
            yield from self._finish(before=index)
            call = self._calls.setdefault(index, {"name": "", "arguments": "", "sent": False})
            fn = d.get("function") or {}
            call["name"] += fn.get("name") or ""
            args = fn.get("arguments")
            call["arguments"] += args if isinstance(args, str) else json.dumps(args) if args else ""
            if _is_object(call["arguments"]):
                yield from self._send(call)

    @property
    def made(self) -> list[dict[str, str]]:
        """The calls that were passed on, as the model wrote them. Half a call
        is shown as an empty one: servers refuse to read broken JSON back."""
        return [{"name": c["name"], "arguments": c["arguments"] if _is_object(c["arguments"]) else "{}"}
                for _, c in sorted(self._calls.items()) if c["sent"]]

    def flush(self) -> Iterator[str]:
        yield from self._finish(before=None)

    def _finish(self, before: int | None) -> Iterator[str]:
        for index in sorted(self._calls):
            if before is None or index < before:
                yield from self._send(self._calls[index])

    def _send(self, call: dict[str, Any]) -> Iterator[str]:
        if call["sent"] or self.stopped:
            return
        call["sent"] = True
        try:
            args = json.loads(call["arguments"] or "{}")
        except ValueError:
            self.bad_json.append(call["name"])
            args = {}
        line = as_line(call["name"], args if isinstance(args, dict) else {})
        if line is None:
            self.stopped = True
            names = ", ".join(sorted(_NAMES))
            line = f"{NO_SUCH_TOOL} {' '.join(call['name'].split())[:40]!r}. Use one of: {names}."
        yield line + "\n"
