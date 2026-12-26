#!/usr/bin/env python3
"""
codex-client.py - Zero-dependency native client for OpenAI Codex (`codex app-server --stdio`).

Talks directly to the Rust `codex app-server` over stdio JSON-RPC 2.0 (no Node.js / npm
wrapper required), supporting ChatGPT subscription auth (`codex login --device-auth`) and
API keys, zero-disk ephemeral one-shot turns, persistent multi-turn sessions with real
`thread/delete` cleanup, graceful cancellation (`turn/interrupt`), permission/sandbox and
reasoning-effort mapping, and structured JSON output.
"""

from __future__ import annotations

import collections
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
import tempfile
import threading
import time
from typing import Any, Iterator

try:
    import security_policy
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import security_policy

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None  # type: ignore[assignment]


DEFAULT_MODEL = "gpt-6-luna"
DEFAULT_EFFORT = "medium"
DEFAULT_PERMISSION_MODE = "auto"

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
BRACKET_EFFORT_RE = re.compile(r"^(.+)\[([A-Za-z0-9][A-Za-z0-9_-]{0,31})\]$")

THREAD_LIST_SOURCE_KINDS = ["cli", "vscode", "exec", "appServer"]

# Maps CLI --permission-mode values (including devin-subagent aliases) to:
#   (sandbox_mode, approval_policy, approvals_reviewer, collaboration_mode)
PERMISSION_MODE_MAP: dict[str, tuple[str, str, str, str]] = {
    "agent-full-access": ("danger-full-access", "never", "user", "default"),
    "full-access": ("danger-full-access", "never", "user", "default"),
    "dangerous": ("danger-full-access", "never", "user", "default"),
    "bypass": ("danger-full-access", "never", "user", "default"),
    "workspace-write": ("workspace-write", "never", "user", "default"),
    "accept-edits": ("workspace-write", "never", "user", "default"),
    "code": ("workspace-write", "never", "user", "default"),
    "agent": ("workspace-write", "on-request", "auto_review", "default"),
    "auto-review": ("workspace-write", "on-request", "auto_review", "default"),
    "smart": ("workspace-write", "on-request", "auto_review", "default"),
    "read-only": ("read-only", "never", "user", "default"),
    "readonly": ("read-only", "never", "user", "default"),
    "ask": ("read-only", "never", "user", "default"),
    "auto": ("read-only", "never", "user", "default"),
    "plan": ("read-only", "never", "user", "plan"),
}


class CodexClientError(RuntimeError):
    """Raised when `codex app-server` returns an error or exits unexpectedly."""


class CodexRpcError(CodexClientError):
    """Raised when `codex app-server` returns a JSON-RPC error response."""

    def __init__(self, method: str, code: Any, message: str) -> None:
        super().__init__(f"Codex {method} error ({code}): {message}")
        self.method = method
        self.code = code
        self.rpc_message = message


class CancelledError(RuntimeError):
    """Raised when execution is interrupted by SIGINT/SIGTERM or turn cancellation."""


def _native_beside_launcher(path: str) -> str | None:
    """The npm package's native binary, when `path` is its Node launcher script.

    `npm i -g @openai/codex` puts a `#!/usr/bin/env node` script on PATH and the real
    Rust binary under `<pkg>/node_modules/@openai/codex-<platform>/vendor/*/bin/codex`.
    Running the launcher needs a working `node`; running the binary does not, so a
    broken or missing Node (`env: node: No such file or directory`) cannot take the
    app-server — and with it quota reads — down.
    """
    try:
        real = pathlib.Path(path).resolve()
        with open(real, "rb") as fh:
            first = fh.readline(200)
    except OSError:
        return None
    if not (first.startswith(b"#!") and b"node" in first):
        return None
    pkg = real.parent.parent  # <pkg>/bin/codex.js -> <pkg>
    for cand in sorted(pkg.glob("node_modules/@openai/codex-*/vendor/*/bin/codex")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def resolve_codex_bin(explicit_path: str | None = None) -> str:
    """Resolve the native `codex` CLI executable (never its Node launcher if avoidable)."""
    found = _resolve_codex_launcher(explicit_path)
    return _native_beside_launcher(found) or found


def _resolve_codex_launcher(explicit_path: str | None = None) -> str:
    for raw in (explicit_path, os.environ.get("CODEX_BIN"), os.environ.get("CODEX_PATH")):
        cand_str = (raw or "").strip()
        if not cand_str:
            continue
        found_env = shutil.which(cand_str)
        if found_env:
            return found_env
        cand_path = pathlib.Path(cand_str)
        if cand_path.is_file() and os.access(cand_path, os.X_OK):
            return str(cand_path)
        raise CodexClientError(f"Configured codex binary '{cand_str}' does not exist or is not executable.")

    for name in ("codex", "codex.exe", "codex.cmd"):
        found = shutil.which(name)
        if found:
            return found

    candidates = [
        pathlib.Path("/usr/local/bin/codex"),
        pathlib.Path("/opt/homebrew/bin/codex"),
        pathlib.Path.home() / ".local" / "bin" / "codex",
        pathlib.Path.home() / ".cargo" / "bin" / "codex",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(pathlib.Path(appdata) / "npm" / "codex.cmd")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(pathlib.Path(local_appdata) / "Programs" / "codex" / "codex.exe")

    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    raise CodexClientError(
        "codex binary not found. Ensure 'codex' is in PATH or set CODEX_BIN."
    )


def resolve_state_dir() -> pathlib.Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return pathlib.Path(xdg_cache) / "codex-subagent" / "sessions"
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        return pathlib.Path(local_app_data) / "codex-subagent" / "sessions"
    return pathlib.Path.home() / ".cache" / "codex-subagent" / "sessions"


def canonical_cwd(cwd: str | None = None) -> str:
    path = pathlib.Path(cwd) if cwd else pathlib.Path.cwd()
    return os.path.realpath(str(path))


def _path_identity(path_value: str) -> str:
    try:
        value = os.path.realpath(path_value)
    except (OSError, ValueError):
        value = path_value
    value = value.replace("\\", "/") if os.name == "nt" else value
    while len(value) > 1 and value.endswith("/"):
        value = value[:-1]
    return value.lower() if os.name == "nt" else value


def workspace_hash(cwd_real: str) -> str:
    norm = cwd_real.replace("\\", "/").lower() if os.name == "nt" else cwd_real
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def sanitize_tag(tag: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in tag)


def session_file_for_cwd(state_dir: pathlib.Path, cwd_real: str, tag: str = "") -> pathlib.Path:
    override = (os.environ.get("CODEX_SUBAGENT_SESSION_FILE") or "").strip()
    if override and not tag:
        return pathlib.Path(override)
    whash = workspace_hash(cwd_real)
    if tag:
        return state_dir / f"{whash}__{sanitize_tag(tag)}.id"
    return state_dir / f"{whash}.id"


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _file_lock(lock_path: pathlib.Path) -> Iterator[None]:
    """Cross-platform best-effort exclusive file lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is not None:
        with lock_path.open("a+b") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        with lock_path.open("a+b") as fh:
            if lock_path.stat().st_size == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        return
    yield


@contextlib.contextmanager
def _state_lock(state_dir: pathlib.Path) -> Iterator[None]:
    state_dir.mkdir(parents=True, exist_ok=True)
    with _file_lock(state_dir / ".state.lock"):
        yield


def register_managed_session(state_dir: pathlib.Path, sid: str) -> None:
    if not sid:
        return
    with _state_lock(state_dir):
        managed_file = state_dir / "managed_sessions.list"
        lines: list[str] = []
        if managed_file.is_file():
            lines = [
                line.strip()
                for line in managed_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        if sid not in lines:
            lines.append(sid)
            _atomic_write_text(managed_file, "\n".join(lines) + "\n")


def unregister_managed_session(state_dir: pathlib.Path, sid: str) -> None:
    if not sid:
        return
    with _state_lock(state_dir):
        managed_file = state_dir / "managed_sessions.list"
        if not managed_file.is_file():
            return
        lines = [
            line.strip()
            for line in managed_file.read_text(encoding="utf-8").splitlines()
            if line.strip() and line.strip() != sid
        ]
        if lines:
            _atomic_write_text(managed_file, "\n".join(lines) + "\n")
        else:
            managed_file.unlink(missing_ok=True)


def read_managed_sessions(state_dir: pathlib.Path) -> list[str]:
    managed_file = state_dir / "managed_sessions.list"
    try:
        with _state_lock(state_dir):
            if not managed_file.is_file():
                return []
            return [
                line.strip()
                for line in managed_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
    except OSError:
        return []


def session_is_managed(state_dir: pathlib.Path, sid: str) -> bool:
    return bool(sid) and sid in read_managed_sessions(state_dir)


def clear_matching_pins(state_dir: pathlib.Path, sid: str) -> None:
    with _state_lock(state_dir):
        if state_dir.is_dir():
            for pin_file in state_dir.glob("*.id"):
                try:
                    if pin_file.read_text(encoding="utf-8").strip() == sid:
                        pin_file.unlink(missing_ok=True)
                except OSError:
                    pass
    override = (os.environ.get("CODEX_SUBAGENT_SESSION_FILE") or "").strip()
    if override:
        ov_path = pathlib.Path(override)
        if ov_path.is_file():
            try:
                if ov_path.read_text(encoding="utf-8").strip() == sid:
                    ov_path.unlink(missing_ok=True)
            except OSError:
                pass


def split_model_and_effort(
    model_spec: str,
    effort_spec: str | None,
    available_models: set[str] | None = None,
) -> tuple[str, str | None]:
    """Parse `model[effort]` or `model-effort` shorthands alongside explicit `--effort`."""
    raw = model_spec.strip()
    inferred_effort: str | None = None

    m = BRACKET_EFFORT_RE.match(raw)
    if m:
        raw = m.group(1)
        inferred_effort = m.group(2).lower()
    elif not available_models or raw not in available_models:
        if available_models:
            candidate, sep, suffix = raw.rpartition("-")
            if sep and candidate in available_models and EFFORT_VALUE_RE.match(suffix):
                raw = candidate
                inferred_effort = suffix.lower()
        if inferred_effort is None:
            for lvl in EFFORT_LEVELS:
                suffix = f"-{lvl}"
                if raw.endswith(suffix):
                    candidate = raw[: -len(suffix)]
                    if not available_models or candidate in available_models:
                        raw = candidate
                        inferred_effort = lvl
                        break

    final_effort = effort_spec or inferred_effort
    return raw, final_effort


def build_sandbox_policy(sandbox_mode: str, cwd: str) -> dict[str, Any]:
    if sandbox_mode == "danger-full-access":
        return {"type": "dangerFullAccess"}
    if sandbox_mode == "workspace-write":
        return {
            "type": "workspaceWrite",
            "writableRoots": [cwd],
            "networkAccess": False,
            "excludeTmpdirEnvVar": False,
            "excludeSlashTmp": False,
        }
    return {"type": "readOnly", "networkAccess": False}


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


class CodexAppServerClient:
    """JSON-RPC 2.0 stdio client for native `codex app-server`."""

    def __init__(
        self,
        codex_bin: str,
        process_model: str = "in-process",
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        verbosity: int = 0,
        stream_text: bool = True,
    ) -> None:
        self.codex_bin = codex_bin
        self.process_model = process_model
        (
            self.sandbox_mode,
            self.approval_policy,
            self.approvals_reviewer,
            self.collaboration_mode,
        ) = PERMISSION_MODE_MAP[permission_mode]
        self.verbosity = verbosity
        self.stream_text = stream_text

        self._next_id = 1
        self._write_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._msg_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_ring: collections.deque[str] = collections.deque(maxlen=50)
        self.proc: subprocess.Popen[str] | None = None

        self.active_thread_id: str | None = None
        self.active_turn_id: str | None = None
        self.cancel_requested = threading.Event()
        self.interrupt_signal: int = 0

        # Per-turn accumulated state
        self._in_turn: bool = False
        self._streamed_agent_msg_ids: set[str] = set()
        self._last_tool_log: dict[str, tuple[str, str]] = {}
        self.text_chunks: list[str] = []
        self.thought_chunks: list[str] = []
        self.tool_calls: dict[str, dict[str, Any]] = {}
        self.latest_usage: dict[str, Any] = {}
        self.completed_turn: dict[str, Any] | None = None
        self.turn_error_message: str | None = None

    def start(self, cwd: str) -> dict[str, Any]:
        env = os.environ.copy()

        if self.process_model == "daemon":
            start_res = subprocess.run(
                [self.codex_bin, "app-server", "daemon", "start"],
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if start_res.returncode != 0:
                detail = (start_res.stderr or start_res.stdout or "").strip()
                raise CodexClientError(
                    f"Failed to start 'codex app-server daemon': {detail or f'exit {start_res.returncode}'}"
                )
            cmd = [self.codex_bin, "app-server", "proxy"]
        else:
            cmd = [self.codex_bin, "app-server", "--stdio"]

        popen_kwargs: dict[str, Any] = {
            "cwd": cwd,
            "env": env,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        try:
            self.proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            raise CodexClientError(f"Failed to launch '{' '.join(cmd)}': {exc}") from exc

        threading.Thread(target=self._drain_stderr, daemon=True).start()
        threading.Thread(target=self._read_stdout, daemon=True).start()

        init_result = self.request(
            "initialize",
            {
                "clientInfo": {
                    "name": "codex-subagent",
                    "title": "Codex Subagent",
                    "version": "2.0.0",
                },
                "capabilities": {
                    "experimentalApi": True,
                    "requestAttestation": False,
                },
            },
        )
        self.notify("initialized")

        # Ensure authentication (ChatGPT subscription in ~/.codex or API key fallback)
        acct_res = self.request("account/read", {})
        account = acct_res.get("account")
        requires_auth = bool(acct_res.get("requiresOpenaiAuth", True))
        api_key = (env.get("CODEX_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
        if account is None and requires_auth and api_key:
            self.request("account/login/start", {"type": "apiKey", "apiKey": api_key})
            acct_res = self.request("account/read", {})
        self.account_info = acct_res
        return init_result

    def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            for line in self.proc.stderr:
                stripped = line.rstrip("\r\n")
                with self._stderr_lock:
                    self._stderr_ring.append(stripped)
                if self.verbosity >= 3:
                    sys.stderr.write(f"[codex-stderr] {stripped}\n")
                    sys.stderr.flush()
        except Exception:
            pass

    def _read_stdout(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            for line in self.proc.stdout:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    if self.verbosity >= 2:
                        sys.stderr.write(f"[codex] Non-JSON stdout line: {raw}\n")
                        sys.stderr.flush()
                    continue
                self._msg_queue.put(msg)
        except Exception:
            pass
        finally:
            self._msg_queue.put(None)

    def _send(self, payload: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise CodexClientError("codex app-server stdin is closed.")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise CodexClientError(self._format_crash("Broken pipe writing to codex app-server")) from exc

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

    def _format_crash(self, prefix: str) -> str:
        with self._stderr_lock:
            tail = "\n".join(list(self._stderr_ring))
        if tail:
            return f"{prefix}\nRecent codex app-server stderr:\n{tail}"
        return prefix

    def request(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        ignore_cancel: bool = False,
    ) -> dict[str, Any]:
        if not ignore_cancel and self.cancel_requested.is_set():
            raise CancelledError(f"Interrupted before {method}.")

        req_id = self._next_id
        self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        self._send(payload)

        while True:
            if not ignore_cancel and self.cancel_requested.is_set():
                raise CancelledError(f"Interrupted during {method}.")

            try:
                msg = self._msg_queue.get(timeout=0.1)
            except queue.Empty:
                if self.proc and self.proc.poll() is not None and self._msg_queue.empty():
                    raise CodexClientError(
                        self._format_crash(
                            f"codex app-server exited with code {self.proc.returncode} during {method}"
                        )
                    )
                continue

            if msg is None:
                raise CodexClientError(
                    self._format_crash(f"codex app-server closed stdout unexpectedly during {method}")
                )

            if "id" in msg and "method" not in msg:
                if msg["id"] == req_id:
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        code = err.get("code")
                        err_msg = str(err.get("message") or "")
                        if "auth" in err_msg.lower() or "login" in err_msg.lower() or "unauthorized" in err_msg.lower():
                            err_msg += (
                                " — Authenticate with 'codex login --device-auth' (ChatGPT subscription) "
                                "or set CODEX_API_KEY / OPENAI_API_KEY."
                            )
                        raise CodexRpcError(method, code, err_msg)
                    return msg.get("result") or {}
            elif "id" in msg and "method" in msg:
                self._handle_server_request(msg)
            elif "method" in msg:
                self._handle_notification(msg)

    def _is_read_only_mode(self) -> bool:
        return self.sandbox_mode == "read-only" or self.collaboration_mode == "plan"

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = msg.get("method", "")
        params = msg.get("params") or {}
        read_only = self._is_read_only_mode()

        if method == "item/commandExecution/requestApproval":
            decision = "decline" if read_only else "accept"
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"decision": decision}})
            return

        if method == "item/fileChange/requestApproval":
            decision = "decline" if read_only else "accept"
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"decision": decision}})
            return

        if method in ("execCommandApproval", "applyPatchApproval"):
            decision_v1: Any = (
                {"denied": {"rejection": "Blocked in read-only/plan subagent mode."}}
                if read_only
                else "approved"
            )
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"decision": decision_v1}})
            return

        if method == "item/permissions/requestApproval":
            granted = {} if read_only else (params.get("permissions") or {})
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"permissions": granted, "scope": "turn"},
                }
            )
            return

        if method == "item/tool/requestUserInput":
            if self.verbosity >= 1:
                sys.stderr.write("[input:skipped] Non-interactive subagent returned empty answers\n")
                sys.stderr.flush()
            self._send({"jsonrpc": "2.0", "id": req_id, "result": {"answers": {}}})
            return

        if method == "mcpServer/elicitation/request":
            if self.verbosity >= 1:
                sys.stderr.write("[elicitation:cancelled] Non-interactive subagent\n")
                sys.stderr.flush()
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"action": "cancel", "content": None, "_meta": None},
                }
            )
            return

        if method == "item/tool/call":
            self._send(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"contentItems": [], "success": False},
                }
            )
            return

        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client request: {method}"},
            }
        )

    def _record_tool_item(self, item: dict[str, Any], default_status: str) -> None:
        item_type = str(item.get("type") or "")
        if item_type in ("userMessage", "agentMessage", "reasoning", "plan", "hookPrompt"):
            return

        tc_id = str(item.get("id") or f"tc-{len(self.tool_calls)}")
        status = str(item.get("status") or default_status)
        title = item_type
        kind = item_type

        if item_type == "commandExecution":
            kind = "execute"
            cmd_str = str(item.get("command") or "").strip()
            title = f"Run {cmd_str}" if cmd_str else "Run command"
        elif item_type == "fileChange":
            kind = "edit"
            changes = item.get("changes") or []
            paths = [str(c.get("path")) for c in changes if isinstance(c, dict) and c.get("path")]
            title = f"Edit {', '.join(paths[:3])}" if paths else "Edit files"
        elif item_type == "mcpToolCall":
            kind = "mcp"
            server = item.get("server") or "mcp"
            tool = item.get("tool") or "tool"
            title = f"{server}/{tool}"
        elif item_type == "dynamicToolCall":
            kind = "tool"
            title = str(item.get("tool") or "dynamicToolCall")
        elif item_type == "collabAgentToolCall":
            kind = "subagent"
            title = f"subagent:{item.get('tool') or 'call'}"
        elif item_type == "webSearch":
            kind = "search"
            q = item.get("query")
            title = f"Search web: {q}" if q else "Search web"

        entry = self.tool_calls.setdefault(tc_id, {"toolCallId": tc_id})
        entry["title"] = title
        entry["kind"] = kind
        entry["status"] = status

        if self.verbosity >= 1:
            key_pair = (title, status)
            if self._last_tool_log.get(tc_id) != key_pair:
                self._last_tool_log[tc_id] = key_pair
                sys.stderr.write(f"[tool:{status}] {title}\n")
                sys.stderr.flush()

    def _handle_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if not self._in_turn:
            return

        if method in ("item/agentMessage/delta", "item/plan/delta"):
            delta = str(params.get("delta") or "")
            item_id = str(params.get("itemId") or "")
            if delta:
                if item_id:
                    self._streamed_agent_msg_ids.add(item_id)
                self.text_chunks.append(delta)
                if self.stream_text:
                    sys.stdout.write(delta)
                    sys.stdout.flush()

        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            delta = str(params.get("delta") or "")
            if delta:
                self.thought_chunks.append(delta)
                if self.verbosity >= 2 and self.stream_text:
                    sys.stderr.write(delta)
                    sys.stderr.flush()

        elif method == "item/started":
            item = params.get("item") or {}
            if isinstance(item, dict):
                self._record_tool_item(item, "running")

        elif method == "item/completed":
            item = params.get("item") or {}
            if isinstance(item, dict):
                itype = item.get("type")
                item_id = str(item.get("id") or "")
                if itype in ("agentMessage", "plan"):
                    text = str(item.get("text") or "")
                    if text and item_id not in self._streamed_agent_msg_ids:
                        self.text_chunks.append(text)
                        if self.stream_text:
                            sys.stdout.write(text)
                            sys.stdout.flush()
                else:
                    self._record_tool_item(item, "completed")

        elif method == "thread/tokenUsage/updated":
            token_usage = params.get("tokenUsage") or {}
            last = token_usage.get("last") or token_usage.get("total") or {}
            if last:
                self.latest_usage = {
                    "totalTokens": last.get("totalTokens"),
                    "inputTokens": last.get("inputTokens"),
                    "cachedReadTokens": last.get("cachedInputTokens"),
                    "cachedWriteTokens": last.get("cacheWriteInputTokens"),
                    "outputTokens": last.get("outputTokens"),
                    "thoughtTokens": last.get("reasoningOutputTokens"),
                    "modelContextWindow": token_usage.get("modelContextWindow"),
                }

        elif method == "error":
            err = params.get("error") or {}
            will_retry = bool(params.get("willRetry"))
            err_msg = str(err.get("message") or "")
            if not will_retry and err_msg:
                self.turn_error_message = err_msg
            if self.verbosity >= 2 and err_msg:
                retry_tag = "retrying" if will_retry else "fatal"
                sys.stderr.write(f"[codex:error:{retry_tag}] {err_msg}\n")
                sys.stderr.flush()

        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if not self.active_turn_id or turn.get("id") == self.active_turn_id:
                self.completed_turn = turn

    def list_models(self) -> list[dict[str, Any]]:
        models: list[dict[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(50):
            params: dict[str, Any] = {"includeHidden": True}
            if cursor:
                params["cursor"] = cursor
            res = self.request("model/list", params)
            models.extend(res.get("data") or [])
            next_cursor = res.get("nextCursor")
            if not next_cursor or next_cursor in seen:
                break
            seen.add(str(next_cursor))
            cursor = str(next_cursor)
        return models

    def resolve_model_and_effort(
        self,
        model_spec: str | None,
        configured_effort: str | None,
        current_model: str | None,
        current_effort: str | None,
        apply_model: bool,
        created_new: bool,
        effort_explicit: bool,
    ) -> tuple[str | None, str | None]:
        catalog = self.list_models()
        model_ids = {str(m["id"]) for m in catalog if m.get("id")}
        efforts_by_model: dict[str, set[str]] = {}
        for m in catalog:
            mid = str(m.get("id") or "")
            if mid:
                efforts_by_model[mid] = {
                    str(opt["reasoningEffort"])
                    for opt in (m.get("supportedReasoningEfforts") or [])
                    if isinstance(opt, dict) and opt.get("reasoningEffort")
                }

        parsed_model, embedded_effort = split_model_and_effort(
            model_spec or DEFAULT_MODEL,
            None,
            model_ids or None,
        )
        effective_model = parsed_model if apply_model else (current_model or parsed_model)

        if effort_explicit:
            desired_effort: str | None = configured_effort
        elif embedded_effort:
            desired_effort = embedded_effort
        elif created_new:
            desired_effort = configured_effort
        else:
            desired_effort = current_effort

        allowed_efforts = efforts_by_model.get(effective_model or "", set())
        if desired_effort and allowed_efforts and desired_effort not in allowed_efforts:
            sys.stderr.write(
                f"Warning: reasoning effort '{desired_effort}' is not supported by '{effective_model}' "
                f"({sorted(allowed_efforts)}); keeping '{current_effort or 'default'}'.\n"
            )
            sys.stderr.flush()
            desired_effort = current_effort

        return effective_model, desired_effort

    def thread_start(self, cwd: str, model: str | None, ephemeral: bool) -> dict[str, Any]:
        params: dict[str, Any] = {
            "cwd": cwd,
            "approvalPolicy": self.approval_policy,
            "approvalsReviewer": self.approvals_reviewer,
            "sandbox": self.sandbox_mode,
            "ephemeral": ephemeral,
        }
        if model:
            params["model"] = model
        res = self.request("thread/start", params)
        thread = res.get("thread") or {}
        self.active_thread_id = str(thread.get("id") or "")
        return res

    def thread_resume(self, thread_id: str, cwd: str) -> dict[str, Any]:
        params: dict[str, Any] = {
            "threadId": thread_id,
            "cwd": cwd,
            "approvalPolicy": self.approval_policy,
            "approvalsReviewer": self.approvals_reviewer,
            "sandbox": self.sandbox_mode,
            "excludeTurns": True,
        }
        res = self.request("thread/resume", params)
        self.active_thread_id = thread_id
        return res

    def run_turn(
        self,
        thread_id: str,
        cwd: str,
        prompt_text: str,
        model: str | None,
        effort: str | None,
    ) -> dict[str, Any]:
        self.text_chunks.clear()
        self.thought_chunks.clear()
        self.tool_calls.clear()
        self._last_tool_log.clear()
        self._streamed_agent_msg_ids.clear()
        self.latest_usage = {}
        self.completed_turn = None
        self.turn_error_message = None
        self.active_turn_id = None

        turn_params: dict[str, Any] = {
            "threadId": thread_id,
            "cwd": cwd,
            "input": [{"type": "text", "text": prompt_text, "text_elements": []}],
            "approvalPolicy": self.approval_policy,
            "approvalsReviewer": self.approvals_reviewer,
            "sandboxPolicy": build_sandbox_policy(self.sandbox_mode, cwd),
        }
        if model:
            turn_params["model"] = model
        if effort:
            turn_params["effort"] = effort
        if model:
            turn_params["collaborationMode"] = {
                "mode": self.collaboration_mode,
                "settings": {
                    "model": model,
                    "reasoning_effort": effort,
                    "developer_instructions": None,
                },
            }

        self._in_turn = True
        try:
            start_res = self.request("turn/start", turn_params)
            turn_obj = start_res.get("turn") or {}
            self.active_turn_id = str(turn_obj.get("id") or "")
            if turn_obj.get("status") in ("completed", "interrupted", "failed"):
                self.completed_turn = turn_obj

            interrupt_sent = False
            interrupt_deadline: float | None = None

            while self.completed_turn is None:
                if self.cancel_requested.is_set():
                    if not interrupt_sent and self.active_turn_id:
                        try:
                            self._send(
                                {
                                    "jsonrpc": "2.0",
                                    "id": self._next_id,
                                    "method": "turn/interrupt",
                                    "params": {
                                        "threadId": thread_id,
                                        "turnId": self.active_turn_id,
                                    },
                                }
                            )
                            self._next_id += 1
                        except Exception:
                            pass
                        interrupt_sent = True
                        interrupt_deadline = time.monotonic() + 3.0
                    elif not self.active_turn_id or (
                        interrupt_deadline is not None and time.monotonic() >= interrupt_deadline
                    ):
                        raise CancelledError("Timed out waiting for turn/interrupt acknowledgement.")

                try:
                    msg = self._msg_queue.get(timeout=0.1)
                except queue.Empty:
                    if self.proc and self.proc.poll() is not None and self._msg_queue.empty():
                        raise CodexClientError(
                            self._format_crash(
                                f"codex app-server exited with code {self.proc.returncode} during turn"
                            )
                        )
                    continue

                if msg is None:
                    raise CodexClientError(
                        self._format_crash("codex app-server closed stdout unexpectedly during turn")
                    )

                if "id" in msg and "method" in msg:
                    self._handle_server_request(msg)
                elif "method" in msg and "id" not in msg:
                    self._handle_notification(msg)

            final_turn = self.completed_turn or {}
            status = str(final_turn.get("status") or "completed")
            if self.cancel_requested.is_set() or status == "interrupted":
                raise CancelledError("Turn interrupted.")
            if status == "failed":
                turn_err = final_turn.get("error") or {}
                err_msg = str(turn_err.get("message") or self.turn_error_message or "Turn failed.")
                extra = turn_err.get("additionalDetails")
                if extra:
                    err_msg = f"{err_msg} ({extra})"
                raise CodexClientError(err_msg)
            return final_turn
        finally:
            self._in_turn = False
            self.active_turn_id = None

    def thread_list(self, cwd: str | None = None) -> list[dict[str, Any]]:
        all_threads: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(500):
            params: dict[str, Any] = {"sourceKinds": THREAD_LIST_SOURCE_KINDS}
            if cwd:
                params["cwd"] = cwd
            if cursor:
                params["cursor"] = cursor
            res = self.request("thread/list", params)
            all_threads.extend(res.get("data") or [])
            next_cursor = res.get("nextCursor")
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)
        return all_threads

    def thread_unsubscribe(self, thread_id: str) -> None:
        self.request("thread/unsubscribe", {"threadId": thread_id}, ignore_cancel=True)

    def thread_delete(self, thread_id: str) -> None:
        self.request("thread/delete", {"threadId": thread_id}, ignore_cancel=True)

    def _signal_process_tree(self, sig: int) -> None:
        if not self.proc:
            return
        if os.name == "posix":
            try:
                os.killpg(self.proc.pid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            if sig == signal.SIGKILL:
                self.proc.kill()
            else:
                self.proc.terminate()
        except (ProcessLookupError, OSError):
            pass

    def shutdown(self) -> None:
        if not self.proc:
            return
        try:
            if self.proc.stdin and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._signal_process_tree(signal.SIGTERM)
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._signal_process_tree(signal.SIGKILL)
                try:
                    self.proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass


def show_help(default_model: str, default_effort: str, default_perm: str) -> None:
    print(
        f"""Usage: codex-runner.sh <command> [options] [arguments...]

Commands:
  ephemeral [options] "<prompt>"
      Run a one-shot task in an isolated zero-disk ephemeral Codex thread and
      clean up automatically on exit. Does not touch workspace pins. Aliases: oneshot.

  run [options] "<prompt>"
      Reuse the pinned persistent session for this workspace/tag (or start & pin
      a new one if none exists). Aliases: send.

  continue [options] "<prompt>"
      Continue the pinned persistent session for this workspace/tag (starts & pins
      a new session if none exists yet). Aliases: -c.

  new [options] "<prompt>"
      Start a fresh persistent Codex session for this workspace/tag and pin it.

  resume <session_id> [options] "<prompt>"
      Resume a specific Codex thread/session by UUID and pin it for this workspace/tag.
      Aliases: -r.

  session [-C <dir>] [-t <tag>]
      Print the active pinned persistent session ID for this workspace/tag, or 'none'.
      Aliases: current.

  reset [-C <dir>] [-t <tag>]
      Detach/clear the workspace pin file without deleting the Codex session.

  cleanup [-C <dir>] [-t <tag>] [<session_id>...] [--all]
      Orchestrator cleanup: permanently delete Codex session(s) via native
      thread/delete (with 'codex delete --force' fallback) and clear matching pins.
      Aliases: clean, close, rm, delete.

  list [-C <dir>]
      List Codex threads in this workspace as JSON via thread/list. Aliases: ls.

  status
      Check native codex CLI version, subscription/API authentication, and rate limits.
      Aliases: doctor.

  quota [--json]
      Query remaining subscription quota / rate-limit windows and reset credits via
      native account/rateLimits/read (zero token/inference cost).

Options (for ephemeral, run, continue, new, resume):
  -m, --model <model>            Model to use (default: {default_model})
                                 Supports shorthand like gpt-6-luna[xhigh] or gpt-6-luna-max
  -E, --effort <level>           Model reasoning effort (commonly low|medium|high|xhigh|max;
                                 some models also expose ultra)
                                 (default: {default_effort}; alias: --reasoning-effort)
  -p, --permission-mode <mode>   Mode: auto|read-only|plan|workspace-write|agent|agent-full-access
                                 (auto is read-only; also accepts ask|accept-edits|smart|
                                 dangerous|bypass)
                                 (required unless --security-profile is given; no default)
  --security-profile <name>      read-only|workspace-write|strict-review|unrestricted
                                 (instead of -p; see also --security-execution)
  -t, --tag <name>               Named persistent session slot within the workspace
  -f, --prompt-file <file>       Load prompt text from a file instead of argument
  -C, --cwd <dir>                Run inside <dir> (session is pinned per canonical dir)
  -v, --verbosity <0|1|2|3>      Output detail (1: tools, 2: thoughts/errors, 3: raw stderr)
  -n, --new                      Force a new persistent session and update the pin
  -e, --ephemeral                Run one-shot ephemeral session without touching pins
      --export[=<path>]          Export structured conversation result to JSON file
      --json                     Emit structured JSON result to stdout
      --process-model <model>    App-server mode: in-process|daemon (default: in-process)
      --codex-bin <path>         Explicit path to codex executable (alias: --codex-path)
  -r, --resume <session_id>      Explicit session ID to resume
      --                         End option parsing (useful before single-token '-' prompts)

Environment Variables:
  CODEX_BIN / CODEX_PATH         Explicit path to codex executable
  CODEX_MODEL                    Default model (fallback: {DEFAULT_MODEL})
  CODEX_REASONING_EFFORT         Default reasoning effort (fallback: {DEFAULT_EFFORT})
  CODEX_PERMISSION_MODE          Permission mode used when -p is omitted
  CODEX_PROCESS_MODEL            Default process model: in-process|daemon
  CODEX_VERBOSITY                Default verbosity level 0-3 (fallback: 0)
  CODEX_SESSION_ID               Override pinned session ID externally (when --tag unset)
  CODEX_SUBAGENT_SESSION_FILE    Override workspace pin file path (when --tag unset)
  CODEX_API_KEY / OPENAI_API_KEY Optional API key fallback when not signed in via ChatGPT
"""
    )


def _parse_verbosity(raw: str) -> int:
    try:
        level = int(raw)
    except ValueError as exc:
        raise CodexClientError(f"Invalid verbosity level '{raw}': expected integer 0-3.") from exc
    if level < 0 or level > 3:
        raise CodexClientError(f"Invalid verbosity level '{raw}': expected 0, 1, 2, or 3.")
    return level


def _parse_effort(raw: str) -> str:
    val = raw.strip().lower()
    if not EFFORT_VALUE_RE.match(val):
        raise CodexClientError(
            f"Invalid reasoning effort '{raw}': use an effort name such as "
            f"{', '.join(EFFORT_LEVELS)} (letters, digits, '_' and '-' only)."
        )
    return val


def _parse_process_model(raw: str) -> str:
    val = raw.strip().lower()
    if val not in ("in-process", "daemon"):
        raise CodexClientError(
            f"Invalid process model '{raw}': expected 'in-process' or 'daemon'."
        )
    return val


def parse_args(argv: list[str]) -> tuple[str, dict[str, Any], list[str]]:
    if not argv:
        return "help", {}, []

    raw_cmd = argv[0]
    cmd_aliases = {
        "oneshot": "ephemeral",
        "send": "run",
        "-c": "continue",
        "-r": "resume",
        "current": "session",
        "clean": "cleanup",
        "close": "cleanup",
        "rm": "cleanup",
        "delete": "cleanup",
        "ls": "list",
        "doctor": "status",
        "-h": "help",
        "--help": "help",
    }
    cmd = cmd_aliases.get(raw_cmd, raw_cmd)
    rest = argv[1:]

    env_verbosity = (os.environ.get("CODEX_VERBOSITY") or "").strip()
    default_verbosity = _parse_verbosity(env_verbosity) if env_verbosity else 0

    env_effort = (os.environ.get("CODEX_REASONING_EFFORT") or "").strip()
    default_effort = _parse_effort(env_effort) if env_effort else DEFAULT_EFFORT

    env_pm = (os.environ.get("CODEX_PROCESS_MODEL") or "").strip()
    default_pm = _parse_process_model(env_pm) if env_pm else "in-process"

    opts: dict[str, Any] = {
        "model": (os.environ.get("CODEX_MODEL") or "").strip() or DEFAULT_MODEL,
        "model_explicit": False,
        "effort": default_effort,
        "effort_explicit": False,
        "permission_mode": None,
        "security_profile": None,
        "security_execution": None,
        "security_json": None,
        "security_resolution": None,
        "process_model": default_pm,
        "tag": "",
        "prompt_file": "",
        "cwd": "",
        "verbosity": default_verbosity,
        "force_new": cmd == "new",
        "ephemeral": cmd == "ephemeral",
        "export": False,
        "export_path": "",
        "json_out": False,
        "codex_bin": None,
        "target_session": "",
        "cleanup_all": False,
    }
    positional: list[str] = []

    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            positional.extend(rest[i + 1 :])
            break
        elif arg in ("-h", "--help"):
            return "help", opts, []
        elif arg in ("-m", "--model"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise CodexClientError(f"{arg} requires a non-empty model name.")
            opts["model"] = rest[i]
            opts["model_explicit"] = True
        elif arg.startswith("--model="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise CodexClientError("--model requires a non-empty model name.")
            opts["model"] = val
            opts["model_explicit"] = True
        elif arg in ("-E", "--effort", "--reasoning-effort"):
            i += 1
            if i >= len(rest):
                raise CodexClientError(f"{arg} requires a level ({'|'.join(EFFORT_LEVELS)}).")
            opts["effort"] = _parse_effort(rest[i])
            opts["effort_explicit"] = True
        elif arg.startswith("--effort=") or arg.startswith("--reasoning-effort="):
            opts["effort"] = _parse_effort(arg.split("=", 1)[1])
            opts["effort_explicit"] = True
        elif arg in ("-p", "--permission", "--permission-mode"):
            i += 1
            if i >= len(rest):
                raise CodexClientError(f"{arg} requires a permission mode.")
            opts["permission_mode"] = rest[i]
        elif arg.startswith("--permission-mode=") or arg.startswith("--permission="):
            opts["permission_mode"] = arg.split("=", 1)[1]
        elif arg == "--security-profile":
            i += 1
            if i >= len(rest):
                raise CodexClientError("--security-profile requires a profile name.")
            opts["security_profile"] = rest[i]
        elif arg.startswith("--security-profile="):
            opts["security_profile"] = arg.split("=", 1)[1]
        elif arg == "--security-execution":
            i += 1
            if i >= len(rest):
                raise CodexClientError("--security-execution requires none, sandboxed, or unrestricted.")
            opts["security_execution"] = rest[i]
        elif arg.startswith("--security-execution="):
            opts["security_execution"] = arg.split("=", 1)[1]
        elif arg == "--security-json":
            i += 1
            if i >= len(rest):
                raise CodexClientError("--security-json requires a JSON object.")
            opts["security_json"] = rest[i]
        elif arg.startswith("--security-json="):
            opts["security_json"] = arg.split("=", 1)[1]
        elif arg == "--process-model":
            i += 1
            if i >= len(rest):
                raise CodexClientError("--process-model requires 'in-process' or 'daemon'.")
            opts["process_model"] = _parse_process_model(rest[i])
        elif arg.startswith("--process-model="):
            opts["process_model"] = _parse_process_model(arg.split("=", 1)[1])
        elif arg in ("-t", "--tag"):
            i += 1
            if i >= len(rest):
                raise CodexClientError(f"{arg} requires a tag name.")
            opts["tag"] = rest[i]
        elif arg.startswith("--tag="):
            opts["tag"] = arg.split("=", 1)[1]
        elif arg in ("-f", "--prompt-file"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise CodexClientError(f"{arg} requires a non-empty file path.")
            opts["prompt_file"] = rest[i]
        elif arg.startswith("--prompt-file="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise CodexClientError("--prompt-file requires a non-empty file path.")
            opts["prompt_file"] = val
        elif arg in ("-C", "--cwd"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise CodexClientError(f"{arg} requires a non-empty directory path.")
            opts["cwd"] = rest[i]
        elif arg.startswith("--cwd="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise CodexClientError("--cwd requires a non-empty directory path.")
            opts["cwd"] = val
        elif arg in ("-v", "--verbosity"):
            i += 1
            if i >= len(rest):
                raise CodexClientError(f"{arg} requires a level (0-3).")
            opts["verbosity"] = _parse_verbosity(rest[i])
        elif arg.startswith("--verbosity="):
            opts["verbosity"] = _parse_verbosity(arg.split("=", 1)[1])
        elif arg in ("-n", "--new"):
            opts["force_new"] = True
        elif arg in ("-e", "--ephemeral"):
            opts["ephemeral"] = True
        elif arg == "--export":
            opts["export"] = True
        elif arg.startswith("--export="):
            opts["export"] = True
            opts["export_path"] = arg.split("=", 1)[1]
        elif arg == "--json":
            opts["json_out"] = True
        elif arg in ("--codex-bin", "--codex-path"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise CodexClientError(f"{arg} requires a non-empty executable path.")
            opts["codex_bin"] = rest[i]
        elif arg.startswith("--codex-bin=") or arg.startswith("--codex-path="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise CodexClientError("--codex-bin requires a non-empty executable path.")
            opts["codex_bin"] = val
        elif arg in ("-r", "--resume"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise CodexClientError(f"{arg} requires a non-empty session ID.")
            opts["target_session"] = rest[i]
        elif arg.startswith("--resume="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise CodexClientError("--resume requires a non-empty session ID.")
            opts["target_session"] = val
        elif arg in ("--all", "--all-managed"):
            opts["cleanup_all"] = True
        elif arg == "-":
            positional.append(arg)
        elif arg.startswith("-"):
            if any(ch.isspace() for ch in arg):
                positional.append(arg)
            else:
                raise CodexClientError(
                    f"Unknown option '{arg}'. Use '--' before single-token prompts starting with '-'."
                )
        else:
            positional.append(arg)
        i += 1

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            sec_res, perm = security_policy.resolve_adapter_security(
                "codex",
                permission_mode=opts.get("permission_mode"),
                security_profile=opts.get("security_profile"),
                security_execution=opts.get("security_execution"),
                security_json=opts.get("security_json"),
                cwd=opts.get("cwd") or os.getcwd(),
                binary=opts.get("codex_bin"),
            )
        except security_policy.SecurityPolicyError as exc:
            raise CodexClientError(str(exc)) from exc
        opts["security_resolution"] = sec_res
    else:
        perm = opts.get("permission_mode")
        if perm is None:
            perm = DEFAULT_PERMISSION_MODE

    lowered_perm = str(perm).strip().lower()
    if lowered_perm in PERMISSION_MODE_MAP:
        opts["permission_mode"] = lowered_perm
    elif cmd in ("ephemeral", "run", "continue", "new", "resume"):
        valid = sorted(PERMISSION_MODE_MAP.keys())
        raise CodexClientError(
            f"Invalid permission mode '{perm}'. Expected one of: {', '.join(valid)}"
        )

    return cmd, opts, positional


def _normalize_thread_entry(thread: dict[str, Any]) -> dict[str, Any]:
    tid = str(thread.get("id") or "")
    return {
        "sessionId": tid,
        "cwd": thread.get("cwd"),
        "title": thread.get("preview"),
        "model": thread.get("model"),
        "reasoningEffort": thread.get("reasoningEffort"),
        "createdAt": thread.get("createdAt"),
        "updatedAt": thread.get("updatedAt"),
        "status": thread.get("status"),
    }


def threads_for_cwd(client: CodexAppServerClient, cwd_real: str) -> list[dict[str, Any]]:
    direct = client.thread_list(cwd_real)
    by_id = {str(t.get("id")): _normalize_thread_entry(t) for t in direct if t.get("id")}
    try:
        all_threads = client.thread_list(None)
    except CodexClientError:
        return list(by_id.values())
    wanted = _path_identity(cwd_real)
    for t in all_threads:
        tid = t.get("id")
        tcwd = t.get("cwd")
        if not tid or str(tid) in by_id or not isinstance(tcwd, str):
            continue
        if _path_identity(tcwd) == wanted:
            by_id[str(tid)] = _normalize_thread_entry(t)
    return list(by_id.values())


def thread_exists(client: CodexAppServerClient, sid: str, cwd_real: str) -> bool:
    if not sid:
        return False
    for t in client.thread_list(cwd_real):
        if t.get("id") == sid:
            return True
    wanted = _path_identity(cwd_real)
    for t in client.thread_list(None):
        tcwd = t.get("cwd")
        if t.get("id") == sid and isinstance(tcwd, str) and _path_identity(tcwd) == wanted:
            return True
    return False


def fallback_cli_delete(codex_bin: str, sid: str) -> None:
    if not sid:
        return
    try:
        subprocess.run(
            [codex_bin, "delete", "--force", sid],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except Exception:
        pass


def delete_session_cleanly(
    client: CodexAppServerClient | None,
    codex_bin: str,
    state_dir: pathlib.Path,
    sid: str,
) -> None:
    if not sid:
        return
    deleted_via_rpc = False
    if client is not None:
        try:
            client.thread_unsubscribe(sid)
        except Exception:
            pass
        try:
            client.thread_delete(sid)
            deleted_via_rpc = True
        except Exception:
            deleted_via_rpc = False

    if not deleted_via_rpc:
        fallback_cli_delete(codex_bin, sid)

    clear_matching_pins(state_dir, sid)
    unregister_managed_session(state_dir, sid)


def handle_turn(
    cmd: str,
    opts: dict[str, Any],
    positional: list[str],
    codex_bin: str,
    state_dir: pathlib.Path,
    cwd_real: str,
) -> int:
    if cmd == "resume" and not opts["target_session"]:
        if not positional:
            raise CodexClientError('session_id is required. Usage: codex-runner.sh resume <session_id> "<prompt>"')
        opts["target_session"] = positional.pop(0)

    prompt = " ".join(positional)
    prompt_file = opts["prompt_file"]
    if prompt_file and prompt:
        raise CodexClientError("Specify either a prompt or --prompt-file, not both.")
    if prompt_file:
        pfile = pathlib.Path(prompt_file)
        if pfile.is_dir():
            raise CodexClientError(f"Prompt file is a directory: '{prompt_file}'")
        try:
            prompt = pfile.read_text(encoding="utf-8")
        except OSError as exc:
            raise CodexClientError(f"Prompt file is not readable: '{prompt_file}' ({exc})") from exc
    elif prompt == "-" or (not prompt and not sys.stdin.isatty()):
        prompt = sys.stdin.read()

    if not prompt:
        raise CodexClientError("Prompt is required (pass inline string, --prompt-file, or pipe via stdin).")

    ephemeral = bool(opts["ephemeral"])
    tag = opts["tag"]
    force_new = bool(opts["force_new"])
    target_session = opts["target_session"]

    client = CodexAppServerClient(
        codex_bin=codex_bin,
        process_model=opts["process_model"],
        permission_mode=opts["permission_mode"],
        verbosity=opts["verbosity"],
        stream_text=not opts["json_out"],
    )

    def _on_signal(signum: int, _frame: Any) -> None:
        client.interrupt_signal = signum
        client.cancel_requested.set()

    _start_cancel_file_watcher(_cancel_file_for(opts.get("export_path")), lambda: _on_signal(15, None))
    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_term = signal.signal(signal.SIGTERM, _on_signal)

    # pre-seeded so the cancel path can measure/persist partial-turn state even when
    # interruption lands before the turn proper starts
    turn_start = time.monotonic()
    turn_started_wall = time.time()
    effective_model = None  # properly resolved inside the turn try-block; None here means "died before resolution"

    created_new = False
    sid = ""
    pin_source: str | None = None
    pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
    lock_stack = contextlib.ExitStack()

    try:
        if not ephemeral:
            pin_lock_path = pin_path.with_name(f"{pin_path.name}.lock")
            lock_stack.enter_context(_file_lock(pin_lock_path))

        client.start(cwd_real)

        if not ephemeral:
            if cmd == "resume" or target_session:
                sid = target_session
                pin_source = "explicit"
            elif not force_new:
                env_sid = (os.environ.get("CODEX_SESSION_ID") or "").strip()
                if not tag and env_sid:
                    sid = env_sid
                    pin_source = "env"
                elif pin_path.is_file():
                    candidate = pin_path.read_text(encoding="utf-8").strip()
                    if candidate:
                        sid = candidate
                        pin_source = "pin"

        loaded = False
        current_model: str | None = None
        current_effort: str | None = None

        if sid:
            try:
                resume_res = client.thread_resume(sid, cwd_real)
                loaded = True
                current_model = resume_res.get("model")
                current_effort = resume_res.get("reasoningEffort")
            except CodexRpcError:
                if pin_source == "explicit":
                    raise
                if pin_source == "env":
                    sys.stderr.write(
                        f"Warning: CODEX_SESSION_ID='{sid}' could not be resumed; creating new session.\n"
                    )
                    sys.stderr.flush()
                elif pin_source == "pin":
                    pin_path.unlink(missing_ok=True)
                sid = ""

        effective_model, effective_effort = client.resolve_model_and_effort(
            model_spec=opts["model"],
            configured_effort=opts["effort"],
            current_model=current_model,
            current_effort=current_effort,
            apply_model=(not loaded) or bool(opts["model_explicit"]),
            created_new=not loaded,
            effort_explicit=bool(opts["effort_explicit"]),
        )

        if not loaded:
            start_res = client.thread_start(cwd_real, effective_model, ephemeral=ephemeral)
            sid = str((start_res.get("thread") or {}).get("id") or "")
            if not sid:
                raise CodexClientError("Codex thread/start did not return a thread id.")
            created_new = True

        if not ephemeral and (cmd == "resume" or created_new or target_session):
            _atomic_write_text(pin_path, f"{sid}\n")
            if created_new:
                register_managed_session(state_dir, sid)

        turn_start = time.monotonic()
        turn_started_wall = time.time()
        final_turn = client.run_turn(
            thread_id=sid,
            cwd=cwd_real,
            prompt_text=prompt,
            model=effective_model,
            effort=effective_effort,
        )
        turn_elapsed_ms = (time.monotonic() - turn_start) * 1000.0

        full_text = "".join(client.text_chunks)
        if not opts["json_out"] and full_text and not full_text.endswith("\n"):
            sys.stdout.write("\n")
            sys.stdout.flush()

        stop_reason = "end_turn" if final_turn.get("status") == "completed" else final_turn.get("status")
        payload = {
            "sessionId": sid,
            "stopReason": stop_reason,
            "text": full_text,
            "thoughts": "".join(client.thought_chunks),
            "toolCalls": list(client.tool_calls.values()),
            "usage": client.latest_usage,
            "model": effective_model,
            "effort": effective_effort,
            "durationMs": round(turn_elapsed_ms, 1),
            "turnStartedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(turn_started_wall)),
            "turnEndedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

        security_policy.attach_security(
            payload,
            opts.get("security_resolution"),
            legacy_permission=str(opts.get("permission_mode") or ""),
        )
        if opts["json_out"]:
            print(json.dumps(payload, ensure_ascii=False, indent=2))

        if opts["export"]:
            export_dest = (
                pathlib.Path(opts["export_path"])
                if opts["export_path"]
                else (pathlib.Path(cwd_real) / f"codex-export-{sid}.json")
            )
            _atomic_write_text(export_dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

        return 0

    except CancelledError:
        sig = client.interrupt_signal or signal.SIGINT
        if not client.interrupt_signal:
            sys.stderr.write("Turn cancelled before completion.\n")
            sys.stderr.flush()
        # Watchdog/operator kills must not erase the run from telemetry: persist whatever
        # the turn produced before dying. isError=true so closeout never mistakes the
        # partial text for a completed report; usage may be honestly absent.
        if opts["export"]:
            partial = {
                "sessionId": sid or None,
                "stopReason": "cancelled",
                "text": "".join(client.text_chunks),
                "thoughts": "".join(client.thought_chunks),
                "toolCalls": list(client.tool_calls.values()),
                "usage": client.latest_usage,
                "model": effective_model,
                "durationMs": round((time.monotonic() - turn_start) * 1000.0, 1),
                "turnStartedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(turn_started_wall)),
                "turnEndedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "isError": True,
                "exitCode": 128 + sig,
                "interrupted": True,
            }
            security_policy.attach_security(
                partial,
                opts.get("security_resolution"),
                legacy_permission=str(opts.get("permission_mode") or ""),
            )
            export_dest = (
                pathlib.Path(opts["export_path"])
                if opts["export_path"]
                else (pathlib.Path(cwd_real) / f"codex-export-{sid or 'interrupted'}.json")
            )
            with contextlib.suppress(Exception):
                _atomic_write_text(export_dest, json.dumps(partial, ensure_ascii=False, indent=2) + "\n")
        return 128 + sig

    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if sid:
            if ephemeral:
                try:
                    client.thread_unsubscribe(sid)
                except Exception:
                    pass
            else:
                try:
                    client.thread_unsubscribe(sid)
                except Exception:
                    pass
        client.shutdown()
        lock_stack.close()


def _iso_utc(unix_ts: Any) -> str | None:
    if not isinstance(unix_ts, (int, float)) or unix_ts <= 0:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(unix_ts))


def _normalize_codex_window(name: str, win: Any) -> dict[str, Any] | None:
    if not isinstance(win, dict):
        return None
    used_pct = win.get("usedPercent")
    remaining_pct = round(max(0.0, 100.0 - float(used_pct)), 1) if isinstance(used_pct, (int, float)) else None
    reset_unix = win.get("resetsAt")
    return {
        "name": name,
        "remainingPercent": remaining_pct,
        "usedPercent": float(used_pct) if isinstance(used_pct, (int, float)) else None,
        "windowDurationMins": win.get("windowDurationMins"),
        "resetAtUnix": reset_unix,
        "resetAt": _iso_utc(reset_unix),
    }


def fetch_codex_quota(
    client: CodexAppServerClient,
    authenticated: bool,
    account: Any,
    include_usage_summary: bool = False,
) -> dict[str, Any]:
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    plan = account.get("planType") if isinstance(account, dict) else None
    if not authenticated:
        return {
            "subagent": "codex",
            "available": False,
            "source": "codex-app-server",
            "fetchedAt": now_iso,
            "plan": plan,
            "reason": "Not authenticated. Run 'codex login --device-auth' or set CODEX_API_KEY.",
            "windows": [],
        }

    rl_res = client.request("account/rateLimits/read", {})
    rate_limits = rl_res.get("rateLimits") if isinstance(rl_res.get("rateLimits"), dict) else {}
    windows: list[dict[str, Any]] = []
    for wname in ("primary", "secondary"):
        w = _normalize_codex_window(wname, rate_limits.get(wname))
        if w is not None:
            windows.append(w)

    reset_credits = rl_res.get("rateLimitResetCredits") if isinstance(rl_res.get("rateLimitResetCredits"), dict) else {}
    payload: dict[str, Any] = {
        "subagent": "codex",
        "available": bool(windows) or rate_limits is not None,
        "source": "codex-app-server",
        "fetchedAt": now_iso,
        "plan": rate_limits.get("planType") or plan,
        "ordinaryUsageAllowed": rl_res.get("ordinaryUsageAllowed"),
        "spendControlReached": rate_limits.get("spendControlReached"),
        "rateLimitReachedType": rate_limits.get("rateLimitReachedType"),
        "windows": windows,
        "credits": rate_limits.get("credits"),
        "resetCreditsAvailable": reset_credits.get("availableCount"),
        "rawRateLimits": rate_limits,
    }
    if include_usage_summary:
        try:
            usage_res = client.request("account/usage/read", {})
            payload["usageSummary"] = usage_res.get("summary")
        except CodexClientError:
            pass
    return payload


def handle_quota(codex_bin: str, process_model: str, cwd_real: str, json_out: bool) -> int:
    client = CodexAppServerClient(codex_bin=codex_bin, process_model=process_model)
    try:
        client.start(cwd_real)
        acct_res = getattr(client, "account_info", {}) or {}
        account = acct_res.get("account")
        requires_auth = bool(acct_res.get("requiresOpenaiAuth", True))
        authenticated = (account is not None) or (not requires_auth)
        quota_payload = fetch_codex_quota(client, authenticated, account, include_usage_summary=True)
        if json_out:
            print(json.dumps(quota_payload, ensure_ascii=False, indent=2))
        else:
            print(f"Subagent:  codex ({quota_payload.get('plan') or 'unknown'})")
            print(f"Available: {quota_payload.get('available')}")
            if quota_payload.get("ordinaryUsageAllowed") is not None:
                print(f"Allowed:   {quota_payload.get('ordinaryUsageAllowed')}")
            for w in quota_payload.get("windows") or []:
                print(
                    f"Window[{w['name']}]: {w.get('remainingPercent')}% remaining "
                    f"({w.get('usedPercent')}% used, resets {w.get('resetAt') or w.get('resetAtUnix')})"
                )
            if quota_payload.get("resetCreditsAvailable") is not None:
                print(f"ResetCredits: {quota_payload.get('resetCreditsAvailable')} available")
            if quota_payload.get("reason"):
                print(f"Reason:    {quota_payload['reason']}")
        return 0 if authenticated else 1
    except CodexClientError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    finally:
        client.shutdown()


def handle_status(codex_bin: str, process_model: str, cwd_real: str, json_out: bool) -> int:
    cli_version = None
    try:
        res = subprocess.run(
            [codex_bin, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        cli_version = (res.stdout or res.stderr).strip()
    except Exception:
        cli_version = None

    client = CodexAppServerClient(codex_bin=codex_bin, process_model=process_model)
    try:
        init_res = client.start(cwd_real)
        acct_res = getattr(client, "account_info", {}) or {}
        account = acct_res.get("account")
        requires_auth = bool(acct_res.get("requiresOpenaiAuth", True))
        authenticated = (account is not None) or (not requires_auth)

        quota_payload: dict[str, Any] | None = None
        rate_limits: dict[str, Any] | None = None
        if authenticated:
            try:
                quota_payload = fetch_codex_quota(client, authenticated, account)
                rate_limits = quota_payload.get("rawRateLimits")
            except CodexClientError:
                quota_payload = None
                rate_limits = None

        models_summary = []
        if authenticated:
            try:
                for m in client.list_models():
                    if not m.get("hidden"):
                        models_summary.append(
                            {
                                "id": m.get("id"),
                                "defaultEffort": m.get("defaultReasoningEffort"),
                                "efforts": [
                                    e.get("reasoningEffort")
                                    for e in (m.get("supportedReasoningEfforts") or [])
                                    if isinstance(e, dict) and e.get("reasoningEffort")
                                ],
                            }
                        )
            except CodexClientError:
                pass

        status_payload = {
            "transport": f"codex app-server ({process_model})",
            "codexBin": codex_bin,
            "codexCli": cli_version,
            "codexHome": init_res.get("codexHome"),
            "authState": "authenticated" if authenticated else "unauthenticated",
            "account": account,
            "quota": quota_payload,
            "rateLimits": rate_limits,
            "models": models_summary,
        }
        if json_out:
            print(json.dumps(status_payload, ensure_ascii=False, indent=2))
        else:
            print(f"Transport: codex app-server ({process_model})")
            print(f"CLI:       {cli_version or 'unknown'} ({codex_bin})")
            print(f"Auth:      {'authenticated' if authenticated else 'unauthenticated'}")
            if isinstance(account, dict):
                atype = account.get("type")
                if atype == "chatgpt":
                    plan = str(account.get("planType") or "").capitalize()
                    email = account.get("email") or ""
                    print(f"Account:   ChatGPT {plan}{f' <{email}>' if email else ''}".strip())
                else:
                    print(f"Account:   {atype}")
            if isinstance(rate_limits, dict):
                primary = rate_limits.get("primary") or {}
                used_pct = primary.get("usedPercent")
                if used_pct is not None:
                    print(f"Quota:     {used_pct}% used in current window")
            if models_summary:
                m_str = ", ".join(
                    f"{m['id']} ({'/'.join(m['efforts'])})" for m in models_summary
                )
                print(f"Models:    {m_str}")
            if not authenticated:
                print(
                    "Hint:      Run 'codex login --device-auth' (ChatGPT subscription) "
                    "or set CODEX_API_KEY / OPENAI_API_KEY."
                )
        return 0 if authenticated else 1
    except CodexClientError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    finally:
        client.shutdown()


def main(argv: list[str]) -> int:
    try:
        cmd, opts, positional = parse_args(argv)
    except CodexClientError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    default_model = (os.environ.get("CODEX_MODEL") or "").strip() or DEFAULT_MODEL
    default_effort = (os.environ.get("CODEX_REASONING_EFFORT") or "").strip() or DEFAULT_EFFORT
    default_perm = (os.environ.get("CODEX_PERMISSION_MODE") or "").strip() or DEFAULT_PERMISSION_MODE

    if cmd == "help":
        show_help(default_model, default_effort, default_perm)
        return 0

    try:
        codex_bin = resolve_codex_bin(opts.get("codex_bin"))
    except CodexClientError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    state_dir = resolve_state_dir()

    if opts.get("cwd"):
        if not pathlib.Path(opts["cwd"]).is_dir():
            sys.stderr.write(f"Error: Directory does not exist: '{opts['cwd']}'\n")
            return 1
    cwd_real = canonical_cwd(opts.get("cwd") or None)

    if cmd == "status":
        return handle_status(codex_bin, opts["process_model"], cwd_real, bool(opts.get("json_out")))

    if cmd == "quota":
        return handle_quota(codex_bin, opts["process_model"], cwd_real, bool(opts.get("json_out")))

    if cmd == "models":
        client = CodexAppServerClient(codex_bin=codex_bin, process_model=opts["process_model"])
        try:
            client.start(cwd_real)
            out = {"provider": "codex", "source": "live", "models": []}
            for m in client.list_models():
                if m.get("hidden"):
                    continue
                out["models"].append({
                    "id": m.get("id"),
                    "efforts": [e.get("reasoningEffort") for e in (m.get("supportedReasoningEfforts") or [])
                                if isinstance(e, dict) and e.get("reasoningEffort")],
                    "defaultEffort": m.get("defaultReasoningEffort"),
                    "cost": "subscription",
                })
            print(json.dumps(out, indent=2))
            return 0
        except CodexClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd == "reset":
        pin_path = session_file_for_cwd(state_dir, cwd_real, opts["tag"])
        pin_path.unlink(missing_ok=True)
        suffix = f" (tag: {opts['tag']})" if opts["tag"] else ""
        print(f"Session pin cleared for {cwd_real}{suffix}")
        return 0

    if cmd == "list":
        client = CodexAppServerClient(codex_bin=codex_bin, process_model=opts["process_model"])
        try:
            client.start(cwd_real)
            sessions = threads_for_cwd(client, cwd_real)
            print(json.dumps(sessions, ensure_ascii=False, indent=2))
            return 0
        except CodexClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd == "session":
        tag = opts["tag"]
        env_sid = (os.environ.get("CODEX_SESSION_ID") or "").strip()
        candidate = env_sid if (not tag and env_sid) else ""
        pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
        if not candidate and pin_path.is_file():
            candidate = pin_path.read_text(encoding="utf-8").strip()
        if not candidate:
            print("none")
            return 0
        client = CodexAppServerClient(codex_bin=codex_bin, process_model=opts["process_model"])
        try:
            client.start(cwd_real)
            if thread_exists(client, candidate, cwd_real):
                print(candidate)
            else:
                if candidate != env_sid:
                    pin_path.unlink(missing_ok=True)
                print("none")
            return 0
        except CodexClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd == "cleanup":
        client = CodexAppServerClient(codex_bin=codex_bin, process_model=opts["process_model"])
        try:
            client.start(cwd_real)
            rc = 0
            if opts["cleanup_all"]:
                cleaned = 0
                managed_file = state_dir / "managed_sessions.list"
                ids: list[str] = []
                with _state_lock(state_dir):
                    if managed_file.is_file():
                        ids = [
                            line.strip()
                            for line in managed_file.read_text(encoding="utf-8").splitlines()
                            if line.strip()
                        ]
                for msid in ids:
                    delete_session_cleanly(client, codex_bin, state_dir, msid)
                    print(f"Cleaned up managed session: {msid}")
                    cleaned += 1
                with _state_lock(state_dir):
                    managed_file.unlink(missing_ok=True)
                    if state_dir.is_dir():
                        for pf in state_dir.glob("*.id"):
                            pf.unlink(missing_ok=True)
                if cleaned == 0:
                    print("Cleared workspace pins (no managed sessions recorded).")
            elif positional:
                for sid in positional:
                    if session_is_managed(state_dir, sid):
                        delete_session_cleanly(client, codex_bin, state_dir, sid)
                        print(f"Cleaned up managed session: {sid}")
                    else:
                        sys.stderr.write(
                            f"Refusing to delete unmanaged session {sid}; only sessions created by this subagent skill can be cleaned up.\n"
                        )
                        rc = 1
            else:
                tag = opts["tag"]
                env_sid = (os.environ.get("CODEX_SESSION_ID") or "").strip()
                pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
                pin_lock_cm = _file_lock(pin_path.parent / f"{pin_path.name}.lock")
                pin_lock_cm.__enter__()
                try:
                    sid = ""
                    pin_owned = False
                    if not tag and env_sid:
                        sid = env_sid
                    elif pin_path.is_file():
                        sid = pin_path.read_text(encoding="utf-8").strip()
                        pin_owned = bool(sid)
                    if sid and session_is_managed(state_dir, sid):
                        delete_session_cleanly(client, codex_bin, state_dir, sid)
                        print(f"Cleaned up pinned managed session: {sid}")
                    elif sid:
                        if pin_owned:
                            pin_path.unlink(missing_ok=True)
                        sys.stderr.write(
                            f"Refusing to delete unmanaged session {sid}; detached the local pin but left the session untouched.\n"
                        )
                        rc = 1
                    else:
                        suffix = f" (tag: {tag})" if tag else ""
                        print(f"No pinned session to clean up for {cwd_real}{suffix}")
                finally:
                    pin_lock_cm.__exit__(None, None, None)
            return rc
        except CodexClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            return handle_turn(cmd, opts, positional, codex_bin, state_dir, cwd_real)
        except CodexClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    sys.stderr.write(f"Unknown command: {cmd}\n")
    show_help(default_model, default_effort, default_perm)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
