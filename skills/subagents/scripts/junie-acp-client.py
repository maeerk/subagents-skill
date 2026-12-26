#!/usr/bin/env python3
"""
junie-acp-client.py - Zero-dependency ACP (Agent Client Protocol) client for JetBrains Junie.

Speaks JSON-RPC 2.0 over stdio (`junie --acp true`), supporting ephemeral and
persistent session lifecycles, graceful cancellation (`session/cancel`),
permission-mode mapping, live `junie list-models` catalog, and structured `--export`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import pathlib
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

try:
    import security_policy
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import security_policy

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

DEFAULT_MODEL = "junie-lite"
DEFAULT_EFFORT = "high"
DEFAULT_PERM = "auto"
QUOTA_EXIT = 75

# Permission mapping: unified subagents flags -> (skip_permissions, native_mode_hint)
PERMISSION_MAP: Dict[str, Tuple[bool, str]] = {
    "dangerous": (True, "bypass"),
    "bypass": (True, "bypass"),
    "yolo": (True, "bypass"),
    "agent-full-access": (True, "bypass"),
    "accept-edits": (False, "accept-edits"),
    "workspace-write": (False, "accept-edits"),
    "code": (False, "accept-edits"),
    "edit": (False, "accept-edits"),
    "smart": (True, "auto"),
    "auto": (True, "auto"),
    "ask": (False, "ask"),
    "plan": (False, "plan"),
    "read-only": (False, "read-only"),
    "readonly": (False, "read-only"),
}


def resolve_permission_mode(raw: str) -> Tuple[bool, str]:
    key = (raw or "").strip().lower()  # an explicit empty value must fail, not become auto
    if key not in PERMISSION_MAP:
        valid = ", ".join(sorted(PERMISSION_MAP))
        raise JunieAcpError(f"Invalid permission mode '{raw}'. Expected one of: {valid}")
    return PERMISSION_MAP[key]


class JunieAcpError(RuntimeError):
    """Raised when the Junie ACP server returns an error or exits unexpectedly."""


class JunieRpcError(JunieAcpError):
    """Raised when the Junie ACP server returns a JSON-RPC error response."""

    def __init__(self, method: str, code: Any, message: str) -> None:
        super().__init__(f"ACP {method} error ({code}): {message}")
        self.method = method
        self.code = code
        self.rpc_message = message


class CancelledError(RuntimeError):
    """Raised when execution is interrupted by SIGINT/SIGTERM or timeout."""


def resolve_junie_bin(explicit: Optional[str] = None) -> str:
    env_bin = (explicit or os.environ.get("JUNIE_BIN") or "").strip()
    if env_bin:
        found = shutil.which(env_bin)
        if found:
            return found
        p = pathlib.Path(env_bin).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        raise JunieAcpError(f"JUNIE_BIN='{env_bin}' does not exist or is not executable.")

    for name in ("junie", "junie.exe"):
        found = shutil.which(name)
        if found:
            return found

    for cand in (
        pathlib.Path.home() / ".local" / "bin" / "junie",
        pathlib.Path.home() / ".local" / "bin" / "junie.exe",
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    raise JunieAcpError("junie binary not found. Set JUNIE_BIN or install via https://junie.jetbrains.com/install.sh")


def resolve_state_dir() -> pathlib.Path:
    env_dir = (os.environ.get("JUNIE_SUBAGENT_STATE_DIR") or "").strip()
    base = pathlib.Path(env_dir).expanduser() if env_dir else (pathlib.Path.home() / ".cache" / "junie-subagent")
    return base / "sessions"


def canonical_cwd(cwd: Optional[str] = None) -> str:
    return str(pathlib.Path(cwd or os.getcwd()).resolve())


def sanitize_tag(tag: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (tag or "").strip()).strip("._-")
    return cleaned or "default"


def pin_path(state_dir: pathlib.Path, cwd_real: str, tag: str = "") -> pathlib.Path:
    h = hashlib.sha256(cwd_real.encode("utf-8")).hexdigest()[:16]
    suffix = f".{sanitize_tag(tag)}" if tag and tag != "default" else ""
    return state_dir / f"{h}{suffix}.json"


@contextlib.contextmanager
def _file_lock(lock_path: pathlib.Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            with contextlib.suppress(Exception):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def load_pin(state_dir: pathlib.Path, cwd_real: str, tag: str = "") -> Optional[Dict[str, Any]]:
    p = pin_path(state_dir, cwd_real, tag)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("sessionId") else None
    except Exception:
        return None


def save_pin(state_dir: pathlib.Path, cwd_real: str, tag: str, data: Dict[str, Any]) -> None:
    p = pin_path(state_dir, cwd_real, tag)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(p)


def remove_pin(state_dir: pathlib.Path, cwd_real: str, tag: str = "") -> bool:
    p = pin_path(state_dir, cwd_real, tag)
    if p.is_file():
        p.unlink()
        return True
    return False


def parse_model_spec(model_spec: str, explicit_effort: Optional[str]) -> Tuple[str, Optional[str]]:
    raw = (model_spec or DEFAULT_MODEL).strip()
    effort = (explicit_effort or "").strip() or None
    m = re.match(r"^(.+?)\[([^\]]+)\]$", raw)
    if m:
        raw = m.group(1).strip()
        if not effort:
            effort = m.group(2).strip()
    return raw, effort


def _run_capture(cmd: Sequence[str], timeout: int = 15) -> Tuple[int, str, str]:
    proc = subprocess.run(
        list(cmd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def fetch_models_payload(junie_bin: str) -> Dict[str, Any]:
    rc, out, err = _run_capture([junie_bin, "list-models"], timeout=20)
    combined = out if "{" in out else (out + "\n" + err)
    idx = combined.find("{")
    if rc != 0 or idx < 0:
        return {"provider": "junie", "source": "unavailable", "models": [], "error": (err or out).strip()}

    raw_json = combined[idx:]
    try:
        parsed = json.loads(raw_json)
    except Exception as exc:
        return {"provider": "junie", "source": "unavailable", "models": [], "error": str(exc)}

    models: List[Dict[str, Any]] = []
    for item in parsed.get("models") or []:
        mid = str(item.get("id") or "")
        if not mid:
            continue
        cost = "free" if mid == "junie-lite" else "subscription"
        models.append(
            {
                "id": mid,
                "displayName": item.get("displayName") or mid,
                "efforts": item.get("efforts") or [],
                "defaultEffort": item.get("defaultEffort"),
                "cost": cost,
                "default": bool(item.get("default")),
            }
        )
    return {
        "provider": "junie",
        "source": "live",
        "defaultModel": DEFAULT_MODEL,
        "upstreamDefault": parsed.get("default"),
        "defaultEffort": parsed.get("defaultEffort") or DEFAULT_EFFORT,
        "models": models,
    }


def is_auth_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "authentication is required" in msg or "unauthenticated" in msg or "unauthorized" in msg


def is_quota_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return any(tok in msg for tok in ("quota", "rate limit", "rate_limit", "429", "credit", "limit exceeded"))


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


class JunieAcpClient:
    """Minimal JSON-RPC 2.0 over stdio client for `junie --acp true`."""

    def __init__(
        self,
        junie_bin: str,
        *,
        cwd: str,
        perm_mode: str = DEFAULT_PERM,
        verbosity: int = 0,
        stream_text: bool = False,
        auth_token: str = "",
    ) -> None:
        self.junie_bin = junie_bin
        self.cwd = cwd
        self.perm_mode = (perm_mode or "").lower().strip()
        self.skip_permissions, self.native_mode = resolve_permission_mode(self.perm_mode)
        self.verbosity = verbosity
        self.stream_text = stream_text
        self.auth_token = auth_token

        self.proc: Optional[subprocess.Popen[str]] = None
        self._next_id = 1
        self._write_lock = threading.Lock()
        self._pending: Dict[int, "queue.Queue[Dict[str, Any]]"] = {}
        self._reader_thread: Optional[threading.Thread] = None
        self._stderr_thread: Optional[threading.Thread] = None
        self._stderr_lines: List[str] = []

        self.cancel_requested = threading.Event()
        self.active_session_id: Optional[str] = None
        self.agent_capabilities: Dict[str, Any] = {}
        self.agent_info: Dict[str, Any] = {}

        self._in_prompt = False
        self.text_chunks: List[str] = []
        self.thought_chunks: List[str] = []
        self.tool_calls: Dict[str, Dict[str, Any]] = {}
        self._last_tool_log: Dict[str, Tuple[str, str]] = {}
        self.latest_usage: Dict[str, Any] = {}

    def start(self) -> None:
        cmd = [self.junie_bin, "--acp", "true", "--skip-update-check", "-p", self.cwd]
        if self.auth_token:
            cmd.extend(["--auth", self.auth_token])
        if self.verbosity >= 3 or os.environ.get("JUNIE_ACP_LOG") == "1":
            cmd.extend(["--acp-logging", "true"])

        self.proc = subprocess.Popen(
            cmd,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._reader_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._reader_thread.start()
        self._stderr_thread.start()

    def close_process(self) -> None:
        if not self.proc:
            return
        with contextlib.suppress(Exception):
            if self.proc.stdin:
                self.proc.stdin.close()
        if self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.terminate()
                self.proc.wait(timeout=3)
        if self.proc.poll() is None:
            with contextlib.suppress(Exception):
                self.proc.kill()
                self.proc.wait(timeout=2)

    def _send(self, payload: Dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise JunieAcpError("Junie ACP process is not running.")
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._write_lock:
            self.proc.stdin.write(line)
            self.proc.stdin.flush()

    def _read_stderr(self) -> None:
        if not self.proc or not self.proc.stderr:
            return
        for line in self.proc.stderr:
            s = line.rstrip("\r\n")
            if s:
                self._stderr_lines.append(s)
                if self.verbosity >= 2:
                    sys.stderr.write(f"[junie] {s}\n")
                    sys.stderr.flush()

    def _read_stdout(self) -> None:
        if not self.proc or not self.proc.stdout:
            return
        for line in self.proc.stdout:
            s = line.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except Exception:
                continue
            if "id" in msg and ("result" in msg or "error" in msg):
                q = self._pending.get(int(msg["id"]))
                if q is not None:
                    q.put(msg)
            elif "id" in msg and "method" in msg:
                self._handle_server_request(msg)
            elif "method" in msg:
                self._handle_notification(msg)

        # Unblock any pending waiters if stdout closes unexpectedly
        for q in list(self._pending.values()):
            q.put({"error": {"code": -32000, "message": "Junie ACP stream closed unexpectedly."}})

    def request(self, method: str, params: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        req_id = self._next_id
        self._next_id += 1
        q: "queue.Queue[Dict[str, Any]]" = queue.Queue()
        self._pending[req_id] = q
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            deadline = time.monotonic() + timeout
            while True:
                if self.cancel_requested.is_set() and method == "session/prompt":
                    with contextlib.suppress(Exception):
                        if self.active_session_id:
                            self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.active_session_id}})
                    raise CancelledError("Execution cancelled.")
                rem = min(0.25, max(0.01, deadline - time.monotonic()))
                try:
                    msg = q.get(timeout=rem)
                    break
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        raise JunieAcpError(f"Timed out waiting for ACP {method} ({timeout}s)")
            if "error" in msg and msg["error"] is not None:
                err = msg["error"]
                raise JunieRpcError(method, err.get("code"), str(err.get("message") or err))
            res = msg.get("result")
            return res if isinstance(res, dict) else {}
        finally:
            self._pending.pop(req_id, None)

    def _handle_server_request(self, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}
        if method == "session/request_permission":
            chosen = self._select_permission_option(params)
            result: Dict[str, Any] = (
                {"outcome": {"outcome": "selected", "optionId": chosen}}
                if chosen is not None
                else {"outcome": {"outcome": "cancelled"}}
            )
            self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
            return
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            }
        )

    def _select_permission_option(self, params: Dict[str, Any]) -> Optional[str]:
        options = params.get("options") or []
        if not options or self.cancel_requested.is_set():
            return None
        tc = params.get("toolCall") or {}
        kind = str(tc.get("kind") or tc.get("name") or "").lower()
        allow = self.skip_permissions or (self.native_mode == "accept-edits" and kind == "edit")
        preferred = ("allow_always", "allow_once") if allow else ("reject_once", "reject_always")
        for wanted in preferred:
            for opt in options:
                if opt.get("kind") == wanted and opt.get("optionId"):
                    return str(opt["optionId"])
        return None

    def _handle_notification(self, msg: Dict[str, Any]) -> None:
        if msg.get("method") != "session/update" or not self._in_prompt:
            return
        update = (msg.get("params") or {}).get("update") or {}
        kind = str(update.get("sessionUpdate") or "")
        if kind == "agent_message_chunk":
            text = str((update.get("content") or {}).get("text") or "")
            if text:
                self.text_chunks.append(text)
                if self.stream_text:
                    sys.stdout.write(text)
                    sys.stdout.flush()
        elif kind == "agent_thought_chunk":
            text = str((update.get("content") or {}).get("text") or "")
            if text:
                self.thought_chunks.append(text)
                if self.verbosity >= 2:
                    sys.stderr.write(text)
                    sys.stderr.flush()
        elif kind in ("tool_call", "tool_call_update"):
            tc_id = str(update.get("toolCallId") or f"tc-{len(self.tool_calls)}")
            entry = self.tool_calls.setdefault(tc_id, {"toolCallId": tc_id})
            for k in ("title", "kind", "name", "status", "locations"):
                if update.get(k) is not None:
                    entry[k] = update.get(k)
            if self.verbosity >= 1:
                title = str(entry.get("title") or entry.get("name") or entry.get("kind") or tc_id)
                status = str(entry.get("status") or "running")
                if self._last_tool_log.get(tc_id) != (title, status):
                    self._last_tool_log[tc_id] = (title, status)
                    sys.stderr.write(f"[tool:{status}] {title}\n")
                    sys.stderr.flush()
        elif kind == "usage_update":
            self.latest_usage = dict(update)

    def initialize(self) -> Dict[str, Any]:
        res = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "junie-subagent-acp", "version": "1.0.0"},
            },
            timeout=20.0,
        )
        self.agent_capabilities = res.get("agentCapabilities") or {}
        self.agent_info = res.get("agentInfo") or {}
        return res

    def new_session(self, add_dirs: Sequence[str] = ()) -> str:
        params: Dict[str, Any] = {"cwd": self.cwd, "mcpServers": []}
        if add_dirs:
            params["additionalDirectories"] = [canonical_cwd(d) for d in add_dirs]
        res = self.request("session/new", params, timeout=30.0)
        sid = str(res.get("sessionId") or "")
        if not sid:
            raise JunieAcpError("ACP session/new did not return a sessionId.")
        self.active_session_id = sid
        return sid

    def resume_or_load_session(self, sid: str) -> str:
        params = {"sessionId": sid, "cwd": self.cwd, "mcpServers": []}
        try:
            self.request("session/resume", params, timeout=30.0)
        except JunieRpcError:
            self.request("session/load", params, timeout=30.0)
        self.active_session_id = sid
        return sid

    def configure_session(self, sid: str, model_id: str, effort: Optional[str]) -> None:
        if model_id:
            with contextlib.suppress(JunieRpcError):
                self.request("session/set_model", {"sessionId": sid, "modelId": model_id}, timeout=15.0)
        if effort:
            with contextlib.suppress(JunieRpcError):
                self.request(
                    "session/set_config_option",
                    {"sessionId": sid, "configId": "reasoning_effort", "value": effort},
                    timeout=15.0,
                )

    def prompt(self, sid: str, text: str, timeout: float = 600.0) -> Dict[str, Any]:
        self._in_prompt = True
        try:
            return self.request(
                "session/prompt",
                {"sessionId": sid, "prompt": [{"type": "text", "text": text}]},
                timeout=timeout,
            )
        finally:
            self._in_prompt = False

    def cleanup_session(self, sid: str) -> None:
        with contextlib.suppress(Exception):
            self.request("session/close", {"sessionId": sid}, timeout=5.0)
        with contextlib.suppress(Exception):
            self.request("session/delete", {"sessionId": sid}, timeout=5.0)


def read_brief(positional: Sequence[str], file_path: Optional[str]) -> str:
    if file_path and file_path != "-":
        return pathlib.Path(file_path).read_text(encoding="utf-8")
    if file_path == "-" or (len(positional) == 1 and positional[0] == "-"):
        return sys.stdin.read()
    if positional:
        return " ".join(positional)
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise JunieAcpError("No prompt provided (pass positional text, -f file, or stdin).")


def make_export(
    *,
    sid: Optional[str],
    exit_code: int,
    is_error: bool,
    text: str,
    thoughts: List[str],
    tool_calls: List[Dict[str, Any]],
    usage: Dict[str, Any],
    duration_ms: int,
    model: str,
    effort: Optional[str],
    stop_reason: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "sessionId": sid,
        "exitCode": exit_code,
        "stopReason": stop_reason,
        "isError": is_error,
        "interrupted": exit_code in (124, 130) or None,
        "text": text,
        "thoughts": thoughts,
        "toolCalls": tool_calls,
        "usage": usage,
        "costUSD": 0.0,
        "durationMs": duration_ms,
        "numTurns": 1,
        "model": model,
        "effort": effort,
        "provider": "junie",
    }


def write_export(pathspec: Optional[str], payload: Dict[str, Any]) -> None:
    if not pathspec:
        return
    p = pathlib.Path(pathspec)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def probe_auth_status(junie_bin: str, cwd: str, auth_token: str = "") -> Dict[str, Any]:
    client = JunieAcpClient(junie_bin, cwd=cwd, auth_token=auth_token)
    try:
        client.start()
        init = client.initialize()
        try:
            sid = client.new_session()
            client.cleanup_session(sid)
            return {
                "authenticated": True,
                "agentInfo": init.get("agentInfo") or {},
                "authMethods": init.get("authMethods") or [],
            }
        except JunieRpcError as exc:
            return {
                "authenticated": False,
                "error": str(exc),
                "agentInfo": init.get("agentInfo") or {},
                "authMethods": init.get("authMethods") or [],
            }
    finally:
        client.close_process()


def cmd_models(junie_bin: str) -> int:
    print(json.dumps(fetch_models_payload(junie_bin), indent=2))
    return 0


def cmd_quota(junie_bin: str, cwd: str, json_out: bool, auth_token: str = "") -> int:
    probe = probe_auth_status(junie_bin, cwd, auth_token=auth_token)
    payload = {
        "provider": "junie",
        "available": bool(probe.get("authenticated")),
        "authenticated": bool(probe.get("authenticated")),
        "defaultModel": DEFAULT_MODEL,
        "windows": [],
        "note": (
            "Junie authenticated (junie-lite available)"
            if probe.get("authenticated")
            else "Junie authentication required — run `junie` to sign in with JetBrains account"
        ),
    }
    if probe.get("error"):
        payload["error"] = probe["error"]
    if json_out:
        print(json.dumps(payload, indent=2))
    else:
        print(f"junie: available={payload['available']} default={DEFAULT_MODEL} ({payload['note']})")
    return 0


def cmd_status(junie_bin: str, cwd: str, json_out: bool, auth_token: str = "") -> int:
    rc, ver_out, _ = _run_capture([junie_bin, "--version"], timeout=10)
    version = ver_out.strip().splitlines()[-1] if rc == 0 and ver_out.strip() else "unknown"
    probe = probe_auth_status(junie_bin, cwd, auth_token=auth_token)
    payload = {
        "provider": "junie",
        "binary": junie_bin,
        "version": version,
        "authenticated": bool(probe.get("authenticated")),
        "ready": bool(probe.get("authenticated")),
        "defaultModel": DEFAULT_MODEL,
        "agentInfo": probe.get("agentInfo") or {},
        "authMethods": probe.get("authMethods") or [],
    }
    if probe.get("error"):
        payload["error"] = probe["error"]
    if json_out:
        print(json.dumps(payload, indent=2))
    else:
        print(f"junie ({version}) binary={junie_bin} authenticated={payload['authenticated']}")
    return 0 if payload["ready"] else 1


def execute_turn(
    *,
    mode: str,
    junie_bin: str,
    state_dir: pathlib.Path,
    cwd: str,
    tag: str,
    model_id: str,
    effort: Optional[str],
    perm: str,
    verbosity: int,
    prompt_text: str,
    add_dirs: Sequence[str],
    timeout: float,
    json_out: bool,
    export_path: Optional[str],
    force: bool,
    auth_token: str,
    security_resolution: Optional[Dict[str, Any]] = None,
) -> int:
    pin = load_pin(state_dir, cwd, tag) if mode in ("new", "continue", "run") else None
    if mode == "new" and pin and not force:
        raise JunieAcpError(f"Workspace already has pinned session {pin['sessionId']} — use continue, or --force.")
    if mode == "continue" and not pin:
        raise JunieAcpError(f"No pinned session for {cwd} tag '{tag}' — run `new` first.")

    client = JunieAcpClient(
        junie_bin,
        cwd=cwd,
        perm_mode=perm,
        verbosity=verbosity,
        stream_text=not json_out,
        auth_token=auth_token,
    )

    def _on_sig(signum: int, _frame: Any) -> None:
        client.cancel_requested.set()
        raise CancelledError(f"Interrupted by signal {signum}")

    disarm_cancel = _start_cancel_file_watcher(_cancel_file_for(export_path), lambda: client.cancel_requested.set())
    prev_int = signal.signal(signal.SIGINT, _on_sig)
    prev_term = signal.signal(signal.SIGTERM, _on_sig)

    t0 = time.monotonic()
    sid: Optional[str] = None
    prompt_res: Dict[str, Any] = {}
    exit_code = 0
    is_error = False
    err_msg = ""

    try:
        client.start()
        client.initialize()

        if mode in ("continue", "run") and pin:
            sid = client.resume_or_load_session(str(pin["sessionId"]))
        else:
            sid = client.new_session(add_dirs=add_dirs)
            if mode in ("new", "run"):
                save_pin(
                    state_dir,
                    cwd,
                    tag,
                    {
                        "sessionId": sid,
                        "managed": True,
                        "cwd": cwd,
                        "tag": tag or "default",
                        "model": model_id,
                        "effort": effort,
                        "createdAt": time.time(),
                    },
                )

        client.configure_session(sid, model_id, effort)
        prompt_res = client.prompt(sid, prompt_text, timeout=timeout)

    except CancelledError as exc:
        is_error = True
        err_msg = str(exc)
        exit_code = 130
    except Exception as exc:
        is_error = True
        err_msg = str(exc)
        if is_quota_error(exc):
            exit_code = QUOTA_EXIT
        elif "Timed out waiting for ACP" in err_msg:
            exit_code = 124  # GNU timeout convention — closeout/telemetry can distinguish time-outs from crashes
        else:
            exit_code = 1
    finally:
        disarm_cancel()
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if mode == "ephemeral" and sid:
            client.cleanup_session(sid)
        client.close_process()

    duration_ms = int((time.monotonic() - t0) * 1000)
    full_text = "".join(client.text_chunks)
    if is_error and err_msg:
        sys.stderr.write(f"Error: junie {model_id}: {err_msg}\n")

    payload = make_export(
        sid=sid,
        exit_code=exit_code,
        is_error=is_error,
        text=full_text,
        thoughts=client.thought_chunks,
        tool_calls=list(client.tool_calls.values()),
        usage=client.latest_usage,
        duration_ms=duration_ms,
        model=model_id,
        effort=effort,
        stop_reason=prompt_res.get("stopReason"),
    )
    security_policy.attach_security(payload, security_resolution, legacy_permission=perm)
    write_export(export_path, payload)

    if json_out:
        print(json.dumps(payload, indent=2))
    elif full_text and not full_text.endswith("\n"):
        sys.stdout.write("\n")
        sys.stdout.flush()

    return exit_code


def parse_cli(argv: Sequence[str]) -> Tuple[str, Dict[str, Any], List[str]]:
    opts: Dict[str, Any] = {
        "model": os.environ.get("JUNIE_SUBAGENT_MODEL", DEFAULT_MODEL),
        "effort": os.environ.get("JUNIE_SUBAGENT_EFFORT") or DEFAULT_EFFORT,
        "perm": None,
        "security_profile": None,
        "security_execution": None,
        "security_json": None,
        "security_resolution": None,
        "tag": "",
        "file": None,
        "cwd": None,
        "verbosity": int(os.environ.get("JUNIE_VERBOSITY", "0") or 0),
        "json": False,
        "export": None,
        "add_dirs": [],
        "timeout": float(os.environ.get("JUNIE_SUBAGENT_TIMEOUT", "600") or 600),
        "force": False,
        "all": False,
        "auth": os.environ.get("JUNIE_AUTH_TOKEN", ""),
    }
    subcmd = "ephemeral"
    pos: List[str] = []
    known = {"ephemeral", "new", "continue", "run", "send", "status", "quota", "models", "list", "ls", "cleanup", "reset"}
    it = iter(argv)
    first = True
    for tok in it:
        if first and tok in known:
            subcmd = tok
            first = False
            continue
        first = False
        if tok in ("-h", "--help"):
            return "help", opts, []
        if tok in ("-m", "--model"):
            opts["model"] = next(it, "")
        elif tok.startswith("--model="):
            opts["model"] = tok.split("=", 1)[1]
        elif tok in ("-E", "--effort"):
            opts["effort"] = next(it, "")
        elif tok.startswith("--effort="):
            opts["effort"] = tok.split("=", 1)[1]
        elif tok in ("-p", "--permission", "--permission-mode", "--perm"):
            value = next(it, None)
            if value is None:
                raise JunieAcpError(f"{tok} requires a permission mode.")
            opts["perm"] = value
        elif tok.startswith("--permission-mode=") or tok.startswith("--permission="):
            opts["perm"] = tok.split("=", 1)[1]
        elif tok == "--security-profile":
            opts["security_profile"] = next(it, "")
        elif tok.startswith("--security-profile="):
            opts["security_profile"] = tok.split("=", 1)[1]
        elif tok == "--security-execution":
            opts["security_execution"] = next(it, "")
        elif tok.startswith("--security-execution="):
            opts["security_execution"] = tok.split("=", 1)[1]
        elif tok == "--security-json":
            opts["security_json"] = next(it, "")
        elif tok.startswith("--security-json="):
            opts["security_json"] = tok.split("=", 1)[1]
        elif tok in ("-t", "--tag"):
            opts["tag"] = next(it, "")
        elif tok.startswith("--tag="):
            opts["tag"] = tok.split("=", 1)[1]
        elif tok in ("-f", "--file"):
            opts["file"] = next(it, "")
        elif tok.startswith("--file="):
            opts["file"] = tok.split("=", 1)[1]
        elif tok in ("-C", "--cwd"):
            opts["cwd"] = next(it, "")
        elif tok.startswith("--cwd="):
            opts["cwd"] = tok.split("=", 1)[1]
        elif tok in ("-v", "--verbosity"):
            opts["verbosity"] = int(next(it, "1"))
        elif tok.startswith("--verbosity="):
            opts["verbosity"] = int(tok.split("=", 1)[1])
        elif tok == "--json":
            opts["json"] = True
        elif tok == "--export":
            opts["export"] = next(it, "")
        elif tok.startswith("--export="):
            opts["export"] = tok.split("=", 1)[1]
        elif tok == "--add-dir":
            opts["add_dirs"].append(next(it, ""))
        elif tok == "--timeout":
            opts["timeout"] = float(next(it, "600"))
        elif tok.startswith("--timeout="):
            opts["timeout"] = float(tok.split("=", 1)[1])
        elif tok == "--force":
            opts["force"] = True
        elif tok == "--all":
            opts["all"] = True
        elif tok in ("-a", "--auth"):
            opts["auth"] = next(it, "")
        else:
            pos.append(tok)
    if subcmd == "send":
        subcmd = "continue"
    if subcmd == "ls":
        subcmd = "list"
    # Safety: an unknown first token silently becomes prompt text, so a typo of a
    # read-only command (e.g. `statsu` for `status`) launches an agent turn that
    # can edit files. Reject bare first tokens that look like a mistyped subcommand.
    if pos and subcmd == "ephemeral" and argv and not argv[0].startswith("-"):
        first_tok = argv[0]
        if first_tok not in known and first_tok == pos[0] and len(pos) >= 1:
            def _lev(a: str, b: str) -> int:
                if abs(len(a) - len(b)) > 2:
                    return 3
                prev = list(range(len(b) + 1))
                for i, ca in enumerate(a, 1):
                    cur = [i]
                    for j, cb in enumerate(b, 1):
                        cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
                    prev = cur
                return prev[-1]
            close = sorted(known, key=lambda k: _lev(first_tok.lower(), k))
            if close and _lev(first_tok.lower(), close[0]) <= 2 and first_tok.lower() not in ("run",):
                raise JunieAcpError(
                    f"Unknown command '{first_tok}' — did you mean '{close[0]}'? "
                    f"(If this is really your prompt, use the explicit subcommand: ephemeral '{first_tok} …')"
                )
    if subcmd in ("ephemeral", "new", "continue", "run"):
        try:
            sec_res, perm = security_policy.resolve_adapter_security(
                "junie",
                permission_mode=opts.get("perm"),
                security_profile=opts.get("security_profile"),
                security_execution=opts.get("security_execution"),
                security_json=opts.get("security_json"),
                cwd=opts.get("cwd") or os.getcwd(),
            )
        except security_policy.SecurityPolicyError as exc:
            raise JunieAcpError(str(exc)) from exc
        opts["security_resolution"] = sec_res
        opts["perm"] = perm
        resolve_permission_mode(opts["perm"])
    return subcmd, opts, pos


def show_help() -> None:
    print(
        f"""junie-runner - ACP-backed runner for JetBrains Junie ({DEFAULT_MODEL} default)

Usage:
  junie-runner.sh <ephemeral|new|continue|run> [options] [prompt | -f file | -]
  junie-runner.sh <status|quota|models|list|cleanup|reset> [options]

Options:
  -m, --model <id[effort]>   Model id (default: {DEFAULT_MODEL})
  -E, --effort <level>       Effort: minimal|low|medium|high|xhigh|max
  -p, --permission-mode <m>  auto|accept-edits|dangerous|read-only|plan (required unless
                             --security-profile is given; no default)
      --security-profile <p> read-only|workspace-write|strict-review|unrestricted
  -t, --tag <name>           Session pin tag for persistent workspaces
  -f, --file <path>          Read prompt from file (or '-' for stdin)
  -C, --cwd <dir>            Workspace directory
  -v, --verbosity <0-3>      Stream tool calls (1) / thoughts (2) to stderr
      --json                 Emit JSON payload on stdout
      --export[=path]        Write telemetry export JSON
      --timeout <sec>        Prompt timeout in seconds (default: 600)
  -a, --auth <token>         Junie CLI auth token (or JUNIE_AUTH_TOKEN)
"""
    )


def main(argv: Sequence[str]) -> int:
    subcmd, opts, pos = parse_cli(argv)
    if subcmd == "help":
        show_help()
        return 0

    junie_bin = resolve_junie_bin()
    cwd = canonical_cwd(opts["cwd"])
    state_dir = resolve_state_dir()

    if subcmd == "models":
        return cmd_models(junie_bin)
    if subcmd == "quota":
        return cmd_quota(junie_bin, cwd, opts["json"], auth_token=opts["auth"])
    if subcmd == "status":
        return cmd_status(junie_bin, cwd, opts["json"], auth_token=opts["auth"])
    if subcmd == "list":
        rows = []
        if state_dir.is_dir():
            for f in sorted(state_dir.glob("*.json")):
                with contextlib.suppress(Exception):
                    rows.append(json.loads(f.read_text(encoding="utf-8")))
        print(json.dumps(rows, indent=2))
        return 0
    if subcmd == "reset":
        removed = remove_pin(state_dir, cwd, opts["tag"])
        print(json.dumps({"reset": removed, "cwd": cwd, "tag": opts["tag"] or "default"}))
        return 0
    if subcmd == "cleanup":
        removed: List[str] = []
        if opts["all"] and state_dir.is_dir():
            for f in sorted(state_dir.glob("*.json")):
                f.unlink()
                removed.append(f.name)
        elif remove_pin(state_dir, cwd, opts["tag"]):
            removed.append(pin_path(state_dir, cwd, opts["tag"]).name)
        print(json.dumps({"cleaned": removed}))
        return 0

    model_id, effort = parse_model_spec(opts["model"], opts["effort"])
    prompt_text = read_brief(pos, opts["file"])
    return execute_turn(
        mode=subcmd,
        junie_bin=junie_bin,
        state_dir=state_dir,
        cwd=cwd,
        tag=opts["tag"],
        model_id=model_id,
        effort=effort,
        perm=opts["perm"],
        verbosity=opts["verbosity"],
        prompt_text=prompt_text,
        add_dirs=opts["add_dirs"],
        timeout=opts["timeout"],
        json_out=opts["json"],
        export_path=opts["export"],
        force=opts["force"],
        auth_token=opts["auth"],
        security_resolution=opts.get("security_resolution"),
    )


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except JunieAcpError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(1)
