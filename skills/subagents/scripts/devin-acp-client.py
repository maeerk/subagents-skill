#!/usr/bin/env python3
"""
devin-acp-client.py - Zero-dependency ACP (Agent Client Protocol) client for Devin.

Replaces brittle CLI (`devin -p`) + SQLite scraping with native JSON-RPC 2.0
over stdio (`devin acp`), supporting ephemeral and persistent session lifecycles,
graceful cancellation (`session/cancel`), permission-mode mapping, and structured output.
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
import urllib.error
import urllib.request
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


DEFAULT_PERMISSION_MODE = "auto"

PERMISSION_MODE_MAP = {
    "dangerous": "bypass",
    "bypass": "bypass",
    "agent-full-access": "bypass",
    "full-access": "bypass",
    "accept-edits": "accept-edits",
    "workspace-write": "accept-edits",
    "code": "accept-edits",
    "smart": "smart",
    "auto": "ask",
    "ask": "ask",
    "read-only": "ask",
    "readonly": "ask",
    "plan": "plan",
}


def resolve_permission_mode(raw: str) -> str:
    key = (raw or "").strip().lower()  # an explicit empty value must fail, not become auto
    if key not in PERMISSION_MODE_MAP:
        valid = ", ".join(sorted(PERMISSION_MODE_MAP))
        raise AcpError(f"Invalid permission mode '{raw}'. Expected one of: {valid}")
    return PERMISSION_MODE_MAP[key]


class AcpError(RuntimeError):
    """Raised when the ACP server returns an error or exits unexpectedly."""


class AcpRpcError(AcpError):
    """Raised when the ACP server returns a JSON-RPC error response."""

    def __init__(self, method: str, code: Any, message: str) -> None:
        super().__init__(f"ACP {method} error ({code}): {message}")
        self.method = method
        self.code = code
        self.rpc_message = message


class CancelledError(RuntimeError):
    """Raised when execution is interrupted by SIGINT/SIGTERM."""


def resolve_devin_bin() -> str:
    env_bin = (os.environ.get("DEVIN_BIN") or "").strip()
    if env_bin:
        found_env = shutil.which(env_bin)
        if found_env:
            return found_env
        env_path = pathlib.Path(env_bin)
        if env_path.is_file() and os.access(env_path, os.X_OK):
            return str(env_path)
        raise AcpError(f"DEVIN_BIN='{env_bin}' does not exist or is not executable.")

    found = shutil.which("devin") or shutil.which("devin.exe")
    if found:
        return found
    candidates = [
        pathlib.Path.home() / ".local" / "bin" / "devin",
        pathlib.Path.home() / ".local" / "bin" / "devin.exe",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(pathlib.Path(local_app_data) / "Programs" / "devin" / "devin.exe")
    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    raise AcpError("devin binary not found. Set DEVIN_BIN or ensure 'devin' is in PATH.")


def resolve_devin_data_dir() -> pathlib.Path:
    env_dir = (os.environ.get("DEVIN_DATA_DIR") or "").strip()
    if env_dir:
        return pathlib.Path(env_dir)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data and (pathlib.Path(local_app_data) / "devin").is_dir():
        return pathlib.Path(local_app_data) / "devin"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = pathlib.Path(xdg_data) if xdg_data else (pathlib.Path.home() / ".local" / "share")
    return base / "devin"


def resolve_state_dir() -> pathlib.Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return pathlib.Path(xdg_cache) / "devin-subagent" / "sessions"
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        return pathlib.Path(local_app_data) / "devin-subagent" / "sessions"
    return pathlib.Path.home() / ".cache" / "devin-subagent" / "sessions"


def canonical_cwd(cwd: str | None = None) -> str:
    path = pathlib.Path(cwd).expanduser() if cwd else pathlib.Path.cwd()
    return os.path.realpath(str(path))


def _path_identity(value: str) -> str:
    p = pathlib.Path(value).expanduser()
    try:
        if not p.is_absolute():
            p = pathlib.Path.cwd() / p
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(str(p)))


def workspace_hash(cwd_real: str) -> str:
    norm = cwd_real.replace("\\", "/").lower() if os.name == "nt" else cwd_real
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def sanitize_tag(tag: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in tag)


def session_file_for_cwd(state_dir: pathlib.Path, cwd_real: str, tag: str = "") -> pathlib.Path:
    override = (os.environ.get("DEVIN_SUBAGENT_SESSION_FILE") or "").strip()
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
    """Cross-platform advisory lock used for state files and per-session pins."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt" and msvcrt is not None:
        with lock_path.open("a+b") as fh:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            while True:
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    time.sleep(0.05)
            try:
                yield
            finally:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        return
    with lock_path.open("a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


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
    override = (os.environ.get("DEVIN_SUBAGENT_SESSION_FILE") or "").strip()
    if override:
        ov_path = pathlib.Path(override)
        if ov_path.is_file():
            try:
                if ov_path.read_text(encoding="utf-8").strip() == sid:
                    ov_path.unlink(missing_ok=True)
            except OSError:
                pass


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


class AcpClient:
    """JSON-RPC 2.0 stdio client for `devin acp`."""

    def __init__(
        self,
        devin_bin: str,
        model: str | None = None,
        process_model: str | None = None,
        agent_type: str | None = None,
        cloud: bool = False,
        permission_mode: str = DEFAULT_PERMISSION_MODE,
        verbosity: int = 0,
        stream_text: bool = True,
    ) -> None:
        self.devin_bin = devin_bin
        self.model = model
        self.process_model = process_model
        self.agent_type = agent_type
        self.cloud = cloud
        self.acp_mode = resolve_permission_mode(permission_mode)
        self.verbosity = verbosity
        self.stream_text = stream_text

        self._next_id = 1
        self._write_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._msg_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._stderr_ring: collections.deque[str] = collections.deque(maxlen=50)
        self.proc: subprocess.Popen[str] | None = None

        self.active_session_id: str | None = None
        self.cancel_requested = threading.Event()
        self.interrupt_signal: int = 0

        # Per-turn accumulated state
        self._in_prompt: bool = False
        self._last_tool_log: dict[str, tuple[str, str]] = {}
        self.text_chunks: list[str] = []
        self.thought_chunks: list[str] = []
        self.tool_calls: dict[str, dict[str, Any]] = {}
        self.latest_usage: dict[str, Any] = {}
        self.plan_file_path: str | None = None

    def start(self, cwd: str) -> dict[str, Any]:
        cmd = [self.devin_bin, "acp"]
        if self.cloud:
            cmd.append("--cloud")
        else:
            if self.model:
                cmd.extend(["--model", self.model])
            if self.agent_type:
                cmd.extend(["--agent-type", self.agent_type])
        if self.process_model:
            cmd.extend(["--process-model", self.process_model])

        popen_kwargs: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        # Isolate process group on POSIX so Ctrl-C goes to this client first,
        # allowing graceful session/cancel -> session/delete or session/close.
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        try:
            self.proc = subprocess.Popen(cmd, **popen_kwargs)
        except OSError as exc:
            raise AcpError(f"Failed to launch '{self.devin_bin} acp': {exc}") from exc

        threading.Thread(target=self._drain_stderr, daemon=True).start()
        threading.Thread(target=self._read_stdout, daemon=True).start()

        init_result = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "devin-subagent-acp", "version": "1.1.0"},
            },
        )
        # ACP hosts do NOT reuse local CLI credentials: every fresh connection
        # starts unauthenticated and session/new fails with -32000 until we
        # authenticate. Auth is per-connection (nothing persists across runs),
        # but with a valid local login the devin-browser method completes
        # silently without opening a browser. DEVIN_API_KEY (or --api-key env)
        # is sent as meta.api_key for headless/SSH environments.
        auth_params: dict[str, Any] = {"methodId": "devin-browser"}
        api_key = (os.environ.get("DEVIN_API_KEY") or "").strip()
        if not api_key:
            # Fall back to a key file so non-login shells and GUI-launched
            # processes (which never source .zshenv/.bashrc) still authenticate
            # without a browser. First existing file wins, whitespace stripped.
            for candidate in (
                os.path.expanduser("~/.config/devin-subagent/api-key"),
                os.path.expanduser("~/.devin-api-key"),
            ):
                try:
                    with open(candidate, "r", encoding="utf-8") as fh:
                        api_key = fh.read().strip()
                    if api_key:
                        break
                except OSError:
                    continue
        if api_key:
            auth_params["_meta"] = {"api_key": api_key}
        try:
            self.request("authenticate", auth_params)
        except AcpError as exc:
            raise AcpError(
                f"ACP authenticate failed ({exc}). Sign in with 'devin auth login' "
                "or set DEVIN_API_KEY for headless use."
            ) from exc
        return init_result

    def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            for line in self.proc.stderr:
                stripped = line.rstrip("\r\n")
                with self._stderr_lock:
                    self._stderr_ring.append(stripped)
                if self.verbosity >= 3:
                    sys.stderr.write(f"[devin-stderr] {stripped}\n")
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
                        sys.stderr.write(f"[devin-acp] Non-JSON stdout line: {raw}\n")
                        sys.stderr.flush()
                    continue
                self._msg_queue.put(msg)
        except Exception:
            pass
        finally:
            self._msg_queue.put(None)

    def _send(self, payload: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise AcpError("ACP process stdin is closed.")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise AcpError(self._format_crash("Broken pipe writing to devin acp")) from exc

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _format_crash(self, prefix: str) -> str:
        with self._stderr_lock:
            tail = "\n".join(list(self._stderr_ring))
        if tail:
            return f"{prefix}\nRecent devin acp stderr:\n{tail}"
        return prefix

    def request(
        self,
        method: str,
        params: dict[str, Any],
        allow_cancel: bool = False,
        ignore_cancel: bool = False,
    ) -> dict[str, Any]:
        if not ignore_cancel and not allow_cancel and self.cancel_requested.is_set():
            raise CancelledError(f"Interrupted before {method}.")

        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        cancel_sent = False
        cancel_deadline: float | None = None

        while True:
            if not ignore_cancel and self.cancel_requested.is_set():
                if not allow_cancel:
                    raise CancelledError(f"Interrupted during {method}.")
                if not cancel_sent and self.active_session_id:
                    try:
                        self.notify("session/cancel", {"sessionId": self.active_session_id})
                    except Exception:
                        pass
                    cancel_sent = True
                    cancel_deadline = time.monotonic() + 2.0
                elif cancel_deadline is not None and time.monotonic() >= cancel_deadline:
                    raise CancelledError("Timed out waiting for session/cancel acknowledgement.")

            try:
                msg = self._msg_queue.get(timeout=0.1)
            except queue.Empty:
                if self.proc and self.proc.poll() is not None and self._msg_queue.empty():
                    raise AcpError(
                        self._format_crash(f"devin acp exited with code {self.proc.returncode} during {method}")
                    )
                continue

            if msg is None:
                raise AcpError(self._format_crash(f"devin acp closed stdout unexpectedly during {method}"))

            if "id" in msg and "method" not in msg:
                if msg["id"] == req_id:
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        raise AcpRpcError(method, err.get("code"), str(err.get("message") or ""))
                    result = msg.get("result") or {}
                    if allow_cancel and not ignore_cancel and (self.cancel_requested.is_set() or result.get("stopReason") == "cancelled"):
                        raise CancelledError("Turn cancelled.")
                    return result
            elif "id" in msg and "method" in msg:
                self._handle_server_request(msg)
            elif "method" in msg:
                self._handle_notification(msg)

    def _handle_server_request(self, msg: dict[str, Any]) -> None:
        req_id = msg["id"]
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "session/request_permission":
            options = params.get("options") or []
            chosen_id = self._select_permission_option(options, params=params)
            if chosen_id is not None:
                result: dict[str, Any] = {"outcome": {"outcome": "selected", "optionId": chosen_id}}
            else:
                result = {"outcome": {"outcome": "cancelled"}}
            self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
            return

        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            }
        )

    def _select_permission_option(
        self,
        options: list[dict[str, Any]],
        params: dict[str, Any] | None = None,
    ) -> str | None:
        if not options:
            return None
        tool_kind = str(((params or {}).get("toolCall") or {}).get("kind") or "").strip().lower()
        if self.acp_mode in ("ask", "plan"):
            preferred_kinds = ("reject_once", "reject_always")
        elif self.acp_mode == "accept-edits":
            preferred_kinds = (
                ("allow_always", "allow_once")
                if tool_kind == "edit"
                else ("reject_once", "reject_always")
            )
        else:
            preferred_kinds = ("allow_always", "allow_once")
        for kind in preferred_kinds:
            for opt in options:
                if opt.get("kind") == kind and opt.get("optionId"):
                    return str(opt["optionId"])
        return None

    def _handle_notification(self, msg: dict[str, Any]) -> None:
        method = msg.get("method", "")
        params = msg.get("params") or {}

        if method == "session/update":
            if not self._in_prompt:
                # Ignore historical replay notifications emitted during session/load
                return
            update = params.get("update") or {}
            kind = update.get("sessionUpdate", "")

            if kind == "agent_message_chunk":
                text = (update.get("content") or {}).get("text", "")
                if text:
                    self.text_chunks.append(text)
                    if self.stream_text:
                        sys.stdout.write(text)
                        sys.stdout.flush()

            elif kind == "agent_thought_chunk":
                text = (update.get("content") or {}).get("text", "")
                if text:
                    self.thought_chunks.append(text)
                    if self.verbosity >= 2 and self.stream_text:
                        sys.stderr.write(text)
                        sys.stderr.flush()

            elif kind in ("tool_call", "tool_call_update"):
                tc_id = str(update.get("toolCallId") or f"tc-{len(self.tool_calls)}")
                entry = self.tool_calls.setdefault(tc_id, {"toolCallId": tc_id})
                for key in ("title", "kind", "status"):
                    if key in update and update[key] is not None:
                        entry[key] = update[key]
                if self.verbosity >= 1:
                    title = str(entry.get("title") or entry.get("kind") or tc_id)
                    status = str(entry.get("status") or "running")
                    key_pair = (title, status)
                    if self._last_tool_log.get(tc_id) != key_pair:
                        self._last_tool_log[tc_id] = key_pair
                        sys.stderr.write(f"[tool:{status}] {title}\n")
                        sys.stderr.flush()

            elif kind == "usage_update":
                self.latest_usage = {
                    "used": update.get("used"),
                    "size": update.get("size"),
                    **(update.get("_meta") or {}),
                }

        elif method == "_cognition.ai/output" and self.verbosity >= 2:
            channel = params.get("channel", "acp")
            message = params.get("message", "")
            if message:
                sys.stderr.write(f"[{channel}] {message}\n")
                sys.stderr.flush()

    def session_new(self, cwd: str) -> dict[str, Any]:
        res = self.request("session/new", {"cwd": cwd, "mcpServers": []})
        self.active_session_id = res.get("sessionId")
        self.plan_file_path = (res.get("_meta") or {}).get("cognition.ai/planFilePath")
        return res

    def session_load(self, session_id: str, cwd: str) -> dict[str, Any]:
        res = self.request("session/load", {"sessionId": session_id, "cwd": cwd, "mcpServers": []})
        self.active_session_id = session_id
        self.plan_file_path = (res.get("_meta") or {}).get("cognition.ai/planFilePath")
        return res

    def session_set_mode(self, session_id: str, mode_id: str) -> None:
        self.request("session/set_mode", {"sessionId": session_id, "modeId": mode_id})

    def apply_model_config(self, session_id: str, model_spec: str, config_options: list[dict[str, Any]]) -> None:
        """Apply explicit model selection (including -max/-high/-medium thought-level mapping)."""
        if not model_spec or self.cloud:
            return
        model_values: set[str] = set()
        thought_values: set[str] = set()
        for opt in config_options:
            if opt.get("id") == "model":
                for choice in opt.get("options") or []:
                    if choice.get("value"):
                        model_values.add(str(choice["value"]))
            elif opt.get("id") == "thought_level":
                for choice in opt.get("options") or []:
                    if choice.get("value"):
                        thought_values.add(str(choice["value"]))

        target_model = model_spec
        target_thought: str | None = None
        if model_spec not in model_values:
            for suffix in ("max", "high", "medium"):
                if model_spec.endswith(f"-{suffix}"):
                    base = model_spec[: -(len(suffix) + 1)]
                    for candidate in (f"{base}-high", f"{base}-medium", base):
                        if candidate in model_values:
                            target_model = candidate
                            if suffix in thought_values:
                                target_thought = suffix
                            break
                    break

        try:
            self.request(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "model", "value": target_model},
            )
        except AcpError as exc:
            sys.stderr.write(f"Warning: could not set model '{model_spec}': {exc}\n")
            sys.stderr.flush()

        if target_thought:
            try:
                self.request(
                    "session/set_config_option",
                    {"sessionId": session_id, "configId": "thought_level", "value": target_thought},
                )
            except AcpError as exc:
                sys.stderr.write(f"Warning: could not set thought_level '{target_thought}': {exc}\n")
                sys.stderr.flush()

    def session_prompt(self, session_id: str, prompt_text: str) -> dict[str, Any]:
        self.text_chunks.clear()
        self.thought_chunks.clear()
        self.tool_calls.clear()
        self._last_tool_log.clear()
        self.latest_usage = {}
        self._in_prompt = True
        try:
            return self.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                allow_cancel=True,
            )
        finally:
            self._in_prompt = False

    def session_list(self, cwd: str | None = None) -> list[dict[str, Any]]:
        all_sessions: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        cursor: str | None = None
        for _ in range(50):
            params: dict[str, Any] = {}
            if cwd:
                params["cwd"] = cwd
            if cursor:
                params["cursor"] = cursor
            res = self.request("session/list", params)
            all_sessions.extend(res.get("sessions") or [])
            next_cursor = res.get("nextCursor")
            if not next_cursor or next_cursor in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)
        return all_sessions

    def session_close(self, session_id: str) -> None:
        self.request("session/close", {"sessionId": session_id}, ignore_cancel=True)

    def session_delete(self, session_id: str) -> None:
        self.request("session/delete", {"sessionId": session_id}, ignore_cancel=True)

    def _signal_process_tree(self, signum: int) -> None:
        if not self.proc:
            return
        if os.name == "posix":
            try:
                os.killpg(self.proc.pid, signum)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            if signum == signal.SIGTERM:
                self.proc.terminate()
            else:
                self.proc.kill()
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
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._signal_process_tree(signal.SIGTERM)
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._signal_process_tree(signal.SIGKILL)
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass


def show_help(default_model: str, default_perm: str) -> None:
    print(
        f"""Usage: devin-runner.sh <command> [options] [arguments...]

Commands:
  ephemeral [options] "<prompt>"
      Run a one-shot task in an isolated ACP session and automatically delete that
      session upon completion. Does not touch workspace pins. Aliases: oneshot.

  run [options] "<prompt>"
      Reuse the pinned persistent session for this workspace/tag (or start & pin
      a new one if none exists). Aliases: send.

  continue [options] "<prompt>"
      Continue the pinned persistent session for this workspace/tag (starts & pins
      a new session if none exists yet). Aliases: -c.

  new [options] "<prompt>"
      Start a fresh persistent Devin session for this workspace/tag and pin it.

  resume <session_id> [options] "<prompt>"
      Resume a specific Devin session by ID and pin it for this workspace/tag.
      Aliases: -r.

  session [-C <dir>] [-t <tag>]
      Print the active pinned persistent session ID for this workspace/tag, or 'none'.
      Aliases: current.

  reset [-C <dir>] [-t <tag>]
      Detach/clear the workspace pin file without deleting the Devin session.

  cleanup [-C <dir>] [-t <tag>] [<session_id>...] [--all]
      Orchestrator cleanup: permanently delete Devin session(s) via ACP session/delete,
      and clear matching pin files.
      Aliases: clean, close, rm, delete.

  list [-C <dir>]
      List Devin sessions in this workspace as JSON via ACP session/list. Aliases: ls.

  status [--json]
      Check 'devin daemon status', 'devin doctor', and cached/live quota. Aliases: doctor.

  quota [--raw] [--refresh] [--json]
      Query remaining daily/weekly Devin subscription quota via internal GetUserStatus
      RPC (unsupported interface; 45s local cache, zero token/ACU cost).

Options (for ephemeral, run, continue, new, resume):
  -m, --model <model>            Model to use (default: {default_model})
  -p, --permission-mode <mode>   Mode: auto|read-only|ask|plan|accept-edits|smart|bypass|dangerous
                                 (required unless --security-profile is given; no default)
  --security-profile <name>      read-only|workspace-write|strict-review|unrestricted
                                 (instead of -p; see also --security-execution)
  -t, --tag <name>               Named persistent session slot within the workspace
  -f, --prompt-file <file>       Load prompt text from a file instead of argument
  -C, --cwd <dir>                Run inside <dir> (session is pinned per canonical dir)
  -v, --verbosity <0|1|2|3>      Output detail (1: tools, 2: thoughts/mcp, 3: raw stderr)
  -n, --new                      Force a new persistent session and update the pin
  -e, --ephemeral                Run one-shot session with automatic cleanup on exit
      --export[=<path>]          Export structured conversation result to JSON file
      --json                     Emit structured JSON result to stdout
      --agent-type <type>        ACP agent type: summarizer|review|codemap
      --process-model <model>    ACP process model: daemon|in-process
      --cloud                    Relay ACP to Devin Cloud (ignores --model/--agent-type)
  -r, --resume <session_id>      Explicit session ID to resume
      --                         End option parsing (useful before single-token '-' prompts)

Environment Variables:
  DEVIN_BIN                      Explicit path to devin executable
  DEVIN_MODEL                    Default model (fallback: swe-2-1-max)
  DEVIN_PERMISSION_MODE          Permission mode used when -p is omitted
  DEVIN_VERBOSITY                Default verbosity level 0-3 (fallback: 0)
  DEVIN_PROCESS_MODEL            Default ACP process model (daemon|in-process)
  DEVIN_SESSION_ID               Override pinned session ID externally (when --tag unset)
  DEVIN_SUBAGENT_SESSION_FILE    Override workspace pin file path (when --tag unset)
"""
    )


def _parse_verbosity(raw: str) -> int:
    try:
        level = int(raw)
    except ValueError as exc:
        raise AcpError(f"Invalid verbosity level '{raw}': expected integer 0-3.") from exc
    if level < 0 or level > 3:
        raise AcpError(f"Invalid verbosity level '{raw}': expected 0, 1, 2, or 3.")
    return level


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

    env_verbosity = (os.environ.get("DEVIN_VERBOSITY") or "").strip()
    default_verbosity = _parse_verbosity(env_verbosity) if env_verbosity else 0

    opts: dict[str, Any] = {
        "model": (os.environ.get("DEVIN_MODEL") or "").strip() or "swe-2-1-max",
        "model_explicit": False,
        "permission_mode": None,
        "security_profile": None,
        "security_execution": None,
        "security_json": None,
        "security_resolution": None,
        "tag": "",
        "prompt_file": "",
        "cwd": "",
        "verbosity": default_verbosity,
        "force_new": cmd == "new",
        "ephemeral": cmd == "ephemeral",
        "export": False,
        "export_path": "",
        "json_out": False,
        "agent_type": None,
        "process_model": (os.environ.get("DEVIN_PROCESS_MODEL") or "").strip() or None,
        "cloud": False,
        "target_session": "",
        "cleanup_all": False,
        "raw": False,
        "refresh": False,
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
            if i >= len(rest):
                raise AcpError(f"{arg} requires a model name.")
            opts["model"] = rest[i]
            opts["model_explicit"] = True
        elif arg.startswith("--model="):
            opts["model"] = arg.split("=", 1)[1]
            opts["model_explicit"] = True
        elif arg in ("-p", "--permission", "--permission-mode"):
            i += 1
            if i >= len(rest):
                raise AcpError(f"{arg} requires a permission mode.")
            opts["permission_mode"] = rest[i]
        elif arg.startswith("--permission-mode=") or arg.startswith("--permission="):
            opts["permission_mode"] = arg.split("=", 1)[1]
        elif arg == "--security-profile":
            i += 1
            if i >= len(rest):
                raise AcpError("--security-profile requires a profile name.")
            opts["security_profile"] = rest[i]
        elif arg.startswith("--security-profile="):
            opts["security_profile"] = arg.split("=", 1)[1]
        elif arg == "--security-execution":
            i += 1
            if i >= len(rest):
                raise AcpError("--security-execution requires none, sandboxed, or unrestricted.")
            opts["security_execution"] = rest[i]
        elif arg.startswith("--security-execution="):
            opts["security_execution"] = arg.split("=", 1)[1]
        elif arg == "--security-json":
            i += 1
            if i >= len(rest):
                raise AcpError("--security-json requires a JSON object.")
            opts["security_json"] = rest[i]
        elif arg.startswith("--security-json="):
            opts["security_json"] = arg.split("=", 1)[1]
        elif arg in ("-t", "--tag"):
            i += 1
            if i >= len(rest):
                raise AcpError(f"{arg} requires a tag name.")
            opts["tag"] = rest[i]
        elif arg.startswith("--tag="):
            opts["tag"] = arg.split("=", 1)[1]
        elif arg in ("-f", "--prompt-file"):
            i += 1
            if i >= len(rest):
                raise AcpError(f"{arg} requires a file path.")
            opts["prompt_file"] = rest[i]
        elif arg.startswith("--prompt-file="):
            opts["prompt_file"] = arg.split("=", 1)[1]
        elif arg in ("-C", "--cwd"):
            i += 1
            if i >= len(rest):
                raise AcpError(f"{arg} requires a directory path.")
            opts["cwd"] = rest[i]
        elif arg.startswith("--cwd="):
            opts["cwd"] = arg.split("=", 1)[1]
        elif arg in ("-v", "--verbosity"):
            i += 1
            if i >= len(rest):
                raise AcpError(f"{arg} requires a level (0-3).")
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
        elif arg == "--agent-type":
            i += 1
            if i >= len(rest):
                raise AcpError("--agent-type requires a value (summarizer|review|codemap).")
            opts["agent_type"] = rest[i]
        elif arg.startswith("--agent-type="):
            opts["agent_type"] = arg.split("=", 1)[1]
        elif arg == "--process-model":
            i += 1
            if i >= len(rest):
                raise AcpError("--process-model requires a value (daemon|in-process).")
            opts["process_model"] = rest[i]
        elif arg.startswith("--process-model="):
            opts["process_model"] = arg.split("=", 1)[1]
        elif arg == "--cloud":
            opts["cloud"] = True
        elif arg in ("-r", "--resume"):
            i += 1
            if i >= len(rest):
                raise AcpError(f"{arg} requires a session ID.")
            opts["target_session"] = rest[i]
        elif arg.startswith("--resume="):
            opts["target_session"] = arg.split("=", 1)[1]
        elif arg in ("--all", "--all-managed"):
            opts["cleanup_all"] = True
        elif arg == "--raw":
            opts["raw"] = True
        elif arg == "--refresh":
            opts["refresh"] = True
        elif arg == "-":
            positional.append(arg)
        elif arg.startswith("-"):
            if any(ch.isspace() for ch in arg):
                positional.append(arg)
            else:
                raise AcpError(f"Unknown option '{arg}'. Use '--' before single-token prompts starting with '-'.")
        else:
            positional.append(arg)
        i += 1

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            sec_res, perm = security_policy.resolve_adapter_security(
                "devin",
                permission_mode=opts.get("permission_mode"),
                security_profile=opts.get("security_profile"),
                security_execution=opts.get("security_execution"),
                security_json=opts.get("security_json"),
                cwd=opts.get("cwd") or os.getcwd(),
            )
        except security_policy.SecurityPolicyError as exc:
            raise AcpError(str(exc)) from exc
        opts["security_resolution"] = sec_res
        opts["permission_mode"] = perm
        resolve_permission_mode(str(opts["permission_mode"]))

    return cmd, opts, positional


def _session_cwd_value(session: dict[str, Any]) -> str:
    for key in ("cwd", "cwdReal", "workspace", "workspaceRoot", "workspacePath", "folder"):
        value = session.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def sessions_for_cwd(client: AcpClient, cwd_real: str) -> list[dict[str, Any]]:
    """List sessions for a workspace, normalizing symlinked cwd values locally.

    Some CLI versions filter session/list using the literal cwd supplied at
    session creation. Merging the server-filtered result with a local realpath
    filter over the unfiltered list keeps symlinked workspace paths visible.
    """
    direct = client.session_list(cwd_real)
    try:
        all_sessions = client.session_list(None)
    except Exception:
        all_sessions = []
    target = _path_identity(cwd_real)
    keyed = [s for s in all_sessions if _session_cwd_value(s)]
    if not keyed:
        return direct
    merged: dict[str, dict[str, Any]] = {}
    for sess in direct:
        sid = str(sess.get("sessionId") or sess.get("id") or "")
        if sid:
            merged[sid] = sess
    for sess in keyed:
        if _path_identity(_session_cwd_value(sess)) == target:
            sid = str(sess.get("sessionId") or sess.get("id") or "")
            if sid:
                merged.setdefault(sid, sess)
    return list(merged.values())


def session_exists_via_acp(client: AcpClient, sid: str, cwd_real: str) -> bool:
    if not sid:
        return False
    sessions = sessions_for_cwd(client, cwd_real)
    return any(s.get("sessionId") == sid for s in sessions)


def fallback_delete_session(devin_bin: str, data_dir: pathlib.Path, sid: str) -> None:
    if not sid:
        return
    try:
        subprocess.run([devin_bin, "rm", "--force", sid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except Exception:
        pass
    for artifact in (
        data_dir / "cli" / "session_locks" / f"{sid}.lock",
        data_dir / "cli" / "transcripts" / f"{sid}.json",
        data_dir / "summaries" / f"{sid}.md",
    ):
        try:
            artifact.unlink(missing_ok=True)
        except OSError:
            pass


def delete_session_cleanly(
    client: AcpClient | None,
    devin_bin: str,
    data_dir: pathlib.Path,
    state_dir: pathlib.Path,
    sid: str,
    plan_file_path: str | None = None,
) -> None:
    if not sid:
        return
    deleted_via_acp = False
    if client is not None:
        try:
            client.session_delete(sid)
            deleted_via_acp = True
        except Exception:
            deleted_via_acp = False

    if not deleted_via_acp:
        fallback_delete_session(devin_bin, data_dir, sid)

    if plan_file_path:
        p = pathlib.Path(plan_file_path)
        try:
            if p.is_file() and p.stat().st_size == 0:
                p.unlink(missing_ok=True)
        except OSError:
            pass

    clear_matching_pins(state_dir, sid)
    unregister_managed_session(state_dir, sid)


def handle_turn(
    cmd: str,
    opts: dict[str, Any],
    positional: list[str],
    devin_bin: str,
    data_dir: pathlib.Path,
    state_dir: pathlib.Path,
    cwd_real: str,
) -> int:
    if cmd == "resume" and not opts["target_session"]:
        if not positional:
            raise AcpError("session_id is required. Usage: devin-runner.sh resume <session_id> \"<prompt>\"")
        opts["target_session"] = positional.pop(0)

    prompt = " ".join(positional)
    prompt_file = opts["prompt_file"]
    if prompt_file and prompt:
        raise AcpError("Specify either a prompt or --prompt-file, not both.")
    if prompt_file:
        pfile = pathlib.Path(prompt_file)
        if pfile.is_dir():
            raise AcpError(f"Prompt file is a directory: '{prompt_file}'")
        try:
            prompt = pfile.read_text(encoding="utf-8")
        except OSError as exc:
            raise AcpError(f"Prompt file is not readable: '{prompt_file}' ({exc})") from exc
    elif prompt == "-" or (not prompt and not sys.stdin.isatty()):
        prompt = sys.stdin.read()

    if not prompt:
        raise AcpError("Prompt is required (pass inline string, --prompt-file, or pipe via stdin).")

    ephemeral = bool(opts["ephemeral"])
    tag = opts["tag"]
    force_new = bool(opts["force_new"])
    target_session = opts["target_session"]

    client = AcpClient(
        devin_bin=devin_bin,
        model=opts["model"],
        process_model=opts["process_model"],
        agent_type=opts["agent_type"],
        cloud=opts["cloud"],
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

    created_new = False
    sid = ""
    pin_source: str | None = None  # "explicit", "env", or "pin"
    pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
    prompt_res: dict[str, Any] = {}
    pin_lock_cm = (
        _file_lock(pin_path.parent / f"{pin_path.name}.lock")
        if not ephemeral
        else contextlib.nullcontext()
    )
    pin_lock_cm.__enter__()
    turn_start = time.monotonic()
    turn_started_wall = time.time()

    try:
        client.start(cwd_real)

        # Resolve target session ID
        if not ephemeral:
            if cmd == "resume" or target_session:
                sid = target_session
                pin_source = "explicit"
            elif not force_new:
                env_sid = (os.environ.get("DEVIN_SESSION_ID") or "").strip()
                if not tag and env_sid:
                    sid = env_sid
                    pin_source = "env"
                elif pin_path.is_file():
                    candidate = pin_path.read_text(encoding="utf-8").strip()
                    if candidate:
                        sid = candidate
                        pin_source = "pin"

        loaded = False
        if sid:
            try:
                load_res = client.session_load(sid, cwd_real)
                loaded = True
                if opts["model_explicit"]:
                    client.apply_model_config(sid, opts["model"], load_res.get("configOptions") or [])
            except AcpRpcError:
                if pin_source == "explicit":
                    raise
                if pin_source == "env":
                    sys.stderr.write(f"Warning: DEVIN_SESSION_ID='{sid}' could not be loaded; creating new session.\n")
                    sys.stderr.flush()
                elif pin_source == "pin":
                    pin_path.unlink(missing_ok=True)
                sid = ""

        if not loaded:
            new_res = client.session_new(cwd_real)
            sid = str(new_res.get("sessionId") or "")
            if not sid:
                raise AcpError("ACP session/new did not return a sessionId.")
            created_new = True
            if opts["model"].endswith("-max"):
                for opt in new_res.get("configOptions") or []:
                    if opt.get("id") == "thought_level" and opt.get("currentValue") != "max":
                        client.apply_model_config(sid, opts["model"], new_res.get("configOptions") or [])
                        break

        # Pin/register before the first turn so a managed session is never
        # orphaned if the turn itself fails or is interrupted.
        if not ephemeral and (cmd == "resume" or created_new or target_session):
            _atomic_write_text(pin_path, f"{sid}\n")
            if created_new:
                register_managed_session(state_dir, sid)

        client.session_set_mode(sid, client.acp_mode)
        turn_start = time.monotonic()
        turn_started_wall = time.time()
        prompt_res = client.session_prompt(sid, prompt)
        turn_elapsed_ms = (time.monotonic() - turn_start) * 1000.0

        full_text = "".join(client.text_chunks)
        if not opts["json_out"] and full_text and not full_text.endswith("\n"):
            sys.stdout.write("\n")
            sys.stdout.flush()

        payload = {
            "sessionId": sid,
            "stopReason": prompt_res.get("stopReason"),
            "text": full_text,
            "thoughts": "".join(client.thought_chunks),
            "toolCalls": list(client.tool_calls.values()),
            "usage": prompt_res.get("usage") or client.latest_usage,
            "model": str(opts["model"]) if opts.get("model") else None,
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
                else (pathlib.Path(cwd_real) / f"devin-export-{sid}.json")
            )
            _atomic_write_text(export_dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

        return 0

    except CancelledError:
        sig = client.interrupt_signal or signal.SIGINT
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
                "model": str(opts["model"]) if opts.get("model") else None,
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
                else (pathlib.Path(cwd_real) / f"devin-export-{sid or 'interrupted'}.json")
            )
            with contextlib.suppress(Exception):
                _atomic_write_text(export_dest, json.dumps(partial, ensure_ascii=False, indent=2) + "\n")
        return 128 + sig

    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if sid:
            if ephemeral:
                delete_session_cleanly(client, devin_bin, data_dir, state_dir, sid, client.plan_file_path)
            else:
                try:
                    client.session_close(sid)
                except Exception:
                    pass
        try:
            pin_lock_cm.__exit__(None, None, None)
        finally:
            client.shutdown()


def _iso_utc_devin(unix_ts: Any) -> str | None:
    try:
        ts = int(unix_ts)
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _read_devin_credentials(data_dir: pathlib.Path) -> tuple[str, str, str]:
    """Return (api_server_url, token, cred_key_id) without logging secrets."""
    api_server = "https://server.codeium.com"
    cred_path = data_dir / "credentials.toml"
    cred_vals: dict[str, str] = {}
    if cred_path.is_file():
        try:
            for line in cred_path.read_text(encoding="utf-8").splitlines():
                m = re.match(r'^\s*([A-Za-z0-9_]+)\s*=\s*"([^"]*)"', line)
                if m:
                    cred_vals[m.group(1)] = m.group(2)
        except OSError:
            pass
    if cred_vals.get("api_server_url"):
        api_server = cred_vals["api_server_url"].rstrip("/")

    token = ""
    key_id = "none"
    env_key = (os.environ.get("DEVIN_API_KEY") or "").strip()
    if env_key:
        token = env_key
        key_id = f"env:{hashlib.sha256(env_key.encode('utf-8')).hexdigest()[:12]}"
    elif cred_vals.get("windsurf_api_key"):
        token = cred_vals["windsurf_api_key"].strip()
        key_id = f"toml:{hashlib.sha256(f'{cred_path}:{token}'.encode('utf-8')).hexdigest()[:12]}"

    if token and not token.startswith("devin-session-token$"):
        token = f"devin-session-token${token}"
    return api_server, token, key_id


def _devin_cli_version(devin_bin: str) -> str:
    try:
        res = subprocess.run([devin_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
        out = (res.stdout or res.stderr or "").strip()
        m = re.search(r"\b(\d+\.\d+\.\d+)\b", out)
        if m:
            return m.group(1)
    except Exception:
        pass
    return "3000.15.14"


def _redact_sensitive(value: Any) -> Any:
    """Recursively redact credential-like values while preserving raw response shape."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            compact = re.sub(r"[^a-z0-9]", "", str(key).lower())
            sensitive = (
                compact in {"token", "apikey", "secret", "password", "authorization", "credential", "credentials"}
                or compact.endswith(("accesstoken", "refreshtoken", "sessiontoken", "bearertoken"))
                or "apikey" in compact
                or "secret" in compact
            )
            out[str(key)] = "<redacted>" if sensitive else _redact_sensitive(item)
        return out
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


def _normalize_devin_quota(raw_resp: dict[str, Any], fetched_at: str, include_raw: bool = False) -> dict[str, Any]:
    us = raw_resp.get("userStatus") if isinstance(raw_resp.get("userStatus"), dict) else {}
    ps = us.get("planStatus") if isinstance(us.get("planStatus"), dict) else {}
    pi = ps.get("planInfo") if isinstance(ps.get("planInfo"), dict) else {}

    windows: list[dict[str, Any]] = []
    for wname, rem_key, reset_key in (
        ("daily", "dailyQuotaRemainingPercent", "dailyQuotaResetAtUnix"),
        ("weekly", "weeklyQuotaRemainingPercent", "weeklyQuotaResetAtUnix"),
    ):
        rem = ps.get(rem_key) if rem_key in ps else us.get(rem_key)
        raw_reset = ps.get(reset_key) if reset_key in ps else us.get(reset_key)
        try:
            reset_unix: int | None = int(raw_reset) if raw_reset is not None else None
        except (TypeError, ValueError):
            reset_unix = None
        if rem is None and reset_unix:
            rem = 0  # the service omits zero values: an empty window arrives as a reset time only
        if isinstance(rem, (int, float)):
            rem_f = round(float(rem), 1)
            used_f = round(max(0.0, 100.0 - rem_f), 1)
            windows.append(
                {
                    "name": wname,
                    "remainingPercent": rem_f,
                    "usedPercent": used_f,
                    "resetAtUnix": reset_unix,
                    "resetAt": _iso_utc_devin(reset_unix),
                }
            )

    payload: dict[str, Any] = {
        "subagent": "devin",
        "available": bool(windows),
        "source": "devin-get-user-status",
        "unsupportedInterface": True,
        "fetchedAt": fetched_at,
        "plan": pi.get("planName"),
        "teamsTier": pi.get("teamsTier") or us.get("teamsTier"),
        "billingStrategy": pi.get("billingStrategy"),
        "billingWindow": {
            "start": ps.get("planStart"),
            "end": ps.get("planEnd"),
        },
        "windows": windows,
        "credits": {
            "availablePromptCredits": ps.get("availablePromptCredits"),
            "usedPromptCredits": ps.get("usedPromptCredits"),
            "flexCreditBalance": ps.get("flexCreditBalance"),
        },
    }
    if include_raw:
        payload["rawUserStatus"] = _redact_sensitive(us)
    return payload


def fetch_devin_quota(
    devin_bin: str,
    data_dir: pathlib.Path,
    state_dir: pathlib.Path,
    refresh: bool = False,
    include_raw: bool = False,
) -> dict[str, Any]:
    api_server, token, key_id = _read_devin_credentials(data_dir)
    if not token:
        return {
            "subagent": "devin",
            "available": False,
            "source": "devin-get-user-status",
            "unsupportedInterface": True,
            "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reason": "No Devin credentials found. Run 'devin auth login' or set DEVIN_API_KEY.",
            "windows": [],
        }

    cache_path = state_dir.parent / "quota_cache.json"
    if not refresh and not include_raw and cache_path.is_file():
        try:
            with _state_lock(state_dir):
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if (
                isinstance(cached, dict)
                and cached.get("keyId") == key_id
                and isinstance(cached.get("cachedAtUnix"), (int, float))
                and (time.time() - float(cached["cachedAtUnix"])) <= 45.0
                and isinstance(cached.get("payload"), dict)
            ):
                return cached["payload"]
        except (OSError, json.JSONDecodeError):
            pass

    ver = _devin_cli_version(devin_bin)
    url = f"{api_server}/exa.seat_management_pb.SeatManagementService/GetUserStatus"
    body = json.dumps(
        {
            "metadata": {
                "ideName": "devin-cli",
                "ideType": "chisel",
                "ideVersion": ver,
                "extensionName": "chisel",
                "extensionVersion": ver,
                "apiKey": token,
                "locale": "en",
                "os": "darwin" if sys.platform == "darwin" else ("windows" if os.name == "nt" else "linux"),
            }
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))
        if not isinstance(raw_resp, dict):
            raise ValueError("GetUserStatus returned a non-object JSON response")
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "subagent": "devin",
            "available": False,
            "source": "devin-get-user-status",
            "unsupportedInterface": True,
            "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "reason": f"GetUserStatus request failed: {exc}",
            "windows": [],
        }

    fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    normalized = _normalize_devin_quota(raw_resp, fetched_at, include_raw=False)
    try:
        with _state_lock(state_dir):
            _atomic_write_text(
                cache_path,
                json.dumps({"keyId": key_id, "cachedAtUnix": time.time(), "payload": normalized}, ensure_ascii=False) + "\n",
            )
            try:
                os.chmod(cache_path, 0o600)
            except OSError:
                pass
    except OSError:
        pass
    if include_raw:
        return _normalize_devin_quota(raw_resp, fetched_at, include_raw=True)
    return normalized


def main(argv: list[str]) -> int:
    try:
        cmd, opts, positional = parse_args(argv)
    except AcpError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    default_model = (os.environ.get("DEVIN_MODEL") or "").strip() or "swe-2-1-max"
    default_perm = (os.environ.get("DEVIN_PERMISSION_MODE") or "").strip() or DEFAULT_PERMISSION_MODE

    if cmd == "help":
        show_help(default_model, default_perm)
        return 0

    try:
        devin_bin = resolve_devin_bin()
    except AcpError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    data_dir = resolve_devin_data_dir()
    state_dir = resolve_state_dir()

    if opts.get("cwd"):
        if not pathlib.Path(opts["cwd"]).expanduser().is_dir():
            sys.stderr.write(f"Error: Directory does not exist: '{opts['cwd']}'\n")
            return 1
    cwd_real = canonical_cwd(opts.get("cwd") or None)

    if cmd == "status":
        try:
            if opts.get("json_out"):
                r1 = subprocess.run([devin_bin, "daemon", "status"], capture_output=True, text=True, check=False)
                r2 = subprocess.run([devin_bin, "doctor", "--json"], capture_output=True, text=True, check=False)
                doctor_obj: Any = None
                try:
                    doctor_obj = json.loads(r2.stdout) if r2.stdout.strip() else None
                except json.JSONDecodeError:
                    doctor_obj = (r2.stdout or r2.stderr or "").strip()
                quota_obj = fetch_devin_quota(devin_bin, data_dir, state_dir, refresh=bool(opts.get("refresh")))
                reason = str(quota_obj.get("reason") or "")
                auth_state = "authenticated" if quota_obj.get("windows") else ("unauthenticated" if "No Devin credentials" in reason else "unknown")
                print(
                    json.dumps(
                        {
                            "subagent": "devin",
                            "transport": "devin acp",
                            "authState": auth_state,
                            "daemon": {"exitCode": r1.returncode, "output": (r1.stdout or r1.stderr or "").strip()},
                            "doctor": {"exitCode": r2.returncode, "result": doctor_obj},
                            "quota": quota_obj,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return r2.returncode if r2.returncode != 0 else r1.returncode
            r1 = subprocess.run([devin_bin, "daemon", "status"], check=False)
            r2 = subprocess.run([devin_bin, "doctor"], check=False)
            return r2.returncode if r2.returncode != 0 else r1.returncode
        except OSError as exc:
            sys.stderr.write(f"Error running '{devin_bin}': {exc}\n")
            return 1

    if cmd == "quota":
        q = fetch_devin_quota(
            devin_bin,
            data_dir,
            state_dir,
            refresh=bool(opts.get("refresh")),
            include_raw=bool(opts.get("raw")),
        )
        if opts.get("json_out"):
            print(json.dumps(q, ensure_ascii=False, indent=2))
        else:
            print(f"Subagent:  devin ({q.get('plan') or 'unknown'})")
            suffix = " (unsupported internal GetUserStatus RPC)" if q.get("unsupportedInterface") else ""
            print(f"Available: {q.get('available')}{suffix}")
            for w in q.get("windows") or []:
                print(
                    f"Window[{w['name']}]: {w.get('remainingPercent')}% remaining "
                    f"({w.get('usedPercent')}% used, resets {w.get('resetAt') or w.get('resetAtUnix')})"
                )
            if q.get("reason"):
                print(f"Reason:    {q['reason']}")
        return 0 if q.get("available") else 1

    if cmd == "reset":
        pin_path = session_file_for_cwd(state_dir, cwd_real, opts["tag"])
        with _file_lock(pin_path.parent / f"{pin_path.name}.lock"):
            pin_path.unlink(missing_ok=True)
        suffix = f" (tag: {opts['tag']})" if opts["tag"] else ""
        print(f"Session pin cleared for {cwd_real}{suffix}")
        return 0

    if cmd == "list":
        client = AcpClient(devin_bin=devin_bin, process_model=opts["process_model"], cloud=opts["cloud"])
        try:
            client.start(cwd_real)
            sessions = sessions_for_cwd(client, cwd_real)
            print(json.dumps(sessions, ensure_ascii=False, indent=2))
            return 0
        except AcpError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd == "session":
        tag = opts["tag"]
        env_sid = (os.environ.get("DEVIN_SESSION_ID") or "").strip()
        candidate = env_sid if (not tag and env_sid) else ""
        pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
        if not candidate and pin_path.is_file():
            candidate = pin_path.read_text(encoding="utf-8").strip()
        if not candidate:
            print("none")
            return 0
        client = AcpClient(devin_bin=devin_bin, process_model=opts["process_model"], cloud=opts["cloud"])
        try:
            client.start(cwd_real)
            if session_exists_via_acp(client, candidate, cwd_real):
                print(candidate)
            else:
                if candidate != env_sid:
                    pin_path.unlink(missing_ok=True)
                print("none")
            return 0
        except AcpError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd == "cleanup":
        client = AcpClient(devin_bin=devin_bin, process_model=opts["process_model"], cloud=opts["cloud"])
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
                    delete_session_cleanly(client, devin_bin, data_dir, state_dir, msid)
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
                        delete_session_cleanly(client, devin_bin, data_dir, state_dir, sid)
                        print(f"Cleaned up managed session: {sid}")
                    else:
                        sys.stderr.write(
                            f"Refusing to delete unmanaged session {sid}; only sessions created by this subagent skill can be cleaned up.\n"
                        )
                        rc = 1
            else:
                tag = opts["tag"]
                env_sid = (os.environ.get("DEVIN_SESSION_ID") or "").strip()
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
                        delete_session_cleanly(client, devin_bin, data_dir, state_dir, sid)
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
        except AcpError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1
        finally:
            client.shutdown()

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            return handle_turn(cmd, opts, positional, devin_bin, data_dir, state_dir, cwd_real)
        except AcpError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    sys.stderr.write(f"Unknown command: {cmd}\n")
    show_help(default_model, default_perm)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
