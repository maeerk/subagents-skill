#!/usr/bin/env python3
"""quota-summary.py — standalone cross-engine quota overview (zero dependencies).

Queries sibling subagent engine clients concurrently using Python 3.9+ stdlib only.
No database, cache daemon, or companion telemetry skill is required.

Usage:
  quota-summary.py                         # human table, all 7 engines
  quota-summary.py --refresh               # live refresh where supported (claude, devin)
  quota-summary.py --engines claude,codex  # subset of engines
  quota-summary.py --json                  # machine-readable JSON output
"""
import argparse
import concurrent.futures
import datetime
import json
import pathlib
import subprocess
import sys

ENGINES = {
    "claude": ("claude-client.py", True),
    "codex": ("codex-client.py", False),
    "devin": ("devin-acp-client.py", True),
    "gemini": ("gemini-acp-client.py", False),
    "junie": ("junie-acp-client.py", False),
    "capy": ("capy-client.py", False),
    "opencode": ("opencode-client.py", False),
}

DAY = 86400.0
SHORT_NAMES = {"five_hour", "5h", "daily", "day", "hourly"}
LONG_NAMES = {"weekly", "seven_day", "7d", "monthly", "primary", "30d", "thirty_day"}
NAMED_DAYS = {
    "weekly": 7.0,
    "seven_day": 7.0,
    "7d": 7.0,
    "monthly": 30.0,
    "30d": 30.0,
    "thirty_day": 30.0,
}
PACE_BAND = 10.0


def _base_name(window):
    return (window.get("name") or "").split(":")[-1].lower()


def classify_window(window):
    mins = window.get("windowDurationMins")
    if isinstance(mins, (int, float)) and mins > 0:
        return "short" if mins <= 1440 else "long"
    base = _base_name(window)
    if base in SHORT_NAMES:
        return "short"
    if base in LONG_NAMES:
        return "long"
    return "other"


def reset_unix_of(window):
    val = window.get("resetAtUnix")
    if isinstance(val, (int, float)):
        return float(val)
    rs = window.get("resetAt")
    if rs:
        try:
            return datetime.datetime.fromisoformat(str(rs).replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def window_days(window):
    mins = window.get("windowDurationMins")
    if isinstance(mins, (int, float)) and mins > 0:
        return float(mins) / 1440.0
    return NAMED_DAYS.get(_base_name(window))


def compute_pace(window, now):
    if classify_window(window) != "long":
        return None
    rem = window.get("remainingPercent")
    reset = reset_unix_of(window)
    if rem is None or not reset or reset <= now:
        return None
    days_left = (reset - now) / DAY
    out = {
        "daysToReset": round(days_left, 2),
        "dailyBudgetPercent": round(float(rem) / max(days_left, 1.0), 1),
        "expectedRemainingPercent": None,
        "pace": None,
    }
    length = window_days(window)
    if length:
        expected = min(100.0, max(0.0, 100.0 * days_left / length))
        delta = float(rem) - expected
        out["expectedRemainingPercent"] = round(expected, 1)
        out["pace"] = (
            "underused" if delta >= PACE_BAND
            else "overspent" if delta <= -PACE_BAND
            else "on-pace"
        )
    return out


def fmt_reset(unix, now):
    if not unix:
        return "?"
    hours = (unix - now) / 3600.0
    if hours < 0:
        return "due now"
    if hours < 1:
        return f"{hours * 60:.0f}m"
    if hours < 48:
        return f"{hours:.1f}h"
    return f"{hours / 24.0:.1f}d"


def short_reason(text, limit=72):
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 1] + "…"


def probe_engine(script_dir, engine, refresh, timeout):
    filename, supports_refresh = ENGINES[engine]
    client = script_dir / filename
    if not client.is_file():
        return engine, {"available": False, "provider": engine, "reason": f"missing {filename}", "windows": []}

    cmd = [sys.executable, str(client), "quota", "--json"]
    if refresh and supports_refresh:
        cmd.append("--refresh")

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return engine, {"available": False, "provider": engine, "reason": f"timed out after {timeout}s", "windows": []}
    except OSError as exc:
        return engine, {"available": False, "provider": engine, "reason": short_reason(exc), "windows": []}

    stdout = (proc.stdout or "").strip()
    if not stdout:
        err = short_reason(proc.stderr or f"exit {proc.returncode}")
        return engine, {"available": False, "provider": engine, "reason": err, "exitCode": proc.returncode, "windows": []}

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        err = short_reason(proc.stderr or stdout)
        return engine, {
            "available": False,
            "provider": engine,
            "reason": f"non-JSON output ({err})",
            "exitCode": proc.returncode,
            "windows": [],
        }

    if not isinstance(payload, dict):
        return engine, {"available": False, "provider": engine, "reason": "unexpected JSON payload", "windows": []}

    if proc.returncode != 0 and payload.get("available") is None:
        payload["available"] = False
        payload.setdefault("reason", short_reason(proc.stderr or f"exit {proc.returncode}"))
    payload.setdefault("windows", [])
    return engine, payload


def engine_status_note(engine, payload):
    parts = []
    credits = payload.get("credits")
    if isinstance(credits, dict) and credits.get("balance") is not None:
        parts.append(f"credits={credits['balance']}")
    if engine == "opencode":
        if payload.get("limitReached"):
            parts.append("zen limit reached")
        elif payload.get("zenAvailable"):
            parts.append("zen ok")
        byok = payload.get("byokFreeRoutes") or []
        if byok:
            parts.append("byok=" + ",".join(str(x) for x in byok))
    if payload.get("note"):
        parts.append(short_reason(payload["note"], 56))
    elif payload.get("reason"):
        parts.append(short_reason(payload["reason"], 56))
    elif payload.get("error"):
        parts.append(short_reason(payload["error"], 56))
    if not parts:
        return "ok" if payload.get("available") else "unavailable"
    return "; ".join(parts)


def main():
    parser = argparse.ArgumentParser(description="Standalone cross-engine quota summary.")
    parser.add_argument(
        "--engines",
        default=",".join(ENGINES.keys()),
        help="Comma-separated engine list (default: all 7).",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Request live refresh where supported (claude, devin).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--timeout", type=int, default=25, help="Per-engine probe timeout in seconds (default: 25).")
    args = parser.parse_args()

    selected = [e.strip().lower() for e in args.engines.split(",") if e.strip()]
    unknown = [e for e in selected if e not in ENGINES]
    if unknown:
        print(f"unknown engine(s): {', '.join(unknown)} (valid: {', '.join(ENGINES.keys())})", file=sys.stderr)
        return 2
    if args.timeout <= 0:
        print("--timeout must be a positive integer", file=sys.stderr)
        return 2

    script_dir = pathlib.Path(__file__).resolve().parent
    results = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(selected))) as pool:
        futures = [pool.submit(probe_engine, script_dir, eng, args.refresh, args.timeout) for eng in selected]
        for fut in concurrent.futures.as_completed(futures):
            eng, payload = fut.result()
            results[eng] = payload

    now = datetime.datetime.now(datetime.timezone.utc).timestamp()
    generated_at = datetime.datetime.fromtimestamp(now, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    ordered = {eng: results[eng] for eng in selected}
    windows_out = []
    for eng, payload in ordered.items():
        wins = [w for w in (payload.get("windows") or []) if isinstance(w, dict) and not w.get("disabled") and w.get("remainingPercent") is not None]
        wins.sort(key=lambda w: (classify_window(w) != "short", -(w.get("windowDurationMins") or 0)))
        for w in wins:
            reset_unix = reset_unix_of(w)
            pc = compute_pace(w, now)
            windows_out.append({
                "provider": eng,
                "window": w.get("name") or "?",
                "remainingPercent": w.get("remainingPercent"),
                "resetsIn": fmt_reset(reset_unix, now),
                "resetAt": w.get("resetAt"),
                "windowClass": classify_window(w),
                "daysToReset": pc["daysToReset"] if pc else None,
                "dailyBudgetPercent": pc["dailyBudgetPercent"] if pc else None,
                "expectedRemainingPercent": pc["expectedRemainingPercent"] if pc else None,
                "pace": pc["pace"] if pc else None,
            })

    if args.json:
        print(json.dumps({"generatedAt": generated_at, "engines": ordered, "windows": windows_out}, indent=2))
        return 0

    print(f"{'provider':<10} {'window':<22} {'left':<8} {'resets in':<10} {'per day':<9} {'pace':<10} {'status/notes'}")
    print("-" * 98)
    by_engine = {}
    for row in windows_out:
        by_engine.setdefault(row["provider"], []).append(row)

    for eng in selected:
        payload = ordered[eng]
        rows = by_engine.get(eng, [])
        note = engine_status_note(eng, payload)
        if not rows:
            status = "available" if payload.get("available") else "unavailable"
            print(f"{eng:<10} {'(no windows)':<22} {'—':<8} {'—':<10} {'—':<9} {'—':<10} {status}: {note}")
            continue
        for idx, row in enumerate(rows):
            pcell = eng if idx == 0 else ""
            rem = row["remainingPercent"]
            left = f"{rem:.0f}%" if isinstance(rem, (int, float)) else "—"
            if isinstance(rem, (int, float)) and rem <= 0:
                left += " !"
            per_day = f"{row['dailyBudgetPercent']:.1f}%" if row["dailyBudgetPercent"] is not None else "—"
            pace = row["pace"] or "—"
            status_cell = note if (idx == 0 and note != "ok") else ""
            print(f"{pcell:<10} {row['window']:<22} {left:<8} {row['resetsIn']:<10} {per_day:<9} {pace:<10} {status_cell}")

    print()
    print("Use --refresh for live reads where supported (claude, devin). Zero token cost.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
