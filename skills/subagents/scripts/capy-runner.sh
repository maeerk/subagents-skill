#!/usr/bin/env bash
# capy-runner.sh - wrapper for running Capy cloud threads (device lanes) as autonomous subagents
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)}"

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.9+ is required to run capy-client.py" >&2
  exit 1
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/capy-client.py" "$@"
