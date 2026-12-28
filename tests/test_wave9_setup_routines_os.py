"""Wave 9 tests: 1-command `tandem model-setup`, anti-CSRF managed `llama-server`,
loopback discovery, `tandem connect`, secret-free semantic routines & voice macros,
reversible undo stack, 2-minute HMAC Continue checkpoint, chained local commands,
spatial/ordinal disambiguator, 2-slot Fast-4B escalation, GNOME/KDE Wayland portal,
pure-Python `jeepney` AT-SPI2, and Job-Object-supervised out-of-process UIA worker.
"""
from __future__ import annotations

import asyncio
from io import BytesIO
import json
from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace

import httpx
from PIL import Image
import pytest

from tandem import __version__
from tandem.act.atspi import Reading, Target
from tandem.act.atspi_jeepney import (
    AccessibleRef,
    STATE_CHECKED,
    STATE_FOCUSED,
    STATE_SENSITIVE,
    STATE_SHOWING,
    walk_tree,
)
from tandem.act.events import OSEvent
from tandem.act.executor import Executor
from tandem.act.gnome_portal import (
    EVDEV_BUTTONS,
    GnomePortalBackend,
    is_portal_available,
    key_to_keysym,
    mutter_idle_ms,
)
from tandem.act.history import ActionHistory, CheckpointLedger
from tandem.act.quartz import DryRunBackend
from tandem.act.uia_worker import SupervisedUIAWorker
from tandem.brain import Brain, BrainConfig
from tandem.capture.displays import WindowInfo
from tandem.capture.ring import FrameRing
from tandem.cli import build_parser
from tandem.clock import SessionClock
from tandem.decide.fake import FakeDecider
from tandem.local_commands import split_chained_commands, try_local_command
from tandem.model_setup import (
    HardwareProfile,
    ManagedLlamaServer,
    connect_mcp_client,
    discover_local_servers,
    install_model,
    recommend_tandem_quant,
)
from tandem.pointing import match_name
from tandem.providers.fake import FakeProvider
from tandem.routines import Routine, RoutineRecorder, RoutineRunner, RoutineStep, RoutineStore
from tandem.safety.gate import SafetyGate
from tandem.safety.killswitch import KillSwitch
from tandem.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1280, 720, 1.0)
WIN = WindowInfo(pid=7777, app="DemoApp", title="Workspace", x=100, y=50, w=1000, h=600)


# ------------------------------------ model_setup, ManagedLlamaServer, connect
def test_recommend_tandem_quant_tiers():
    r_6gb = recommend_tandem_quant(HardwareProfile("linux", 16.0, 6.0, gpu_name="RTX 3060"))
    assert r_6gb.quant == "Q4_K_M" and r_6gb.gpu_layers == -1
    assert r_6gb.model_file == "tandem-holo31-4b-r2-q4km.gguf"
    assert r_6gb.mmproj_file == "holo31-4b-mmproj.gguf"

    r_12gb = recommend_tandem_quant(HardwareProfile("win32", 32.0, 12.0, gpu_name="RTX 4070"))
    assert r_12gb.quant == "Q8_0" and r_12gb.gpu_layers == -1
    assert r_12gb.model_file == "tandem-holo31-4b-r2.gguf"

    r_mac16 = recommend_tandem_quant(HardwareProfile("darwin", 16.0, 12.0, unified_memory=True))
    assert r_mac16.quant == "Q8_0" and r_mac16.gpu_layers == -1

    r_mac8 = recommend_tandem_quant(HardwareProfile("darwin", 8.0, 6.0, unified_memory=True))
    assert r_mac8.quant == "Q4_K_M" and r_mac8.gpu_layers == -1

    r_cpu = recommend_tandem_quant(HardwareProfile("linux", 16.0, 2.0))
    assert r_cpu.quant == "Q4_K_M" and r_cpu.gpu_layers == 0

    r_override = recommend_tandem_quant(HardwareProfile("win32", 32.0, 16.0), quant_override="Q4_K_M")
    assert r_override.quant == "Q4_K_M"


def test_managed_llama_server_anti_csrf_relative_paths_and_lifecycle(tmp_path):
    unicode_dir = tmp_path / "cody_üñîçødé"
    unicode_dir.mkdir()
    model = unicode_dir / "Tandem-4B-R2-Q4_K_M.gguf"
    mmproj = unicode_dir / "mmproj-Tandem-4B-R2-F16.gguf"
    model.write_bytes(b"gguf")
    mmproj.write_bytes(b"mmproj")

    srv = ManagedLlamaServer(model_path=model, mmproj_path=mmproj, binary="/usr/bin/llama-server")
    assert srv.api_prefix.startswith("/t-") and len(srv.api_prefix) == 35
    assert srv.base_url == f"http://127.0.0.1:{srv.port}{srv.api_prefix}/v1"

    argv, cwd = srv.build_launch()
    assert cwd == unicode_dir
    assert argv[argv.index("-m") + 1] == "Tandem-4B-R2-Q4_K_M.gguf"
    assert argv[argv.index("--mmproj") + 1] == "mmproj-Tandem-4B-R2-F16.gguf"
    assert argv[argv.index("--api-prefix") + 1] == srv.api_prefix

    # Verify real child process spawn + clean termination (no orphan process)
    sleeper = ManagedLlamaServer(model_path=model, binary=sys.executable)
    sleeper.build_launch = lambda: ([sys.executable, "-c", "import time; time.sleep(30)"], unicode_dir)  # type: ignore[method-assign]
    url = sleeper.start()
    assert url.startswith("http://127.0.0.1:")
    assert sleeper._proc is not None and sleeper._proc.poll() is None
    sleeper.stop()
    assert sleeper._proc is None


def test_discover_local_servers_detects_ready_loading_and_ollama_cloud_warning():
    def handler(req: httpx.Request) -> httpx.Response:
        if ":8080" in str(req.url):
            return httpx.Response(503, json={"error": "Loading model"})
        if ":11434" in str(req.url):
            return httpx.Response(200, json={"data": [{"id": "qwen3-vl:cloud"}, {"id": "tandem-4b"}]})
        if ":1234" in str(req.url):
            return httpx.Response(200, json={"data": [{"id": "tandem-4b-r2"}]})
        raise httpx.ConnectError("refused")

    found = asyncio.run(
        discover_local_servers(
            [
                ("llama-server", "http://127.0.0.1:8080/v1"),
                ("ollama", "http://127.0.0.1:11434/v1"),
                ("lmstudio", "http://127.0.0.1:1234/v1"),
                ("vllm", "http://127.0.0.1:8000/v1"),
            ],
            transport=httpx.MockTransport(handler),
        )
    )
    by_v = {s.vendor: s for s in found}
    assert by_v["llama-server"].status == "loading"
    assert by_v["lmstudio"].status == "ready" and "tandem-4b-r2" in by_v["lmstudio"].models
    assert by_v["vllm"].status == "offline"
    assert by_v["ollama"].status == "ready"
    assert any(":cloud" in w for w in by_v["ollama"].warnings)


def test_install_model_and_connect_mcp_clients_and_cli(tmp_path):
    fetched: list[str] = []

    def fake_dl(url: str, dest: Path, _say):
        fetched.append(url)
        dest.write_bytes(b"weights")

    res = install_model(quant="Q4_K_M", dest_dir=tmp_path / "models", download_fn=fake_dl, say=lambda _m: None)
    assert len(fetched) == 2
    assert Path(res["model_path"]).is_file() and Path(res["mmproj_path"]).is_file()

    # Second run skips already-downloaded files
    fetched.clear()
    install_model(quant="Q4_K_M", dest_dir=tmp_path / "models", download_fn=fake_dl, say=lambda _m: None)
    assert fetched == []

    # Connect Claude Code (preserving existing server entry)
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"other": {"command": "foo"}}}), encoding="utf-8")
    p_claude, _ = connect_mcp_client("claude-code", home_dir=tmp_path, use_uvx=True)
    claude_data = json.loads(p_claude.read_text(encoding="utf-8"))
    assert "other" in claude_data["mcpServers"]
    assert claude_data["mcpServers"]["tandem"]["command"] == "uvx"
    expected_uvx_args = [
        "--from", f"git+https://github.com/VibeCodyH/tandem@v{__version__}", "tandem", "mcp",
    ]
    assert claude_data["mcpServers"]["tandem"]["args"] == expected_uvx_args

    # Connect Cursor
    p_cursor, _ = connect_mcp_client("cursor", home_dir=tmp_path)
    cursor_data = json.loads(p_cursor.read_text(encoding="utf-8"))
    assert cursor_data["mcpServers"]["tandem"] == {
        "command": sys.executable, "args": ["-m", "tandem.cli", "mcp"],
    }
    _, cursor_uvx = connect_mcp_client("cursor", home_dir=tmp_path, use_uvx=True, dry_run=True)
    assert json.loads(cursor_uvx)["mcpServers"]["tandem"]["args"] == expected_uvx_args
    assert json.loads(p_cursor.read_text(encoding="utf-8")) == cursor_data

    # Connect Codex TOML (idempotent update preserving existing config)
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
    p_codex, _ = connect_mcp_client("codex", home_dir=tmp_path, use_uvx=True)
    parsed = tomllib.loads(p_codex.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["tandem"] == {
        "command": "uvx", "args": expected_uvx_args,
    }
    # Rerunning without --uvx replaces an old launcher rather than adding a duplicate.
    _, _ = connect_mcp_client("codex", home_dir=tmp_path)
    parsed = tomllib.loads(p_codex.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-5"
    assert parsed["mcp_servers"]["tandem"] == {
        "command": sys.executable, "args": ["-m", "tandem.cli", "mcp"],
    }

    # CLI subcommand parsing
    parser = build_parser()
    a1 = parser.parse_args(["model-setup", "--quant", "Q4_K_M"])
    assert a1.cmd == "model-setup" and a1.quant == "Q4_K_M"
    a2 = parser.parse_args(["connect", "claude-code", "--uvx", "--dry-run"])
    assert a2.cmd == "connect" and a2.client == "claude-code" and a2.uvx and a2.dry_run


# ------------------------------------------- Secret-Free Routines & Voice Macros
def test_routine_recorder_disqualifies_passwords_and_secrets():
    rec_pw = RoutineRecorder("login", "log into bank")
    assert rec_pw.record(RoutineStep("click", role="push button", name="Sign in"))
    assert not rec_pw.record(RoutineStep("type", role="password text", name="Password", text="hunter2"))
    assert rec_pw.disqualified and rec_pw.finish() is None

    rec_tok = RoutineRecorder("deploy", "deploy app")
    assert not rec_tok.record(RoutineStep("type", role="entry", name="Notes", text="ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890"))
    assert rec_tok.disqualified and rec_tok.finish() is None

    rec_otp = RoutineRecorder("2fa", "enter code")
    assert not rec_otp.record(RoutineStep("type", role="entry", name="Code", text="482910"), window="Auth — 2FA Verification")
    assert rec_otp.disqualified


def test_routine_store_slots_voice_only_guard_and_fallback(tmp_path):
    rec = RoutineRecorder("email_note", "email {{person}} about {{topic}}", app="Mail")
    assert rec.record(RoutineStep("click", role="push button", name="Compose", expect_control="Send"))
    assert rec.record(RoutineStep("type", text="{{person}}"))
    assert rec.record(RoutineStep("press", text="tab"))
    assert rec.record(RoutineStep("type", text="{{topic}}"))
    assert rec.record(RoutineStep("click", role="push button", name="Send", expect_gone="Compose"))
    routine = rec.finish()
    assert routine is not None

    store = RoutineStore(tmp_path / "macros.toml")
    store.upsert(routine)
    hit = store.match("Email Kyle about menu sync!")
    assert hit is not None
    loaded_r, slots = hit
    assert slots == {"person": "Kyle", "topic": "menu sync"}

    # Voice/user-only guard blocks untrusted model invocations
    backend = DryRunBackend()
    state = {"controls": [Target("push button", "Compose", 10, 10, 80, 30), Target("push button", "Send", 100, 10, 80, 30)]}
    pressed: list[str] = []

    def fake_ax_press(t: Target) -> bool:
        pressed.append(t.name)
        if t.name == "Send":
            state["controls"] = [Target("push button", "Sent", 10, 10, 80, 30)]
        return True

    runner = RoutineRunner(
        read_controls=lambda: Reading(state["controls"], WIN),
        backend=backend,
        ax_press=fake_ax_press,
    )
    blocked = runner.run(loaded_r, slots=slots, source="model")
    assert not blocked.completed and "refused" in blocked.reason and pressed == [] and backend.posted == []

    # User voice run succeeds via pointer-free AX press + typed slots + expect_gone
    ok = runner.run(loaded_r, slots=slots, source="voice")
    assert ok.completed and ok.steps_run == 5
    assert pressed == ["Compose", "Send"]
    typed_texts = [e.text for e in backend.posted if e.kind == "unicode"]
    assert typed_texts == ["Kyle", "menu sync"]

    # Missing control produces a clean fallback_task for Tandem-4B
    state["controls"] = []
    miss = runner.run(loaded_r, slots=slots, source="voice")
    assert not miss.completed and miss.failed_step == 0 and "Compose" in miss.fallback_task


# ------------------------------- ActionHistory Undo & 2-Minute HMAC Checkpoint
def test_action_history_reversible_undo_stack():
    hist = ActionHistory(platform="linux")
    hist.record_type("abc")
    hist.record_scroll(0, -5)
    assert hist.record_shortcut("zoom in")
    hist.record_toggle(120, 240, "Accept")

    evs, msg = hist.pop_undo() or ([], "")
    assert "Accept" in msg and any(e.kind == "mouse_down" and (e.x, e.y) == (120, 240) for e in evs)

    evs, msg = hist.pop_undo() or ([], "")
    assert "zoomed back out" in msg and any(e.kind == "key_down" and e.key == "-" for e in evs)

    evs, msg = hist.pop_undo() or ([], "")
    assert "scrolled back" in msg and evs == [OSEvent("scroll", dx=0, dy=5)]

    evs, msg = hist.pop_undo() or ([], "")
    assert "3 characters" in msg and sum(1 for e in evs if e.kind == "key_down" and e.key == "delete") == 3
    assert hist.pop_undo() is None


def test_checkpoint_ledger_hmac_ttl_and_single_use(tmp_path):
    now = [1000.0]
    ledger = CheckpointLedger(tmp_path / "cp", ttl_s=120.0, now_fn=lambda: now[0])
    ledger.save(
        task="export monthly report",
        window="Calc — Budget",
        completed_steps=["click #1 File", "click #3 Export"],
        remaining_hint="save dialog still open",
    )

    # Valid within 2 minutes
    now[0] = 1090.0
    cp = ledger.peek()
    assert cp is not None and cp.task == "export monthly report"
    assert "click #3 Export" in cp.resume_prompt()

    # Tampering breaks HMAC verification
    env = json.loads(ledger.path.read_text(encoding="utf-8"))
    env["payload"]["task"] = "rm -rf /"
    ledger.path.write_text(json.dumps(env), encoding="utf-8")
    assert ledger.peek() is None

    # Fresh save + expiration past 120s
    ledger.save(task="finish draft", completed_steps=["type hello"])
    now[0] = 1211.0
    assert ledger.peek() is None

    # Fresh save + single-use consume
    ledger.save(task="finish draft", completed_steps=["type hello"])
    got = ledger.consume()
    assert got is not None and got.task == "finish draft"
    assert ledger.consume() is None


# -------------------- Chained Commands, Spatial/Ordinal Match, 2-Slot Fallback
def test_chained_local_commands_atomic_and_quote_safe():
    assert split_chained_commands("select all and copy") == ["select all", "copy"]
    assert split_chained_commands("copy then next tab then paste") == ["copy", "next tab", "paste"]
    assert split_chained_commands('type "cats and dogs"') == ['type "cats and dogs"']

    backend = DryRunBackend()
    r = try_local_command("select all and copy", backend, dry_run=False, platform="linux")
    assert r.matched and not r.error
    down_keys = [e.key for e in backend.posted if e.kind == "key_down"]
    assert "a" in down_keys and "c" in down_keys

    # Mixed non-local second step must NOT partially execute!
    backend2 = DryRunBackend()
    r2 = try_local_command("select all and write a poem", backend2, dry_run=False, platform="linux")
    assert not r2.matched and backend2.posted == []

    # Quoted text with "and" stays intact as a single type action
    backend3 = DryRunBackend()
    r3 = try_local_command('type "cats and dogs"', backend3, dry_run=False, platform="linux")
    assert r3.matched and r3.typed == "cats and dogs"


def test_pointing_spatial_and_ordinal_disambiguation():
    buttons = [
        Target("push button", "Delete", 40, 40, 80, 30),      # top-left (#1)
        Target("push button", "Delete", 840, 40, 80, 30),     # top-right (#2)
        Target("push button", "Delete", 40, 540, 80, 30),     # bottom-left (#3)
        Target("push button", "Delete", 840, 540, 80, 30),    # bottom-right (#4)
    ]
    assert match_name(buttons, "second Delete") == [buttons[1]]
    assert match_name(buttons, "last Delete") == [buttons[3]]
    assert match_name(buttons, "Delete in top right") == [buttons[1]]
    assert match_name(buttons, "top right Delete") == [buttons[1]]
    assert match_name(buttons, "second Delete on the left") == [buttons[2]]
    assert match_name(buttons, "first Delete in bottom right") == [buttons[3]]


def test_brain_two_slot_fast_to_smart_fallback_escalation():
    clock = SessionClock()
    ring = FrameRing()
    buf = BytesIO()
    Image.new("RGB", (640, 480), (230, 230, 230)).save(buf, format="JPEG")
    ring.push(Frame(buf.getvalue(), 640, 480, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    fast = FakeProvider(script=["click 100 100\n", "click 100 100\n", 'done "fallback unused"\n'], chunk=64, delay_s=0.0)
    smart = FakeProvider(script=['click 300 300\ndone "rescued by smart model"\n'], chunk=64, delay_s=0.0)
    decider = FakeDecider({"risk": 0, "step_done": 0.2})

    brain = Brain(
        provider=fast,
        fallback_provider=smart,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider, live=True),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(
            max_turns=5,
            dry_run=False,
            verify_done=False,
            early_done_threshold=None,
            replan_check=False,
            app_response_timeout_s=0.02,
        ),
        printer=lambda _m: None,
    )
    res = asyncio.run(brain.run("solve tricky dialog"))
    assert res.status == "done" and res.summary == "rescued by smart model"
    assert len(fast.calls) == 2 and len(smart.calls) == 1


# -------------------------- GNOME Portal, Jeepney AT-SPI2, Supervised UIA
def test_gnome_portal_backend_keysyms_events_and_probes():
    assert key_to_keysym("return") == 0xFF0D
    assert key_to_keysym("a") == ord("a")
    assert key_to_keysym("é") == ord("é")
    assert key_to_keysym("✓") == (0x01000000 | ord("✓"))

    calls: list[tuple[str, tuple]] = []
    portal = GnomePortalBackend(
        session_handle="/org/freedesktop/portal/desktop/session/1/t1",
        stream_node_id=42,
        call_fn=lambda method, args: calls.append((method, args)),
    )
    portal.post(OSEvent("mouse_move", 320.0, 240.0))
    portal.post(OSEvent("mouse_down", 320.0, 240.0, button="right"))
    portal.post(OSEvent("mouse_up", 320.0, 240.0, button="right"))
    portal.post(OSEvent("scroll", dx=0, dy=-2))
    portal.post(OSEvent("unicode", text="Hi"))

    assert calls[0] == ("NotifyPointerMotionAbsolute", ("/org/freedesktop/portal/desktop/session/1/t1", {}, 42, 320.0, 240.0))
    assert calls[1] == ("NotifyPointerButton", ("/org/freedesktop/portal/desktop/session/1/t1", {}, EVDEV_BUTTONS["right"], 1))
    assert calls[2] == ("NotifyPointerButton", ("/org/freedesktop/portal/desktop/session/1/t1", {}, EVDEV_BUTTONS["right"], 0))
    assert calls[3][0] == "NotifyPointerAxis" and calls[3][1][3] == pytest.approx(30.0)
    assert [c[0] for c in calls[4:]] == ["NotifyKeyboardKeysym"] * 4

    def fake_run(cmd, **_kw):
        if "GetIdletime" in cmd[-1]:
            return SimpleNamespace(returncode=0, stdout="(uint64 4321,)\n")
        return SimpleNamespace(
            returncode=0,
            stdout="interface org.freedesktop.portal.RemoteDesktop {} interface org.freedesktop.portal.ScreenCast {}",
        )

    assert mutter_idle_ms(run_fn=fake_run) == 4321
    cap = is_portal_available(run_fn=fake_run)
    assert cap.available and cap.remote_desktop and cap.screen_cast and cap.mutter_idle


def test_atspi_jeepney_pure_python_walk_tree():
    def _mask(*bits: int) -> tuple[int, int]:
        lo = hi = 0
        for b in bits:
            if b < 32:
                lo |= 1 << b
            else:
                hi |= 1 << (b - 32)
        return (lo, hi)

    root = AccessibleRef(":1.42", "/root")
    btn = AccessibleRef(":1.42", "/btn")
    chk = AccessibleRef(":1.42", "/chk")
    hidden = AccessibleRef(":1.42", "/hidden")

    nodes = {
        root: {"role_id": 22, "name": "Workspace", "states": _mask(STATE_SHOWING), "extents": (0, 0, 1000, 600), "children": [btn, chk, hidden]},
        btn: {"role_id": 42, "name": "Publish", "states": _mask(STATE_SHOWING, STATE_SENSITIVE), "extents": (20, 30, 90, 32), "children": []},
        chk: {"role_id": 7, "name": "Remember", "states": _mask(STATE_SHOWING, STATE_SENSITIVE, STATE_CHECKED, STATE_FOCUSED), "extents": (20, 80, 140, 24), "children": []},
        hidden: {"role_id": 42, "name": "Ghost", "states": _mask(STATE_SENSITIVE), "extents": (0, 0, 50, 20), "children": []},
    }
    found = walk_tree(root=root, win=WIN, fetch_node=nodes.get, TargetCls=Target, budget_s=0.5)
    assert [t.name for t in found] == ["Publish", "Remember"]
    assert found[0].x == 120.0 and found[0].y == 80.0
    assert found[1].ticked is True and found[1].focused is True


def test_supervised_uia_worker_kills_hang_and_respawns_cleanly(tmp_path):
    script = tmp_path / "mock_uia_worker.py"
    script.write_text(
        "\n".join(
            [
                "import json, sys, time",
                "for line in sys.stdin:",
                "    req = json.loads(line)",
                "    if req.get('op') == 'hang':",
                "        time.sleep(10)",
                "    sys.stdout.write(json.dumps({'ok': True, 'targets': [{'role': 'button', 'name': 'Apply', 'x': 10, 'y': 20, 'w': 60, 'h': 24}]}) + '\\n')",
                "    sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )
    worker = SupervisedUIAWorker(timeout_s=0.35, worker_cmd=[sys.executable, str(script)])
    try:
        # 1. Normal fast read works
        targets = worker.read_window(WIN, budget_s=0.2)
        assert len(targets) == 1 and targets[0].name == "Apply"
        assert worker.timeouts == 0 and worker.restarts == 0

        # 2. Hung COM call is killed cleanly within ~0.35s
        res = worker.request({"op": "hang"}, timeout_s=0.3)
        assert res is None
        assert worker.timeouts == 1 and worker.restarts == 1

        # 3. Next call automatically respawns a fresh healthy worker
        targets2 = worker.read_window(WIN, budget_s=0.2)
        assert len(targets2) == 1 and targets2[0].name == "Apply"
    finally:
        worker.close()
