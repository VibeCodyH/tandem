"""Wave 7 tests: full-duplex local audio stack.

Covers:
1. Partitioned-block FDAF + two-filter shadow software EchoCanceller (pure-Python + NumPy)
2. Noise-gated AdaptiveAGC + soft limiter + digital-silence mic health alert
3. Streaming local neural TTS (sentence chunking, AEC reference tap, mid-sentence barge-in)
   and safe native Windows System.Speech fallback
4. ~5 MB KeywordSpotter wake word, timestamp audio slicing, single-breath wake commands,
   and low-RAM sleep/Parakeet unloading
5. CLI (`tts-setup`, `wake-setup`) & SettingsDialog toggles
"""
from __future__ import annotations

import array
import asyncio
import math
import random
import threading
import time

import pytest

from tandem.audio.agc import AdaptiveAGC
from tandem.audio.echo import EchoCanceller
from tandem.audio.listener import CHUNK_MS, RATE, Listener
from tandem.audio.sources import AudioStreamPlayer, Speaker, pcm_rms
from tandem.audio.tts import chunk_sentences, windows_tts_command
from tandem.audio.wakeword import WakeEvent, slice_after_wake, split_single_breath_wake
from tandem.cli import build_parser
from tandem.handsfree import HandsFree, Intent


def _sine_pcm(freq: float, n_samples: int, amp: float = 0.2, rate: int = RATE) -> bytes:
    arr = array.array(
        "h",
        (int(max(-32768, min(32767, round(amp * 32767.0 * math.sin(2 * math.pi * freq * i / rate))))) for i in range(n_samples)),
    )
    return arr.tobytes()


def _energy(pcm: bytes) -> float:
    s = array.array("h")
    s.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not s:
        return 0.0
    return sum(v * v for v in s) / float(len(s))


# ----------------------------------------- 1. Software Echo Canceller (PBFDAF)
@pytest.mark.parametrize("force_py", [True, False])
def test_echo_canceller_converges_and_preserves_double_talk(force_py):
    aec = EchoCanceller(rate=RATE, block_size=256, partitions=8, mu=0.5)
    if force_py:
        aec._use_numpy = False
        # Ensure py buffers are initialized if numpy was installed
        if not hasattr(aec, "_X_py"):
            aec._X_py = [[0j] * aec.n_bins for _ in range(aec.partitions)]
            aec._W_main_py = [[0j] * aec.n_bins for _ in range(aec.partitions)]
            aec._W_shadow_py = [[0j] * aec.n_bins for _ in range(aec.partitions)]
            aec._power_py = [aec.eps] * aec.n_bins
            aec._ref_prev = [0.0] * aec.block_size

    # Pass-through when idle (zero coloration, exact bytes)
    probe_chunk = _sine_pcm(440.0, 480, amp=0.15)
    assert aec.active is False
    assert aec.process(probe_chunk) == probe_chunk

    # Build colored pseudo-speech far-end signal (3 seconds) and a 3-tap room impulse response
    rng = random.Random(42)
    total = RATE * 3
    ref = [0.0] * total
    prev = 0.0
    for i in range(total):
        prev = 0.7 * prev + 0.3 * rng.uniform(-0.5, 0.5)
        ref[i] = prev

    # Simulated acoustic echo: delayed by 120 samples + reverb taps at 210 and 340 samples
    mic = [0.0] * total
    for i in range(total):
        e = 0.0
        if i >= 120:
            e += 0.60 * ref[i - 120]
        if i >= 210:
            e -= 0.25 * ref[i - 210]
        if i >= 340:
            e += 0.12 * ref[i - 340]
        mic[i] = e

    chunk = 480  # 30 ms chunks (testing non-aligned 480 vs 256 block size!)
    in_tail_e = 0.0
    out_tail_e = 0.0
    tail_chunks = 0
    for off in range(0, total - chunk, chunk):
        ref_pcm = array.array("h", (int(max(-32768, min(32767, round(v * 32767)))) for v in ref[off : off + chunk])).tobytes()
        mic_pcm = array.array("h", (int(max(-32768, min(32767, round(v * 32767)))) for v in mic[off : off + chunk])).tobytes()
        aec.feed_reference(ref_pcm, RATE)
        cleaned = aec.process(mic_pcm, RATE)
        assert len(cleaned) == len(mic_pcm)
        if off >= RATE * 2:  # measure ERLE over final second after convergence
            in_tail_e += _energy(mic_pcm)
            out_tail_e += _energy(cleaned)
            tail_chunks += 1

    assert tail_chunks > 0 and out_tail_e > 0
    erle_db = 10.0 * math.log10(in_tail_e / out_tail_e)
    assert erle_db > 12.0, f"expected >12 dB echo reduction, got {erle_db:.1f} dB"

    # Double-talk: near-end user voice (440 Hz) added on top of echo survives cleanly
    near = [0.35 * math.sin(2 * math.pi * 440.0 * i / RATE) for i in range(chunk * 6)]
    out_dt_e = 0.0
    near_e = 0.0
    for k in range(6):
        s0, s1 = k * chunk, (k + 1) * chunk
        r_slice = ref[s0:s1]
        m_slice = [mic[s0 + j] + near[s0 + j] for j in range(chunk)]
        r_pcm = array.array("h", (int(max(-32768, min(32767, round(v * 32767)))) for v in r_slice)).tobytes()
        m_pcm = array.array("h", (int(max(-32768, min(32767, round(v * 32767)))) for v in m_slice)).tobytes()
        n_pcm = array.array("h", (int(max(-32768, min(32767, round(v * 32767)))) for v in near[s0:s1])).tobytes()
        aec.feed_reference(r_pcm, RATE)
        out = aec.process(m_pcm, RATE)
        out_dt_e += _energy(out)
        near_e += _energy(n_pcm)
    # Near-end speech power is preserved (within reasonable range of near_e, not muted or blown up)
    assert 0.35 * near_e < out_dt_e < 2.2 * near_e


def test_echo_canceller_resamples_24khz_live_reference():
    aec = EchoCanceller(rate=16000)
    ref_24k = _sine_pcm(300.0, 2400, amp=0.25, rate=24000)  # 100 ms at 24 kHz
    aec.feed_reference(ref_24k, rate=24000)
    assert aec.active is True
    mic_16k = _sine_pcm(300.0, 480, amp=0.1, rate=16000)
    out = aec.process(mic_16k, rate=16000)
    assert len(out) == len(mic_16k)


# ----------------------------------------- 2. Adaptive AGC + Soft Limiter + Silent Mic Alert
def test_adaptive_agc_boosts_soft_speech_ignores_noise_limits_peaks_and_alerts_silence():
    alerts: list[bool] = []
    agc = AdaptiveAGC(rate=RATE, silence_alert_s=0.3, on_silence_change=alerts.append)

    # 1. Pure digital silence triggers alert ONCE after silence_alert_s
    zeros = b"\x00\x00" * 480  # 30 ms
    for _ in range(15):  # 450 ms
        assert agc.process(zeros) == zeros
    assert agc.is_digitally_silent is True
    assert alerts == [True]

    # 2. Soft room signal clears silence alert and low noise floor (-60 dBFS) is NOT boosted
    floor_noise = _sine_pcm(120.0, 480, amp=0.0008)  # ~ -62 dBFS (< -54 dBFS gate)
    for _ in range(10):
        agc.process(floor_noise)
    assert agc.is_digitally_silent is False
    assert alerts == [True, False]
    assert agc.gain <= 1.05

    # 3. Soft-spoken user (-38 dBFS) gets smoothly boosted toward -20 dBFS
    soft_voice = _sine_pcm(300.0, 480, amp=0.015)
    in_rms = pcm_rms(soft_voice)
    boosted = soft_voice
    for _ in range(60):  # ~1.8 s of soft speech
        boosted = agc.process(soft_voice)
    assert agc.gain > 3.0
    assert pcm_rms(boosted) > in_rms * 2.5

    # 4. Sudden loud cough/bump is soft-limited cleanly without wrapping or clipping overflow
    gain_before = agc.gain
    loud = _sine_pcm(300.0, 480, amp=0.95)
    limited = agc.process(loud)
    s = array.array("h")
    s.frombytes(limited)
    assert max(abs(v) for v in s) <= 32767
    assert agc.gain < gain_before  # fast attack starts pulling gain down immediately
    for _ in range(20):
        agc.process(loud)
    assert agc.gain < 2.0  # settles down quickly during sustained loud audio


# ----------------------------------------- 3. Local Neural TTS & Windows SAPI Fallback
def test_chunk_sentences_and_windows_tts_injection_safety():
    parts = chunk_sentences("First sentence done. Second sentence is here! And third?")
    assert parts == ["First sentence done.", "Second sentence is here!", "And third?"]

    long_text = "Part one of a very long explanation, part two with extra detail, part three finishing up."
    chunks = chunk_sentences(long_text, max_chars=45)
    assert len(chunks) >= 2 and all(len(c) <= 50 for c in chunks)

    # Windows TTS passes text strictly via env var (zero PowerShell injection!)
    payload = 'hello"; Remove-Item -Recurse C:\\; $(whoami)'
    cmd, env = windows_tts_command(payload)
    assert env["TANDEM_TTS_TEXT"] == payload
    assert "Remove-Item" not in " ".join(cmd)
    assert "$env:TANDEM_TTS_TEXT" in " ".join(cmd)
    assert Speaker.command("hello", platform="win32") is not None


def test_speaker_neural_tts_streams_taps_aec_and_barges_in(monkeypatch):
    synthesized: list[str] = []
    tapped: list[tuple[bytes, int]] = []
    started_s1 = threading.Event()
    allow_s1_finish = threading.Event()

    class FakeNeuralTTS:
        def synthesize(self, text: str):
            synthesized.append(text)
            return _sine_pcm(440.0, 1600, amp=0.2, rate=16000), 16000

        def close(self):
            pass

    def fake_play(pcm, rate, stop_event, *, on_chunk=None, chunk_ms=40):
        if on_chunk is not None:
            on_chunk(pcm, rate)
        started_s1.set()
        while not allow_s1_finish.is_set():
            if stop_event.is_set():
                return False
            time.sleep(0.005)
        return not stop_event.is_set()

    import tandem.audio.tts as tts_mod

    monkeypatch.setattr(tts_mod, "play_pcm_interruptible", fake_play)

    spk = Speaker(on_playback_pcm=lambda pcm, r: tapped.append((pcm, r)), neural_tts=FakeNeuralTTS())
    spk.say("First sentence. Second sentence. Third sentence.")
    assert started_s1.wait(timeout=2.0)
    assert spk.speaking is True
    assert len(tapped) == 1
    # Barge-in cuts off before sentences 2 & 3 are even synthesized!
    spk.stop()
    time.sleep(0.05)
    assert synthesized == ["First sentence."]
    spk.close()


def test_audio_stream_player_taps_playback_pcm_for_aec():
    tapped: list[tuple[bytes, int]] = []
    player = AudioStreamPlayer(rate=24000, on_playback_pcm=lambda pcm, r: tapped.append((pcm, r)))
    pcm = _sine_pcm(500.0, 480, amp=0.2, rate=24000)
    player.write(pcm)
    assert tapped == [(pcm, 24000)]


# ----------------------------------------- 4. KeywordSpotter Wake Word & Single-Breath
def test_single_breath_wake_splitting_and_audio_slicing():
    assert split_single_breath_wake("wake up") == (True, "")
    assert split_single_breath_wake("Hey Tandem") == (True, "")
    assert split_single_breath_wake("Hey Tandem, open YouTube") == (True, "open YouTube")
    assert split_single_breath_wake("Wake up Tandem scroll down") == (True, "scroll down")
    assert split_single_breath_wake("Tandem wake up, click save") == (True, "click save")
    # Room/TV chatter must NOT trigger wake!
    assert split_single_breath_wake("and coming up after the break wake up to") == (False, "")
    assert split_single_breath_wake("wake up early tomorrow") == (False, "")

    hf = HandsFree(asleep=True)
    intent = hf.route("Hey Tandem, scroll down")
    assert intent == Intent("wake", "scroll down")
    assert hf.route("and coming up after the break wake up to").kind == "ignore"

    # Audio timestamp slicing: 1.0 s buffer, wake ends at 0.40 s, keep_lead_s = 0.04 s -> cuts at 0.36 s
    buf = bytes(RATE * 2)  # 1.0 s
    sliced = slice_after_wake(buf, RATE, wake_end_s=0.40, keep_lead_s=0.04)
    expected_bytes = int(round((1.0 - 0.36) * RATE)) * 2
    assert abs(len(sliced) - expected_bytes) <= 4
    assert slice_after_wake(buf, RATE, wake_end_s=2.0) == b""


def test_listener_wakeword_bypasses_stt_while_asleep_and_forwards_single_breath():
    asleep = [True]
    woke_events: list[WakeEvent] = []
    heard_texts: list[str] = []
    stt_calls = [0]
    trailing_audio = _sine_pcm(440.0, int(RATE * 0.25), amp=0.25)

    class FakeSTT:
        name = "fake"

        async def transcribe(self, pcm, rate):
            stt_calls[0] += 1
            return "open youtube"

    class FakeWake:
        def __init__(self):
            self.chunks = 0

        async def feed(self, pcm, rate):
            self.chunks += 1
            if self.chunks == 3:
                return WakeEvent(keyword="HEY TANDEM", end_s=0.4, trailing_pcm=trailing_audio, rate=RATE)
            return None

    async def on_wake(ev):
        woke_events.append(ev)
        asleep[0] = False

    async def on_text(text):
        heard_texts.append(text)

    wake = FakeWake()
    ear = Listener(
        lambda: FakeSTT(),
        on_text,
        wakeword=wake,
        is_asleep=lambda: asleep[0],
        on_wake=on_wake,
    )

    async def run():
        t_wake = asyncio.create_task(ear.wake_loop())
        t_txt = asyncio.create_task(ear.transcripts())
        try:
            # Feed 2 non-wake chunks while asleep -> STT must NOT be called
            loud_chunk = _sine_pcm(300.0, RATE * CHUNK_MS // 1000, amp=0.3)
            ear.feed(loud_chunk)
            ear.feed(loud_chunk)
            await asyncio.sleep(0.05)
            assert asleep[0] is True and stt_calls[0] == 0

            # 3rd chunk triggers single-breath wake with trailing audio -> wakes AND transcribes command!
            ear.feed(loud_chunk)
            for _ in range(50):
                if heard_texts:
                    break
                await asyncio.sleep(0.01)
            assert asleep[0] is False
            assert len(woke_events) == 1 and woke_events[0].keyword == "HEY TANDEM"
            assert heard_texts == ["open youtube"]
            assert stt_calls[0] == 1
        finally:
            t_wake.cancel()
            t_txt.cancel()
            await asyncio.gather(t_wake, t_txt, return_exceptions=True)

    asyncio.run(run())


# ----------------------------------------- 5. Engine Sleep/Wake, CLI & Settings UI
def test_cli_parsers_and_engine_low_ram_sleep_and_single_breath(monkeypatch):
    # CLI accepts tts-setup and wake-setup
    parser = build_parser()
    assert parser.parse_args(["tts-setup"]).func.__name__ == "cmd_tts_setup"
    assert parser.parse_args(["wake-setup"]).func.__name__ == "cmd_wake_setup"

    qt = pytest.importorskip("tandem.ui.qt")
    from tandem.ui import app as app_mod, engine as eng_mod
    from tandem.ui.secrets import default_ui_prefs

    qapp = qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setattr(app_mod, "list_displays", lambda: [])
    dlg = app_mod.SettingsDialog({"mic_agc": False, "software_aec": False})
    try:
        assert dlg.agc_chk.isChecked() is False
        assert dlg.aec_chk.isChecked() is False
    finally:
        dlg.close()

    # Engine can sleep using ONLY KeywordSpotter (unloading Parakeet 1 GB worker!)
    monkeypatch.setattr(eng_mod.TandemEngine, "_start_monitor", lambda self: None)
    monkeypatch.setattr(eng_mod, "active_window_info", lambda: None)
    monkeypatch.setattr(eng_mod, "system_audio_playing", lambda: False)
    eng = eng_mod.TandemEngine({**default_ui_prefs(), "mode": "dry-run"})
    try:
        closed_parakeet = [0]
        warmed_wake = [0]

        class FakeParakeet:
            def close(self):
                closed_parakeet[0] += 1

        class FakeWakeDet:
            async def warm(self):
                warmed_wake[0] += 1

            def close(self):
                pass

        eng._wakeword = FakeWakeDet()
        monkeypatch.setattr(eng, "_local_stt", lambda: FakeParakeet())
        eng._voice_on = True

        asyncio.run_coroutine_threadsafe(eng._sleep(), eng._loop).result(5)
        assert eng._handsfree.asleep is True
        assert warmed_wake[0] == 1
        assert closed_parakeet[0] == 1  # Parakeet unloaded during sleep!

        # Single-breath wake executes the chained command right away
        started: list[str] = []

        async def fake_start(text: str, times: int = 1):
            started.append(text)
            return None

        monkeypatch.setattr(eng, "_start_task", fake_start)
        asyncio.run_coroutine_threadsafe(eng._on_heard("Hey Tandem, scroll down"), eng._loop).result(5)
        assert eng._handsfree.asleep is False
        assert started == ["scroll down"]
    finally:
        eng.shutdown()
        qapp.processEvents()
