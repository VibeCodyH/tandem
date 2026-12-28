"""Audio sources yielding mono PCM16 chunks: WAV files (real-time paced or fast)
and the live microphone (PipeWire `pw-record`, PulseAudio `parec`, ALSA `arecord`,
or `sounddevice`). Also includes lightweight PCM playback and optional TTS."""
from __future__ import annotations

import array
import asyncio
import math
import shutil
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from typing import AsyncIterator, Callable

CHUNK_MS = 30


def read_wav(path: str | Path) -> tuple[bytes, int]:
    """Return (mono PCM16LE bytes, sample_rate)."""
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise ValueError("only 16-bit PCM WAV is supported")
        rate = w.getframerate()
        ch = w.getnchannels()
        data = w.readframes(w.getnframes())
    if ch == 1:
        return data, rate
    samples = array.array("h")
    samples.frombytes(data)
    mono = array.array("h", (sum(samples[i : i + ch]) // ch for i in range(0, len(samples), ch)))
    return mono.tobytes(), rate


def write_wav(path: str | Path, pcm: bytes, rate: int) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)


def resample(pcm: bytes, src: int, dst: int) -> bytes:
    """Linear resampling of mono PCM16, good enough for speech."""
    if src == dst:
        return pcm
    s = array.array("h")
    s.frombytes(pcm)
    n = int(len(s) * dst / src)
    out = array.array("h", [0] * n)
    for i in range(n):
        pos = i * src / dst
        j = int(pos)
        frac = pos - j
        a = s[j] if j < len(s) else 0
        b = s[j + 1] if j + 1 < len(s) else a
        out[i] = int(a + (b - a) * frac)
    return out.tobytes()


def pcm_rms(pcm: bytes) -> float:
    """Return normalized RMS level in [0.0, 1.0] for mono PCM16LE."""
    if len(pcm) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return 0.0
    mean_sq = sum(s * s for s in samples) / len(samples)
    return min(1.0, math.sqrt(mean_sq) / 16000.0)


async def wav_chunks(path: str | Path, realtime: bool = True, chunk_ms: int = CHUNK_MS) -> AsyncIterator[tuple[bytes, int]]:
    pcm, rate = read_wav(path)
    step = rate * chunk_ms // 1000 * 2
    for i in range(0, len(pcm), step):
        if realtime:
            await asyncio.sleep(chunk_ms / 1000)
        yield pcm[i : i + step], rate


def _linux_mic_cmd(rate: int, device: str | None = None) -> list[str] | None:
    if shutil.which("pw-record"):
        cmd = ["pw-record", "--format", "s16", "--rate", str(rate), "--channels", "1", "--raw"]
        if device:
            cmd.extend(["--target", device])
        cmd.append("-")
        return cmd
    if shutil.which("parec"):
        cmd = ["parec", "--format=s16le", f"--rate={rate}", "--channels=1", "--raw"]
        if device:
            cmd.extend(["--device", device])
        return cmd
    if shutil.which("arecord"):
        cmd = ["arecord", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw"]
        if device:
            cmd.extend(["-D", device])
        cmd.append("-")
        return cmd
    return None


async def mic_chunks(
    rate: int = 16000,
    chunk_ms: int = CHUNK_MS,
    device: str | None = None,
) -> AsyncIterator[tuple[bytes, int]]:
    """Live microphone stream yielding (mono PCM16LE bytes, sample_rate).

    On Linux uses PipeWire `pw-record` (or `parec`/`arecord`) with zero extra
    Python dependencies; falls back to `sounddevice`.
    """
    chunk_bytes = rate * chunk_ms // 1000 * 2
    if sys.platform == "linux":
        cmd = _linux_mic_cmd(rate, device=device)
        if cmd is not None:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                assert proc.stdout is not None
                buf = bytearray()
                while True:
                    data = await proc.stdout.read(chunk_bytes)
                    if not data:
                        break
                    buf.extend(data)
                    while len(buf) >= chunk_bytes:
                        yield bytes(buf[:chunk_bytes]), rate
                        del buf[:chunk_bytes]
            finally:
                if proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            return

    try:
        import sounddevice as sd
    except ImportError as exc:  # pragma: no cover - optional
        raise RuntimeError(
            "live mic needs PipeWire (pw-record) on Linux or the voice extra: "
            "from the cloned Tandem repository, run python -m pip install -e '.[voice]' in Tandem's Python environment"
        ) from exc
    loop = asyncio.get_running_loop()
    q: asyncio.Queue[bytes] = asyncio.Queue()

    def cb(indata, frames, t, status):  # pragma: no cover - needs hardware
        loop.call_soon_threadsafe(q.put_nowait, bytes(indata))

    blocksize = rate * chunk_ms // 1000
    with sd.RawInputStream(samplerate=rate, channels=1, dtype="int16", blocksize=blocksize, callback=cb):
        while True:
            yield await q.get(), rate


def list_linux_audio_sources() -> list[tuple[str, str]]:
    """Return [(source_id, description)] of non-monitor PipeWire/PulseAudio microphones."""
    if not shutil.which("pactl"):
        return []
    try:
        r = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=2.0, check=False)
        if r.returncode != 0:
            return []
        out = []
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and not parts[1].endswith(".monitor"):
                out.append((parts[1], parts[1]))
        return out
    except Exception:
        return []


def find_linux_aec_source(sources: list[tuple[str, str]] | None = None) -> str | None:
    """Return the first PipeWire/PulseAudio WebRTC echo-cancelled source, if present."""
    for src_id, desc in (sources if sources is not None else list_linux_audio_sources()):
        low = f"{src_id} {desc}".lower()
        if "echo-cancel" in low or "echo_cancel" in low or "aec" in low:
            return src_id
    return None


def _linux_sink_inputs_playing(raw: str) -> bool:
    """True if `pactl list sink-inputs` shows any real, un-muted, un-corked playback stream.

    Skips PipeWire virtual filter-chain nodes (`node.virtual = "true"`, e.g.
    upmixers, EasyEffects, AEC) and muted/corked streams so they never block
    hands-free voice confirmation on a quiet desktop.
    """
    in_block = False
    corked = False
    muted = False
    virtual = False

    def _active() -> bool:
        return in_block and not corked and not muted and not virtual

    for line in raw.splitlines():
        s = line.strip()
        if s.startswith("Sink Input #"):
            if _active():
                return True
            in_block, corked, muted, virtual = True, False, False, False
        elif in_block:
            low = s.lower()
            if low.startswith("corked:"):
                corked = low.endswith("yes")
            elif low.startswith("mute:"):
                muted = low.endswith("yes")
            elif 'node.virtual = "true"' in low or "filter-chain" in low or 'media.role = "filter"' in low:
                virtual = True
    return _active()


def _linux_monitor_audible(threshold_rms: float = 0.008) -> bool | None:
    """Sample ~50 ms of the default PipeWire/PulseAudio sink monitor to check for real audio energy.

    Returns True if audible, False if silent (e.g. idle browser/Teams stream sending zeros),
    or None if the monitor could not be read.
    """
    if not shutil.which("parec"):
        return None
    proc = None
    try:
        proc = subprocess.Popen(
            [
                "parec",
                "-d",
                "@DEFAULT_MONITOR@",
                "--format=s16le",
                "--rate=16000",
                "--channels=1",
                "--raw",
                "--latency-msec=40",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdout is not None
        import select

        buf = bytearray()
        deadline = time.monotonic() + 0.25
        while len(buf) < 1600 and time.monotonic() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], max(0.01, deadline - time.monotonic()))
            if not ready:
                break
            chunk = proc.stdout.read1(1600 - len(buf)) if hasattr(proc.stdout, "read1") else proc.stdout.read(1600 - len(buf))
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) < 320:
            return None
        return pcm_rms(bytes(buf)) >= threshold_rms
    except Exception:
        return None
    finally:
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=0.3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _darwin_audio_playing() -> bool:
    """CoreAudio check: is the default output device running anywhere?"""
    try:
        import ctypes
        import struct

        ca = ctypes.CDLL("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")

        class _AudioObjectPropertyAddress(ctypes.Structure):
            _fields_ = [
                ("mSelector", ctypes.c_uint32),
                ("mScope", ctypes.c_uint32),
                ("mElement", ctypes.c_uint32),
            ]

        def _fourcc(s: str) -> int:
            return struct.unpack(">I", s.encode("ascii"))[0]

        ca.AudioObjectGetPropertyData.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_AudioObjectPropertyAddress),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_void_p,
        ]
        ca.AudioObjectGetPropertyData.restype = ctypes.c_int32

        dev_id = ctypes.c_uint32(0)
        size = ctypes.c_uint32(ctypes.sizeof(dev_id))
        addr = _AudioObjectPropertyAddress(_fourcc("dOut"), _fourcc("glob"), 0)
        if ca.AudioObjectGetPropertyData(1, ctypes.byref(addr), 0, None, ctypes.byref(size), ctypes.byref(dev_id)) != 0:
            return False
        running = ctypes.c_uint32(0)
        size2 = ctypes.c_uint32(ctypes.sizeof(running))
        addr2 = _AudioObjectPropertyAddress(_fourcc("gone"), _fourcc("glob"), 0)
        if ca.AudioObjectGetPropertyData(dev_id.value, ctypes.byref(addr2), 0, None, ctypes.byref(size2), ctypes.byref(running)) != 0:
            return False
        return bool(running.value)
    except Exception:
        return False


def system_audio_playing() -> bool:
    """Best-effort OS check: is audio currently playing on the system speakers?

    Used by `QuietWatch` to prevent videos/podcasts/calls on speakers from
    spoofing hands-free voice confirmation. Always fails soft to False.
    """
    if sys.platform == "darwin":
        return _darwin_audio_playing()
    if sys.platform == "win32":
        return False
    if shutil.which("pactl"):
        try:
            r = subprocess.run(["pactl", "list", "sink-inputs"], capture_output=True, text=True, timeout=0.35, check=False)
            if r.returncode == 0:
                if not _linux_sink_inputs_playing(r.stdout):
                    return False
                audible = _linux_monitor_audible()
                return True if audible is None else audible
        except Exception:
            pass
    try:
        for p in Path("/proc/asound").glob("card*/pcm*p/sub*/status"):
            txt = p.read_text(encoding="utf-8", errors="ignore")
            if "state: RUNNING" in txt:
                return True
    except Exception:
        pass
    return False


class QuietWatch:
    """Polls system audio playback during open confirmations so speaker audio
    cannot spoof voice approvals (inspired by Versailles' QuietWatch)."""

    def __init__(
        self,
        probe: Callable[[], bool] = system_audio_playing,
        *,
        poll_s: float = 0.15,
        hold_s: float = 1.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.probe = probe
        self.poll_s = poll_s
        self.hold_s = hold_s
        self.clock = clock
        self.last_audible_t: float | None = None

    def reset(self) -> None:
        self.last_audible_t = None

    def record(self, playing: bool, now: float | None = None) -> None:
        if playing:
            self.last_audible_t = self.clock() if now is None else now

    def is_quiet(self, now: float | None = None) -> bool:
        if self.last_audible_t is None:
            return True
        t = self.clock() if now is None else now
        return (t - self.last_audible_t) >= self.hold_s

    async def watch(self, stop: asyncio.Event, *, ignore: Callable[[], bool] | None = None) -> None:
        """Poll `probe()` every `poll_s` until `stop` is set, ignoring ticks while `ignore()` is True."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.poll_s)
                break
            except TimeoutError:
                pass
            if ignore is not None and ignore():
                continue
            try:
                playing = await asyncio.to_thread(self.probe)
            except Exception:
                playing = False
            self.record(bool(playing))


async def play_pcm(pcm: bytes, rate: int = 24000) -> None:
    """Play mono PCM16LE bytes asynchronously via PipeWire/PulseAudio/ALSA."""
    if not pcm:
        return
    cmd = _linux_play_cmd(rate)
    if not cmd:
        return
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await proc.communicate(pcm)
    except Exception:
        if proc.returncode is None:
            proc.kill()


def _linux_play_cmd(rate: int) -> list[str] | None:
    if shutil.which("pw-play"):
        return ["pw-play", "--format", "s16", "--rate", str(rate), "--channels", "1", "--raw", "-"]
    if shutil.which("paplay"):
        return ["paplay", "--raw", "--format=s16le", f"--rate={rate}", "--channels=1"]
    if shutil.which("aplay"):
        return ["aplay", "-q", "-f", "S16_LE", "-r", str(rate), "-c", "1", "-t", "raw", "-"]
    return None


class AudioStreamPlayer:
    """Persistent gapless PCM16LE player for Live mode voice output.

    Streams all chunks sequentially into ONE `pw-play` / `paplay` process
    (avoiding overlapping subprocesses) and tracks `is_playing` (including an
    acoustic echo tail) so the microphone can be gated while the agent speaks.
    """

    def __init__(
        self,
        rate: int = 24000,
        *,
        echo_tail_s: float = 0.65,
        on_playback_pcm: Callable[[bytes, int], None] | None = None,
    ) -> None:
        self.rate = rate
        self.echo_tail_s = echo_tail_s
        self.on_playback_pcm = on_playback_pcm
        self._q: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._playing_until = 0.0

    @property
    def is_playing(self) -> bool:
        return time.monotonic() < self._playing_until

    def start(self) -> "AudioStreamPlayer":
        if self._task is None:
            self._task = asyncio.create_task(self._writer())
        return self

    def write(self, pcm: bytes) -> None:
        if not pcm:
            return
        if self.on_playback_pcm is not None:
            try:
                self.on_playback_pcm(pcm, self.rate)
            except Exception:
                pass
        dur = len(pcm) / float(self.rate * 2)
        now = time.monotonic()
        base = max(now, self._playing_until - self.echo_tail_s)
        self._playing_until = base + dur + self.echo_tail_s
        self._q.put_nowait(pcm)

    def clear(self) -> None:
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except asyncio.QueueEmpty:
                break

    def hush(self) -> None:
        """Go quiet now, including the second or so that is already on its way out."""
        self.clear()
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            proc.terminate()
        self._playing_until = min(self._playing_until, time.monotonic() + self.echo_tail_s)

    async def _spawn(self) -> asyncio.subprocess.Process | None:
        cmd = _linux_play_cmd(self.rate)
        if not cmd:
            return None
        return await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _writer(self) -> None:
        try:
            while True:
                chunk = await self._q.get()
                if chunk is None:
                    break
                if self._proc is None or self._proc.returncode is not None:
                    self._proc = await self._spawn()
                if self._proc is None or self._proc.stdin is None:
                    continue
                try:
                    self._proc.stdin.write(chunk)
                    await self._proc.stdin.drain()
                except Exception:
                    self._proc = None
        except asyncio.CancelledError:
            pass
        finally:
            await self._kill_proc()

    async def _kill_proc(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except Exception:
                pass
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    async def close(self) -> None:
        self.clear()
        self._q.put_nowait(None)
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._kill_proc()
        self._playing_until = 0.0


class Speaker:
    """Local text-to-speech that knows when it is still talking, so the
    microphone can ignore or echo-cancel Tandem's own voice.

    Priority order:
    1. Streaming local neural TTS via sherpa-onnx (Kokoro / Piper) when installed,
       with sentence-chunked instant barge-in and AEC playback reference tap.
    2. Native OS speech fallback: `say` (macOS), safe `System.Speech` PowerShell
       (Windows), `spd-say` / `espeak-ng` (Linux).
    """

    TAIL_S = 0.35  # room echo after the last word

    def __init__(
        self,
        *,
        on_playback_pcm: Callable[[bytes, int], None] | None = None,
        neural_tts: object | None = None,
    ) -> None:
        self.on_playback_pcm = on_playback_pcm
        self._neural = neural_tts
        self._neural_checked = neural_tts is not None
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._quiet_at = 0.0
        self.text = ""  # what it is saying, or said last

    @staticmethod
    def command(text: str, *, platform: str | None = None) -> list[str] | None:
        plat = sys.platform if platform is None else platform
        if plat == "darwin":
            return ["say", "--", text]
        if plat == "win32":
            from .tts import windows_tts_command

            cmd, _ = windows_tts_command(text)
            return cmd
        if shutil.which("spd-say"):
            return ["spd-say", "--wait", "--", text]
        if shutil.which("espeak-ng"):
            return ["espeak-ng", "-s", "175", "--", text]
        return None

    def _get_neural(self):
        if not self._neural_checked:
            self._neural_checked = True
            try:
                from .tts import LocalNeuralTTS

                if LocalNeuralTTS.is_available():
                    self._neural = LocalNeuralTTS()
            except Exception:
                self._neural = None
        return self._neural

    def _run_neural(self, text: str, cancel: threading.Event) -> None:
        from .tts import chunk_sentences, play_pcm_interruptible

        neural = self._get_neural()
        if neural is None:
            return
        try:
            for sentence in chunk_sentences(text):
                if cancel.is_set():
                    return
                pcm, rate = neural.synthesize(sentence)
                if cancel.is_set() or not pcm:
                    return
                played = play_pcm_interruptible(pcm, rate, cancel, on_chunk=self.on_playback_pcm)
                if not played:
                    return
        except Exception:
            # Fall back softly if neural TTS fails mid-utterance
            if not cancel.is_set():
                self._spawn_os_tts(text)
        finally:
            self._quiet_at = time.monotonic() + self.TAIL_S

    def _spawn_os_tts(self, clean_text: str) -> None:
        if sys.platform == "win32":
            from .tts import windows_tts_command

            cmd, env = windows_tts_command(clean_text)
            try:
                self._proc = subprocess.Popen(
                    cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            except OSError:
                self._proc = None
            return
        cmd = self.command(clean_text)
        if cmd is None:
            return
        try:
            self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self._proc = None

    def say(self, text: str) -> None:
        clean_text = (text or "").strip()
        if not clean_text:
            return
        self.stop()
        self.text = clean_text
        if self._get_neural() is not None:
            cancel = threading.Event()
            self._cancel = cancel
            t = threading.Thread(
                target=self._run_neural,
                args=(clean_text, cancel),
                name="tandem-neural-tts",
                daemon=True,
            )
            self._thread = t
            t.start()
            return
        self._spawn_os_tts(clean_text)

    @property
    def speaking(self) -> bool:
        now = time.monotonic()
        if self._thread is not None:
            if self._thread.is_alive():
                self._quiet_at = now + self.TAIL_S
                return True
            self._thread = None
        if self._proc is not None:
            if self._proc.poll() is None:
                self._quiet_at = now + self.TAIL_S
                return True
            self._proc = None
        return now < self._quiet_at

    def stop(self) -> None:
        self._cancel.set()
        self._thread = None
        if self._proc is not None and self._proc.poll() is None:
            if self._proc.args and self._proc.args[0] == "spd-say":
                # Ending the client does not silence the service that speaks for it.
                try:
                    subprocess.Popen(["spd-say", "-S"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass
            self._proc.terminate()
        self._proc = None

    def close(self) -> None:
        self.stop()
        if self._neural is not None and hasattr(self._neural, "close"):
            try:
                self._neural.close()
            except Exception:
                pass
