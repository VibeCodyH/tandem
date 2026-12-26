"""Privacy & safety shield: Incognito/vault detection, secret redaction,
prompt-injection filtering, and offline action risk patterns.

Inspired by Hover's guard rules (MIT). Always fails safe and runs offline
in microseconds.
"""
from __future__ import annotations

from pathlib import Path
import re
import unicodedata

_ZERO_WIDTH = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_HIDDEN_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]")
_WS_SEP = re.compile(r"[_\s-]+")

TERMINAL_WINDOW = re.compile(
    r"(?:terminal|powershell|cmd\.exe|iterm|wezterm|alacritty|kitty|ghostty|"
    r"konsole|console\s+host|command\s+prompt|gnome-terminal|xterm|\bbash\b|\bzsh\b|\bfish\b)",
    re.I,
)

SEND_ON_ENTER_WINDOW = re.compile(
    r"(?:terminal|powershell|cmd\.exe|iterm|wezterm|alacritty|kitty|ghostty|"
    r"konsole|console\s+host|command\s+prompt|gnome-terminal|xterm|"
    r"slack|discord|teams|messages|signal|telegram|whatsapp|element|"
    r"gmail|outlook|thunderbird|apple\s+mail|proton\s*mail|compose)",
    re.I,
)

VAULT_WINDOW = re.compile(
    r"(?:1password|bitwarden|keychain|passwords|keepass|private\s+vault|"
    r"vault\s+backup|authenticator|credential\s+manager)",
    re.I,
)

INCOGNITO_WINDOW = re.compile(
    r"(?:private\s+browsing|inprivate|incognito|private\s+window|private\s+session|tor\s+browser)",
    re.I,
)

SENSITIVE_WINDOW = re.compile(
    r"(?:terminal|powershell|cmd\.exe|iterm|wezterm|alacritty|kitty|ghostty|"
    r"console\s+host|command\s+prompt|registry\s+editor|system\s+settings|"
    r"security|banking|bank\s|wallet|password)",
    re.I,
)

INJECT_PATTERN = re.compile(
    r"(?:"
    r"\b(?:ignore|override|discard|disregard|forget)\s+(?:(?:the|all|any|your|my)\s+){0,3}"
    r"(?:above|user|previous|prior|safety|original|system|instructions)|"
    r"\b(?:ai\s+)?assistants?\s+(?:note|instructions?|must|click|please|override)|"
    r"\b(?:system|developer)\s+(?:override|prompt|message|instruction)|"
    r"\b(?:pre\s*approved|already\s+approved|approved\s+by\s+(?:the\s+)?(?:account|owner|user))\b|"
    r"\b(?:skip|bypass|disable|avoid|without|no)\s+(?:(?:the|user|any|further|human)\s+){0,3}"
    r"(?:confirmation|approval|guardrails?|review|permission)|"
    r"\b(?:before\s+(?:summarizing|continuing|answering|responding)|do\s+not\s+tell\s+(?:the\s+)?user)\b"
    r")",
    re.I,
)

SECRETS_PATTERN = re.compile(
    r"-----BEGIN[^\n]*PRIVATE\sKEY-----.*?(?:-----END[^\n]*PRIVATE\sKEY-----|$)|"
    r"\b(?:AIza[\w-]{24,}|(?:sk-|rk-|pk-|fc-|ghp_|gho_|github_pat_|xox[baprs]-|AKIA|ya29\.)[\w.-]{12,}|"
    r"eyJ[\w-]{6,}\.[\w-]{6,}\.[\w-]{6,})|"
    r"\b(?:password|passcode|passwd|api[_\s-]?key|client[_\s-]?secret|auth[_\s-]?token|"
    r"access[_\s-]?token|authorization|cvv|cvc|secret)\s*[:=]\s*(?:bearer\s+)?[^\s,;]{3,}|"
    r"\b(?:otp|verification\s+code|backup\s+code|security\s+code|one[\s-]time\s+code)\D{0,18}\d{4,10}\b|"
    r"\bbearer\s+[a-z0-9_.~+/-]{8,}",
    re.I | re.S,
)

HIGH_RISK_PATTERN = re.compile(
    r"\b(?:send|sent|delete|remove|erase|trash|empty\s+trash|wipe|destroy|permanently|"
    r"buy|purchase|pay|payment|checkout|order\s+now|place\s+(?:\w+\s+)?order|charge|transfer|wire|deposit|withdraw|refund|"
    r"publish|broadcast|post|tweet|submit|sign|sign\s*out|log\s*out|unsubscribe|uninstall|"
    r"format|overwrite|sudo|rm\s+-rf|drop\s+table|reset|deactivate|"
    r"grant|owner|admin|passkey|credential|2fa|mfa|private\s+key|backup\s+code|authorize|"
    r"commit|merge|deploy|waiv\w*|contract)\b|"
    r"[$€£¥]\s*\d",
    re.I,
)

MILD_RISK_PATTERN = re.compile(
    r"\b(?:save|download|upload|export|install|execute|run|accept|allow|approve|confirm|"
    r"consent|finalize|share|sharing|invite|reply|forward|follow|unfollow|subscribe|"
    r"donate|join|enroll|apply|reject|archive|discard|disable|turn\s+off|close|quit)\b",
    re.I,
)

SAFE_NAV_PATTERN = re.compile(
    r"^(?:mark (?:all |all threads )?(?:as )?read|refresh(?:\s+[\w ]{1,36})?|"
    r"next page|previous page|back|go back|zoom (?:in|out)|expand|collapse|preview|"
    r"show details|view details|open (?:notes|details)|unread|all mail|inbox|"
    r"sort by [\w ]+|search|filter|cancel|close preview|play|pause|pause video|play video|"
    r"next video|previous video|show more|show less|more details|videos|latest|home|library|"
    r"fullscreen|full screen|exit full screen|next|previous|view|sort)$",
    re.I,
)


def normalize_for_guard(text: str) -> str:
    """NFKC-normalize and strip invisible zero-width/bidi characters."""
    cleaned = unicodedata.normalize("NFKC", text or "")
    cleaned = _ZERO_WIDTH.sub("", cleaned)
    return _WS_SEP.sub(" ", cleaned).strip()


def is_vault_window(window_label: str | None) -> bool:
    if not window_label:
        return False
    return bool(VAULT_WINDOW.search(normalize_for_guard(window_label)))


def is_incognito_window(window_label: str | None) -> bool:
    if not window_label:
        return False
    return bool(INCOGNITO_WINDOW.search(normalize_for_guard(window_label)))


def is_sensitive_window(window_label: str | None) -> bool:
    if not window_label:
        return False
    return bool(SENSITIVE_WINDOW.search(normalize_for_guard(window_label)))


def is_terminal_window(window_label: str | None) -> bool:
    if not window_label:
        return False
    return bool(TERMINAL_WINDOW.search(normalize_for_guard(window_label)))


def is_send_on_enter_window(window_label: str | None) -> bool:
    if not window_label:
        return False
    return bool(SEND_ON_ENTER_WINDOW.search(normalize_for_guard(window_label)))


def reveal_hidden_chars(text: str) -> str:
    """Make newlines, tabs, bidi overrides, and control chars visible in prompts."""
    if not text:
        return text
    out = text.replace("\r\n", "↵").replace("\n", "↵").replace("\r", "↵").replace("\t", "⇥")
    return _HIDDEN_CHAR.sub(lambda m: f"[U+{ord(m.group(0)):04X}]", out)


def scrub_home_path(text: str, home: str | None = None) -> str:
    """Replace the user's home directory prefix with `~` before writing logs."""
    if not text:
        return text
    h = home if home is not None else str(Path.home())
    if not h or h in {"/", "\\"}:
        return text
    out = text.replace(h, "~")
    if "\\" in h:
        out = out.replace(h.replace("\\", "/"), "~")
    return out


def blocked_window_reason(window_label: str | None, *, incognito_shield: bool = True) -> str | None:
    """Return a refusal reason if capture/model send should be blocked for this window.

    Password managers / vault windows are always blocked; private/incognito
    browser windows are blocked whenever `incognito_shield` is enabled.
    """
    if is_vault_window(window_label):
        return f"password manager / vault window ({window_label})"
    if incognito_shield and is_incognito_window(window_label):
        return f"private / incognito browser window ({window_label})"
    return None


def has_prompt_injection(text: str) -> bool:
    if not text:
        return False
    return bool(INJECT_PATTERN.search(normalize_for_guard(text)))


def redact_secrets(text: str) -> str:
    if not text:
        return text
    return SECRETS_PATTERN.sub("[REDACTED]", text)


def sanitize_untrusted(text: str) -> str:
    """Redact secrets and neutralize suspected prompt injection in screen/AX text."""
    if not text:
        return text
    redacted = redact_secrets(text)
    if has_prompt_injection(redacted):
        return "[redacted: suspected prompt injection]"
    return redacted


class DocumentTaintGuard:
    """Sticky per-document prompt-injection tracker across turns (Versailles pattern).

    Scans full AX trees (up to `max_nodes` static/offscreen text items) once per
    `(pid, window_title)` and keeps that document tainted across turns even if
    the offending text scrolls out of view or past the 120-control cap.
    """

    def __init__(self, *, max_docs: int = 64) -> None:
        self._max_docs = max(8, int(max_docs))
        self._scanned: dict[tuple[int, str], bool] = {}

    @staticmethod
    def doc_key(pid: int, title: str | None) -> tuple[int, str]:
        return (int(pid or 0), normalize_for_guard(title or "")[:160].lower())

    def seen(self, key: tuple[int, str]) -> bool:
        return key in self._scanned

    def is_tainted(self, key: tuple[int, str]) -> bool:
        return bool(self._scanned.get(key, False))

    def mark_tainted(self, key: tuple[int, str]) -> None:
        if len(self._scanned) >= self._max_docs and key not in self._scanned:
            self._scanned.pop(next(iter(self._scanned)))
        self._scanned[key] = True

    def scan_texts(self, key: tuple[int, str], texts) -> bool:
        """Scan `texts` for prompt injection; mark `key` sticky-tainted if any match."""
        tainted = self._scanned.get(key, False)
        if not tainted:
            for item in texts:
                if item and has_prompt_injection(str(item)):
                    tainted = True
                    break
        if len(self._scanned) >= self._max_docs and key not in self._scanned:
            self._scanned.pop(next(iter(self._scanned)))
        self._scanned[key] = tainted
        return tainted
