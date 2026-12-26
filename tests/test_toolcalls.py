"""Models that act through tool calls. Every call must end up as the same
command line another model would have written, and go through the same checks."""
import asyncio
import json
from pathlib import Path

import pytest

from tandem.act.atspi import Reading, Target
from tandem.act.executor import Executor
from tandem.act.quartz import DryRunBackend
from tandem.brain import Brain, BrainConfig
from tandem.brain.controls import Controls
from tandem.capture.displays import WindowInfo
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


@pytest.mark.parametrize("args,line", [
    ({"element": "19"}, "click #19 left"),  # NorthCUA-Nano, 67 times in four rounds
    ({"element": '#17 button "Submit"'}, "click #17 left"),
    ({"element": "15", "control": 15, "x": 203, "y": 361}, "click #15 left"),
    ({"element": "19", "x": 203, "y": 361}, "click 203 361 left"),
    ({"element": "3 stars"}, "click 0 left"), ({"element": "2024"}, "click 0 left"),
])
def test_a_control_named_in_the_description(args, line):
    assert as_line("click", args) == line


def test_a_point_with_its_x_in_the_control_field_too_is_a_point():
    """What Holo4-35B sent for a star that no list has, 16 turns in a row."""
    assert as_line("click", {"control": 225, "x": 225, "y": 578}) == "click 225 578 left"
    assert as_line("click", {"control": 225}) == "click #225 left", "a number alone is still a control, and refused if there is none"
    assert as_line("click", {"control": 7, "x": 225, "y": 578}) == "click #7 left"


@pytest.mark.parametrize("keys,line", [
    ('["ctrl", "a"]', "press ctrl+a"),  # what Holo4-35B sent, 14 turns in a row
    (["ctrl", "shift", "t"], "press ctrl+shift+t"), (["enter"], "press enter"), ("ctrl+a", "press ctrl+a"), ("[", "press ["),
])
def test_keys_may_come_as_a_list(keys, line):
    assert as_line("press", {"keys": keys}) == line


def test_the_tools_go_out_with_the_request_and_only_when_asked_for(mock):
    seen = mock(lambda r: sse(deltas(begin(0, "done", '{"summary": "ok"}'))))
    p = OpenAICompatibleProvider("qwen3.5-4b", None, "http://localhost:1/v1")

    async def go(**kw):
        return [c async for c in p.stream(MSGS, max_tokens=50, **kw)]

    asyncio.run(go(tools=TOOLS))
    asyncio.run(go())
    first, second = (json.loads(r.content) for r in seen)
    assert [t["function"]["name"] for t in first["tools"]] == [t.name for t in TOOLS] and first["parallel_tool_calls"]
    assert first["temperature"] == 0.8 and "tool_choice" not in first
    assert first["chat_template_kwargs"] == {"preserve_thinking": False} and "chat_template_kwargs" not in second
    assert "tools" not in second and second["temperature"] == 0.2, "other models as before"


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


def run(mock, replies, model="northcua-nano", between=None, controls=None, **cfg):
    bodies = []

    def answer(request):
        bodies.append(json.loads(request.content))
        if between:
            between(brain, len(bodies))
        return sse(replies[min(len(bodies), len(replies)) - 1])

    mock(answer)
    clock, ring, ks, backend = SessionClock(), FrameRing(), KillSwitch(), DryRunBackend()
    ring.push(Frame(b"\xff\xd8jpeg", 1000, 500, clock.now(), display=DISPLAY))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(provider=OpenAICompatibleProvider(model, None, "http://localhost:1/v1"), decider=decider, ring=ring,
                  executor=Executor(backend, clock, ks), gate=SafetyGate(decider), clock=clock, killswitch=ks,
                  controls=controls, config=BrainConfig(**{"max_turns": 3, "app_response_timeout_s": 0.02, **cfg}), printer=lambda m: None)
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
    told = bodies[1]["messages"][-1]["content"][-1]["text"]
    assert "secret" not in told.split("Feedback")[0], "typed into whatever had the focus"
    assert "There is no tool" in told or "click needs X Y" in told


@pytest.mark.parametrize("model,setting,used", [
    ("NorthCUA-Nano-Q6_K", "auto", True), ("Hcompany/Holo4-35B-A3B-GGUF:Q4_K_M", "auto", True), ("holo-3.1-4b", "auto", True),
    ("tandem-holo31-4b-r2", "auto", True), ("tandem-holo31-4b-r2-q4km", "auto", True), ("tandem-4b", "auto", True),
    ("VibeCodyH/tandem-4b-r2", "auto", True),
    ("hologram-7b", "auto", False), ("qwen/qwen3.5-9b", "auto", True), ("qwen3.5-4b", "off", False),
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


def pictures(message):
    return sum(p["type"] == "image_url" for p in message["content"]) if isinstance(message["content"], list) else 0


def words(message):
    return message["content"] if isinstance(message["content"], str) else "".join(p.get("text", "") for p in message["content"])


def clicks(n):
    return [deltas(begin(0, "click", json.dumps({"x": 100 + 9 * i, "y": 100})), begin(1, "wait", '{"ms": 1}')) for i in range(n)]


def test_later_turns_are_a_conversation_the_api_accepts(mock):
    """The rules are the API's: a message with calls is followed by one answer
    per call, under the same id, before anybody else speaks."""
    button = Controls(read=lambda w, budget_s: Reading([Target("button", "Save", 20, 20, 80, 40)], w), refind=lambda t, w: t,
                      window=lambda: WindowInfo(pid=-1, title="Editor", app="editor", x=0, y=0, w=2000, h=1000))
    _, bodies, _ = run(mock, clicks(5), controls=button, max_turns=5)
    last = bodies[-1]["messages"]
    assert [m["role"] for m in last] == ["system"] + ["user", "assistant", "tool", "tool"] * 4 + ["user"]
    ids = []
    for i, m in enumerate(last):
        if m["role"] == "assistant":
            asked = [c["id"] for c in m["tool_calls"]]
            assert asked == [t["tool_call_id"] for t in last[i + 1:i + 1 + len(asked)]]
            ids += asked
    assert len(set(ids)) == len(ids) == 8
    assert json.loads(last[2]["tool_calls"][0]["function"]["arguments"]) == {"x": 100, "y": 100}, "as the model wrote it"
    assert "click" in last[3]["content"] and "wait" in last[4]["content"]
    users = [m for m in last if m["role"] == "user"]
    assert [pictures(m) for m in users] == [0, 0, 1, 1, 1], "more than three screenshots make Holo4 worse, its makers say"
    assert ["[old screenshot left out]" in words(m) for m in users] == [True, True, False, False, False]
    assert ["Task: t" in words(m) for m in users] == [True] + [False] * 4
    assert ["Controls in the active window" in words(m) for m in users] == [False] * 4 + [True], "old numbers mean nothing now"


def test_a_long_task_keeps_its_beginning_and_stays_short(mock):
    _, bodies, _ = run(mock, clicks(40), max_turns=35)
    last = bodies[-1]["messages"]
    turns = [sum(m["role"] == "user" for m in b["messages"]) for b in bodies]
    assert turns[:22] == list(range(1, 23)) and turns[22:33] == [13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 13]
    assert "Task: t" in words(last[1])
    assert json.loads(last[-4]["tool_calls"][0]["function"]["arguments"])["x"] == 100 + 9 * 33, "the turn before this one"
    shown = [sum(pictures(m) for m in b["messages"] if m["role"] == "user") for b in bodies]
    assert shown[:7] == [1, 2, 3, 2, 3, 2, 3] and max(shown) == 3 and min(shown[1:]) == 2


def test_most_turns_only_add_to_what_a_local_server_already_read(mock):
    """Its cache works up to the first difference. The newest message always
    differs, because its list of controls is not repeated."""
    _, bodies, _ = run(mock, clicks(12), max_turns=12)
    sent = [b["messages"] for b in bodies]
    kept = [all(a == b for a, b in zip(old[:-1], new)) for old, new in zip(sent, sent[1:])]
    assert kept == [True, True, False] + [True, False] * 4


def test_a_task_that_changes_on_the_way_is_said_again(mock):
    def between(brain, turn):
        if turn == 2:
            brain.task = "something else"

    _, bodies, _ = run(mock, clicks(4), between=between, max_turns=4)
    newest = [words(b["messages"][-1]) for b in bodies]
    assert ["Task: " in n for n in newest] == [True, False, True, False] and "Task: something else" in newest[2]


def test_the_next_task_starts_a_new_conversation(mock):
    bodies = []

    def answer(request):
        bodies.append(json.loads(request.content))
        return sse(DONE)

    mock(answer)
    clock, ring, ks = SessionClock(), FrameRing(), KillSwitch()
    ring.push(Frame(b"\xff\xd8jpeg", 1000, 500, clock.now(), display=DISPLAY))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    brain = Brain(provider=OpenAICompatibleProvider("northcua-nano", None, "http://localhost:1/v1"), decider=decider, ring=ring,
                  executor=Executor(DryRunBackend(), clock, ks), gate=SafetyGate(decider), clock=clock, killswitch=ks,
                  config=BrainConfig(max_turns=3), printer=lambda m: None)
    asyncio.run(brain.run("first"))
    asyncio.run(brain.run("second"))
    assert [m["role"] for m in bodies[-1]["messages"]] == ["system", "user"] and "Task: second" in words(bodies[-1]["messages"][1])


def test_what_the_model_noted_stays_when_its_screenshot_goes(mock):
    first = [{"choices": [{"delta": {"content": "<think>\nlong thoughts\n</think>\n\nThe code is 4711."}}]}]
    _, bodies, _ = run(mock, [first + clicks(1)[0]] + clicks(4)[1:], max_turns=4)
    said = [m["content"] for m in bodies[-1]["messages"] if m["role"] == "assistant"]
    assert said == ["The code is 4711.", "", ""]


def test_an_answer_without_a_call_is_not_shown_to_the_model_again(mock):
    """Holo-3.1-4B wrote "Task 1/16 Complete" once, read it, and wrote it 15 times more."""
    words_only = [{"choices": [{"delta": {"content": "Task 1/16 Complete"}}]}]
    _, bodies, _ = run(mock, [words_only] + clicks(3), max_turns=3)
    assert [m["role"] for m in bodies[1]["messages"]] == ["system", "user"]
    assert "Task: t" in words(bodies[1]["messages"][1]) and "no usable tool call" in words(bodies[1]["messages"][1])
    assert "1/16" not in json.dumps(bodies[1:])


def test_nothing_runs_after_a_sentence_that_was_refused(mock):
    both = [{"choices": [{"delta": {"content": "Drag the smaller box into the larger one.\npress return\nclick 5 5\n"}}]}]
    _, bodies, downs = run(mock, [both, DONE], max_turns=2)
    assert downs == [] and "Drag" not in words(bodies[1]["messages"][-1])


def test_broken_json_is_not_sent_back(mock):
    """llama.cpp b13559 answers 500 to a conversation with half a call in it."""
    _, bodies, _ = run(mock, [deltas(begin(0, "click", '{"x": 5'))] + clicks(2), max_turns=2)
    call, = bodies[1]["messages"][2]["tool_calls"]
    assert json.loads(call["function"]["arguments"]) == {}
