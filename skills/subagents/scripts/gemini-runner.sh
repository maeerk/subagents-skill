#!/usr/bin/env bash
# gemini-runner.sh - ACP-backed wrapper for running Google Antigravity CLI (`agy acp`) as an autonomous subagent
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)}"

if [[ -z "$PYTHON_BIN" ]]; then
  echo "Error: Python 3.9+ is required to run gemini-acp-client.py" >&2
  exit 1
fi

if ! "$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "Error: Python 3.9+ is required (found '$PYTHON_BIN'). Set PYTHON_BIN to a Python 3.9+ interpreter." >&2
  exit 1
fi

if [[ "${1:-}" == "models" ]]; then
  # Live account-specific catalog via `agy models` (tab-separated slug/display pairs).
  RAW=$(agy models 2>/dev/null | grep -v "^Fetching") || true
  "$PYTHON_BIN" - "$RAW" <<'MODELEOF'
import json, re, sys
raw = sys.argv[1] if len(sys.argv) > 1 else ""
out = {"provider": "gemini", "source": "live" if raw.strip() else "unavailable", "models": []}
for line in raw.splitlines():
    parts = line.split("\t")
    if len(parts) < 2 or not parts[0].strip():
        continue
    slug, display = parts[0].strip(), parts[1].strip()
    em = re.search(r"-(low|medium|high|xhigh)$", slug)
    efforts = [em.group(1)] if em else []
    cost = "subscription"
    notes = display
    if slug.startswith("claude-"):
        notes = display + " — shared claude-gpt pool on the agy host; separate window from the claude subscription"
    out["models"].append({"id": slug, "efforts": efforts, "cost": cost, "notes": notes})
print(json.dumps(out, indent=2))
MODELEOF
  exit 0
fi

exec "$PYTHON_BIN" "$SCRIPT_DIR/gemini-acp-client.py" "$@"
