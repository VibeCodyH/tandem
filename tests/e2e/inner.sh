#!/usr/bin/env bash
# Runs INSIDE the rig container. Refuses uinput, then runs pytest.
set -euo pipefail

if [ -e /dev/uinput ]; then
  echo "REFUSING: /dev/uinput exists inside the rig (input must be real XTest/wlr, not uinput)" >&2
  exit 3
fi

if [ ! -d /src/tests/e2e ]; then
  echo "REFUSING: /src is not the tandem worktree (missing tests/e2e)" >&2
  exit 3
fi

# /src is mounted read-only: keep bytecode, caches and HOME writes in /logs.
export TANDEM_E2E_RIG=1
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="/src/src${PYTHONPATH:+:$PYTHONPATH}"
export HOME="${TANDEM_E2E_HOME:-/logs/home}"
mkdir -p "$HOME" /logs/.pytest_cache

cd /src
# No args: the whole rig suite. Any args: plain pytest passthrough, so
# `run.sh tests/e2e/test_rig.py -k gtk3` scoping works as expected.
if [ $# -eq 0 ]; then
  set -- tests/e2e
fi
set -- "$@" -o "cache_dir=/logs/.pytest_cache"
exec python3 -m pytest "$@"
