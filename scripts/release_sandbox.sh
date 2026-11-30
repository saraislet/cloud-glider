#!/bin/sh
set -eu
REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
RELEASE_PYTHON=${GLIDER_RELEASE_PYTHON:-"$REPO_ROOT/.venv/bin/python"}
if [ ! -x "$RELEASE_PYTHON" ]; then
  RELEASE_PYTHON=python3
fi
exec "$RELEASE_PYTHON" "$REPO_ROOT/scripts/release_sandbox.py" "$@"
