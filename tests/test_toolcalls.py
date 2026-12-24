"""Models that act through tool calls. Every call must end up as the same
command line another model would have written, and go through the same checks."""
import asyncio
import json
from pathlib import Path

import pytest

from tandem.act.executor import Executor
from tandem.act.quartz import DryRunBackend
from tandem.brain import Brain, BrainConfig
from tandem.capture.ring import FrameRing
from tandem.clock import SessionClock
from tandem.commands import Rejected, parse_line
from tandem.config import Config
from tandem.decide.fake import FakeDecider
from tandem.providers import get_provider
from tandem.providers.openai_compatible import OpenAICompatibleProvider
from tandem.safety.gate import SafetyGate
from tandem.safety.killswitch import KillSwitch
from tandem.toolcalls import TOOLS, CallReader, as_line
from tandem.types import DisplayGeometry, Frame

from test_providers import FRAME, MSGS, mock, sse  # noqa: F401  mock is a fixture


def deltas(*parts):
    return [{"choices": [{"delta": {"tool_calls": [p]}}]} for p in parts]


def begin(i, name, args=""):
    return {"index": i, "id": f"c{i}", "type": "function", "function": {"name": name, "arguments": args}}


def more(i, args):
    return {"index": i, "function": {"arguments": args}}


def lines_of(events, mock):
    mock(lambda r: sse(events))
    p = OpenAICompatibleProvider("qwen3.5-4b", None, "http://localhost:1/v1")

    async def go():
        return [c async for c in p.stream(MSGS, images=(FRAME,), tools=TOOLS, max_tokens=50)]

    return asyncio.run(go())


def test_streamed_calls_come_out_one_line_at_a_time(mock):
    got = lines_of(deltas(begin(0, "click"), more(0, '{"control"'), more(0, ": 7}"), begin(1, "type"), more(1, '{"text": "a \\"b\\"\\nc"}')), mock)
    assert got == ["click #7 left\n", 'type "a \\"b\\"\\nc"\n']
    assert parse_line(got[1]).args["text"] == 'a "b"\nc'


def test_what_llama_server_really_sends(mock):
    """Two answers from NorthCUA on llama.cpp b13559, as they came over the wire."""
    events = [json.loads(line) for line in (Path(__file__).parent / "data/llama_server_tool_calls.jsonl").read_text().splitlines()]
    first, second = ([e for e in events if e["id"] == i] for i in ("chatcmpl-1", "chatcmpl-5"))
    assert lines_of(first, mock) == ["click #16 left\n", "click #17 left\n"]
    assert lines_of(second, mock) == ["click 243 575 left\n"]


def test_the_tools_go_out_with_the_request_and_only_when_asked_for(mock):
    seen = mock(lambda r: sse(deltas(begin(0, "done", '{"summary": "ok"}'))))
    p = OpenAICompatibleProvider("qwen3.5-4b", None, "http://localhost:1/v1")

    async def go(**kw):
        return [c async for c in p.stream(MSGS, max_tokens=50, **kw)]

    asyncio.run(go(tools=TOOLS))
    asyncio.run(go())
    first, second = (json.loads(r.content) for r in seen)
    assert [t["function"]["name"] for t in first["tools"]] == [t.name for t in TOOLS] and first["parallel_tool_calls"]
    assert "tools" not in second


def test_a_model_that_writes_lines_anyway_is_still_heard(mock):
    assert "".join(lines_of([{"choices": [{"delta": {"content": c}}]} for c in ("click 1", "0 20\n")], mock)) == "click 10 20\n"


def test_what_a_model_says_next_to_its_calls_is_not_a_command(mock):
    events = [{"choices": [{"delta": {"content": "press return\n"}}]}] + deltas(begin(0, "wait", '{"ms": 5}'))
    assert lines_of(events, mock) == ["wait 5\n"]


def test_servers_that_send_whole_calls_without_numbering_them():
    whole = lambda name, args, **kw: {"function": {"name": name, "arguments": args}, **kw}
    for kw in ({}, {"index": 0}):
        r = CallReader()
        got = list(r.feed([whole("move", {"x": 1, "y": 2}, **kw), whole("press", '{"keys": "tab"}', **kw)])) + list(r.flush())
        assert got == ["move 1 2\n", "press tab\n"]


@pytest.mark.parametrize("name,args", [
    ("click", {}), ("click", {"x": 5}), ("click", {"x": 5, "y": 6, "button": "left\npress return"}), ("click", {"control": "Save"}),
    ("type", {}), ("press", {}), ("press", {"keys": "nonsense"}), ("scroll", {"amount": 300}), ("drag", {"x1": 1, "y1": 2, "x2": 3}),
    ("move", {"y": 4}), ("wait", {}), ("open", {}),
])
def test_a_call_with_something_missing_is_refused(name, args):
    line = as_line(name, args)
    assert "\n" not in line and isinstance(parse_line(line, width=1000, height=1000), (Rejected, type(None)))


# --------------------------------------------------------------- in the loop
DISPLAY = DisplayGeometry(1, 0, 0, 2000, 1000, 1.0)


def run(mock, replies, model="northcua-nano", **cfg):
    bodies = []

    def answer(request):
        bodies.append(json.loads(request.content))
        return sse(replies[min(len(bodies), len(replies)) - 1])

    mock(answer)
    clock, ring, ks, backend = SessionClock(), FrameRing(), KillSwitch(), DryRunBackend()
    ring.push(Frame(b"\xff\xd8jpeg", 1000, 500, clock.now(), display=DISPLAY))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(provider=OpenAICompatibleProvider(model, None, "http://localhost:1/v1"), decider=decider, ring=ring,
                  executor=Executor(backend, clock, ks), gate=SafetyGate(decider), clock=clock, killswitch=ks,
                  config=BrainConfig(max_turns=3, **cfg), printer=lambda m: None)
    result = asyncio.run(brain.run("t"))
    return result, bodies, [e for e in backend.posted if e.kind == "mouse_down"]


DONE = deltas(begin(0, "done", '{"summary": "ok"}'))


def test_a_call_lands_where_the_grid_says(mock):
    result, bodies, (down,) = run(mock, [deltas(begin(0, "click", '{"x": 500, "y": 250}')), DONE])
    assert result.status == "done"
    assert abs(down.x - 1000) <= 2 and abs(down.y - 250) <= 2  # half of 2000, a quarter of 1000
    system, user = bodies[0]["messages"][0]["content"], bodies[0]["messages"][1]["content"][-1]["text"]
    assert "calling the tools" in system and "command line" not in system + user


@pytest.mark.parametrize("first", [begin(0, "click", '{"x": 5}'), begin(0, "left_click", '{"x": 5, "y": 5}'), begin(0, "click", '{"x": 5')])
def test_nothing_runs_after_a_call_that_was_refused(mock, first):
    _, bodies, _ = run(mock, [deltas(first, begin(1, "type", '{"text": "secret"}'), begin(2, "press", '{"keys": "return"}')), DONE])
    told = bodies[1]["messages"][1]["content"][-1]["text"]
    assert "secret" not in told.split("Feedback")[0], "typed into whatever had the focus"
    assert "There is no tool" in told or "click needs X Y" in told


@pytest.mark.parametrize("model,setting,used", [
    ("NorthCUA-Nano-Q6_K", "auto", True), ("qwen/qwen3.5-9b", "auto", True), ("qwen3.5-4b", "off", False),
    ("llava", "auto", False), ("llava", "on", True), ("holo2-4b", "auto", False),
])
def test_which_models_are_offered_tools(mock, model, setting, used):
    line = [{"choices": [{"delta": {"content": 'done "ok"\n'}}]}]
    _, bodies, _ = run(mock, [DONE if used else line], model=model, tool_calls=setting)
    assert ("tools" in bodies[0]) == used


def test_a_provider_that_cannot_call_tools_is_left_alone(monkeypatch):
    from tandem.toolcalls import use_tools

    assert not use_tools(get_provider("fake:demo", Config()), "on")
    with pytest.raises(ValueError):
        use_tools(None, "maybe")
