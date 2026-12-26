#!/bin/sh
# Installs Tandem for the current user:
#   ./install.sh         asks before each step
#   ./install.sh --yes   asks nothing (sudo may still want your password)
set -eu
cd "$(dirname "$0")"

yes=""
[ "${1:-}" = "--yes" ] && yes="--yes"

ask() {
  [ -n "$yes" ] && return 0
  [ -t 0 ] || return 1
  printf '%s [Y/n] ' "$1"
  read -r answer
  case "$answer" in "" | y | Y | yes) return 0 ;; *) return 1 ;; esac
}

if [ "$(uname)" = Linux ]; then
  # The system Python, because the accessibility library is only installed there.
  python=/usr/bin/python3
  # -I: next to that file, Python would take our types.py for its own.
  "$python" -I src/tandem/needs.py $yes
else
  # macOS ships Python 3.9 in /usr/bin; prefer Homebrew/pyenv Python >= 3.11 or uv.
  python=""
  for cand in /opt/homebrew/bin/python3 /usr/local/bin/python3 python3.13 python3.12 python3.11 python3; do
    if command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
      python="$cand"
      break
    fi
  done
  if [ -z "$python" ]; then
    if command -v uv >/dev/null 2>&1; then
      python="3.12"
    else
      echo "Tandem needs Python 3.11 or newer. On macOS, install it with: brew install python" >&2
      exit 1
    fi
  fi
fi

echo "Installing Tandem..."
if [ ! -x .venv/bin/python ]; then
  if command -v uv >/dev/null 2>&1; then
    uv venv --quiet --python "$python" --system-site-packages .venv
  else
    "$python" -m venv --system-site-packages .venv
  fi
fi
pip_install() {
  if [ -x .venv/bin/pip ]; then
    .venv/bin/python -m pip install --quiet --disable-pip-version-check "$@"
  else
    uv pip install --quiet --python .venv/bin/python "$@"
  fi
}
pip_install -e ".[dev]"
# PySide6 even where the system has PyQt6: only PySide6 can make a screen reader speak.
.venv/bin/python -c "import PySide6.QtWidgets" 2>/dev/null || pip_install -e ".[ui]"

mkdir -p "$HOME/.local/bin"
for name in tandem tandem-app; do
  ln -sf "$PWD/.venv/bin/$name" "$HOME/.local/bin/$name"
done
case ":$PATH:" in
  *":$HOME/.local/bin:"*) tandem=tandem ;;
  *) tandem="$HOME/.local/bin/tandem" ;;
esac

if ask "Download offline speech recognition (480 MB)? Your voice then never leaves this computer."; then
  .venv/bin/tandem voice-setup || echo "That did not work. Try again later with: $tandem voice-setup"
fi

echo
echo "Tandem is installed. Start it with:"
echo "  $tandem app"
echo "Check that everything works with:"
echo "  $tandem doctor"
