"""Wave 10 tests: Optional webcam Face Switches (`tandem[face]`), Semantic Head-Dwell,
Safe Hold-Until-Match Speculative Planner (`WastedCalls <= 2`), Dual-STT 300 ms Rescue,
and Optional On-Device Speaker Voiceprint Lock.
"""
from __future__ import annotations

from array import array
import asyncio
import json
import math
import os
import stat
import sys

import pytest

from tandem.act.atspi import Target
from tandem.audio.rescue import DualSTTRescue, is_plausible_transcript
from tandem.audio.stt import make_stt
from tandem.audio.voiceprint import (
    SpeakerVoiceprint,
    extract_spectral_embedding,
    is_emergency_bypass,
)
from tandem.brain.speculate import (
    SpeculativePlanner,
    can_speculate,
    match_transcript,
)
from tandem.config import Config
from tandem.input.face_switch import (
    FaceSwitchBinding,
    FaceSwitchDetector,
    SemanticHeadDwell,
    WebcamFaceLoop,
)
from tandem.providers.base import Message
from tandem.providers.fake import FakeProvider


def _synth_voice_pcm(freqs: list[tuple[float, float]], *, rate: int = 16000, dur_s: float = 0.6, gain: float = 0.6) -> bytes:
    """Synthesize a deterministic multi-harmonic vocal-like PCM16LE signal for voiceprint tests."""
    n = int(rate * dur_s)
    buf = array("h")
    for i in range(n):
        t = i / rate
        v = sum(amp * math.sin(2.0 * math.pi * f * t) for f, amp in freqs)
        s = max(-1.0, min(1.0, v * gain))
        buf.append(int(s * 32000))
    return buf.tobytes()


# ------------------------------------------- Webcam Face Switches & Head-Dwell
def test_face_switch_debounce_latch_and_asymmetric_wink_guard():
    det = FaceSwitchDetector()

    # Brief jawOpen (100 ms < 220 ms hold) must NOT fire (tremor / brief yawn guard)
    assert det.update({"jawOpen": 0.75}, 1.00) == []
    assert det.update({"jawOpen": 0.75}, 1.10) == []
    assert det.update({"jawOpen": 0.10}, 1.15) == []

    # Held jawOpen >= 220 ms fires silent emergency STOP once, then stays latched
    assert det.update({"jawOpen": 0.70}, 2.00) == []
    evs = det.update({"jawOpen": 0.72}, 2.25)
    assert len(evs) == 1 and evs[0].action == "stop"
    # Still held open -> stays latched, does not spam stop
    assert det.update({"jawOpen": 0.75}, 2.50) == []
    # Release below threshold and respect cooldown before re-triggering
    assert det.update({"jawOpen": 0.10}, 2.60) == []
    assert det.update({"jawOpen": 0.70}, 3.10) == []
    evs2 = det.update({"jawOpen": 0.70}, 3.35)
    assert len(evs2) == 1 and evs2[0].action == "stop"

    # Eyebrow raise held >= 280 ms fires confirm
    assert det.update({"browInnerUp": 0.65}, 4.00) == []
    evs_c = det.update({"browInnerUp": 0.65}, 4.30)
    assert len(evs_c) == 1 and evs_c[0].action == "confirm"

    # Natural two-eye blink MUST NEVER fire click or cancel!
    assert det.update({"eyeBlinkLeft": 0.90, "eyeBlinkRight": 0.88}, 5.00) == []
    assert det.update({"eyeBlinkLeft": 0.90, "eyeBlinkRight": 0.88}, 5.25) == []
    assert det.update({"eyeBlinkLeft": 0.05, "eyeBlinkRight": 0.05}, 5.30) == []

    # Clean asymmetric left wink fires click; clean right wink fires cancel
    assert det.update({"eyeBlinkLeft": 0.80, "eyeBlinkRight": 0.05}, 6.00) == []
    evs_l = det.update({"eyeBlinkLeft": 0.82, "eyeBlinkRight": 0.05}, 6.20)
    assert len(evs_l) == 1 and evs_l[0].action == "click"

    assert det.update({"eyeBlinkLeft": 0.05, "eyeBlinkRight": 0.85}, 7.00) == []
    evs_r = det.update({"eyeBlinkLeft": 0.05, "eyeBlinkRight": 0.85}, 7.20)
    assert len(evs_r) == 1 and evs_r[0].action == "cancel"


def test_face_switch_custom_binding_and_missing_extra_error(monkeypatch):
    custom = FaceSwitchDetector(
        [FaceSwitchBinding("pucker_scroll", "scroll_down", "mouthPucker", threshold=0.6, hold_ms=150.0)]
    )
    assert custom.update({"mouthPucker": 0.7}, 1.0) == []
    evs = custom.update({"mouthPucker": 0.7}, 1.2)
    assert len(evs) == 1 and evs[0].action == "scroll_down"

    monkeypatch.setattr(FaceSwitchDetector, "is_available", staticmethod(lambda: False))
    loop = WebcamFaceLoop()
    with pytest.raises(RuntimeError, match=r"pip install -e '\.\[face\]'"):
        loop.start()


def test_semantic_head_dwell_magnetic_snap_and_single_activation():
    save_btn = Target("push button", "Save", 610, 340, 80, 36)  # center = (650, 358)
    cancel_btn = Target("push button", "Cancel", 900, 340, 80, 36)
    targets = [save_btn, cancel_btn]

    dwell = SemanticHeadDwell(screen_w=1280, screen_h=720, snap_px=36.0, dwell_ms=600.0, smoothing=1.0)

    # Head pose maps to (640, 360) — inside/near Save -> magnetically snaps to Save center (650, 358)
    e0 = dwell.update(0.0, 0.0, 1.00, targets=targets)
    assert e0.action == "move" and e0.target == save_btn
    assert (e0.x, e0.y) == save_btn.center and e0.progress == 0.0

    # Halfway through dwell
    e1 = dwell.update(0.01, 0.0, 1.30, targets=targets)
    assert e1.action == "move" and e1.target == save_btn and 0.45 <= e1.progress <= 0.55

    # Cross dwell_ms -> emits single dwell_activate
    e2 = dwell.update(0.0, 0.0, 1.65, targets=targets)
    assert e2.action == "dwell_activate" and e2.target == save_btn and e2.progress == 1.0

    # Staying on Save MUST NOT double-click
    e3 = dwell.update(0.0, 0.0, 2.50, targets=targets)
    assert e3.action == "move" and e3.target == save_btn

    # Moving head onto Cancel resets dwell and activates Cancel once
    # yaw = (940/1280)*2 - 1 = 0.46875
    e4 = dwell.update(0.47, 0.0, 3.00, targets=targets)
    assert e4.action == "move" and e4.target == cancel_btn and e4.progress == 0.0
    e5 = dwell.update(0.47, 0.0, 3.65, targets=targets)
    assert e5.action == "dwell_activate" and e5.target == cancel_btn


# ------------------------------------ Safe Hold-Until-Match Speculative Plan
def test_speculative_planner_hold_until_match_and_wasted_cap():
    assert not can_speculate("open")  # too short
    assert not can_speculate("delete the draft")  # high risk refused
    assert not can_speculate("send email now")  # high risk refused
    assert can_speculate("open settings")

    assert match_transcript("open settings", "Open settings, please!")
    assert not match_transcript("open settings", "open settings and reset")

    async def scenario():
        prov = FakeProvider(script=['click #1\ndone "ok"\n'] * 5, chunk=16, delay_s=0.005)
        spec = SpeculativePlanner(prov, max_wasted_calls=2)
        msgs = [Message("user", "open settings")]

        # 1. Hit: buffered silently, released on matching final transcript
        started = await spec.speculate("open settings", msgs)
        assert started
        await asyncio.sleep(0.02)
        chunks = await spec.commit("Open settings, please.")
        assert chunks is not None and 'done "ok"' in "".join(chunks)
        assert spec.hits == 1 and spec.wasted_calls == 0

        # 2. Miss #1: final transcript diverges -> discarded, wasted_calls = 1
        assert await spec.speculate("open notes", msgs)
        miss1 = await spec.commit("open notes and delete everything")
        assert miss1 is None and spec.wasted_calls == 1

        # 3. Miss #2: superseded partial -> wasted_calls = 2 (hits cap!)
        assert await spec.speculate("open calendar", msgs)
        # Superseding counts as waste #2 and immediately hits cap so 3rd call does NOT fire
        started3 = await spec.speculate("open calculator", msgs)
        assert not started3 and spec.wasted_calls == 2
        calls_at_cap = len(prov.calls)
        assert not await spec.speculate("open files", msgs)
        assert len(prov.calls) == calls_at_cap  # zero extra calls past WastedCalls <= 2!

        # Resetting for the next utterance restores budget
        spec.reset_utterance()
        assert await spec.speculate("open files", msgs)
        await spec.cancel()

    asyncio.run(scenario())


# ------------------------------------------------------- Dual-STT 300ms Rescue
def test_dual_stt_rescue_fast_path_fallback_hedging_and_make_stt():
    assert not is_plausible_transcript("")
    assert not is_plausible_transcript("...")
    assert not is_plausible_transcript("[BLANK_AUDIO]")
    assert not is_plausible_transcript("(music)")
    assert not is_plausible_transcript("the the the the")
    assert is_plausible_transcript("1")
    assert is_plausible_transcript("click Save")

    class _StubSTT:
        def __init__(self, name: str, reply: str, delay_s: float = 0.0, fail: bool = False):
            self.name = name
            self.reply = reply
            self.delay_s = delay_s
            self.fail = fail
            self.calls = 0

        async def transcribe(self, _pcm: bytes, _rate: int) -> str:
            self.calls += 1
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            if self.fail:
                raise RuntimeError("boom")
            return self.reply

    async def scenario():
        # 1. Clean fast primary -> zero secondary call
        p1 = _StubSTT("parakeet", "open settings", delay_s=0.005)
        s1 = _StubSTT("whisper", "should not run")
        r1 = DualSTTRescue(p1, s1, parallel_after_ms=300.0)
        out1 = await r1.transcribe(b"\x00\x01" * 100, 16000)
        assert out1 == "open settings" and s1.calls == 0 and r1.last_stats and not r1.last_stats.used_rescue

        # 2. Primary returns Whisper hallucination -> secondary rescues
        p2 = _StubSTT("parakeet", "the the the the", delay_s=0.005)
        s2 = _StubSTT("whisper", "click submit")
        r2 = DualSTTRescue(p2, s2, parallel_after_ms=300.0)
        out2 = await r2.transcribe(b"\x00\x01" * 100, 16000)
        assert out2 == "click submit" and s2.calls == 1 and r2.last_stats and r2.last_stats.used_rescue

        # 3. Primary stalls past 30ms hedge and returns empty -> hedged secondary rescues
        p3 = _StubSTT("parakeet", "", delay_s=0.08)
        s3 = _StubSTT("whisper", "scroll down", delay_s=0.01)
        r3 = DualSTTRescue(p3, s3, parallel_after_ms=30.0)
        out3 = await r3.transcribe(b"\x00\x01" * 100, 16000)
        assert out3 == "scroll down" and s3.calls == 1 and r3.last_stats and r3.last_stats.used_rescue

        # 4. Primary throws -> secondary rescues
        p4 = _StubSTT("parakeet", "", fail=True)
        s4 = _StubSTT("whisper", "close tab")
        r4 = DualSTTRescue(p4, s4, parallel_after_ms=300.0)
        assert await r4.transcribe(b"\x00\x01" * 100, 16000) == "close tab"

    asyncio.run(scenario())

    # Composite spec wiring in make_stt
    dual = make_stt("fake:+fake:open youtube", Config())
    assert isinstance(dual, DualSTTRescue)
    assert asyncio.run(dual.transcribe(b"\x00\x00" * 16000, 16000)) == "open youtube"


# ----------------------------------------- Optional On-Device Voiceprint Lock
def test_speaker_voiceprint_enroll_verify_and_emergency_bypass(tmp_path):
    vp_path = tmp_path / "voiceprint.json"
    vp = SpeakerVoiceprint(vp_path, threshold=0.78)

    # Low-formant speaker A (e.g. baritone voice) vs high-formant speaker B (distinct timbre)
    speaker_a_1 = _synth_voice_pcm([(130, 0.5), (260, 0.4), (390, 0.3), (520, 0.25)], gain=0.7)
    speaker_a_quiet = _synth_voice_pcm([(132, 0.5), (264, 0.4), (396, 0.3), (528, 0.25)], gain=0.2)
    speaker_b = _synth_voice_pcm([(1100, 0.5), (2200, 0.45), (3100, 0.4)], gain=0.7)

    # Fail-open before enrollment
    assert not vp.enrolled
    pre = vp.verify(speaker_b, 16000)
    assert pre.verified and not pre.enrolled

    # Enroll speaker A — persists ONLY numeric embedding (no raw PCM!)
    centroid = vp.enroll([speaker_a_1], 16000)
    assert len(centroid) == 24 and vp.enrolled
    stored = json.loads(vp_path.read_text(encoding="utf-8"))
    assert "embedding" in stored and "pcm" not in stored and "audio" not in stored
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vp_path).st_mode) == 0o600

    # Speaker A at much quieter volume still verifies (gain invariant)
    res_a = vp.verify(speaker_a_quiet, 16000, transcript="open youtube")
    assert res_a.verified and res_a.enrolled and res_a.score >= 0.78

    # Speaker B is rejected on normal commands
    res_b = vp.verify(speaker_b, 16000, transcript="yes, send")
    assert not res_b.verified and res_b.enrolled and res_b.score < 0.78

    # Emergency stop ALWAYS bypasses voiceprint lock even for an unknown speaker
    assert is_emergency_bypass("Stop!")
    res_stop = vp.verify(speaker_b, 16000, transcript="stop")
    assert res_stop.verified and res_stop.backend == "emergency_bypass"

    # Embedding sanity on silence returns zero vector cleanly
    assert all(x == 0.0 for x in extract_spectral_embedding(b"", 16000))
