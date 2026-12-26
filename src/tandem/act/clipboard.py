"""Privacy-safe clipboard paste-and-restore for long/dictated text (Windows & macOS).

Safety invariants (all mandatory — any violation falls back to Unicode typing):
1. Only used for long text (>= PASTE_MIN_CHARS) to speed up dictation & forms.
2. Never flattens rich clipboard contents: aborts if the clipboard holds images,
   file lists, HTML, RTF, or anything beyond plain text (>4 MiB also aborts).
3. Suppresses OS clipboard history & cloud sync:
   - Windows: ExcludeClipboardContentFromMonitorProcessing,
     CanIncludeInClipboardHistory, CanUploadToCloudClipboard (4 zero bytes).
   - macOS: org.nspasteboard.TransientType & org.nspasteboard.ConcealedType.
4. Target-class aware:
   - Never pastes into terminals (falls back cleanly to Unicode typing).
   - Windows Edit/RichEdit controls get direct SendMessageTimeoutW(WM_PASTE);
     allowlisted browsers/editors get an atomic Ctrl+V batch.
5. Sequence-guarded restore: only restores the user's prior plain-text clipboard
   if GetClipboardSequenceNumber() / NSPasteboard.changeCount() is unchanged.
"""
from __future__ import annotations

import ctypes
import sys
import time
from typing import Callable

PASTE_MIN_CHARS = 32
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024  # 4 MiB

# Win32 clipboard constants
CF_TEXT = 1
CF_OEMTEXT = 7
CF_UNICODETEXT = 13
CF_LOCALE = 16
PLAIN_WIN32_FORMATS = frozenset({CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE})
GMEM_MOVEABLE = 0x0002
WM_PASTE = 0x0302
SMTO_ABORTIFHUNG = 0x0002

WIN32_PRIVACY_FORMATS = (
    "ExcludeClipboardContentFromMonitorProcessing",
    "CanIncludeInClipboardHistory",
    "CanUploadToCloudClipboard",
)

WIN32_TERMINAL_CLASSES = frozenset({
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "mintty",
    "virtualconsoleclass",
    "putty",
    "alacritty",
    "wezterm",
    "org.wezfurlong.wezterm",
    "ghostty",
})

WIN32_EDIT_PREFIXES = ("edit", "richedit", "rich_edit")

WIN32_CTRLV_PREFIXES = (
    "chrome_widgetwin",
    "mozillawindowclass",
    "scintilla",
    "applicationframewindow",
    "windows.ui.core.corewindow",
    "notepad",
    "opusapp",
    "rctrl_renwnd32",
    "qt6",
    "qt5",
)

DARWIN_TERMINAL_APPS = frozenset({
    "terminal",
    "iterm2",
    "iterm",
    "warp",
    "alacritty",
    "kitty",
    "wezterm",
    "ghostty",
    "hyper",
})

DARWIN_PLAIN_TYPES = frozenset({
    "public.utf8-plain-text",
    "NSStringPboardType",
    "public.utf16-plain-text",
    "public.utf16-external-plain-text",
    "public.text",
})


def win32_paste_method(window_class: str) -> str | None:
    """Classify a Win32 focused control class -> 'wm_paste' | 'ctrl_v' | None."""
    cls = (window_class or "").strip().lower()
    if not cls or cls in WIN32_TERMINAL_CLASSES:
        return None
    if cls == "edit" or any(cls.startswith(p) for p in WIN32_EDIT_PREFIXES):
        return "wm_paste"
    if any(cls.startswith(p) for p in WIN32_CTRLV_PREFIXES):
        return "ctrl_v"
    return None


def win32_formats_are_plain_text(formats: list[int]) -> bool:
    """True only when every clipboard format is plain text (or clipboard is empty)."""
    return all(fmt in PLAIN_WIN32_FORMATS for fmt in formats)


def darwin_paste_allowed(app_name: str, item_types: list[str]) -> bool:
    """True when macOS frontmost app is not a terminal and pasteboard is plain text or empty."""
    if (app_name or "").strip().lower() in DARWIN_TERMINAL_APPS:
        return False
    return all(t in DARWIN_PLAIN_TYPES for t in item_types)


def _win32_alloc_bytes(k32, data: bytes) -> int:
    h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h:
        raise OSError("GlobalAlloc failed")
    ptr = k32.GlobalLock(h)
    if not ptr:
        k32.GlobalFree(h)
        raise OSError("GlobalLock failed")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        k32.GlobalUnlock(h)
    return int(h)


def _win32_read_hglobal(k32, h: int, limit: int = MAX_SNAPSHOT_BYTES) -> bytes | None:
    size = int(k32.GlobalSize(h))
    if size <= 0 or size > limit:
        return None
    ptr = k32.GlobalLock(h)
    if not ptr:
        return None
    try:
        return ctypes.string_at(ptr, size)
    finally:
        k32.GlobalUnlock(h)


def _win32_focus_info(u32) -> tuple[int, str]:
    from ctypes import wintypes

    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]

    fg = u32.GetForegroundWindow()
    if not fg:
        return 0, ""
    tid = u32.GetWindowThreadProcessId(fg, None)
    focus = fg
    gti = _GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
    if tid and u32.GetGUIThreadInfo(tid, ctypes.byref(gti)) and gti.hwndFocus:
        focus = gti.hwndFocus
    buf = ctypes.create_unicode_buffer(256)
    n = u32.GetClassNameW(focus, buf, len(buf))
    cls = buf.value[:n] if n > 0 else ""
    if not cls and focus != fg:
        n = u32.GetClassNameW(fg, buf, len(buf))
        cls = buf.value[:n] if n > 0 else ""
    return int(focus), cls


def paste_win32(
    text: str,
    *,
    send_ctrl_v: Callable[[], None],
    settle_s: float = 0.04,
) -> bool:
    """Paste `text` on Windows if safe, restoring plain-text clipboard afterward.

    Returns True if pasted cleanly, False if caller should fall back to Unicode typing.
    """
    if sys.platform != "win32" or len(text) < PASTE_MIN_CHARS:
        return False
    try:
        from ctypes import wintypes

        u32 = ctypes.WinDLL("user32", use_last_error=True)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        u32.GetForegroundWindow.argtypes = []
        u32.GetForegroundWindow.restype = wintypes.HWND
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetWindowThreadProcessId.restype = wintypes.DWORD
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.restype = ctypes.c_int
        u32.OpenClipboard.argtypes = [wintypes.HWND]
        u32.OpenClipboard.restype = wintypes.BOOL
        u32.CloseClipboard.argtypes = []
        u32.CloseClipboard.restype = wintypes.BOOL
        u32.EmptyClipboard.argtypes = []
        u32.EmptyClipboard.restype = wintypes.BOOL
        u32.EnumClipboardFormats.argtypes = [wintypes.UINT]
        u32.EnumClipboardFormats.restype = wintypes.UINT
        u32.GetClipboardData.argtypes = [wintypes.UINT]
        u32.GetClipboardData.restype = wintypes.HANDLE
        u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u32.SetClipboardData.restype = wintypes.HANDLE
        u32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        u32.RegisterClipboardFormatW.restype = wintypes.UINT
        u32.GetClipboardSequenceNumber.argtypes = []
        u32.GetClipboardSequenceNumber.restype = wintypes.DWORD
        u32.SendMessageTimeoutW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
            wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t),
        ]
        u32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

        k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k32.GlobalAlloc.restype = wintypes.HGLOBAL
        k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k32.GlobalUnlock.restype = wintypes.BOOL
        k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k32.GlobalFree.restype = wintypes.HGLOBAL
        k32.GlobalSize.argtypes = [wintypes.HGLOBAL]
        k32.GlobalSize.restype = ctypes.c_size_t

        focus_hwnd, cls = _win32_focus_info(u32)
        method = win32_paste_method(cls)
        if method is None:
            return False

        # Open clipboard (brief retry in case another app holds it momentarily)
        opened = False
        for _ in range(4):
            if u32.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.01)
        if not opened:
            return False

        saved: dict[int, bytes] = {}
        try:
            fmts: list[int] = []
            fmt = u32.EnumClipboardFormats(0)
            while fmt:
                fmts.append(int(fmt))
                fmt = u32.EnumClipboardFormats(fmt)
            if not win32_formats_are_plain_text(fmts):
                return False
            total = 0
            for f in fmts:
                h = u32.GetClipboardData(f)
                if not h:
                    continue
                blob = _win32_read_hglobal(k32, int(h))
                if blob is None or total + len(blob) > MAX_SNAPSHOT_BYTES:
                    return False
                saved[f] = blob
                total += len(blob)

            # Pre-allocate payload + privacy markers BEFORE emptying clipboard
            payload = (text + "\x00").encode("utf-16-le")
            allocs: list[tuple[int, int]] = [(CF_UNICODETEXT, _win32_alloc_bytes(k32, payload))]
            zero4 = b"\x00\x00\x00\x00"
            for name in WIN32_PRIVACY_FORMATS:
                fid = int(u32.RegisterClipboardFormatW(name))
                if fid:
                    allocs.append((fid, _win32_alloc_bytes(k32, zero4)))

            if not u32.EmptyClipboard():
                for _, h in allocs:
                    k32.GlobalFree(h)
                return False
            for idx, (fid, h) in enumerate(allocs):
                if not u32.SetClipboardData(fid, h):
                    for _, rem in allocs[idx:]:
                        k32.GlobalFree(rem)
                    return False
            seq = int(u32.GetClipboardSequenceNumber())
        finally:
            u32.CloseClipboard()

        # Deliver paste outside the clipboard lock
        pasted = False
        try:
            if method == "wm_paste":
                res = ctypes.c_size_t(0)
                pasted = bool(u32.SendMessageTimeoutW(focus_hwnd, WM_PASTE, 0, 0, SMTO_ABORTIFHUNG, 300, ctypes.byref(res)))
            else:
                send_ctrl_v()
                pasted = True
            if pasted and settle_s > 0:
                time.sleep(settle_s)
        finally:
            # Restore only if clipboard sequence has not advanced
            if int(u32.GetClipboardSequenceNumber()) == seq:
                for _ in range(4):
                    if u32.OpenClipboard(None):
                        try:
                            if int(u32.GetClipboardSequenceNumber()) == seq and u32.EmptyClipboard():
                                for fid, blob in saved.items():
                                    try:
                                        h = _win32_alloc_bytes(k32, blob)
                                        if not u32.SetClipboardData(fid, h):
                                            k32.GlobalFree(h)
                                    except Exception:
                                        pass
                        finally:
                            u32.CloseClipboard()
                        break
                    time.sleep(0.01)
        return pasted
    except Exception:
        return False


def paste_darwin(
    text: str,
    *,
    send_cmd_v: Callable[[], None],
    settle_s: float = 0.04,
) -> bool:
    """Paste `text` on macOS if safe, restoring plain-text pasteboard afterward.

    Returns True if pasted cleanly, False if caller should fall back to Unicode typing.
    """
    if sys.platform != "darwin" or len(text) < PASTE_MIN_CHARS:
        return False
    try:
        from AppKit import NSPasteboard, NSWorkspace

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        app_name = str(front.localizedName() or "") if front is not None else ""
        pb = NSPasteboard.generalPasteboard()
        items = list(pb.pasteboardItems() or [])
        if len(items) > 1:
            return False
        item_types = [str(t) for t in (items[0].types() or [])] if items else []
        if not darwin_paste_allowed(app_name, item_types):
            return False

        saved_str = pb.stringForType_("public.utf8-plain-text") if items else None
        if saved_str is not None and len(str(saved_str).encode("utf-8")) > MAX_SNAPSHOT_BYTES:
            return False

        pb.clearContents()
        pb.setString_forType_(text, "public.utf8-plain-text")
        # Mark transient/concealed so clipboard managers ignore dictated pastes
        pb.setData_forType_(b"", "org.nspasteboard.TransientType")
        pb.setData_forType_(b"", "org.nspasteboard.ConcealedType")
        cc = int(pb.changeCount())
        try:
            send_cmd_v()
            if settle_s > 0:
                time.sleep(settle_s)
        finally:
            if int(pb.changeCount()) == cc:
                pb.clearContents()
                if saved_str is not None:
                    pb.setString_forType_(str(saved_str), "public.utf8-plain-text")
        return True
    except Exception:
        return False
