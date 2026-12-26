"""Cross-OS permission inspection with macOS TCC PARTIAL detection & Settings deep links."""
from __future__ import annotations

from dataclasses import dataclass
import os
import subprocess
import sys


@dataclass(frozen=True)
class PermissionRow:
    key: str
    label: str
    status: str  # ok | PARTIAL | MISSING | DENIED | optional | ...
    detail: str
    settings_url: str = ""
    reset_cmd: str = ""

    @property
    def needs_attention(self) -> bool:
        low = self.status.lower()
        return any(tok in low for tok in ("missing", "denied", "partial", "error", "limited"))


MACOS_SETTINGS_URLS: dict[str, str] = {
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "input_monitoring": "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
    "microphone": "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
}

MACOS_TCC_RESET: dict[str, str] = {
    "screen_recording": "tccutil reset ScreenCapture",
    "accessibility": "tccutil reset Accessibility",
    "input_monitoring": "tccutil reset ListenEvent",
    "microphone": "tccutil reset Microphone",
}

ALLOWED_SETTINGS_SCHEMES = ("x-apple.systempreferences:", "ms-settings:")


def inspect_macos_permissions(
    *,
    _quartz=None,
    _ax_trusted: bool | None = None,
    _av=None,
) -> list[PermissionRow]:
    """Inspect all macOS TCC grants, catching PostEvent vs AXIsProcessTrusted PARTIAL splits."""
    rows: list[PermissionRow] = []

    screen_ok = False
    listen_ok = False
    post_ok = False
    quartz_err = ""
    try:
        Q = _quartz
        if Q is None:
            import Quartz as Q  # type: ignore[no-redef]
        screen_ok = bool(Q.CGPreflightScreenCaptureAccess())
        listen_ok = bool(Q.CGPreflightListenEventAccess())
        post_ok = bool(Q.CGPreflightPostEventAccess())
    except Exception as exc:
        quartz_err = str(exc)

    if _ax_trusted is None:
        from .act.ax import is_trusted

        ax_ok = is_trusted()
    else:
        ax_ok = bool(_ax_trusted)

    if quartz_err:
        rows.append(
            PermissionRow(
                "screen_recording",
                "Screen Recording",
                f"ERROR ({quartz_err[:60]})",
                "Screen capture",
                MACOS_SETTINGS_URLS["screen_recording"],
                MACOS_TCC_RESET["screen_recording"],
            )
        )
    else:
        rows.append(
            PermissionRow(
                "screen_recording",
                "Screen Recording",
                "ok" if screen_ok else "MISSING",
                "Screen capture for vision & controls",
                MACOS_SETTINGS_URLS["screen_recording"],
                MACOS_TCC_RESET["screen_recording"],
            )
        )
        rows.append(
            PermissionRow(
                "input_monitoring",
                "Input Monitoring",
                "ok" if listen_ok else "MISSING",
                "User-input takeover & Esc x2 killswitch",
                MACOS_SETTINGS_URLS["input_monitoring"],
                MACOS_TCC_RESET["input_monitoring"],
            )
        )

    # Catch the common macOS post-upgrade split where PostEvent and AXIsProcessTrusted disagree.
    if not quartz_err and post_ok != ax_ok:
        which = (
            "Post events is on but Accessibility is off"
            if post_ok
            else "Accessibility is on but Post events is off"
        )
        rows.append(
            PermissionRow(
                "accessibility",
                "Accessibility",
                "PARTIAL",
                f"{which} — toggle off & back on in System Settings, or run: tccutil reset Accessibility",
                MACOS_SETTINGS_URLS["accessibility"],
                MACOS_TCC_RESET["accessibility"],
            )
        )
    else:
        rows.append(
            PermissionRow(
                "accessibility",
                "Accessibility",
                "ok" if ax_ok else "MISSING",
                "Click by name/number & live control",
                MACOS_SETTINGS_URLS["accessibility"],
                MACOS_TCC_RESET["accessibility"],
            )
        )

    mic_status = "unknown"
    try:
        AV = _av
        if AV is None:
            import AVFoundation as AV  # type: ignore[no-redef]
        st = int(AV.AVCaptureDevice.authorizationStatusForMediaType_(AV.AVMediaTypeAudio))
        mic_status = {0: "not asked yet", 1: "restricted", 2: "DENIED", 3: "ok"}.get(st, str(st))
    except Exception as exc:
        mic_status = f"unknown ({type(exc).__name__})"

    rows.append(
        PermissionRow(
            "microphone",
            "Microphone",
            mic_status,
            "Voice commands & dictation",
            MACOS_SETTINGS_URLS["microphone"],
            MACOS_TCC_RESET["microphone"],
        )
    )
    return rows


def inspect_permissions() -> list[PermissionRow]:
    """Return structured cross-platform permission rows for UI and doctor."""
    if sys.platform == "darwin":
        return inspect_macos_permissions()

    from .cli import _perm_checks

    out: list[PermissionRow] = []
    for label, status, why in _perm_checks():
        key = label.lower().replace(" ", "_")
        url = ""
        if sys.platform == "win32" and key == "microphone":
            url = "ms-settings:privacy-microphone"
        out.append(PermissionRow(key=key, label=label, status=status, detail=why, settings_url=url))
    return out


def open_permission_settings(url: str) -> bool:
    """Open a validated macOS System Settings or Windows Settings privacy URI."""
    u = (url or "").strip()
    if not u.startswith(ALLOWED_SETTINGS_SCHEMES):
        return False
    try:
        if sys.platform == "darwin":
            return subprocess.run(["open", u], check=False, timeout=5.0).returncode == 0
        if sys.platform == "win32":
            os.startfile(u)  # type: ignore[attr-defined]
            return True
    except Exception:
        return False
    return False
