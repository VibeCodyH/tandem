#!/usr/bin/env bash
# Tandem e2e rig runner. Builds the image if needed, then runs pytest inside
# a rootless, network-less container with the worktree mounted read-only.
#
#   tests/e2e/run.sh [--rebuild] [--] [pytest args...]
#   TANDEM_E2E_SESSION=sway tests/e2e/run.sh   # Wayland half instead of X11
#
# Works from any directory. Exit code is pytest's.
set -euo pipefail

E2E_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
REPO_ROOT="$(git -C "$E2E_DIR" rev-parse --show-toplevel 2>/dev/null || echo "${E2E_DIR%/*/*}")"
IMAGE="localhost/tandem-e2e:44"
ENGINE=""

REBUILD=0
ARGS=()
for a in "$@"; do
  if [ "$a" = "--rebuild" ] && [ ${#ARGS[@]} -eq 0 ]; then
    REBUILD=1
  else
    ARGS+=("$a")
  fi
done
if [ ${#ARGS[@]} -gt 0 ] && [ "${ARGS[0]}" = "--" ]; then
  ARGS=("${ARGS[@]:1}")
fi

if command -v podman >/dev/null 2>&1; then
  ENGINE=podman
elif command -v docker >/dev/null 2>&1; then
  ENGINE=docker
else
  echo "run.sh: need podman or docker on PATH" >&2
  exit 2
fi

if [ "$REBUILD" = 1 ] || ! "$ENGINE" image inspect "$IMAGE" >/dev/null 2>&1; then
  echo "run.sh: building $IMAGE with $ENGINE" >&2
  "$ENGINE" build -t "$IMAGE" -f "$E2E_DIR/Containerfile" "$E2E_DIR"
fi

LOGS="$(mktemp -d "${TMPDIR:-/tmp}/tandem-e2e-XXXXXX")"
# The container runs as its own e2e user (a different host uid under
# rootless podman, uid 1000 under rootful docker), so it needs write
# access to this run-private dir.
chmod 777 "$LOGS"
echo "run.sh: logs in $LOGS" >&2

set +e
"$ENGINE" run --rm --network=none \
  -v "$REPO_ROOT:/src:ro,z" \
  -v "$LOGS:/logs:z" \
  -e "TANDEM_E2E_SESSION=${TANDEM_E2E_SESSION:-x11}" \
  -e TANDEM_E2E_LOG_DIR=/logs \
  -e TANDEM_E2E_HOME=/logs/home \
  "$IMAGE" /src/tests/e2e/inner.sh "${ARGS[@]}"
CODE=$?
set -e

echo "run.sh: pytest exit $CODE, logs kept in $LOGS" >&2
exit "$CODE"
