#!/usr/bin/env python3
"""capy-client.py - zero-dependency client for running Capy threads as subagent lanes.

Unlike the other providers there is no local agent process: threads are durable
cloud entities executing on the machine's paired dock device (or capy cloud).
The client speaks REST + SSE to api.capy.ai with nothing beyond the stdlib.

Unified interface (mirrors the other provider clients):
  ephemeral   one-shot: create thread -> stream run -> export -> archive
  new         persistent: create thread pinned to this workspace
  continue    message the pinned thread and stream the run
  list        list managed sessions
  cleanup     archive managed sessions (exact threads only, safety-checked)
  reset       reset persistent session state for a workspace
  status      auth + dock online check (JSON)
  models      live catalog with reasoningModes (JSON)
  quota       usage/balance probe for telemetry (JSON)
  setup       interactive discovery: write config (deviceId/projectId)
"""
import argparse
import hashlib
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request
import uuid

try:
    import security_policy
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import security_policy

API_BASE = os.environ.get("CAPY_API_BASE", "https://api.capy.ai/api/v1")
CONFIG_DIR = pathlib.Path(os.environ.get("XDG_CONFIG_HOME", pathlib.Path.home() / ".config")) / "capy-subagent"
CONFIG_FILE = CONFIG_DIR / "config.json"
CACHE_DIR = pathlib.Path(os.environ.get("XDG_CACHE_HOME", pathlib.Path.home() / ".cache")) / "capy-subagent" / "sessions"
MANAGED_LIST = CACHE_DIR.parent / "managed_sessions.list"


DEFAULT_PERMISSION_MODE = "auto"
CAPY_REFUSED_MODES = frozenset({"read-only", "readonly", "plan", "ask", "dontask", "dont-ask"})
CAPY_ALLOWED_MODES = frozenset({
    "auto", "smart", "accept-edits", "workspace-write", "code",
    "dangerous", "bypass", "agent-full-access", "full-access",
})


def resolve_permission_mode(raw: str) -> str:
    key = (raw or "").strip().lower()  # an explicit empty value must fail, not become auto
    if key in CAPY_REFUSED_MODES:
        raise ValueError(
            f"capy ignores -p and writes with full disk access on the paired dock; "
            f"pass -p auto/dangerous to acknowledge (refused: -p {raw})"
        )
    if key not in CAPY_ALLOWED_MODES:
        raise ValueError(
            f"Invalid permission mode '{raw}'. Valid modes for capy: "
            f"{', '.join(sorted(CAPY_ALLOWED_MODES))} "
            f"(read-only/plan/ask are refused because capy always has full disk access)."
        )
    return key


def die(msg, rc=1):
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(rc)


def load_config():
    cfg = {}
    if CONFIG_FILE.is_file():
        try:
            cfg = json.loads(CONFIG_FILE.read_text())
        except Exception:
            pass
    if os.environ.get("CAPY_API_KEY"):
        cfg["apiKey"] = os.environ["CAPY_API_KEY"]
    if os.environ.get("CAPY_DEVICE_ID"):
        cfg["deviceId"] = os.environ["CAPY_DEVICE_ID"]
    if os.environ.get("CAPY_PROJECT_ID"):
        cfg["projectId"] = os.environ["CAPY_PROJECT_ID"]
    return cfg


_last_http_error = None


def api(cfg, method, path, body=None, timeout=60):
    global _last_http_error
    key = cfg.get("apiKey")
    if not key:
        die("no API key — set CAPY_API_KEY or run `capy-client.py setup`")
    url = f"{API_BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "capy-subagent-client/1.0")
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                err = json.loads(raw)
            except Exception:
                err = {"_tag": "http", "message": raw[:300]}
            if e.code == 429 and attempt < 5:
                wait = err.get("retryAfterSeconds") or int(e.headers.get("retry-after", "5"))
                time.sleep(min(int(wait), 30))
                continue
            tag = err.get("_tag", "unknown")
            _last_http_error = e.code
            die(f"API {method} {path} failed [{e.code}] {tag}: {err.get('message', raw[:200])}")
        except urllib.error.URLError as e:
            if attempt < 5:
                time.sleep(2 ** attempt)
                continue
            die(f"API {method} {path} unreachable: {e}")
    die(f"API {method} {path}: exhausted retries")


def resolve_device(cfg, explicit=None):
    device = explicit or cfg.get("deviceId")
    if device:
        return device
    docks = api(cfg, "GET", "/docks")
    items = docks.get("items") or docks.get("docks") or []
    online = [d for d in items if d.get("online") or d.get("status") == "online"]
    pool = online or items
    if len(pool) == 1:
        return pool[0].get("id") or pool[0].get("deviceId")
    if not pool:
        die("no dock devices paired — install `capy dock` and pair this machine first")
    die(f"multiple docks visible — set CAPY_DEVICE_ID or pass --device. ids: {[d.get('id') or d.get('deviceId') for d in pool]}")


def read_brief(args):
    if getattr(args, "file", None):
        p = pathlib.Path(args.file)
        if not p.is_file():
            die(f"brief file '{args.file}' not found")
        text = p.read_text()
    elif getattr(args, "prompt", None):
        text = args.prompt
    else:
        die("a brief is required: pass -f/--file or a positional prompt")
    # Capy projectless threads land in a scratch worktree (~/.capy/worktrees/jam_*), not the
    # target cwd — but device agents hold full user filesystem permissions (verified live:
    # absolute paths work). Route the agent at the real worktree explicitly so every
    # orchestrator brief written for cwd-local engines applies unchanged.
    cwd = str(pathlib.Path(args.cwd).resolve())
    return (f"WORKING DIRECTORY: your shell starts in a scratch folder that is NOT the project. "
            f"The real project worktree is {cwd} — cd there first and do ALL work there with absolute "
            f"paths; every relative path in this brief is relative to {cwd}. Do not commit or clean up "
            f"the scratch folder, it is disposable.\n\n" + text)


def norm_model(m):
    if not m:
        return "particle/particle-1"
    return m if "/" in m else f"particle/{m}" if m.startswith("particle") else m


def apply_dispatch_identity(args, cwd, message):
    """Resolve optional orchestrator dispatch metadata into deterministic Capy idempotency keys.

    A retry of the same logical wave dispatch must not mint fresh server-side ids. Direct
    ad-hoc calls retain random UUIDs so unrelated manual invocations never collide.
    """
    dispatch_id = (getattr(args, "dispatch_id", None) or os.environ.get("SUBAGENT_DISPATCH_ID") or "").strip()
    if dispatch_id:
        digest = hashlib.sha256(message.encode("utf-8")).hexdigest()
        seed = f"subagents-capy:{dispatch_id}:{cwd}:{digest}"
        request_id = str(uuid.uuid5(uuid.NAMESPACE_URL, seed + ":thread-create"))
        client_key = str(uuid.uuid5(uuid.NAMESPACE_URL, seed + ":first-message"))
    else:
        dispatch_id = None
        request_id = str(uuid.uuid4())
        client_key = str(uuid.uuid4())
    args.dispatch_id_resolved = dispatch_id
    args.capy_request_id = request_id
    args.capy_client_key = client_key
    return dispatch_id, request_id, client_key


# A definite refusal: no thread or message was created. Anything else is unclear.
CAPY_REJECTED_STATUSES = frozenset({400, 401, 402, 403, 404, 422, 429})


def post_dispatch(args, cfg, path, body):
    """POST work to capy, leaving <export>.dispatched behind whenever it may be running.

    wave-launch reads the marker: a lane without it never reached the cloud.
    """
    global _last_http_error
    export = getattr(args, "export", None)
    marker = pathlib.Path(f"{export}.dispatched") if export else None
    if marker:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    _last_http_error = None
    try:
        return api(cfg, "POST", path, body)
    except SystemExit:
        if marker and _last_http_error in CAPY_REJECTED_STATUSES:
            marker.unlink(missing_ok=True)
        raise


def _stream_once(cfg, thread_id, timeout_s, cursor=None, verbose=0):
    """Open stream?until=run and collect frames. Returns dict with reply text, tool calls,
    transcript time bounds, outcome and last cursor."""
    key = cfg["apiKey"]
    url = f"{API_BASE}/threads/{thread_id}/stream?until=run"
    req = urllib.request.Request(url)
    req.add_header("Authorization", f"Bearer {key}")
    req.add_header("Accept", "text/event-stream")
    req.add_header("User-Agent", "capy-subagent-client/1.0")
    if cursor:
        req.add_header("Last-Event-ID", cursor)
    out = {"replyFragments": {}, "toolCalls": [], "transcript": [], "turns": 0,
           "firstTs": None, "lastTs": None, "outcome": None, "status": None, "cursor": cursor,
           "_verbose": verbose}
    deadline = time.time() + timeout_s
    event, data_lines, ev_id = None, [], None

    def flush(ev, data, eid, out):
        if not data:
            return
        try:
            payload = json.loads("\n".join(data))
        except Exception:
            return
        if ev == "transcript":
            out["transcript"].append(payload)
            if payload.get("source") == "tool":
                tid_ = payload.get("id")
                if tid_ and tid_ not in {t.get("callId") for t in out["toolCalls"]}:
                    out["toolCalls"].append({"callId": tid_, "name": payload.get("tool"), "text": payload.get("text")})
            if eid:
                out["cursor"] = eid
            ts = payload.get("createdAt")
            if ts:
                if not out["firstTs"]:
                    out["firstTs"] = ts
                out["lastTs"] = ts
        elif ev == "assistant":
            cid = payload.get("callId")
            if cid:
                out["replyFragments"].setdefault(cid, []).append(payload.get("text", ""))
        elif ev == "tool_call":
            if payload.get("callId") not in {t.get("callId") for t in out["toolCalls"]}:
                out["toolCalls"].append(payload)
                if out.get("_verbose"):
                    print(f"  [tool] {payload.get('name') or payload.get('tool') or '?'}", file=sys.stderr)
        elif ev == "turn":
            if payload.get("phase") == "end":
                out["turns"] += 1
                out["outcome"] = payload.get("outcome")
        elif ev == "status":
            out["status"] = payload.get("status")

    try:
        with urllib.request.urlopen(req, timeout=min(120, timeout_s)) as resp:
            _capy_cancel["resp"] = resp
            while time.time() < deadline:
                line = resp.readline()
                if not line:
                    break  # server closed: done or cut — either way the run ended or is unreachable
                line = line.decode(errors="replace").rstrip("\n").rstrip("\r")
                if line == "":
                    if event:
                        flush(event, data_lines, ev_id, out)
                    event, data_lines, ev_id = None, [], None
                    continue
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                elif line.startswith("id:"):
                    ev_id = line[3:].strip()
                elif line.startswith(":"):
                    continue
    except StreamInterrupted as si:
        si.partial = out  # preserve frames collected before the signal for the partial export
        _capy_cancel["resp"] = None
        raise
    except Exception as e:
        out["streamError"] = str(e)
    # final flush
    if event:
        flush(event, data_lines, ev_id, out)
    # settle reply: prefer last committed assistant transcript entry
    reply = ""
    for entry in reversed(out["transcript"]):
        if entry.get("source") == "assistant":
            reply = entry.get("text") or ""
            break
    if not reply and out["replyFragments"]:
        last_cid = list(out["replyFragments"])[-1]
        reply = "".join(out["replyFragments"][last_cid])
    out["reply"] = reply
    return out


def _merge_stream(acc, part):
    """fold one stream segment into the accumulated run result"""
    acc["transcript"].extend(part["transcript"])
    seen = {t.get("callId") for t in acc["toolCalls"]}
    for tc in part["toolCalls"]:
        if tc.get("callId") not in seen:
            acc["toolCalls"].append(tc)
    for cid, frags in part["replyFragments"].items():
        acc["replyFragments"].setdefault(cid, []).extend(frags)
    acc["turns"] += part["turns"]
    acc["firstTs"] = acc["firstTs"] or part["firstTs"]
    acc["lastTs"] = part["lastTs"] or acc["lastTs"]
    acc["outcome"] = part["outcome"] or acc["outcome"]
    acc["status"] = part["status"] or acc["status"]
    acc["cursor"] = part["cursor"] or acc["cursor"]
    if part.get("streamError"):
        acc["streamError"] = part["streamError"]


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


_capy_cancel = {"event": None, "resp": None}  # portable-cancel shared state: event + live response to close


def _capy_cancel_event():
    import threading
    if _capy_cancel["event"] is None:
        _capy_cancel["event"] = threading.Event()
    return _capy_cancel["event"]


def _capy_request_cancel():
    """Portable cancel entry: set the cooperative event, then close the live SSE response so the
    blocked readline unblocks and the loop reaches the cancel checkpoint. Both thread-safe."""
    _capy_cancel_event().set()
    resp = _capy_cancel.get("resp")
    if resp is not None:
        try:
            resp.close()
        except Exception:
            pass

class StreamInterrupted(Exception):
    """SIGTERM/SIGINT converted to an exception so a partial stream can be exported."""


def stream_run(cfg, thread_id, timeout_s, cursor=None, verbose=0):
    """Drive a thread until it is really idle. The SSE stream can close mid-run (server cut,
    turn boundary) while the agent is still working; callers archive/export right after this
    returns, so returning early kills an in-flight run. Re-attach with the saved cursor until the
    thread reports idle (confirmed twice), needs the user, or the deadline passes."""
    deadline = time.time() + timeout_s
    acc = None
    reattach = 0
    import signal as _sig
    _prev = {}
    def _raise_interrupt(signum, _frame):
        print(f"  [capy] signal {signum} received — finishing partial export", file=sys.stderr, flush=True)
        raise StreamInterrupted(f"signal {signum}")
    for _s in (_sig.SIGINT, _sig.SIGTERM):
        try:
            _prev[_s] = _sig.signal(_s, _raise_interrupt)
        except Exception:
            pass
    _disarm_cf = _start_cancel_file_watcher(_cancel_file_for(globals().get("_active_export_path")), _capy_request_cancel)
    try:
      while True:
        if _capy_cancel_event().is_set():
            raise StreamInterrupted("cancel file")
        remaining = max(5, deadline - time.time())
        part = _stream_once(cfg, thread_id, remaining, cursor=cursor, verbose=verbose)
        if acc is None:
            acc = part
            acc["_verbose"] = part.get("_verbose")
        else:
            _merge_stream(acc, part)
        if _capy_cancel_event().is_set():
            raise StreamInterrupted("cancel file")
        cursor = acc.get("cursor")
        state = {}
        try:
            state = api(cfg, "GET", f"/threads/{thread_id}", timeout=30)
        except SystemExit:
            state = {}
        status = state.get("status")
        acc["threadStatus"] = status
        if status == "idle" and (acc["turns"] or acc["transcript"] or reattach >= 5):
            time.sleep(3)  # confirm: a queued follow-up turn can start right after a boundary
            try:
                again = api(cfg, "GET", f"/threads/{thread_id}", timeout=30)
            except SystemExit:
                again = state
            if again.get("status") == "idle":
                break
            continue
        if status == "archived":
            break
        if state.get("needsYou"):
            acc["needsInput"] = True
            break
        if time.time() >= deadline:
            acc["incomplete"] = True
            break
        reattach += 1
        acc["reattaches"] = reattach
        if verbose:
            print(f"  [capy] stream closed while thread is {status!r}; re-attaching (#{reattach})", file=sys.stderr)
        time.sleep(3)
    except StreamInterrupted as si:
        # SIGTERM/SIGINT mid-stream (watchdog or operator): keep whatever accumulated —
        # the cloud thread survives regardless, so this export is purely for telemetry.
        part = getattr(si, "partial", None)
        if part is not None:
            if acc is None:
                acc = part
            else:
                _merge_stream(acc, part)
        if acc is None:
            acc = {"turns": 0, "transcript": [], "reply": "", "replyFragments": [], "toolCalls": []}
        acc["interrupted"] = True
    finally:
        for _s, _h in _prev.items():
            try:
                _sig.signal(_s, _h)
            except Exception:
                pass
    # rebuild the settled reply from the merged transcript
    reply = ""
    for entry in reversed(acc["transcript"]):
        if entry.get("source") == "assistant":
            reply = entry.get("text") or ""
            break
    if not reply and acc["replyFragments"]:
        reply = "".join(acc["replyFragments"][list(acc["replyFragments"])[-1]])
    acc["reply"] = reply
    return acc


def thread_usage(cfg, thread_id, attempts=2, interval=10):
    """Per-thread token + dollar totals from the usage series endpoint (verified live shape:
    items[].tokens.{inputTokens,outputTokens,cacheReadTokens,cacheWriteTokens}, items[].llmDollars).
    The usage pipeline lags behind run completion by ~5+ minutes (measured live), so the
    brief poll only catches fast landings; absence stays honest null. A proper backfill
    reconciliation pass is a known design gap — nulls are the current honest shape."""
    for attempt in range(attempts):
        try:
            ser = api(cfg, "GET", f"/usage/series?groupBy=thread&threadIds={thread_id}", timeout=30)
        except SystemExit:
            return None
        items = (ser or {}).get("items") or []
        for it in items:
            if isinstance(it, dict) and (it.get("dimensions") or {}).get("threadId") == thread_id:
                if (it.get("tokens") or {}).get("inputTokens") is not None:
                    return ser
        if attempt < attempts - 1:
            time.sleep(interval)
    return ser  # last response even if empty — caller handles absence


def write_export(path, payload):
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    tmp.replace(target)


def run_turn(cfg, thread_id, text, timeout_s, verbose=0, client_key=None, args=None):
    body = {"text": text, "clientKey": client_key or str(uuid.uuid4())}
    post_dispatch(args, cfg, f"/threads/{thread_id}/message", body)
    time.sleep(2)  # admit lag before stream opens, per API guidance
    return stream_run(cfg, thread_id, timeout_s, verbose=verbose)


def usage_payload_from_thread(cfg, thread_id, thread):
    """Compose the unified usage block. Prefers real token totals from the usage API;
    falls back to honest absence (None) with credits as measured cost."""
    usage = {"inputTokens": None, "outputTokens": None, "cachedReadTokens": None,
             "cachedWriteTokens": None, "thoughtTokens": None, "totalTokens": None}
    cost = None
    u = thread.get("usage") if isinstance(thread, dict) else None
    if u and u.get("totalCredits") is not None:
        cost = float(u.get("totalCredits") or 0)
    ser = thread_usage(cfg, thread_id)
    if ser and isinstance(ser, dict):
        tin = tout = tcr = tcw = 0
        llm = 0.0
        found = False
        for it in (ser.get("items") or []):
            if not isinstance(it, dict):
                continue
            if (it.get("dimensions") or {}).get("threadId") != thread_id:
                continue
            tk = it.get("tokens") or {}
            if tk.get("inputTokens") is not None:
                tin += tk["inputTokens"]; found = True
            if tk.get("outputTokens") is not None:
                tout += tk["outputTokens"]; found = True
            tcr += tk.get("cacheReadTokens") or 0
            tcw += tk.get("cacheWriteTokens") or 0
            llm += it.get("llmDollars") or 0.0
        if found:
            usage.update({"inputTokens": tin, "outputTokens": tout,
                          "cachedReadTokens": tcr, "cachedWriteTokens": tcw})
        if llm:
            cost = llm  # per-thread measured llm dollars beat whole-thread credit accumulation
    return usage, cost


def session_key(cwd, tag="default"):
    import hashlib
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
    if pin.get("managed"):
        existing = set()
        if MANAGED_LIST.is_file():
            existing = {l.strip() for l in MANAGED_LIST.read_text().splitlines() if l.strip()}
        tid = pin.get("threadId")
        if tid and tid not in existing:
            with open(MANAGED_LIST, "a") as f:
                f.write(tid + "\n")


def classify_tool(name):
    n = (name or "").lower()
    if n in ("bash", "shell", "execute", "run", "terminal", "command"):
        return "execute"
    if any(k in n for k in ("write", "edit", "replace", "patch", "create_file", "apply")):
        return "edit"
    if "mcp" in n:
        return "mcp"
    if any(k in n for k in ("search", "grep", "glob", "find", "read", "list")):
        return "search"
    if any(k in n for k in ("subagent", "task", "captain", "spawn", "delegate")):
        return "subagent"
    return "other"


def make_export(args, thread_id, stream, usage, cost, started, ended):
    tool_list = [{"kind": classify_tool(tc.get("name"))} for tc in stream.get("toolCalls", [])]
    dur_ms = None
    if started and ended:
        try:
            from datetime import datetime
            f = lambda s: datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
            dur_ms = int((f(ended) - f(started)) * 1000)
        except Exception:
            pass
    interrupted = bool(stream.get("interrupted"))
    outcome = stream.get("outcome")
    is_error = (
        interrupted
        or (outcome not in (None, "settled"))
        or bool(stream.get("incomplete") or stream.get("needsInput"))
    )
    stop_reason = "cancelled" if interrupted else outcome
    payload = {
        "sessionId": thread_id,
        "model": getattr(args, "model", None),
        "turnStartedAt": started,
        "turnEndedAt": ended,
        "durationMs": dur_ms,
        "numTurns": stream.get("turns") or None,
        "text": stream.get("reply") or "",
        "stopReason": stop_reason,
        "isError": is_error,
        "costUSD": cost,
        "usage": usage,
        "toolCalls": tool_list,
        "interrupted": interrupted,
        "provider_meta": {
            "transport": "capy-cloud-api",
            "status": stream.get("threadStatus") or stream.get("status"),
            "reattaches": stream.get("reattaches", 0),
            "incomplete": bool(stream.get("incomplete")),
            "needsInput": bool(stream.get("needsInput")),
            "dispatchId": getattr(args, "dispatch_id_resolved", None),
            "requestId": getattr(args, "capy_request_id", None),
            "clientKey": getattr(args, "capy_client_key", None),
        },
    }
    security_policy.attach_security(payload, getattr(args, "security_resolution", None), legacy_permission=getattr(args, "permission", None))
    return payload


def _check_perm(args):
    try:
        sec_res, perm = security_policy.resolve_adapter_security(
            "capy",
            permission_mode=getattr(args, "permission", None),
            security_profile=getattr(args, "security_profile", None),
            security_execution=getattr(args, "security_execution", None),
            security_json=getattr(args, "security_json", None),
            cwd=getattr(args, "cwd", None) or os.getcwd(),
        )
        args.security_resolution = sec_res
        args.permission = perm
        resolve_permission_mode(perm)
    except (ValueError, security_policy.SecurityPolicyError) as exc:
        die(str(exc), 2)


def cmd_ephemeral(args):
    _check_perm(args)
    cfg = load_config()
    device = resolve_device(cfg, args.device)
    text = read_brief(args)
    cwd = str(pathlib.Path(args.cwd).resolve())
    apply_dispatch_identity(args, cwd, text)
    body = {
        "requestId": args.capy_request_id,
        "message": text,
        "model": {"modelId": norm_model(args.model), "reasoningMode": args.effort},
        "device": {"deviceId": device, "workspace": {"kind": "worktree"}},
    }
    if cfg.get("projectId"):
        body["projectId"] = cfg["projectId"]
    if getattr(args, "verbose", 0):
        print("  [capy] creating thread…", file=sys.stderr)
    thread = post_dispatch(args, cfg, "/threads", body)
    tid = thread.get("id")
    if not tid:
        die("thread creation returned no id")
    if getattr(args, "verbose", 0):
        print(f"  [capy] thread {tid} created; opening stream", file=sys.stderr)
    if args.json:
        print(json.dumps({"threadId": tid, "status": thread.get("status")}, indent=1), file=sys.stderr)
    stream = stream_run(cfg, tid, args.timeout, verbose=args.verbose)
    thread_end = {}
    try:
        thread_end = api(cfg, "GET", f"/threads/{tid}")
    except SystemExit:
        pass
    usage, cost = usage_payload_from_thread(cfg, tid, thread_end)
    started = stream.get("firstTs")
    ended = stream.get("lastTs")
    if args.export:
        write_export(args.export, make_export(args, tid, stream, usage, cost, started, ended))
    stream.pop("_verbose", None)
    print(stream.get("reply") or "")
    if stream.get("interrupted"):
        sys.stderr.write("interrupted: partial export written; the cloud thread continues — archive it with cleanup when done\n")
        sys.exit(143)
    # ephemeral hygiene: archive the thread so it leaves the active list
    try:
        api(cfg, "POST", f"/threads/{tid}/archive")
    except SystemExit:
        pass
    if (stream.get("outcome") not in (None, "settled") and not stream.get("reply")) or stream.get("incomplete") or stream.get("needsInput"):
        sys.exit(1)


def cmd_new(args):
    _check_perm(args)
    cfg = load_config()
    device = resolve_device(cfg, args.device)
    cwd = str(pathlib.Path(args.cwd).resolve())
    existing = load_pin(cwd, getattr(args, "tag", None) or "default")
    if existing and not args.force:
        die(f"workspace already has pinned thread {existing['threadId']} — use continue, or --force to replace")
    text = read_brief(args)
    apply_dispatch_identity(args, cwd, text)
    body = {
        "requestId": args.capy_request_id,
        "message": text,
        "model": {"modelId": norm_model(args.model), "reasoningMode": args.effort},
        "device": {"deviceId": device, "workspace": {"kind": "worktree"}},
    }
    if cfg.get("projectId"):
        body["projectId"] = cfg["projectId"]
    thread = post_dispatch(args, cfg, "/threads", body)
    tid = thread.get("id")
    save_pin(cwd, {"threadId": tid, "managed": True, "cwd": cwd, "createdAt": time.time(),
                   "tag": getattr(args, "tag", None) or "default",
                   "model": norm_model(args.model), "effort": args.effort,
                   "dispatchId": getattr(args, "dispatch_id_resolved", None),
                   "requestId": getattr(args, "capy_request_id", None),
                   "clientKey": getattr(args, "capy_client_key", None)})
    stream = stream_run(cfg, tid, args.timeout, verbose=args.verbose)
    thread_end = api(cfg, "GET", f"/threads/{tid}")
    usage, cost = usage_payload_from_thread(cfg, tid, thread_end)
    if args.export:
        write_export(args.export, make_export(args, tid, stream, usage, cost, stream.get("firstTs"), stream.get("lastTs")))
    stream.pop("_verbose", None)
    print(stream.get("reply") or "")
    if stream.get("interrupted"):
        sys.stderr.write("interrupted: partial export written; the cloud thread continues — archive it with cleanup when done\n")
        sys.exit(143)


def cmd_run(args):
    """run = unified upsert: continue the cwd+tag pin if it exists, else create it."""
    _check_perm(args)
    pin = load_pin(str(pathlib.Path(args.cwd).resolve()), getattr(args, "tag", None) or "default")
    if pin:
        cmd_continue(args)
    else:
        cmd_new(args)


def cmd_continue(args):
    _check_perm(args)
    cfg = load_config()
    cwd = str(pathlib.Path(args.cwd).resolve())
    pin = load_pin(cwd, getattr(args, "tag", None) or "default")
    if not pin:
        die(f"no pinned thread for {cwd} tag '{getattr(args, 'tag', None) or 'default'}' — run `new` first")
    text = read_brief(args)
    apply_dispatch_identity(args, cwd, text)
    tid = pin["threadId"]
    stream = run_turn(cfg, tid, text, args.timeout, verbose=args.verbose, client_key=args.capy_client_key, args=args)
    thread_end = api(cfg, "GET", f"/threads/{tid}")
    usage, cost = usage_payload_from_thread(cfg, tid, thread_end)
    if args.export:
        write_export(args.export, make_export(args, tid, stream, usage, cost, stream.get("firstTs"), stream.get("lastTs")))
    stream.pop("_verbose", None)
    print(stream.get("reply") or "")
    if stream.get("interrupted"):
        sys.stderr.write("interrupted: partial export written; the cloud thread continues — archive it with cleanup when done\n")
        sys.exit(143)


def cmd_list(args):
    rows = []
    if CACHE_DIR.is_dir():
        for f in sorted(CACHE_DIR.glob("*.json")):
            try:
                rows.append(json.loads(f.read_text()))
            except Exception:
                pass
    print(json.dumps(rows, indent=1))


def managed_ids():
    if MANAGED_LIST.is_file():
        return {l.strip() for l in MANAGED_LIST.read_text().splitlines() if l.strip()}
    return set()


def cmd_cleanup(args):
    cfg = load_config()
    cwd = str(pathlib.Path(args.cwd).resolve()) if args.cwd else None
    tag = getattr(args, "tag", None)
    targets = []
    pin_file = None
    if args.all:
        targets = sorted(managed_ids())
    elif getattr(args, "target", None):
        # positional exact thread id — must be one this client manages
        targets = [args.target]
    elif cwd or tag:
        pin = load_pin(cwd or os.getcwd(), tag or "default")
        if pin:
            targets = [pin["threadId"]]
            pin_file = pin_path(pin.get("cwd") or (cwd or os.getcwd()), pin.get("tag") or "default")
    if not targets:
        die("nothing to cleanup — pass an exact thread id, --tag, -C, or --all-managed")
    done = []
    for tid in targets:
        if tid not in managed_ids():
            die(f"refusing to archive unmanaged thread {tid} — not created by this client")
        try:
            api(cfg, "POST", f"/threads/{tid}/archive")
            done.append(tid)
        except SystemExit:
            pass
        # drop the id from the managed list — it no longer needs exact-id protection
        remaining = sorted(managed_ids() - {tid})
        MANAGED_LIST.write_text("\n".join(remaining) + ("\n" if remaining else ""))
    if pin_file and pin_file.is_file():
        pin_file.unlink()
    elif cwd and pin_path(cwd, tag or "default").is_file():
        pin_path(cwd, tag or "default").unlink()
    # --all: clear every pin file referencing archived threads
    if args.all and CACHE_DIR.is_dir():
        for f in sorted(CACHE_DIR.glob("*.json")):
            try:
                if json.loads(f.read_text()).get("threadId") in done:
                    f.unlink()
            except Exception:
                pass
    print(json.dumps({"archived": done}))


def cmd_reset(args):
    cwd = str(pathlib.Path(args.cwd).resolve())
    tag = getattr(args, "tag", None) or "default"
    p = pin_path(cwd, tag)
    if p.is_file():
        p.unlink()
        print(f"reset {cwd} tag '{tag}'")
    else:
        print("nothing pinned")


def cmd_status(args):
    cfg = load_config()
    out = {"auth": False, "docks": [], "deviceResolved": None}
    try:
        projects = api(cfg, "GET", "/projects", timeout=20)
        out["auth"] = True
        out["projects"] = len(projects.get("items") or [])
    except SystemExit:
        print(json.dumps(out))
        sys.exit(1)
    try:
        docks = api(cfg, "GET", "/docks", timeout=20)
        out["docks"] = docks.get("items") or docks.get("docks") or []
    except SystemExit:
        pass
    try:
        out["deviceResolved"] = resolve_device(cfg, None)
    except SystemExit:
        pass
    print(json.dumps(out, indent=1))


def cmd_models(args):
    cfg = load_config()
    cat = api(cfg, "GET", "/models", timeout=30)
    items = cat.get("items") or cat.get("models") or []
    lanes = []
    for m in items:
        lanes.append({
            "id": m.get("id"),
            "name": m.get("name"),
            "efforts": m.get("reasoningModes") or [],
            "route": m.get("route") if isinstance(m.get("route"), str) else None,
            "billing": m.get("billing"),
            "cost": "free" if "particle" in (m.get("id") or "") or m.get("billing") in (None, "") else "see-catalog",
        })
    print(json.dumps({"provider": "capy", "source": "live", "models": lanes}, indent=1))


def cmd_quota(args):
    """Emit the normalized quota-snapshot contract. Capy is credit-balance metered,
    not window-percentage metered: balance dollars map into `credits`, and the
    monthly included-usage window is derived best-effort from the usage report."""
    cfg = load_config()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out = {"provider": "capy", "available": False, "fetchedAt": now,
           "source": "capy-usage-api", "windows": [], "credits": None, "plan": None}
    try:
        bal = api(cfg, "GET", "/usage/balance", timeout=20)
        out["available"] = True
        if isinstance(bal, dict):
            amt = bal.get("balance") if bal.get("balance") is not None else bal.get("credits")
            out["credits"] = {"balance": amt, "raw": {k: v for k, v in bal.items() if k not in ("balance", "credits")}}
            if bal.get("plan"):
                out["plan"] = bal["plan"]
    except SystemExit:
        out["reason"] = "usage/balance unreachable"
    try:
        usage = api(cfg, "GET", "/usage", timeout=20)
        if isinstance(usage, dict):
            # windowed monthly included usage, when the report exposes it
            win = usage.get("window") or usage.get("billingWindow")
            if isinstance(win, dict) and win.get("remainingPercent") is not None:
                out["windows"] = [{"name": "monthly", "remainingPercent": win["remainingPercent"],
                                    "usedPercent": win.get("usedPercent"), "resetAt": win.get("resetAt") or win.get("endsAt")}]
            if not out["plan"] and usage.get("plan"):
                out["plan"] = usage["plan"]
            out["usageRaw"] = {k: v for k, v in usage.items() if k in ("llmCredits", "totalCredits", "vmCredits", "imageCredits")}
    except SystemExit:
        pass
    print(json.dumps(out))


def cmd_setup(args):
    cfg = load_config()
    if not cfg.get("apiKey"):
        die("set CAPY_API_KEY first (capy.ai → Settings → API), then re-run setup")
    docks = api(cfg, "GET", "/docks")
    items = docks.get("items") or docks.get("docks") or []
    projects = api(cfg, "GET", "/projects")
    pitems = projects.get("items") or []
    persist = {}
    if CONFIG_FILE.is_file():
        try:
            persist = json.loads(CONFIG_FILE.read_text())
        except Exception:
            pass
    if len(items) == 1:
        persist["deviceId"] = items[0].get("id") or items[0].get("deviceId")
    elif items:
        print("docks visible:")
        for d in items:
            print(f"  {d.get('id') or d.get('deviceId')}  {d.get('hostname') or d.get('name') or '?'}  online={d.get('online')}")
        die("multiple docks — re-run with --device <id> to select")
    if args.project:
        persist["projectId"] = args.project
    elif len(pitems) == 1:
        persist["projectId"] = pitems[0].get("id")
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(persist, indent=1))
    CONFIG_FILE.chmod(0o600)
    print(f"wrote {CONFIG_FILE}: {json.dumps({k: v for k, v in persist.items() if k != 'apiKey'})}")


def main():
    ap = argparse.ArgumentParser(prog="capy-client.py")
    sub = ap.add_subparsers(dest="command", required=True)

    def common(sp, timeout_default=7200):
        sp.add_argument("-m", "--model", default="particle/particle-1")
        sp.add_argument("-E", "--effort", default="high",
                        choices=["none", "instant", "minimal", "low", "medium", "high", "xhigh", "max"])
        sp.add_argument("-p", "--permission", "--permission-mode", dest="permission", default=None,
                        help="required unless --security-profile is given; no default")
        sp.add_argument("--security-profile", default=None)
        sp.add_argument("--security-execution", default=None, choices=["none", "sandboxed", "unrestricted", "any"])
        sp.add_argument("--security-json", default=None)
        sp.add_argument("-C", "--cwd", default=os.getcwd())
        sp.add_argument("-f", "--file")
        sp.add_argument("--export")
        sp.add_argument("--timeout", type=int, default=timeout_default, help="seconds (fleet-uniform units)")
        sp.add_argument("-t", "--tag", default=None)
        sp.add_argument("--dispatch-id", default=None, help="orchestrator dispatch id used for deterministic idempotency keys")
        sp.add_argument("--device")
        sp.add_argument("--json", action="store_true")
        sp.add_argument("-v", "--verbose", type=int, default=int(os.environ.get("CAPY_SUBAGENT_VERBOSITY", "0")),
                        choices=[0, 1, 2, 3], help="verbosity 0-3 (env CAPY_SUBAGENT_VERBOSITY)")

    sp = sub.add_parser("ephemeral")
    common(sp)
    sp.add_argument("prompt", nargs="?")
    sp.set_defaults(func=cmd_ephemeral)

    sp = sub.add_parser("new")
    common(sp)
    sp.add_argument("prompt", nargs="?")
    sp.add_argument("--force", action="store_true")
    sp.set_defaults(func=cmd_new)

    sp = sub.add_parser("continue")
    common(sp)
    sp.add_argument("prompt", nargs="?")
    sp.set_defaults(func=cmd_continue)

    sp = sub.add_parser("list")
    sp.set_defaults(func=cmd_list)

    sp = sub.add_parser("cleanup")
    sp.add_argument("target", nargs="?", help="exact managed thread id")
    sp.add_argument("-C", "--cwd")
    sp.add_argument("-t", "--tag", default=None)
    sp.add_argument("--all", "--all-managed", dest="all", action="store_true")
    sp.set_defaults(func=cmd_cleanup)

    sp = sub.add_parser("run", help="upsert: continue the pinned session for cwd+tag, or create it")
    common(sp)
    sp.add_argument("prompt", nargs="?")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("reset")
    sp.add_argument("-C", "--cwd", default=os.getcwd())
    sp.add_argument("-t", "--tag", default="default")
    sp.set_defaults(func=cmd_reset)

    sp = sub.add_parser("status")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("models")
    sp.add_argument("--json", action="store_true")  # contract: output is always JSON; accepted for uniformity
    sp.set_defaults(func=cmd_models)

    sp = sub.add_parser("quota")
    sp.add_argument("--json", action="store_true")  # contract: output is always JSON; accepted for uniformity
    sp.set_defaults(func=cmd_quota)

    sp = sub.add_parser("setup")
    sp.add_argument("--device")
    sp.add_argument("--project")
    sp.set_defaults(func=cmd_setup)

    args = ap.parse_args()
    globals()["_active_export_path"] = getattr(args, "export", None)  # cancel-file auto-derivation for stream_run
    args.func(args)


if __name__ == "__main__":
    main()
