"""Smart URL, website-alias, and Linux/macOS application launcher for `open`."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import quote_plus, urlsplit

SITE_ALIASES: dict[str, str] = {
    "x": "https://x.com",
    "twitter": "https://x.com",
    "youtube": "https://www.youtube.com",
    "yt": "https://www.youtube.com",
    "reddit": "https://www.reddit.com",
    "github": "https://github.com",
    "gmail": "https://mail.google.com",
    "mail": "https://mail.google.com",
    "google": "https://www.google.com",
    "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai",
    "twitch": "https://www.twitch.tv",
    "netflix": "https://www.netflix.com",
    "amazon": "https://www.amazon.com",
    "hackernews": "https://news.ycombinator.com",
    "hacker news": "https://news.ycombinator.com",
    "hn": "https://news.ycombinator.com",
    "maps": "https://maps.google.com",
    "google maps": "https://maps.google.com",
    "calendar": "https://calendar.google.com",
    "google calendar": "https://calendar.google.com",
    "drive": "https://drive.google.com",
    "google drive": "https://drive.google.com",
    "docs": "https://docs.google.com",
    "google docs": "https://docs.google.com",
    "linkedin": "https://www.linkedin.com",
    "instagram": "https://www.instagram.com",
    "facebook": "https://www.facebook.com",
    "wikipedia": "https://en.wikipedia.org",
    "espn": "https://www.espn.com",
    "weather": "https://www.google.com/search?q=weather",
    "news": "https://news.google.com",
}

APP_LAUNCHERS: dict[str, list[list[str]]] = {
    "browser": [["brave"], ["brave-browser"], ["firefox"], ["google-chrome"], ["chromium"], ["xdg-open", "https://www.google.com"]],
    "brave": [["brave"], ["brave-browser"]],
    "firefox": [["firefox"]],
    "chrome": [["google-chrome"], ["chromium"]],
    "chromium": [["chromium"], ["google-chrome"]],
    "files": [["xdg-open", str(Path.home())], ["dolphin"], ["nautilus"], ["thunar"]],
    "file manager": [["xdg-open", str(Path.home())], ["dolphin"], ["nautilus"], ["thunar"]],
    "terminal": [["ghostty"], ["kitty"], ["alacritty"], ["wezterm"], ["konsole"], ["gnome-terminal"]],
    "calculator": [["kcalc"], ["gnome-calculator"], ["qalculate-gtk"]],
    "settings": [["systemsettings"], ["gnome-control-center"]],
    "notes": [["obsidian"], ["kate"], ["gnome-text-editor"]],
    "editor": [["code"], ["kate"], ["gnome-text-editor"]],
    "code": [["code"]],
    "vscode": [["code"]],
    "vs code": [["code"]],
    "music": [["spotify"]],
    "spotify": [["spotify"]],
    "slack": [["slack"]],
    "discord": [["discord"], ["vesktop"]],
    "steam": [["steam"]],
    "obs": [["obs"]],
}

_DOMAIN_RE = re.compile(
    r"^(?:www\.)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|org|net|io|dev|ai|app|gov|edu|tv|gg|co|me|news|xyz)(?:/\S*)?$",
    re.I,
)


_KNOWN_BROWSER_DESKTOPS = (
    "brave",
    "firefox",
    "chrome",
    "chromium",
    "vivaldi",
    "zen",
    "librewolf",
    "opera",
    "edge",
    "epiphany",
    "floorp",
    "waterfox",
)


def _xdg_default_is_real_browser() -> bool:
    if not shutil.which("xdg-settings"):
        return False
    try:
        r = subprocess.run(
            ["xdg-settings", "get", "default-web-browser"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        desktop = (r.stdout or "").strip().lower()
        return any(b in desktop for b in _KNOWN_BROWSER_DESKTOPS)
    except Exception:
        return False


def _url_open_cmd(url: str) -> list[str]:
    if sys.platform == "darwin":
        return ["open", url]
    if sys.platform == "win32":
        return ["cmd", "/c", "start", "", url]
    # Only use xdg-open if the configured default browser is an actual browser
    # (prevents non-browser handlers like bot-bubble.desktop from hijacking URLs).
    if shutil.which("xdg-open") and _xdg_default_is_real_browser():
        return ["xdg-open", url]
    for b in ("brave", "brave-browser", "firefox", "google-chrome", "chromium", "vivaldi", "zen-browser"):
        if shutil.which(b):
            return [b, url]
    return ["xdg-open", url]


def search_url(query: str, engine: str = "google") -> str:
    q = quote_plus(query.strip())
    if engine == "youtube":
        return f"https://www.youtube.com/results?search_query={q}"
    return f"https://www.google.com/search?q={q}"


@dataclass(frozen=True)
class DesktopApp:
    id: str  # what gtk-launch takes
    name: str
    program: str


def _home_folders() -> list[Path]:
    try:
        return [d for d in Path.home().iterdir() if d.is_dir() and not d.name.startswith(".")]
    except OSError:
        return []


def _app_dirs() -> list[Path]:
    home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
    system = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    dirs = [home, *system.split(":"), str(Path.home() / ".local/share/flatpak/exports/share"), "/var/lib/flatpak/exports/share"]
    return list(dict.fromkeys(Path(d) / "applications" for d in dirs if d))


def parse_desktop_entry(app_id: str, text: str) -> DesktopApp | None:
    """The launcher in a .desktop file, or None if it is hidden or not an app."""
    entry: dict[str, str] = {}
    section = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[Desktop Entry]" and "=" in line and not line.startswith("#"):
            k, _, v = line.partition("=")
            entry.setdefault(k.strip(), v.strip())
    if entry.get("Type", "Application") != "Application" or "true" in (entry.get("NoDisplay"), entry.get("Hidden")):
        return None
    words = [w for w in entry.get("Exec", "").split() if "=" not in w and w != "env"]
    return DesktopApp(app_id, entry.get("Name", app_id), Path(words[0].strip('"')).name.lower() if words else "")


def desktop_apps() -> list[DesktopApp]:
    seen: dict[str, DesktopApp | None] = {}
    for d in _app_dirs():
        for f in sorted(d.glob("*.desktop")) if d.is_dir() else []:
            if f.stem not in seen:  # the user's own copy hides the system one
                try:
                    seen[f.stem] = parse_desktop_entry(f.stem, f.read_text(encoding="utf-8", errors="replace"))
                except OSError:
                    continue
    return [a for a in seen.values() if a is not None]


def find_desktop_app(said: str, apps: list[DesktopApp] | None = None) -> DesktopApp | None:
    """The installed app a spoken name means, best kind of match first."""
    want = " ".join(re.sub(r"[^\w\s]+", " ", said.lower()).split())
    if not want:
        return None
    apps = desktop_apps() if apps is None else apps
    names = [(" ".join(re.sub(r"[^\w\s]+", " ", a.name.lower()).split()), a) for a in apps]
    tests = (
        lambda n, a: n == want or n.replace(" ", "") == want.replace(" ", ""),
        lambda n, a: want in (a.program, a.id.lower(), a.id.lower().rsplit(".", 1)[-1]),
        lambda n, a: len(want) >= 3 and (n.startswith(want + " ") or n.endswith(" " + want)),
    )
    for test in tests:
        found = [a for n, a in names if test(n, a)]
        if found:
            return min(found, key=lambda a: len(a.name))
    return None


_BLOCKED_SCHEMES = frozenset({"file", "javascript", "data", "vbscript", "blob", "ftp", "ftps", "ssh", "telnet", "chrome", "about"})
_INTERNAL_SUFFIXES = (".localhost", ".local", ".lan", ".internal", ".home.arpa", ".localdomain")


def validate_open_url(target: str) -> str | None:
    """Validate a model-emitted `open` target against SSRF / non-HTTPS URL risks.

    Returns a refusal reason string if the target is a disallowed URL, or None if
    it is a safe public HTTPS URL or a normal app/site alias.
    """
    raw = (target or "").strip().strip('"').strip("'")
    if not raw:
        return "empty open target"
    low = raw.lower()

    # Catch explicit scheme URLs (including schemeless-host schemes like javascript: / file: / data:)
    scheme_m = re.match(r"^([a-z][a-z0-9+.-]*):", low)
    is_url = "://" in raw or (scheme_m is not None and scheme_m.group(1) in (_BLOCKED_SCHEMES | {"http", "https"}))
    if not is_url and not _DOMAIN_RE.match(raw):
        return None  # app name or site alias (handled by resolve_open_target)

    candidate = raw if is_url else f"https://{raw}"
    parsed = urlsplit(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        return f"only https:// URLs are allowed (got {scheme or 'unknown'}://)"
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        return "URLs with embedded credentials are not allowed"
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "URL is missing a hostname"
    try:
        ipaddress.ip_address(host)
        return f"raw IP URLs are not allowed ({host})"
    except ValueError:
        pass
    if host == "localhost" or any(host.endswith(suf) for suf in _INTERNAL_SUFFIXES) or "." not in host:
        return f"local or internal hostname is not allowed ({host})"
    return None


class CannotOpen(RuntimeError):
    """The app or site asked for did not open. The planner can try something else."""


def resolve_open_target(target: str) -> tuple[str, list[str] | None]:
    """Return (human_label, argv_to_spawn_or_None) for a URL, site alias, or app."""
    raw = (target or "").strip().strip('"').strip("'")
    if not raw:
        return "", None
    low = raw.lower()

    # 1. Explicit URL
    if low.startswith(("http://", "https://")):
        return raw, _url_open_cmd(raw)

    # 2. Known site alias ("x", "twitter", "youtube", "reddit", ...)
    if low in SITE_ALIASES:
        url = SITE_ALIASES[low]
        return url, _url_open_cmd(url)

    # 3. Bare domain ("x.com", "github.com/trending", "reddit.com/r/linux")
    if _DOMAIN_RE.match(raw):
        url = f"https://{raw}"
        return url, _url_open_cmd(url)

    # 4. Known desktop app alias
    if low in APP_LAUNCHERS:
        chosen = next((c for c in APP_LAUNCHERS[low] if shutil.which(c[0])), None)
        if chosen:
            return low, chosen

    # 5. File or folder. A bare word is only ever a folder in the home directory.
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = next((d for d in _home_folders() if d.name.lower() == low.removesuffix(" folder")), p)
    if p.is_absolute() and p.exists():
        if sys.platform == "darwin":
            return str(p), ["open", str(p)]
        if sys.platform == "win32":
            return str(p), ["cmd", "/c", "start", "", str(p)]
        return str(p), ["xdg-open", str(p)]

    # 6. macOS `open -a` (only when the app actually exists on this Mac)
    if sys.platform == "darwin":
        if _macos_app_exists(raw):
            return raw, ["open", "-a", raw]
        return raw, None

    # 6b. Windows Start Menu shortcuts & common app aliases
    if sys.platform == "win32":
        win_cmd = _windows_app_cmd(low)
        if win_cmd is not None:
            return raw, win_cmd
        return raw, None

    # 7. An installed desktop app. Programs without a launcher are not started:
    # a misheard word must not run `reboot` or `yes`.
    app = find_desktop_app(low)
    if app is not None and shutil.which("gtk-launch"):
        return app.name, ["gtk-launch", app.id]

    return raw, None


def _macos_app_exists(name: str) -> bool:
    """Check whether `name` resolves to an installed macOS application bundle."""
    try:
        from AppKit import NSWorkspace

        if NSWorkspace.sharedWorkspace().fullPathForApplication_(name):
            return True
    except Exception:
        pass
    low = name.lower().removesuffix(".app")
    for base in (
        Path("/Applications"),
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
        Path.home() / "Applications",
    ):
        try:
            for item in base.iterdir():
                if item.suffix.lower() == ".app" and item.stem.lower() == low:
                    return True
        except OSError:
            continue
    return False


_WIN_APP_ALIASES: dict[str, str] = {
    "notepad": "notepad.exe",
    "calculator": "calc.exe",
    "calc": "calc.exe",
    "paint": "mspaint.exe",
    "explorer": "explorer.exe",
    "files": "explorer.exe",
    "file explorer": "explorer.exe",
    "settings": "ms-settings:",
    "terminal": "wt.exe",
    "powershell": "powershell.exe",
    "cmd": "cmd.exe",
    "edge": "msedge.exe",
    "chrome": "chrome.exe",
    "firefox": "firefox.exe",
    "brave": "brave.exe",
    "vs code": "code",
    "vscode": "code",
    "code": "code",
}


def _windows_app_cmd(low: str) -> list[str] | None:
    alias = _WIN_APP_ALIASES.get(low)
    if alias:
        if alias.endswith(":"):
            return ["cmd", "/c", "start", "", alias]
        found = shutil.which(alias)
        if found:
            return [found]
    for cand in (low, f"{low}.exe"):
        found = shutil.which(cand)
        if found:
            return [found]
    roots = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
        Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft" / "Windows" / "Start Menu" / "Programs",
    ]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                if lnk.stem.lower() == low:
                    return ["cmd", "/c", "start", "", str(lnk)]
        except OSError:
            continue
    return None


def launch_target(target: str) -> tuple[bool, str]:
    """Resolve and launch `target` detached. Returns (ok, summary_or_error)."""
    label, cmd = resolve_open_target(target)
    if not cmd:
        return False, f"could not find app or URL for {target!r}"
    try:
        if sys.platform == "win32":
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        else:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as exc:
        return False, f"failed to launch {label}: {exc}"
    return True, f"opened {label}"
