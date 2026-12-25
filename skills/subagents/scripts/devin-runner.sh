#!/usr/bin/env bash
# devin-runner.sh - ACP-backed wrapper for running local Devin as an autonomous subagent
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)}"

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.9+ is required to run devin-acp-client.py" >&2
  exit 1
fi

if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "Error: Python 3.9+ is required (found '$PYTHON_BIN'). Set PYTHON_BIN to a Python 3.9+ interpreter." >&2
  exit 1
fi

if [[ "${1:-}" == "models" ]]; then
  # Live catalog: parse `devin models` structured text into the uniform contract.
  RAW=$(devin models 2>/dev/null) || true
  "$PYTHON_BIN" - "$RAW" <<'MODELEOF'
import json, re, sys
raw = sys.argv[1] if len(sys.argv) > 1 else ""
out = {"provider": "devin", "source": "live" if raw.strip() else "unavailable", "models": []}
for line in raw.splitlines():
    m = re.match(r"^  (\S+)\s+(.*?)\s*\[(.*?)\]\s*$", line)
    if not m:
        continue
    mid, desc, meta = m.groups()
    if mid.startswith("-") or "  " in mid:
        continue
    cost = "free" if "Free" in meta else ("metered" if "$" in meta else "unknown")
    efforts = []
    em = re.search(r"(low|medium|high|xhigh|max)$", mid)
    if em:
        efforts = [em.group(1)]
    out["models"].append({"id": mid, "efforts": efforts, "cost": cost,
                          "context": (re.search(r"(\d+)K context", meta) or [None, None])[1],
                          "notes": desc.strip()})
print(json.dumps(out, indent=2))
MODELEOF
  exit 0
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/devin-acp-client.py" "$@"
