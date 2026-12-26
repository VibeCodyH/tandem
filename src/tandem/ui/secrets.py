"""Secure local storage for API keys and UI preferences on Linux.

Lookup order for keys:
1. Existing process environment variable
2. Freedesktop Secret Service (`secret-tool`, GNOME Keyring / KWallet)
3. Private file `~/.config/tandem/keys.env` (chmod 0600)

Keys are never logged and only loaded into `os.environ` in-process.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

CONFIG_DIR = Path.home() / ".config" / "tandem"
UI_PREFS_PATH = CONFIG_DIR / "ui.json"
KEYS_ENV_PATH = CONFIG_DIR / "keys.env"

MANAGED_KEY_ENVS: list[tuple[str, str]] = [
    ("GEMINI_API_KEY", "Google Gemini (Planner, STT & Gemini Live)"),
    ("OPENAI_API_KEY", "OpenAI (Planner, Decisions, STT & Realtime)"),
    ("OPENROUTER_API_KEY", "OpenRouter (Any model with one key)"),
    ("ANTHROPIC_API_KEY", "Anthropic Claude"),
    ("MISTRAL_API_KEY", "Mistral (Planner & Voxtral STT)"),
    ("GROQ_API_KEY", "Groq (Fast Whisper STT & LLMs)"),
]


def _ensure_config_dir() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(CONFIG_DIR, 0o700)
    except OSError:
        pass


def _secret_tool_get(env_name: str) -> str | None:
    if not shutil.which("secret-tool"):
        return None
    for service in ("tandem", "freefall"):
        try:
            r = subprocess.run(
                ["secret-tool", "lookup", "service", service, "key", env_name],
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                val = r.stdout.strip()
                if service != "tandem":
                    _secret_tool_set(env_name, val)
                return val
        except Exception:
            pass
    return None


def _secret_tool_set(env_name: str, value: str) -> bool:
    if not shutil.which("secret-tool"):
        return False
    try:
        r = subprocess.run(
            ["secret-tool", "store", f"--label=Tandem {env_name}", "service", "tandem", "key", env_name],
            input=value,
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        return r.returncode == 0
    except Exception:
        return False


def _read_keys_file() -> dict[str, str]:
    out: dict[str, str] = {}
    if not KEYS_ENV_PATH.is_file():
        return out
    try:
        for line in KEYS_ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    except Exception:
        pass
    return out


def _write_keys_file(data: dict[str, str]) -> None:
    _ensure_config_dir()
    lines = [f"{k}={v}" for k, v in sorted(data.items()) if v]
    KEYS_ENV_PATH.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    try:
        os.chmod(KEYS_ENV_PATH, 0o600)
    except OSError:
        pass


def load_saved_keys_into_env() -> dict[str, str]:
    """Load saved API keys into os.environ (without overwriting existing env vars).

    Returns {env_name: source} where source is 'env' | 'keyring' | 'file'.
    """
    sources: dict[str, str] = {}
    file_keys = _read_keys_file()
    for env_name, _ in MANAGED_KEY_ENVS:
        if os.environ.get(env_name):
            sources[env_name] = "env"
            continue
        val = _secret_tool_get(env_name)
        if val:
            os.environ[env_name] = val
            sources[env_name] = "keyring"
            continue
        val = file_keys.get(env_name)
        if val:
            os.environ[env_name] = val
            sources[env_name] = "file"
    return sources


def save_key(env_name: str, value: str) -> str:
    """Persist an API key to keyring (or 0600 file fallback) and set os.environ."""
    val = value.strip()
    if not val:
        os.environ.pop(env_name, None)
        data = _read_keys_file()
        if env_name in data:
            del data[env_name]
            _write_keys_file(data)
        return "cleared"
    os.environ[env_name] = val
    if _secret_tool_set(env_name, val):
        return "keyring"
    data = _read_keys_file()
    data[env_name] = val
    _write_keys_file(data)
    return "file"


def default_ui_prefs() -> dict[str, Any]:
    from ..providers.codex import codex_available

    # Pick a strong modern frontier default based on available keys/CLIs
    provider = "fake:demo"
    if os.environ.get("OPENAI_API_KEY"):
        provider = "openai:gpt-6.3-astra"
    elif os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
        provider = "gemini:gemini-4-neon"
    elif os.environ.get("OPENROUTER_API_KEY"):
        provider = "openrouter:google/gemini-4-neon"
    elif os.environ.get("ANTHROPIC_API_KEY"):
        provider = "anthropic:claude-sonnet-5-5"
    elif codex_available():
        provider = "codex:gpt-6.3-astra"
    return {
        "provider": provider,
        "live_provider": "openai-realtime:gpt-realtime-2.1" if os.environ.get("OPENAI_API_KEY") else "gemini-live:gemini-4-live",
        "decider": "local",
        "stt": "auto",
        "mode": "dry-run",  # "dry-run" | "background" | "drive"
        "display": 0,  # 0 = the one with the active window (sharpest picture), -1 = all combined, 1..N = specific display
        "speak_replies": False,
        "continuous_voice": True,
        "end_silence_ms": 900,  # pause that ends a sentence; raise it for slower or halting speech
        "confirm_timeout_s": 60,
        "pointer_takeover": "normal",  # "normal" | "assistive" | "controller" | "keys_only"
        "quiet_watch": True,  # block voice confirm while speakers are playing external audio
        "strict_verb_confirm": False,  # require "yes, send" / "yes, delete" / "yes, pay" for high-risk actions
        "mic_agc": True,  # auto-boost quiet voices + warn on digitally silent/muted mic
        "software_aec": True,  # cancel Tandem's own spoken voice across Linux/macOS/Windows
        "start_asleep": False,  # start at login, listening only for "wake up"
        "reduced_motion": False,
        "large_ui": False,
        "voice_corrections": {},  # {"what it writes": "what I mean"}
        "local_commands": True,
        "hide_while_driving": True,
        "show_overlay": False,
        "auto_hide_tray": True,
        "anchor_enabled": False,
        "anchor_x": None,
        "anchor_y": None,
    }


def load_ui_prefs() -> dict[str, Any]:
    prefs = default_ui_prefs()
    if UI_PREFS_PATH.is_file():
        try:
            saved = json.loads(UI_PREFS_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                prefs.update(saved)
        except Exception:
            pass
    return prefs


def save_ui_prefs(prefs: dict[str, Any]) -> None:
    _ensure_config_dir()
    UI_PREFS_PATH.write_text(json.dumps(prefs, indent=2) + "\n", encoding="utf-8")
