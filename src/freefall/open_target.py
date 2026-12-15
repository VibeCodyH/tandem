"""Smart URL, website-alias, and Linux/macOS application launcher for `open`."""
from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import quote_plus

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

    # 5. Direct executable in PATH
    if " " not in raw and shutil.which(low):
        return low, [low]

    # 6. Local file/folder path
    p = Path(raw).expanduser()
    if p.exists():
        return str(p), (["open", str(p)] if sys.platform == "darwin" else ["xdg-open", str(p)])

    # 7. macOS `open -a`
    if sys.platform == "darwin":
        return raw, ["open", "-a", raw]

    # 8. Linux `.desktop` entry via gtk-launch
    if shutil.which("gtk-launch"):
        for d in (Path.home() / ".local/share/applications", Path("/usr/share/applications")):
            if not d.is_dir():
                continue
            for desktop in d.glob("*.desktop"):
                stem = desktop.stem.lower()
                if stem == low or low in stem.split("."):
                    return desktop.stem, ["gtk-launch", desktop.stem]

    return raw, None


def launch_target(target: str) -> tuple[bool, str]:
    """Resolve and launch `target` detached. Returns (ok, summary_or_error)."""
    label, cmd = resolve_open_target(target)
    if not cmd:
        return False, f"could not find app or URL for {target!r}"
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as exc:
        return False, f"failed to launch {label}: {exc}"
    return True, f"opened {label}"
