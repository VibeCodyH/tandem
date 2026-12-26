"""`tandem voice-setup`: install the offline speech model.

With it, listening needs no API key and no network, "stop" is understood in
under a tenth of a second, and Tandem can sleep without sending the room's
audio anywhere. `tandem autostart` starts Tandem asleep at login, so someone
who cannot use a keyboard can wake it by voice.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from typing import Callable

import httpx

from .audio.stt import ParakeetLocalTranscription

MODEL = ParakeetLocalTranscription.MODEL_NAME
MODEL_URL = f"https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/{MODEL}.tar.bz2"
MODEL_SHA256 = "6fc4426b54aa549a0019b8a75b8dea59164e71790a37ac56a045ad57f915f714"  # published with the release
MODEL_FILES = ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt")
PACKAGES = ["sherpa-onnx>=1.12,<3", "numpy"]
NEEDED_BYTES = 1_300_000_000  # the archive and the unpacked model side by side
HOME = Path.home() / ".local" / "share" / "tandem"

Say = Callable[[str], None]


class SetupError(RuntimeError):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def download(url: str, dest: Path, sha256: str, say: Say) -> None:
    """Fetch `url`, continuing a download that was cut off earlier."""
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={have}-"} if have else {}
    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=60.0) as resp:
        if resp.status_code != 416:  # 416: everything is already here
            resp.raise_for_status()
            if resp.status_code != 206:
                have = 0
            total = have + int(resp.headers.get("content-length") or 0)
            shown = -1
            with part.open("ab" if have else "wb") as fh:
                for block in resp.iter_bytes(1 << 20):
                    fh.write(block)
                    have += len(block)
                    percent = have * 100 // total if total else 0
                    if percent // 10 != shown:
                        shown = percent // 10
                        say(f"  {percent}% of {total / 1e6:.0f} MB")
    if _sha256(part) != sha256:
        part.unlink()
        raise SetupError("the download was damaged. Run the command again")
    part.replace(dest)


def unpack(archive: Path, target: Path) -> None:
    """Put the model files in `target`, all of them or none."""
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        with tarfile.open(archive) as tar:
            for name in MODEL_FILES:
                member = tar.getmember(f"{target.name}/{name}")
                tar.extract(member, tmp, filter="data")
        if target.exists():
            shutil.rmtree(target)
        (Path(tmp) / target.name).rename(target)


def _pythons() -> list[str]:
    """New Python releases often come out before the speech library supports them."""
    names = ["python3.13", "python3.12", "python3.11"]
    return [sys.executable] + [p for p in map(shutil.which, names) if p]


def make_venv(target: Path, say: Say) -> None:
    problem = ""
    venv_py = target / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    for python in _pythons():
        shutil.rmtree(target, ignore_errors=True)
        steps = [
            [python, "-m", "venv", str(target)],
            [str(venv_py), "-m", "pip", "install", "-q", "--only-binary=:all:", *PACKAGES],
            [str(venv_py), "-c", "import sherpa_onnx, numpy"],
        ]
        for step in steps:
            done = subprocess.run(step, capture_output=True, text=True)
            if done.returncode != 0:
                problem = (done.stderr or done.stdout).strip()[-400:]
                say(f"  {python} did not work, trying another")
                break
        else:
            return
    shutil.rmtree(target, ignore_errors=True)
    raise SetupError(f"could not install the speech library: {problem}")


def _download_unchecked(url: str, dest: Path, say: Say) -> None:
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={have}-"} if have else {}
    with httpx.stream("GET", url, headers=headers, follow_redirects=True, timeout=60.0) as resp:
        if resp.status_code != 416:
            resp.raise_for_status()
            if resp.status_code != 206:
                have = 0
            total = have + int(resp.headers.get("content-length") or 0)
            shown = -1
            with part.open("ab" if have else "wb") as fh:
                for block in resp.iter_bytes(1 << 20):
                    fh.write(block)
                    have += len(block)
                    percent = have * 100 // total if total else 0
                    if percent // 10 != shown:
                        shown = percent // 10
                        say(f"  {percent}% of {total / 1e6:.0f} MB")
    part.replace(dest)


def _unpack_tree(archive: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        with tarfile.open(archive) as tar:
            tar.extractall(tmp, filter="data")
        extracted = Path(tmp) / target.name
        if not extracted.is_dir():
            dirs = [p for p in Path(tmp).iterdir() if p.is_dir()]
            if not dirs:
                raise SetupError(f"unexpected archive layout in {archive.name}")
            extracted = dirs[0]
        if target.exists():
            shutil.rmtree(target)
        extracted.rename(target)


def install_tts(say: Say = print) -> None:
    """Install the offline sherpa-onnx neural TTS voice (~65 MB, works on Linux/macOS/Windows)."""
    from .audio.tts import DEFAULT_TTS_MODEL, DEFAULT_TTS_URL, LocalNeuralTTS

    if LocalNeuralTTS.is_available():
        say("Local neural TTS is already installed.")
        return
    HOME.mkdir(parents=True, exist_ok=True)
    if ParakeetLocalTranscription.find_python() is None:
        say("Installing the speech library...")
        make_venv(HOME / "voice-venv", say)
    if LocalNeuralTTS.find_model() is None:
        models = HOME / "models"
        models.mkdir(exist_ok=True)
        archive = models / f"{DEFAULT_TTS_MODEL}.tar.bz2"
        if not archive.exists():
            say(f"Downloading local neural voice ({DEFAULT_TTS_MODEL})...")
            _download_unchecked(DEFAULT_TTS_URL, archive, say)
        say("Unpacking neural voice...")
        _unpack_tree(archive, models / DEFAULT_TTS_MODEL)
        archive.unlink(missing_ok=True)
    say("Done. Tandem now speaks with local neural TTS.")


def install_wake(say: Say = print) -> None:
    """Install the ~5 MB sherpa-onnx KeywordSpotter wake-word model (<15 MB RAM while asleep)."""
    from .audio.wakeword import DEFAULT_WAKE_MODEL, DEFAULT_WAKE_URL, WakeWordDetector

    if WakeWordDetector.is_available():
        say("Offline wake-word model is already installed.")
        return
    HOME.mkdir(parents=True, exist_ok=True)
    if ParakeetLocalTranscription.find_python() is None:
        say("Installing the speech library...")
        make_venv(HOME / "voice-venv", say)
    if WakeWordDetector.find_model() is None:
        models = HOME / "models"
        models.mkdir(exist_ok=True)
        archive = models / f"{DEFAULT_WAKE_MODEL}.tar.bz2"
        if not archive.exists():
            say(f"Downloading wake-word model ({DEFAULT_WAKE_MODEL}, ~5 MB)...")
            _download_unchecked(DEFAULT_WAKE_URL, archive, say)
        say("Unpacking wake-word model...")
        _unpack_tree(archive, models / DEFAULT_WAKE_MODEL)
        archive.unlink(missing_ok=True)
    say('Done. Tandem can now sleep at <15 MB RAM and wake on "Hey Tandem".')


def install(say: Say = print) -> None:
    P = ParakeetLocalTranscription
    if P.is_available():
        say("Offline speech is already installed.")
        return
    HOME.mkdir(parents=True, exist_ok=True)
    if P.find_python() is None:
        say("Installing the speech library...")
        make_venv(HOME / "voice-venv", say)
    if P.find_model() is None:
        if shutil.disk_usage(HOME).free < NEEDED_BYTES:
            raise SetupError(f"not enough free space in {HOME} (needs about 1.3 GB while installing, 660 MB after)")
        models = HOME / "models"
        models.mkdir(exist_ok=True)
        archive = models / f"{MODEL}.tar.bz2"
        if not archive.exists():
            say("Downloading the speech model (482 MB, English)...")
            download(MODEL_URL, archive, MODEL_SHA256, say)
        say("Unpacking...")
        unpack(archive, models / MODEL)
        archive.unlink()
    say("Done. Tandem now understands speech offline.")


# -------------------------------------------------------------------- autostart
def autostart_file() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / "com.tandem.handsfree.plist"
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Tandem.cmd"
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config / "autostart" / "tandem.desktop"


def set_autostart(on: bool, say: Say = print) -> None:
    path = autostart_file()
    if not on:
        path.unlink(missing_ok=True)
        say("Tandem will not start at login.")
        return
    if not ParakeetLocalTranscription.is_available():
        raise SetupError("run `tandem voice-setup` first. Without it, waiting for you to speak would mean "
                         "sending everything the microphone hears to a cloud service")
    exe = shutil.which("tandem") or str(Path(sys.executable).with_name("tandem"))
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        import plistlib

        plist = {
            "Label": "com.tandem.handsfree",
            "ProgramArguments": [exe, "app", "--tray", "--asleep"],
            "RunAtLoad": True,
            "KeepAlive": False,
        }
        path.write_bytes(plistlib.dumps(plist))
        say(f'Tandem will start asleep at login. Say "wake up" to use it.\nWrote {path}')
        return
    if sys.platform == "win32":
        path.write_text(f'@echo off\r\nstart "" /b "{exe}" app --tray --asleep\r\n', encoding="utf-8")
        say(f'Tandem will start asleep at login. Say "wake up" to use it.\nWrote {path}')
        return
    command = f'"{exe}" app --tray --asleep'
    path.write_text(
        "[Desktop Entry]\nType=Application\nName=Tandem\n"
        "Comment=Waits for you to say: wake up\n"
        f"Exec={command}\nTerminal=false\n",
        encoding="utf-8",
    )
    say(f'Tandem will start asleep at login. Say "wake up" to use it.\nWrote {path}')
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or os.environ.get("SWAYSOCK"):
        say("If your window manager does not run autostart entries, add this to its config instead:\n"
            f"  exec-once = {command}" if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") else
            "If your window manager does not run autostart entries, add this to its config instead:\n"
            f"  exec {command}")
