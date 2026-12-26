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

try:
    import security_policy
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import security_policy

ENGINES = {
    "claude": ("claude-client.py", True),
    "codex": ("codex-client.py", False),
    "devin": ("devin-acp-client.py", True),
    "gemini": ("gemini-acp-client.py", False),
    "junie": ("junie-acp-client.py", False),
    "capy": ("capy-client.py", False),
    "opencode": ("opencode-client.py", False),
}

# Verified -p auto write-probe matrix (2026-12-25) & routing defaults.
JUNIE_LITE_PROMO_DEADLINE = datetime.date(2026, 12, 31)
LANE_CAPABILITIES = {
    "devin": {
        "kind": "free",
        "proprietarySafe": True,
        "autoWrites": False,
        "supportsReadOnly": True,
        "models": {"small": "swe-2-1-high", "medium": "swe-2-1-high", "large": "swe-2-1-max"},
    },
    "junie": {
        "kind": "free",
        "proprietarySafe": True,
        "autoWrites": True,
        "supportsReadOnly": True,
        "models": {"small": "junie-lite", "medium": "junie-lite", "large": "junie-lite"},
    },
    "capy": {
        "kind": "free",
        "proprietarySafe": False,
        "autoWrites": True,
        "supportsReadOnly": False,
        "models": {"small": "particle/particle-1", "medium": "particle/particle-1", "large": "particle/particle-1"},
    },
    "opencode": {
        "kind": "free",
        "proprietarySafe": False,
        "autoWrites": True,
        "supportsReadOnly": True,
        "models": {
            "small": "opencode/deepseek-v4.1-flash-free",
            "medium": "opencode/deepseek-v4.1-flash-free",
            "large": "opencode/deepseek-v4.1-flash-free",
        },
    },
    "claude": {
        "kind": "subscription",
        "proprietarySafe": True,
        "autoWrites": True,
        "supportsReadOnly": True,
        "models": {"small": "haiku", "medium": "sonnet", "large": "sonnet"},
    },
    "codex": {
        "kind": "subscription",
        "proprietarySafe": True,
        "autoWrites": False,
        "supportsReadOnly": True,
        "models": {"small": "gpt-6-luna", "medium": "gpt-6-luna", "large": "gpt-6-luna"},
    },
    "gemini": {
        "kind": "subscription",
        "proprietarySafe": True,
        "autoWrites": True,
        "supportsReadOnly": True,
        "models": {
            "small": "gemini-4-hydrogen-medium",
            "medium": "gemini-4-hydrogen-medium",
            "large": "gemini-4-hydrogen-high",
        },
    },
}
SIZE_FREE_ORDER = {
    "small": {"devin": 0, "junie": 1, "capy": 2, "opencode": 3},
    "medium": {"devin": 0, "junie": 1, "capy": 2, "opencode": 3},
    "large": {"devin": 0, "capy": 1, "junie": 2, "opencode": 3},
}
SIZE_HEADROOM_MIN = {"small": 1.0, "medium": 4.0, "large": 15.0}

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
            encoding="utf-8",
            errors="replace",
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


def _parse_as_of_date(as_of):
    if isinstance(as_of, datetime.date):
        return as_of
    if not as_of:
        return datetime.datetime.now(datetime.timezone.utc).date()
    return datetime.date.fromisoformat(str(as_of))


def _recommended_permission(cap, require):
    if require == "read-only":
        # The router reports the native translation as legacy-compatible metadata, but
        # callers should pass the normalized profile; execution adapters enforce it.
        return "read-only"
    if require == "write":
        return "accept-edits" if not cap["autoWrites"] else "auto"
    return "auto"


def _perm_suffix(cap, require):
    if require == "read-only":
        return "; request --security-profile read-only (routing advice only; execution layer enforces)"
    if require == "write" and not cap["autoWrites"]:
        return "; pass -p accept-edits (-p auto is read-only)"
    return ""


def normalized_security_advisory(engine, require, resolver=None):
    """Return advisory-only normalized-security metadata for a routing requirement."""
    if require != "read-only":
        return {
            "recommendedSecurityProfile": None,
            "securityEnforcement": None,
            "securityNotes": "no normalized security requirement requested; routing does not enforce security",
        }
    try:
        if resolver is not None:
            res = resolver(engine, "read-only")
        else:
            res = security_policy.resolve_security(engine, profile="read-only")
    except Exception as exc:
        return {
            "supported": False,
            "errors": [str(exc)],
            "recommendedSecurityProfile": "read-only",
            "securityEnforcement": "unsupported",
            "securityNotes": str(exc),
        }
    dim = ((res.get("dimensions") or {}).get("writeAccess") or {})
    return {
        "supported": bool(res.get("supported")),
        "errors": res.get("errors") or [],
        "nativePermission": res.get("nativePermission"),
        "recommendedSecurityProfile": "read-only",
        "securityEnforcement": dim.get("level"),
        "securityMechanism": dim.get("mechanism"),
        "securityNotes": dim.get("notes") or "normalized profile advisory; execution layer must enforce or reject",
    }


def _usable_rows(eng, payload, rows, now):
    """Drop windows that say nothing about this lane's current headroom.

    Returns (rows, expired); expired means a window that already reset leaves the lane's
    headroom unknown, so a cached percentage must not be ranked as if it were live.
    """
    if eng == "gemini":
        # Antigravity's Claude/GPT pool is metered separately from the recommended gemini models.
        rows = [r for r in rows if not str(r.get("window") or "").startswith("claude-gpt:")]
    resets = {w.get("name"): reset_unix_of(w) for w in payload.get("windows") or [] if isinstance(w, dict)}
    live, dropped = [], []
    for row in rows:
        reset = reset_unix_of(row) or resets.get(row.get("window"))
        (dropped if reset and reset <= now else live).append(row)
    lost_long = any(r.get("windowClass") == "long" for r in dropped)
    has_long = any(r.get("windowClass") == "long" for r in live)
    return live, bool(dropped) and (not live or (lost_long and not has_long))


def _reading_age_note(eng, payload, now):
    """Say how old a cached reading is once it is over an hour old."""
    fetched = reset_unix_of({"resetAt": payload.get("fetchedAt")})
    if not fetched or now - fetched < 3600:
        return ""
    hint = "; use --refresh" if ENGINES[eng][1] else ""
    return f"reading {(now - fetched) / 3600:.0f}h old{hint}"


def recommend_lanes(ordered, windows_out, *, size="medium", require=None, proprietary=False, as_of=None, now=None, security_resolver=None):
    """Rank subagent lanes using live quota payloads and verified safety constraints."""
    as_of_date = _parse_as_of_date(as_of)
    if now is None:
        midnight = datetime.datetime.combine(as_of_date, datetime.time(), tzinfo=datetime.timezone.utc)
        now = midnight.timestamp() if as_of else datetime.datetime.now(datetime.timezone.utc).timestamp()
    by_engine = {}
    for row in windows_out:
        by_engine.setdefault(row["provider"], []).append(row)

    free_items = []
    sub_items = []
    unknown_items = []
    excluded = []
    security_rows = {}

    for eng, payload in ordered.items():
        cap = LANE_CAPABILITIES.get(eng)
        if not cap:
            continue
        security_rows[eng] = normalized_security_advisory(eng, require, resolver=security_resolver)
        sec = security_rows[eng]
        if require == "read-only" and not sec.get("supported"):
            detail = "; ".join(sec.get("errors") or [sec.get("securityNotes") or "unsupported normalized read-only profile"])
            excluded.append({
                "provider": eng,
                "reason": f"excluded: {eng} cannot satisfy normalized read-only profile ({detail})",
            })
            continue
        if proprietary and not cap["proprietarySafe"]:
            note = (
                "cloud control plane is not for proprietary code"
                if eng == "capy"
                else "free Zen/BYOK routes may retain/train on prompts"
            )
            excluded.append({"provider": eng, "reason": f"excluded: {eng} {note}"})
            continue

        model = cap["models"][size]
        perm = _recommended_permission(cap, require)
        perm_note = _perm_suffix(cap, require)
        rows, expired = _usable_rows(eng, payload, by_engine.get(eng, []), now)
        avail = bool(payload.get("available"))
        detail = short_reason(payload.get("reason") or payload.get("error") or payload.get("note") or "probe failed", 52)
        if expired:
            rows, avail = [], False
            detail = "cached reading expired" + ("; use --refresh" if ENGINES[eng][1] else "")
        age_note = _reading_age_note(eng, payload, now)

        rem_vals = [float(r["remainingPercent"]) for r in rows if isinstance(r.get("remainingPercent"), (int, float))]
        min_rem = min(rem_vals) if rem_vals else None
        long_budgets = [
            float(r["dailyBudgetPercent"])
            for r in rows
            if r.get("windowClass") == "long" and isinstance(r.get("dailyBudgetPercent"), (int, float))
        ]
        daily_budget = min(long_budgets) if long_budgets else None

        if eng == "devin" and avail and min_rem is not None and min_rem <= 0:
            # The free swe throttle is separate from these windows, so leave the choice to the caller.
            used_up = ", ".join(str(r.get("window")) for r in rows if r.get("remainingPercent") is not None and r["remainingPercent"] <= 0)
            unknown_items.append({
                "_sort": (2, eng),
                "provider": eng,
                "model": model,
                "tier": "free",
                "recommendedPermission": perm,
                "headroomPercent": 0.0,
                "quotaKnown": True,
                "reason": f"{used_up} quota used up; free swe models may still work (separate throttle){perm_note}",
            })
            continue

        if min_rem is not None and min_rem <= 0:
            excluded.append({
                "provider": eng,
                "reason": f"excluded: {eng} quota window exhausted (0% left)",
            })
            continue

        if cap["kind"] == "free":
            if eng == "junie":
                if as_of_date > JUNIE_LITE_PROMO_DEADLINE:
                    unknown_items.append({
                        "_sort": (1, eng),
                        "provider": eng,
                        "model": model,
                        "tier": "unknown",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": False,
                        "reason": f"quota unknown — junie-lite free promo deadline {JUNIE_LITE_PROMO_DEADLINE.isoformat()} passed; recheck billing{perm_note}",
                    })
                elif avail:
                    free_items.append({
                        "_sort": (
                            0 if (require == "read-only" and not cap["autoWrites"]) else 1,
                            SIZE_FREE_ORDER[size][eng],
                            eng,
                        ),
                        "provider": eng,
                        "model": model,
                        "tier": "free",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": True,
                        "reason": f"free junie-lite lane (promo deadline {JUNIE_LITE_PROMO_DEADLINE.isoformat()} until rechecked){perm_note}",
                    })
                else:
                    unknown_items.append({
                        "_sort": (1, eng),
                        "provider": eng,
                        "model": model,
                        "tier": "unknown",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": False,
                        "reason": f"quota unknown ({detail}){perm_note}",
                    })
                continue

            if eng == "opencode":
                byok = payload.get("byokFreeRoutes") or []
                zen_ok = bool(payload.get("zenAvailable"))
                freeai_ok = "freeai" in byok  # kilo is configured but not operational; see opencode-commands.md
                if payload.get("limitReached") and not byok:
                    excluded.append({
                        "provider": eng,
                        "reason": "excluded: opencode Zen free cap reached and no free BYOK routes configured",
                    })
                    continue
                if avail and (zen_ok or freeai_ok):
                    if zen_ok:
                        route_desc = "free Zen rotating model"
                    else:
                        model = "freeai/auto/coding:free"
                        route_desc = "Zen capped; free BYOK fallback (freeai)"
                    if size == "large":
                        route_desc += " — best for small/triage slices"
                    free_items.append({
                        "_sort": (
                            0 if (require == "read-only" and not cap["autoWrites"]) else 1,
                            SIZE_FREE_ORDER[size][eng],
                            eng,
                        ),
                        "provider": eng,
                        "model": model,
                        "tier": "free",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": True,
                        "reason": f"{route_desc}{perm_note}",
                    })
                else:
                    if avail and byok:
                        detail = f"Zen unavailable; {','.join(str(x) for x in byok)} fallback not operational"
                    unknown_items.append({
                        "_sort": (1, eng),
                        "provider": eng,
                        "model": model,
                        "tier": "unknown",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": False,
                        "reason": f"quota unknown ({detail}){perm_note}",
                    })
                continue

            if eng == "devin":
                if avail and min_rem is None:
                    avail, detail = False, "no quota windows reported"
                if avail:
                    hr = f", {min_rem:.0f}% min window left" + (f", {age_note}" if age_note else "")
                    free_items.append({
                        "_sort": (
                            0 if (require == "read-only" and not cap["autoWrites"]) else 1,
                            SIZE_FREE_ORDER[size][eng],
                            eng,
                        ),
                        "provider": eng,
                        "model": model,
                        "tier": "free",
                        "recommendedPermission": perm,
                        "headroomPercent": round(min_rem, 1),
                        "quotaKnown": True,
                        "reason": f"free swe lane{hr}; cap swe-2-1-max at 1 concurrent lane (hidden -32010 throttle){perm_note}",
                    })
                else:
                    unknown_items.append({
                        "_sort": (1, eng),
                        "provider": eng,
                        "model": model,
                        "tier": "unknown",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": False,
                        "reason": f"quota unknown ({detail}){perm_note}",
                    })
                continue

            if eng == "capy":
                if avail:
                    credits = payload.get("credits")
                    bal = f", credits={credits['balance']}" if isinstance(credits, dict) and credits.get("balance") is not None else ""
                    free_items.append({
                        "_sort": (
                            0 if (require == "read-only" and not cap["autoWrites"]) else 1,
                            SIZE_FREE_ORDER[size][eng],
                            eng,
                        ),
                        "provider": eng,
                        "model": model,
                        "tier": "free",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": True,
                        "reason": f"free 1M-ctx non-windowed cloud lane (non-sensitive, write-capable only{bal})",
                    })
                else:
                    unknown_items.append({
                        "_sort": (1, eng),
                        "provider": eng,
                        "model": model,
                        "tier": "unknown",
                        "recommendedPermission": perm,
                        "headroomPercent": None,
                        "quotaKnown": False,
                        "reason": f"quota unknown ({detail})",
                    })
                continue

        # Subscription lanes (claude, codex, gemini)
        if avail and min_rem is not None:
            notes = [f"subscription, {min_rem:.0f}% min window left"]
            if daily_budget is not None:
                notes.append(f"{daily_budget:.1f}%/d budget")
            if min_rem < SIZE_HEADROOM_MIN[size]:
                notes.append(f"tight headroom for {size}")
            elif min_rem < 25.0:
                notes.append("below 25% reserve")
            if age_note:
                notes.append(age_note)
            sub_items.append({
                "_sort": (
                    -min_rem,
                    -(daily_budget if daily_budget is not None else 0.0),
                    0 if (require == "read-only" and not cap["autoWrites"]) else 1,
                    eng,
                ),
                "provider": eng,
                "model": model,
                "tier": "subscription",
                "recommendedPermission": perm,
                "headroomPercent": round(min_rem, 1),
                "quotaKnown": True,
                "reason": ", ".join(notes) + perm_note,
            })
        else:
            why = detail if not avail else "no quota windows reported"
            unknown_items.append({
                "_sort": (1, eng),
                "provider": eng,
                "model": model,
                "tier": "unknown",
                "recommendedPermission": perm,
                "headroomPercent": None,
                "quotaKnown": False,
                "reason": f"quota unknown ({why}){perm_note}",
            })

    free_items.sort(key=lambda x: x["_sort"])
    sub_items.sort(key=lambda x: x["_sort"])
    unknown_items.sort(key=lambda x: x["_sort"])

    recommendations = []
    for rank, item in enumerate(free_items + sub_items + unknown_items, 1):
        clean = {k: v for k, v in item.items() if k != "_sort"}
        sec = security_rows.get(clean["provider"]) or {}
        for key in ("recommendedSecurityProfile", "securityEnforcement", "securityMechanism", "securityNotes"):
            if key in sec:
                clean[key] = sec[key]
        if require == "read-only" and sec.get("nativePermission"):
            clean["recommendedPermission"] = sec["nativePermission"]
        clean["securityEnforcementOwner"] = "execution-layer"
        clean["rank"] = rank
        recommendations.append(clean)

    return {
        "query": {
            "size": size,
            "require": require,
            "proprietary": bool(proprietary),
            "asOf": as_of_date.isoformat(),
            "securityEnforcementOwner": "execution-layer",
        },
        "recommendations": recommendations,
        "excluded": excluded,
    }


def print_recommendations(rec_data):
    q = rec_data["query"]
    flags = [f"size={q['size']}"]
    if q.get("require"):
        flags.append(f"require={q['require']}")
    if q.get("proprietary"):
        flags.append("proprietary=yes")
    flags.append(f"asOf={q['asOf']}")
    print(f"Recommended lanes ({', '.join(flags)}):")
    print(f"{'#':<3} {'lane (model)':<38} {'security':<13} {'tier':<13} {'reason'}")
    print("-" * 108)
    for r in rec_data["recommendations"]:
        lane = f"{r['provider']} ({r['model']})"
        sec_cell = r.get("recommendedSecurityProfile") or f"-p {r['recommendedPermission']}"
        print(f"{r['rank']:<3} {lane:<38} {sec_cell:<13} {r['tier']:<13} {r['reason']}")
    if not rec_data["recommendations"]:
        print("(no eligible lanes matched filters)")
    if rec_data["excluded"]:
        print("\nExcluded:")
        for ex in rec_data["excluded"]:
            print(f"  - {ex['provider']}: {ex['reason']}")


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
    parser.add_argument("--recommend", action="store_true", help="Rank lanes with routing reasons instead of only listing quotas.")
    parser.add_argument("--size", choices=["small", "medium", "large"], default="medium", help="Task size class for --recommend (default: medium).")
    parser.add_argument("--require", choices=["read-only", "write"], default=None, help="Capability requirement filter for --recommend.")
    parser.add_argument("--proprietary", action="store_true", help="Exclude non-confidential cloud/external free lanes (capy, opencode).")
    parser.add_argument("--as-of", default=None, help="Override UTC date (YYYY-MM-DD) for deterministic promo-deadline checks.")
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

    rec_data = None
    if args.recommend:
        try:
            rec_data = recommend_lanes(
                ordered,
                windows_out,
                size=args.size,
                require=args.require,
                proprietary=args.proprietary,
                as_of=args.as_of,
                now=None if args.as_of else now,
            )
        except ValueError as exc:
            print(f"invalid --as-of date: {exc} (expected YYYY-MM-DD)", file=sys.stderr)
            return 2

    if args.json:
        payload = {"generatedAt": generated_at, "engines": ordered, "windows": windows_out}
        if rec_data is not None:
            payload.update(rec_data)
        print(json.dumps(payload, indent=2))
        return 0

    if rec_data is not None:
        print_recommendations(rec_data)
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
