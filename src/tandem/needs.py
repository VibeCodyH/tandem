"""What Tandem needs from the Linux system, and the one command that installs it.

`install.sh` runs this file directly, before anything is installed, so it uses
only the standard library. `tandem doctor` uses the same list.
"""
from __future__ import annotations

from importlib.util import find_spec
import os
import shutil
import subprocess
import sys

MANAGERS = {
    "dnf": ["sudo", "dnf", "install", "-y"],
    "apt": ["sudo", "apt-get", "install", "-y"],
    "pacman": ["sudo", "pacman", "-S", "--needed", "--noconfirm"],
}


def _wayland() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY"))


def _qt() -> bool:
    return any(find_spec(b) and find_spec(b + ".QtWidgets") for b in ("PyQt6", "PySide6"))


def _atspi() -> bool:
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        return True
    except Exception:
        return False


def _commands(*names):
    return lambda: any(shutil.which(n) for n in names)


# what it is for, is it there, does this session use it, package names
NEEDS = [
    ("the Tandem window", _qt, lambda: True,
     {"dnf": ["python3-pyqt6"], "apt": ["python3-pyqt6"], "pacman": ["python-pyqt6"]}),
    ("clicking by name and number", _atspi, lambda: True,
     {"dnf": ["python3-gobject", "at-spi2-core"], "apt": ["python3-gi", "gir1.2-atspi-2.0", "at-spi2-core"],
      "pacman": ["python-gobject", "at-spi2-core"]}),
    ("stopping when you touch the mouse or press Esc twice", lambda: bool(find_spec("evdev")), lambda: True,
     {"dnf": ["python3-evdev"], "apt": ["python3-evdev"], "pacman": ["python-evdev"]}),
    ("the microphone", _commands("pw-record", "parec", "arecord"), lambda: True,
     {"dnf": ["pipewire-utils"], "apt": ["pipewire-bin"], "pacman": ["pipewire"]}),
    ("talking back to you", _commands("spd-say", "espeak-ng"), lambda: True,
     {"dnf": ["espeak-ng"], "apt": ["espeak-ng"], "pacman": ["espeak-ng"]}),
    ("keeping API keys in the system keyring", _commands("secret-tool"), lambda: True,
     {"dnf": ["libsecret"], "apt": ["libsecret-tools"], "pacman": ["libsecret"]}),
    ("seeing the screen", _commands("grim"), _wayland,
     {"dnf": ["grim"], "apt": ["grim"], "pacman": ["grim"]}),
    ("typing", _commands("wtype"), _wayland,
     {"dnf": ["wtype"], "apt": ["wtype"], "pacman": ["wtype"]}),
    # Arch has no package for it. There, access to /dev/uinput does the same job.
    ("scrolling", _commands("wlrctl"),
     lambda: _wayland() and manager() != "pacman" and not os.access("/dev/uinput", os.W_OK),
     {"dnf": ["wlrctl"], "apt": ["wlrctl"], "pacman": []}),
    ("clicking and typing", _commands("xdotool"), lambda: not _wayland(),
     {"dnf": ["xdotool"], "apt": ["xdotool"], "pacman": ["xdotool"]}),
    ("finding your monitors", _commands("xrandr"), lambda: not _wayland(),
     {"dnf": ["xrandr"], "apt": ["x11-xserver-utils"], "pacman": ["xorg-xrandr"]}),
]


def missing() -> list:
    return [need for need in NEEDS if need[2]() and not need[1]()]


def manager():
    return next((m for m, exe in (("dnf", "dnf"), ("apt", "apt-get"), ("pacman", "pacman")) if shutil.which(exe)), None)


def install_command(needs, extra=()):
    """The command that installs `needs`, or None on a system we have no package names for."""
    m = manager()
    if m is None or not (needs or extra):
        return None
    packages = list(extra)
    for need in needs:
        packages += [p for p in need[3][m] if p not in packages]
    return MANAGERS[m] + packages


def desktop_problem() -> str:
    """Why this desktop limits Tandem, or "" if it is one that works fully."""
    if not _wayland() or os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") or os.environ.get("SWAYSOCK"):
        return ""
    name = os.environ.get("XDG_CURRENT_DESKTOP") or "This desktop"
    return (f"{name} on Wayland does not let Tandem find or control windows. Tandem works fully on Hyprland, on Sway, "
            "and on any desktop in an X11 (Xorg) session, which you can pick on the login screen if yours has one.")


def main(argv) -> int:
    """Install what is missing. 0 = everything is there now."""
    if sys.version_info < (3, 11):
        print(f"Tandem needs Python 3.11 or newer. This system has {sys.version.split()[0]}.")
        return 1
    if desktop_problem():
        print("Note: " + desktop_problem() + "\n")
    need = missing()
    venv = [] if find_spec("ensurepip") else ["python3-venv"]
    if not need and not venv:
        return 0
    print("Tandem needs a few system packages, for:")
    for what in [n[0] for n in need] + ["its own Python folder"] * bool(venv):
        print(f"  - {what}")
    cmd = install_command(need, venv)
    if cmd is None:
        print("Install these with your package manager, then run this again. On Fedora they are called:\n  "
              + " ".join(p for n in need for p in n[3]["dnf"]))
        return 1
    if os.geteuid() == 0:
        cmd = cmd[1:]
    print("\n  " + " ".join(cmd) + "\n")
    if "--yes" not in argv:
        if not sys.stdin.isatty():
            print("Run that command, then run this again.")
            return 1
        if input("Run it now? [Y/n] ").strip().lower() not in ("", "y", "yes"):
            return 1
    if cmd[0] == "sudo" and not shutil.which("sudo"):
        print("This system has no sudo. Run the command above as root without `sudo`, then run this again.")
        return 1
    if "apt-get" in cmd:
        subprocess.run(cmd[: cmd.index("apt-get") + 1] + ["update"], check=False)
    subprocess.run(cmd, check=False)
    # A new process: this one already looked and remembers what was not there.
    left = subprocess.run([sys.executable, "-I", __file__, "--list"], capture_output=True, text=True, check=False).stdout
    if left.strip():
        print("Still missing:\n" + left)
        return 1
    return 0


if __name__ == "__main__":
    if "--list" in sys.argv:
        print("\n".join("  - " + n[0] for n in missing()))
        sys.exit(0)
    sys.exit(main(sys.argv[1:]))
