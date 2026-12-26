#!/usr/bin/env python3
"""opencode client — unified subagent interface over the opencode CLI's headless mode.

opencode is a local open-source agent runtime: `opencode run` executes a one-shot
agentic turn in a project directory and emits raw JSON events with --format json.
Zero-cost rotating models live under the `opencode/` provider prefix (zen catalog).
Sessions are local (sqlite) — no cloud lifecycle, no cleanup surface beyond pins.

Transports: subprocess stdout JSONL. Events: step_start/step_finish (tokens, cost),
text (reply fragments), tool_use/tool_error (tool calls). Token semantics per
step_finish: input/output/reasoning/cache.{read,write} — cache read appears inside
input accounting is unknown; verified empirically in usage.
"""
import argparse, hashlib, json, os, pathlib, re, subprocess, sys, time

try:
    import security_policy
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import security_policy

def _default_opencode_bin() -> str:
    base = pathlib.Path.home() / ".opencode" / "bin"
    for cand in ((base / "opencode.exe"), (base / "opencode")) if os.name == "nt" else ((base / "opencode"),):
        if cand.is_file():
            return str(cand)
    return str(base / ("opencode.exe" if os.name == "nt" else "opencode"))


OPENCODE = os.environ.get("OPENCODE_BIN", _default_opencode_bin())
CACHE_DIR = pathlib.Path.home() / ".cache/opencode-subagent"
MANAGED_LIST = CACHE_DIR / "managed-sessions.txt"
QUOTA_EXIT = 75  # EX_TEMPFAIL: refused for quota — telemetry must not score it as a model failure
QUOTA_RE = re.compile(r"usage limit|FreeUsageLimitError|quota exceeded|insufficient_quota", re.I)

DEFAULT_PERMISSION_MODE = "auto"
OPENCODE_READONLY_MODES = frozenset({"read-only", "readonly", "plan", "ask"})
OPENCODE_WRITE_MODES = frozenset({
    "auto", "smart", "accept-edits", "workspace-write", "code",
    "dangerous", "bypass", "agent-full-access", "full-access",
})
OPENCODE_VALID_MODES = tuple(sorted(OPENCODE_READONLY_MODES | OPENCODE_WRITE_MODES))


def resolve_permission_mode(raw: str) -> bool:
    """Return True if --auto should be passed, False for read-only, else raise ValueError."""
    key = (raw or "").strip().lower()  # an explicit empty value must fail, not become auto
    if key in OPENCODE_READONLY_MODES:
        return False
    if key in OPENCODE_WRITE_MODES:
        return True
    raise ValueError(
        f"Invalid permission mode '{raw}'. Expected one of: {', '.join(OPENCODE_VALID_MODES)}"
    )


def die(msg, code=2):
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(code)


def norm_model(model):
    """Accept bare ids and opencode/-prefixed ids; default to the zen provider prefix."""
    return model if "/" in model else f"opencode/{model}"


def session_key(cwd, tag="default"):
    return hashlib.sha256(f"{pathlib.Path(cwd).resolve()}::{tag}".encode()).hexdigest()[:16]


def pin_path(cwd, tag="default"):
    return CACHE_DIR / f"{session_key(cwd, tag)}.json"


def load_pin(cwd, tag="default"):
    p = pin_path(cwd, tag)
    if p.is_file():
        try:
            return json.loads(p.read_text())
        except Exception:
            return None
    return None


def save_pin(cwd, pin):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    pin_path(cwd, pin.get("tag") or "default").write_text(json.dumps(pin, indent=1))


def read_brief(args):
    if getattr(args, "file", None):
        p = pathlib.Path(args.file)
        if not p.is_file():
            die(f"brief file '{args.file}' not found")
        return p.read_text()
    if getattr(args, "prompt", None):
        return args.prompt
    die("a brief is required: pass -f/--file or a positional prompt")


def _zen_preflight(model_id):
    """One 1-token request straight to the zen gateway. Returns an error string when the free
    tier refuses (FreeUsageLimitError / 429), else None. The opencode CLI retries such refusals
    silently for minutes and prints nothing on stdout, which looked like a hung model."""
    import urllib.request, urllib.error
    mid = model_id.split("/", 1)[-1]
    body = json.dumps({"model": mid, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 1}).encode()
    req = urllib.request.Request("https://opencode.ai/zen/v1/chat/completions", data=body,
                                 headers={"content-type": "application/json", "user-agent": "opencode-subagent-client/1.1"})
    try:
        urllib.request.urlopen(req, timeout=25).read()
        return None
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("error", {})
        except Exception:
            msg = {}
        if e.code == 429 or msg.get("type") == "FreeUsageLimitError":
            return f"free usage limit reached ({msg.get('type') or e.code}); no reset time is published — retry later or use another lane"
        return None  # other statuses: let the real run report them
    except Exception:
        return None  # offline/transient: do not block the run on the preflight


def _start_cancel_file_watcher(cancel_file, on_cancel, interval=0.5):
    """Portable cancellation: poll for a token file, invoke on_cancel() once when it appears.
    Works on Windows where detached processes cannot receive SIGTERM/SIGINT. The watcher
    thread only sets cooperative state — the actual export/exit still happens in the main
    thread at the same checkpoints the unix signal path uses. Returns a disarm callable."""
    if not cancel_file:
        return lambda: None
    import threading
    disarmed = threading.Event()
    fired = threading.Event()

    def _watch():
        while not disarmed.is_set():
            try:
                if os.path.exists(cancel_file):
                    if not fired.is_set():
                        fired.set()
                        try:
                            on_cancel()
                        except Exception:
                            pass
                    return
            except Exception:
                pass
            disarmed.wait(interval)

    threading.Thread(target=_watch, daemon=True).start()
    return disarmed.set


def _cancel_file_for(export_path):
    """Resolve the cancel-token path: explicit env wins, else auto-derived beside the export."""
    import os as _os
    env = (_os.environ.get("SUBAGENT_CANCEL_FILE") or "").strip()
    if env:
        return env
    if export_path:
        return str(export_path) + ".cancel"
    return None


def _run_watched(cmd, timeout_s, idle_s, cancel_event=None):
    """Run opencode with stdin closed; kill it when it is silent for idle_s seconds or exceeds
    timeout_s. Returns (completed-like object, hung_seconds_or_0). hung == -1 means externally
    interrupted (SIGTERM/SIGINT): the partial event stream is still parseable."""
    import threading, types
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out_lines, err_chunks = [], []
    last = [time.time()]
    def pump_out():
        for line in p.stdout:
            out_lines.append(line)
            last[0] = time.time()
    def pump_err():
        for chunk in p.stderr:
            err_chunks.append(chunk)
            last[0] = time.time()
    threads = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
    for t in threads:
        t.start()
    started = time.time()
    hung = 0
    while p.poll() is None:
        time.sleep(1)
        now = time.time()
        if cancel_event is not None and cancel_event.is_set():
            hung = -1
        elif now - last[0] > idle_s:
            hung = int(now - last[0])
        elif now - started > timeout_s:
            hung = int(now - started)
        if hung:
            p.kill()
            break
    p.wait()
    for t in threads:
        t.join(timeout=5)
    return types.SimpleNamespace(stdout="".join(out_lines), stderr="".join(err_chunks), returncode=p.returncode), hung


def run_once(args, text, session_id=None):
    """Execute one headless opencode turn; parse the JSON event stream into the unified shape."""
    model = norm_model(args.model)
    cmd = [OPENCODE, "run", "-m", model, "--format", "json", "--dir", str(pathlib.Path(args.cwd).resolve())]
    # permission mapping: read-only/plan/ask omit --auto so edit/exec approvals cannot trigger;
    # write modes map to --auto (the only headless-viable write mode); unknown modes fail closed.
    if resolve_permission_mode(getattr(args, "permission", DEFAULT_PERMISSION_MODE)):
        cmd.append("--auto")
    effort = getattr(args, "effort", None)
    if effort and effort not in ("none",):
        cmd += ["--variant", effort]
    if session_id:
        cmd += ["--session", session_id]
    cmd.append(text)

    refused = _zen_preflight(model) if (os.environ.get("OPENCODE_SKIP_PREFLIGHT") != "1" and model.startswith("opencode/")) else None  # the preflight probes the zen gateway only; BYOK providers (freeai, kilo) have their own limits
    if refused:
        die(f"opencode {model}: {refused}", QUOTA_EXIT)
    timeout_s = int(getattr(args, "timeout", 7200) or 7200)  # seconds, uniform with junie/wave-launch
    idle_s = int(os.environ.get("OPENCODE_IDLE_SECONDS", "300"))
    started = time.time()
    import threading as _th
    cancel_event = _th.Event()
    _disarm_cancel_file = _start_cancel_file_watcher(_cancel_file_for(getattr(args, "export", None)), cancel_event.set)
    import signal as _sig
    _prev = {}
    def _on_term(signum, _frame):
        cancel_event.set()
    for _s in (_sig.SIGINT, _sig.SIGTERM):
        try:
            _prev[_s] = _sig.signal(_s, _on_term)
        except Exception:
            pass
    proc, hung = _run_watched(cmd, timeout_s, idle_s, cancel_event)
    for _s, _h in _prev.items():
        try:
            _sig.signal(_s, _h)
        except Exception:
            pass
    interrupted = hung == -1
    elapsed = time.time() - started
    if hung and not interrupted:
        # free zen models can accept a request and then never answer (observed: a lane sat
        # 29 min with zero events); never wait out the full timeout for a silent process
        # the CLI retries a quota refusal silently, so ask again: a limit reached mid-run looks like a hang
        if not refused and os.environ.get("OPENCODE_SKIP_PREFLIGHT") != "1" and model.startswith("opencode/"):
            refused = _zen_preflight(model)
        if refused or QUOTA_RE.search(proc.stderr or ""):
            die(f"opencode {model}: {refused or 'usage limit reported while the run hung'}", QUOTA_EXIT)
        prov = model.split("/", 1)[0]
        die(f"opencode run produced no output for {hung}s — model unresponsive, killed. "
            f"Check the live list with `opencode models {prov}`", 1)

    reply_parts, thoughts, tool_calls, tokens, cost = [], [], [], {}, 0.0
    stream_errors = []
    sid, stop, first_ts, last_ts, saw_tool = session_id, None, None, None, set()
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        ts = ev.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts
        sid = sid or ev.get("sessionID")
        part = ev.get("part") or {}
        t = ev.get("type")
        if t == "text":
            txt = part.get("text") or ""
            if txt:
                reply_parts.append(txt)
        elif t in ("tool_use", "tool"):
            name = part.get("tool") or part.get("name") or "tool"
            if name not in saw_tool:
                saw_tool.add(name)
                tool_calls.append({"name": name})
                if getattr(args, "verbose", 0) >= 1:
                    print(f"  [tool] {name}", file=sys.stderr)
        elif t == "error":
            err = (ev.get("error") or {})
            msg = (err.get("data") or {}).get("message") or err.get("name") or "error event"
            stream_errors.append(str(msg))
        elif t == "reasoning":
            txt = part.get("text") or ""
            if txt:
                thoughts.append(txt)
        elif t == "step_finish":
            tk = part.get("tokens") or {}
            for k in ("input", "output", "reasoning"):
                tokens[k] = tokens.get(k, 0) + (tk.get(k) or 0)
            cache = tk.get("cache") or {}
            tokens["cacheRead"] = tokens.get("cacheRead", 0) + (cache.get("read") or 0)
            tokens["cacheWrite"] = tokens.get("cacheWrite", 0) + (cache.get("write") or 0)
            tokens["total"] = tokens.get("total", 0) + (tk.get("total") or 0)
            cost += part.get("cost") or 0.0
            stop = part.get("reason") or stop
    stderr_tail = (proc.stderr or "")[-400:]
    # only a turn that ends on "stop" delivered its answer: "tool-calls" (e.g. a rejected permission
    # halts the run) and "length" leave narration that looks like a reply but is not one
    failure = None
    if interrupted:
        failure = "interrupted by SIGTERM/SIGINT — partial export preserved"
    elif not reply_parts:
        failure = f"no reply (finish reason: {stop or 'none'}, exit {proc.returncode})"
    elif stop != "stop":
        failure = f"turn ended on '{stop or 'no finish event'}', not 'stop' — the final answer is missing or cut off"
    elif proc.returncode != 0:
        failure = f"opencode exited {proc.returncode}"
    is_error = bool(failure) or bool(stream_errors)
    if stream_errors and not reply_parts:
        prov = model.split("/", 1)[0]
        print("opencode model error: " + "; ".join(stream_errors[:2]) + f" (is the model in `opencode models {prov}`?)", file=sys.stderr)
    if proc.returncode != 0 and stderr_tail:
        print(stderr_tail, file=sys.stderr)

    usage = {
        "inputTokens": tokens.get("input"),
        "outputTokens": tokens.get("output"),
        "cachedReadTokens": tokens.get("cacheRead"),
        "cachedWriteTokens": tokens.get("cacheWrite"),
        "thoughtTokens": tokens.get("reasoning"),
        "totalTokens": tokens.get("total"),
    }
    result = {
        "reply": "".join(reply_parts) or None,
        "thoughts": thoughts,
        "toolCalls": tool_calls,
        "usage": usage,
        "cost": cost,
        "sessionId": sid,
        "stopReason": "cancelled" if interrupted else ("error" if is_error and not stop else (stop or "stop")),
        "interrupted": bool(interrupted),
        "isError": bool(is_error),
        "failure": failure,
        "quotaRefused": bool(failure) and any(QUOTA_RE.search(m) for m in [*stream_errors, stderr_tail]),
        "elapsedSec": round(elapsed, 1),
        "durationMs": int((last_ts - first_ts)) if first_ts and last_ts else int(elapsed * 1000),
    }
    return result


def make_export(args, result):
    payload = {
        "sessionId": result.get("sessionId"),
        "stopReason": result.get("stopReason"),
        "isError": result.get("isError"),
        "interrupted": bool(result.get("interrupted")),
        "failure": result.get("failure"),
        "text": result.get("reply"),
        "thoughts": result.get("thoughts") or [],
        "toolCalls": result.get("toolCalls") or [],
        "usage": result.get("usage") or {},
        "costUSD": result.get("cost") or 0.0,
        "durationMs": result.get("durationMs"),
        "numTurns": 1,
        "model": norm_model(args.model),
        "effort": getattr(args, "effort", None),
        "provider": "opencode",
    }
    security_policy.attach_security(payload, getattr(args, "security_resolution", None), legacy_permission=getattr(args, "permission", None))
    return payload


def write_export(pathspec, payload):
    path = pathspec if pathspec not in (None, "") else None
    if not path:
        return
    pathlib.Path(path).write_text(json.dumps(payload, indent=1))


def exit_on_failure(args, result):
    """Exit nonzero, saying why, after the export and any partial text are already out."""
    if result.get("failure"):
        print(f"Error: opencode {norm_model(args.model)}: {result['failure']}", file=sys.stderr)
        sys.exit(QUOTA_EXIT if result.get("quotaRefused") else 1)


def _check_perm(args):
    try:
        sec_res, perm = security_policy.resolve_adapter_security(
            "opencode",
            permission_mode=getattr(args, "permission", None),
            security_profile=getattr(args, "security_profile", None),
            security_execution=getattr(args, "security_execution", None),
            security_json=getattr(args, "security_json", None),
            cwd=getattr(args, "cwd", None) or os.getcwd(),
            binary=OPENCODE,
        )
        args.security_resolution = sec_res
        args.permission = perm
        resolve_permission_mode(perm)
    except (ValueError, security_policy.SecurityPolicyError) as exc:
        die(str(exc), 2)


def cmd_ephemeral(args):
    _check_perm(args)
    text = read_brief(args)
    result = run_once(args, text)
    if args.export:
        write_export(args.export, make_export(args, result))
    print(result.get("reply") or "")
    exit_on_failure(args, result)


def cmd_new(args):
    _check_perm(args)
    text = read_brief(args)
    cwd = str(pathlib.Path(args.cwd).resolve())
    tag = getattr(args, "tag", None) or "default"
    existing = load_pin(cwd, tag)
    if existing and not args.force:
        die(f"workspace already has pinned session {existing['sessionId']} — use continue, or --force")
    result = run_once(args, text)
    if result.get("sessionId"):
        save_pin(cwd, {"sessionId": result["sessionId"], "managed": True, "cwd": cwd, "tag": tag,
                       "createdAt": time.time(), "model": norm_model(args.model), "effort": args.effort})
    if args.export:
        write_export(args.export, make_export(args, result))
    print(result.get("reply") or "")
    exit_on_failure(args, result)


def cmd_continue(args):
    _check_perm(args)
    text = read_brief(args)
    cwd = str(pathlib.Path(args.cwd).resolve())
    tag = getattr(args, "tag", None) or "default"
    pin = load_pin(cwd, tag)
    if not pin:
        die(f"no pinned session for {cwd} tag '{tag}' — run `new` first")
    result = run_once(args, text, session_id=pin["sessionId"])
    if args.export:
        write_export(args.export, make_export(args, result))
    print(result.get("reply") or "")
    exit_on_failure(args, result)


def cmd_run(args):
    _check_perm(args)
    pin = load_pin(str(pathlib.Path(args.cwd).resolve()), getattr(args, "tag", None) or "default")
    if pin:
        cmd_continue(args)
    else:
        cmd_new(args)


def cmd_list(args):
    rows = []
    if CACHE_DIR.is_dir():
        for f in sorted(CACHE_DIR.glob("*.json")):
            try:
                rows.append(json.loads(f.read_text()))
            except Exception:
                pass
    print(json.dumps(rows, indent=1))


def cmd_cleanup(args):
    # opencode sessions are local sqlite rows — cleanup is pin hygiene only; nothing cloud-side to archive
    cwd = str(pathlib.Path(args.cwd).resolve()) if args.cwd else None
    tag = getattr(args, "tag", None)
    removed = []
    if args.all and CACHE_DIR.is_dir():
        for f in sorted(CACHE_DIR.glob("*.json")):
            f.unlink()
            removed.append(f.name)
    elif cwd or tag:
        p = pin_path(cwd or os.getcwd(), tag or "default")
        if p.is_file():
            p.unlink()
            removed.append(p.name)
    elif getattr(args, "target", None):
        for f in CACHE_DIR.glob("*.json"):
            try:
                if json.loads(f.read_text()).get("sessionId") == args.target:
                    f.unlink()
                    removed.append(f.name)
            except Exception:
                pass
    print(json.dumps({"unpinned": removed, "note": "opencode sessions are local; nothing remote to clean"}))


def _live_model_ids():
    """Live model ids across opencode, freeai, and kilo; cached catalogs can be stale or omit BYOK routes."""
    try:
        p = subprocess.run([OPENCODE, "models"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        prefixes = ("opencode/", "freeai/", "kilo/")
        return {l.strip() for l in p.stdout.splitlines() if l.strip().startswith(prefixes)}
    except Exception:
        return set()


def cmd_reset(args):
    cwd = str(pathlib.Path(args.cwd).resolve())
    tag = getattr(args, "tag", None) or "default"
    p = pin_path(cwd, tag)
    if p.is_file():
        p.unlink()
        print(json.dumps({"reset": cwd, "tag": tag}))
    else:
        print(json.dumps({"reset": None, "tag": tag, "note": "nothing pinned"}))


def cmd_status(args):
    binary = OPENCODE if pathlib.Path(OPENCODE).is_file() else None
    out = {"binary": binary, "ready": False}
    if binary:
        try:
            import subprocess as _sp
            r = _sp.run([binary, "--version"], capture_output=True, text=True, timeout=15)
            out["version"] = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr).strip() else None
        except Exception as e:
            out["versionError"] = str(e)[:120]
    live = _live_model_ids()
    out["liveCatalog"] = sorted(live) if live else None
    out["freeRoutes"] = sorted(m for m in live if m.startswith("freeai/") or m.startswith("opencode/") or m.endswith(":free")) if live else []
    cat = pathlib.Path.home() / ".cache/opencode/models.json"
    out["catalogCache"] = str(cat) if cat.is_file() else None
    out["ready"] = bool(binary)
    print(json.dumps(out, indent=1))
    sys.exit(0 if out["ready"] else 1)


def cmd_models(args):
    cat = pathlib.Path.home() / ".cache/opencode/models.json"
    out = {"provider": "opencode", "models": []}
    live = _live_model_ids()
    cached = {}
    if cat.is_file():
        try:
            cached = json.loads(cat.read_text())
        except Exception:
            cached = {}

    seen = set()
    # 1. opencode zen zero-cost models (intersected with live list)
    for mid, m in ((cached.get("opencode") or {}).get("models") or {}).items():
        cost = m.get("cost") or {}
        zero = all((cost.get(k) or 0) == 0 for k in ("input", "output", "cacheRead", "cacheWrite"))
        fid = f"opencode/{mid}"
        if zero and (not live or fid in live):
            seen.add(fid)
            out["models"].append({"id": fid, "context": (m.get("limit") or {}).get("context"),
                                  "reasoning": bool(m.get("reasoning")), "cost": 0.0})

    # 2. freeai and kilo free routes from live catalog, enriched with models.json metadata when present
    kilo_meta = (cached.get("kilo") or {}).get("models") or {}
    for fid in sorted(live):
        if fid in seen:
            continue
        if fid.startswith("freeai/"):
            seen.add(fid)
            out["models"].append({"id": fid, "context": None, "reasoning": "reasoning" in fid, "cost": 0.0})
        elif fid.startswith("kilo/"):
            kid = fid.split("/", 1)[1]
            m = kilo_meta.get(kid) or {}
            cost = m.get("cost") or {}
            zero_meta = bool(m) and all((cost.get(k) or 0) == 0 for k in ("input", "output", "cacheRead", "cacheWrite"))
            if zero_meta or fid.endswith(":free") or fid.endswith("/free"):
                seen.add(fid)
                out["models"].append({"id": fid, "context": (m.get("limit") or {}).get("context"),
                                      "reasoning": bool(m.get("reasoning")), "cost": 0.0})

    print(json.dumps(out, indent=1))


def cmd_quota(args):
    # the free zen tier has an unpublished usage cap: probe it instead of claiming availability
    refused = _zen_preflight("opencode/muse-ember-1.1-free")
    live = _live_model_ids()
    byok_free = sorted({fid.split("/", 1)[0] for fid in live
                        if fid.startswith("freeai/") or (fid.startswith("kilo/") and (fid.endswith(":free") or fid.endswith("/free")))})
    available = (refused is None) or bool(byok_free)
    if refused and byok_free:
        note = f"zen: {refused}; free BYOK routes available: {', '.join(byok_free)}"
    else:
        note = refused
    print(json.dumps({"provider": "opencode", "available": available, "zenAvailable": refused is None,
                      "limitReached": bool(refused), "byokFreeRoutes": byok_free, "note": note,
                      "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "source": "opencode-zen-free", "windows": [], "credits": None, "plan": "free-zero-cost", "usageRaw": {}}))


def cmd_setup(args):
    ok = pathlib.Path(OPENCODE).exists()
    print(json.dumps({"opencodeBin": OPENCODE, "present": ok,
                      "note": "no login needed for zero-cost zen models" if ok else "install: curl -fsSL https://opencode.ai/install | bash"}, indent=1))
    sys.exit(0 if ok else 1)


def main():
    ap = argparse.ArgumentParser(prog="opencode-client.py")
    sub = ap.add_subparsers(dest="command", required=True)

    def common(sp):
        sp.add_argument("-m", "--model", default="opencode/deepseek-v4.1-flash-free")
        sp.add_argument("-E", "--effort", default=None,
                        choices=["none", "instant", "minimal", "low", "medium", "high", "xhigh", "max"],
                        help="passed to opencode --variant; free models may ignore it. Default unset.")
        sp.add_argument("-p", "--permission", "--permission-mode", dest="permission", default=None,
                        help="required unless --security-profile is given; no default")
        sp.add_argument("--security-profile", default=None)
        sp.add_argument("--security-execution", default=None, choices=["none", "sandboxed", "unrestricted", "any"])
        sp.add_argument("--security-json", default=None)
        sp.add_argument("-C", "--cwd", default=os.getcwd())
        sp.add_argument("-f", "--file")
        sp.add_argument("--export")
        sp.add_argument("-t", "--tag", default=None)
        sp.add_argument("--timeout", type=int, default=7200, help="seconds (fleet-uniform units)")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("-v", "--verbose", type=int, default=int(os.environ.get("OPENCODE_SUBAGENT_VERBOSITY", "0")),
                        choices=[0, 1, 2, 3])

    for name, func in (("ephemeral", cmd_ephemeral), ("new", cmd_new), ("continue", cmd_continue), ("run", cmd_run)):
        sp = sub.add_parser(name)
        common(sp)
        sp.add_argument("prompt", nargs="?")
        if name == "new":
            sp.add_argument("--force", action="store_true")
        sp.set_defaults(func=func)

    sp = sub.add_parser("list"); sp.set_defaults(func=cmd_list)
    sp = sub.add_parser("reset")
    sp.add_argument("-C", "--cwd", default=os.getcwd())
    sp.add_argument("-t", "--tag", default="default")
    sp.set_defaults(func=cmd_reset)
    sp = sub.add_parser("status"); sp.set_defaults(func=cmd_status)
    sp = sub.add_parser("cleanup")
    sp.add_argument("target", nargs="?")
    sp.add_argument("-C", "--cwd")
    sp.add_argument("-t", "--tag", default=None)
    sp.add_argument("--all", "--all-managed", dest="all", action="store_true")
    sp.set_defaults(func=cmd_cleanup)
    sp = sub.add_parser("models"); sp.add_argument("--json", action="store_true"); sp.set_defaults(func=cmd_models)  # output is always JSON; flag accepted for uniformity
    sp = sub.add_parser("quota"); sp.add_argument("--json", action="store_true"); sp.set_defaults(func=cmd_quota)
    sp = sub.add_parser("setup"); sp.set_defaults(func=cmd_setup)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
