#!/usr/bin/env bash
# junie-runner.sh - ACP-backed wrapper for running local JetBrains Junie as an autonomous subagent
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)}"

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.9+ is required to run junie-acp-client.py" >&2
  exit 1
fi

if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "Error: Python 3.9+ is required (found '$PYTHON_BIN'). Set PYTHON_BIN to a Python 3.9+ interpreter." >&2
  exit 1
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/junie-acp-client.py" "$@"
