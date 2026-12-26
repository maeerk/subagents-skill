#!/usr/bin/env python3
"""
gemini-acp-client.py - Zero-dependency ACP client for Google Antigravity CLI (`agy acp`).

Talks directly to the native `agy acp` stdio JSON-RPC 2.0 server using only the
Python standard library. Supports ephemeral and persistent session lifecycles,
per-workspace/tag pins with cross-platform locking, dynamic Gemini model/effort
mapping, safe non-interactive permission handling, graceful cancellation, exact
managed-session cleanup, and structured JSON output.
"""

from __future__ import annotations

import collections
import contextlib
import datetime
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
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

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


DEFAULT_MODEL = "gemini-4-hydrogen-medium"
FALLBACK_MODEL = "gemini-4-carbon-medium"
DEFAULT_EFFORT = "medium"
DEFAULT_PERMISSION_MODE = "auto"
CLIENT_VERSION = "1.0.0"

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
BRACKET_EFFORT_RE = re.compile(r"^(.+)\[([A-Za-z0-9][A-Za-z0-9_-]{0,31})\]$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


QUOTA_EXIT = 75  # EX_TEMPFAIL: refused for quota — telemetry must not score it as a model failure
# agy reports a refusal as ordinary answer text ending the turn, so only the last line tells.
QUOTA_NOTICE = re.compile(r"\u26a0 Individual quota reached\.[^\n]*\s*\Z")


class GeminiClientError(RuntimeError):
    """Raised when `agy acp` returns an error or exits unexpectedly."""


class GeminiRpcError(GeminiClientError):
    """Raised when the ACP server returns a JSON-RPC error response."""

    def __init__(self, method: str, code: Any, message: str) -> None:
        super().__init__(f"ACP {method} error ({code}): {message}")
        self.method = method
        self.code = code
        self.rpc_message = message


class CancelledError(RuntimeError):
    """Raised when execution is interrupted by SIGINT/SIGTERM or cancelled remotely."""


def resolve_agy_bin(explicit_path: Optional[str] = None) -> str:
    """Resolve the native Antigravity CLI executable."""
    for raw in (explicit_path, os.environ.get("AGY_BIN"), os.environ.get("GEMINI_AGY_BIN")):
        cand_str = (raw or "").strip()
        if not cand_str:
            continue
        found_env = shutil.which(cand_str)
        if found_env:
            return found_env
        cand_path = pathlib.Path(cand_str).expanduser()
        if cand_path.is_file() and os.access(str(cand_path), os.X_OK):
            return str(cand_path)
        raise GeminiClientError(f"Configured agy binary '{cand_str}' does not exist or is not executable.")

    for name in ("agy", "agy.exe", "agy.cmd"):
        found = shutil.which(name)
        if found:
            return found

    candidates = [
        pathlib.Path.home() / ".local" / "bin" / "agy",
        pathlib.Path("/usr/local/bin/agy"),
        pathlib.Path("/opt/homebrew/bin/agy"),
    ]
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.extend(
            [
                pathlib.Path(local_appdata) / "Programs" / "agy" / "agy.exe",
                pathlib.Path(local_appdata) / "agy" / "agy.exe",
            ]
        )
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(pathlib.Path(appdata) / "npm" / "agy.cmd")

    for cand in candidates:
        if cand.is_file() and os.access(str(cand), os.X_OK):
            return str(cand)

    raise GeminiClientError("agy binary not found. Ensure 'agy' is in PATH or set AGY_BIN.")


def resolve_state_dir() -> pathlib.Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return pathlib.Path(xdg_cache) / "gemini-subagent" / "sessions"
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        return pathlib.Path(local_app_data) / "gemini-subagent" / "sessions"
    return pathlib.Path.home() / ".cache" / "gemini-subagent" / "sessions"


def resolve_agy_data_dir() -> pathlib.Path:
    """Resolve agy's default CLI application-data directory for exact managed cleanup."""
    configured = (os.environ.get("GEMINI_SUBAGENT_AGY_DATA_DIR") or "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    return pathlib.Path.home() / ".gemini" / "antigravity-cli"


def canonical_cwd(cwd: Optional[str] = None) -> str:
    path = pathlib.Path(cwd).expanduser() if cwd else pathlib.Path.cwd()
    return os.path.realpath(str(path))


def _path_identity(path_value: str) -> str:
    try:
        value = os.path.realpath(os.path.expanduser(path_value))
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
    override = (os.environ.get("GEMINI_SUBAGENT_SESSION_FILE") or "").strip()
    if override and not tag:
        return pathlib.Path(override).expanduser()
    whash = workspace_hash(cwd_real)
    if tag:
        return state_dir / f"{whash}__{sanitize_tag(tag)}.id"
    return state_dir / f"{whash}.id"


def pin_meta_path(pin_path: pathlib.Path) -> pathlib.Path:
    return pin_path.with_name(pin_path.name + ".meta.json")


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _file_lock(lock_path: pathlib.Path) -> Iterator[None]:
    """Cross-platform best-effort exclusive file lock (fcntl on POSIX, msvcrt on Windows)."""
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


def read_managed_sessions(state_dir: pathlib.Path) -> List[str]:
    managed_file = state_dir / "managed_sessions.list"
    if not managed_file.is_file():
        return []
    try:
        return [
            line.strip()
            for line in managed_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except OSError:
        return []


def register_managed_session(state_dir: pathlib.Path, sid: str) -> None:
    if not sid:
        return
    with _state_lock(state_dir):
        managed_file = state_dir / "managed_sessions.list"
        lines = read_managed_sessions(state_dir)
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
        lines = [line for line in read_managed_sessions(state_dir) if line != sid]
        if lines:
            _atomic_write_text(managed_file, "\n".join(lines) + "\n")
        else:
            managed_file.unlink(missing_ok=True)


def all_managed_session_ids(state_dir: pathlib.Path) -> List[str]:
    """Return managed IDs from the registry plus managed pin metadata fallback."""
    ids: Set[str] = set(read_managed_sessions(state_dir))
    if state_dir.is_dir():
        for meta_path in state_dir.glob("*.id.meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            sid = str(meta.get("sessionId") or "")
            if sid and meta.get("createdBy") == "gemini-subagent" and meta.get("managed"):
                ids.add(sid)
    return sorted(ids)


def normalize_session_id(raw: str) -> str:
    value = (raw or "").strip()
    if not value or not SESSION_ID_RE.match(value):
        raise GeminiClientError(f"Invalid Gemini/ACP session ID '{raw}'.")
    return value


def read_pin(pin_path: pathlib.Path) -> str:
    try:
        first = pin_path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return ""
    try:
        return normalize_session_id(first)
    except GeminiClientError:
        return ""


def write_pin(pin_path: pathlib.Path, sid: str, cwd_real: str, tag: str, managed: bool, extra: Optional[Dict[str, Any]] = None) -> None:
    _atomic_write_text(pin_path, sid + "\n")
    metadata: Dict[str, Any] = {
        "sessionId": sid,
        "cwd": cwd_real,
        "tag": tag,
        "managed": bool(managed),
        "createdBy": "gemini-subagent",
        "updatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if extra:
        metadata.update(extra)
    _atomic_write_text(pin_meta_path(pin_path), json.dumps(metadata, ensure_ascii=False, indent=2) + "\n")


def remove_pin(pin_path: pathlib.Path) -> None:
    pin_path.unlink(missing_ok=True)
    pin_meta_path(pin_path).unlink(missing_ok=True)


def clear_matching_pins(state_dir: pathlib.Path, sid: str) -> None:
    if not sid or not state_dir.is_dir():
        return
    for pin_path in state_dir.glob("*.id"):
        if read_pin(pin_path) == sid:
            remove_pin(pin_path)
    override = (os.environ.get("GEMINI_SUBAGENT_SESSION_FILE") or "").strip()
    if override:
        ov_path = pathlib.Path(override).expanduser()
        if ov_path.is_file() and read_pin(ov_path) == sid:
            remove_pin(ov_path)


def read_pin_metadata(pin_path: pathlib.Path) -> Dict[str, Any]:
    try:
        data = json.loads(pin_meta_path(pin_path).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def session_is_managed(state_dir: pathlib.Path, sid: str) -> bool:
    if not sid:
        return False
    if sid in read_managed_sessions(state_dir):
        return True
    if state_dir.is_dir():
        for meta_path in state_dir.glob("*.id.meta.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if meta.get("sessionId") == sid and meta.get("createdBy") == "gemini-subagent" and meta.get("managed"):
                return True
    return False


def _mode_lookup_key(raw: str) -> str:
    return re.sub(r"[-_\s]", "", raw.strip().lower())


def normalize_permission_mode(raw: str) -> Tuple[str, bool, str]:
    """Return (native_acp_mode, use_skip_permissions_flag, canonical_label)."""
    key = _mode_lookup_key(raw or "")  # an explicit empty value must fail, not become auto
    table: Dict[str, Tuple[str, bool, str]] = {
        "bypass": ("auto", True, "bypass"),
        "bypasspermissions": ("auto", True, "bypass"),
        "dangerous": ("auto", True, "bypass"),
        "agentfullaccess": ("auto", True, "bypass"),
        "fullaccess": ("auto", True, "bypass"),
        "acceptedits": ("accept-edits", False, "accept-edits"),
        "workspacewrite": ("accept-edits", False, "accept-edits"),
        "code": ("accept-edits", False, "accept-edits"),
        "auto": ("auto", False, "auto"),
        "smart": ("auto", False, "auto"),
        "agent": ("auto", False, "auto"),
        "plan": ("plan", False, "plan"),
        "default": ("default", False, "default"),
        "ask": ("default", False, "default"),
        "manual": ("default", False, "default"),
        "readonly": ("default", False, "default"),
    }
    if key not in table:
        valid = "accept-edits, auto, plan, default, bypass, agent-full-access, workspace-write, smart, read-only, ask"
        raise GeminiClientError(f"Unknown permission mode '{raw}'. Valid modes/aliases: {valid}.")
    return table[key]


def _parse_verbosity(raw: str) -> int:
    try:
        level = int(raw)
    except ValueError as exc:
        raise GeminiClientError(f"Invalid verbosity level '{raw}': expected integer 0-3.") from exc
    if level < 0 or level > 3:
        raise GeminiClientError(f"Invalid verbosity level '{raw}': expected 0, 1, 2, or 3.")
    return level


def _parse_effort(raw: str) -> str:
    value = (raw or "").strip().lower()
    if value not in EFFORT_LEVELS:
        raise GeminiClientError(f"Invalid effort '{raw}': expected low, medium, high, xhigh, or max.")
    return value


def _parse_bool(raw: str) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes", "on")


def _config_values(config_options: Sequence[Dict[str, Any]], config_id: str) -> Set[str]:
    values: Set[str] = set()
    for opt in config_options:
        if opt.get("id") == config_id:
            for choice in opt.get("options") or []:
                value = choice.get("value")
                if value:
                    values.add(str(value))
    return values


def _current_config_value(config_options: Sequence[Dict[str, Any]], config_id: str) -> str:
    for opt in config_options:
        if opt.get("id") == config_id and opt.get("currentValue"):
            return str(opt.get("currentValue"))
    return ""


def _available_model_ids(models: Dict[str, Any]) -> Set[str]:
    ids: Set[str] = set()
    for row in models.get("availableModels") or []:
        model_id = row.get("modelId")
        if model_id:
            ids.add(str(model_id))
    return ids


def parse_model_spec(model_spec: str, base_values: Set[str], available_ids: Set[str]) -> Tuple[str, Optional[str], bool]:
    """Parse model[effort] and model-effort shorthands against live model metadata."""
    raw = (model_spec or "").strip()
    embedded: Optional[str] = None
    bracket = BRACKET_EFFORT_RE.match(raw)
    if bracket:
        raw = bracket.group(1).strip()
        embedded = bracket.group(2).lower()

    # Exact live composite/base model IDs win. Decompose them only when the
    # prefix is an advertised config-option base model.
    if raw in available_ids:
        for base in sorted(base_values, key=len, reverse=True):
            if raw == base:
                return raw, embedded, True
            prefix = base + "-"
            if raw.startswith(prefix):
                suffix = raw[len(prefix) :].lower()
                if suffix in EFFORT_LEVELS:
                    return base, embedded or suffix, True
        return raw, embedded, True

    # Otherwise split a hyphen effort suffix only when the prefix is a known base.
    for level in sorted(EFFORT_LEVELS, key=len, reverse=True):
        suffix = "-" + level
        if raw.endswith(suffix):
            candidate = raw[: -len(suffix)]
            if candidate in base_values:
                return candidate, embedded or level, False

    return raw, embedded, False


def resolve_model_selection(
    model_spec: str,
    effort_spec: str,
    effort_explicit: bool,
    config_options: Sequence[Dict[str, Any]],
    models: Dict[str, Any],
) -> Dict[str, Any]:
    base_values = _config_values(config_options, "model")
    thought_values = _config_values(config_options, "thought_level")
    available_ids = _available_model_ids(models)
    base, embedded_effort, _exact = parse_model_spec(model_spec, base_values, available_ids)
    if not base:
        raise GeminiClientError("Model must not be empty.")

    selected_effort = effort_spec if effort_explicit else (embedded_effort or effort_spec or DEFAULT_EFFORT)
    warnings: List[str] = []

    if base not in base_values and base not in available_ids:
        shown = ", ".join(sorted(available_ids or base_values))
        raise GeminiClientError(f"Unknown model '{model_spec}'. Available agy model IDs include: {shown}")

    # Model families with effort-specific IDs (for example gemini-4-neon-*)
    # are selected atomically through session/set_model. Direct models such as
    # orchestrators and gpt-oss-120b-medium do not expose effort variants.
    family_has_efforts = any(
        model_id.startswith(base + "-") and model_id[len(base) + 1 :] in EFFORT_LEVELS
        for model_id in available_ids
    )
    if base in base_values and family_has_efforts:
        effort = (selected_effort or _current_config_value(config_options, "thought_level") or DEFAULT_EFFORT).lower()
        if effort == "max" and (base + "-max") not in available_ids and (base + "-xhigh") in available_ids:
            warnings.append("agy 1.5.x exposes xhigh, not max, for this model; using xhigh")
            effort = "xhigh"
        target_id = base + "-" + effort
        if target_id not in available_ids:
            efforts = sorted(
                model_id[len(base) + 1 :]
                for model_id in available_ids
                if model_id.startswith(base + "-")
            )
            raise GeminiClientError(
                f"Effort '{effort}' is not offered for model '{base}'. Available efforts: {', '.join(efforts) or 'none'}."
            )
        if thought_values and effort not in thought_values and effort != "max":
            warnings.append(f"thought_level '{effort}' is not listed in configOptions but composite model '{target_id}' is advertised")
        return {"base": base, "effort": effort, "modelId": target_id, "direct": False, "warnings": warnings}

    if (effort_explicit or embedded_effort) and selected_effort and family_has_efforts is False:
        warnings.append(f"model '{base}' does not expose separate effort variants; ignoring effort '{selected_effort}'")
    return {"base": base, "effort": None, "modelId": base, "direct": True, "warnings": warnings}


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
    """JSON-RPC 2.0 stdio client for `agy acp`."""

    def __init__(
        self,
        agy_bin: str,
        native_mode: str = "auto",
        skip_permissions: bool = False,
        process_per_session: bool = False,
        sandbox: bool = False,
        add_dirs: Optional[Sequence[str]] = None,
        verbosity: int = 0,
        stream_text: bool = True,
    ) -> None:
        self.agy_bin = agy_bin
        self.native_mode = native_mode
        self.skip_permissions = skip_permissions
        self.process_per_session = process_per_session
        self.sandbox = sandbox
        self.add_dirs = list(add_dirs or [])
        self.verbosity = verbosity
        self.stream_text = stream_text

        self._next_id = 1
        self._write_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._msg_queue: queue.Queue = queue.Queue()
        self._stderr_ring: collections.deque = collections.deque(maxlen=80)
        self.proc: Optional[subprocess.Popen] = None

        self.active_session_id: Optional[str] = None
        self.cancel_requested = threading.Event()
        self.interrupt_signal = 0
        self.agent_info: Dict[str, Any] = {}
        self.agent_capabilities: Dict[str, Any] = {}
        self.auth_methods: List[Dict[str, Any]] = []
        self.initialize_result: Dict[str, Any] = {}

        self._in_prompt = False
        self._last_tool_log: Dict[str, Tuple[str, str]] = {}
        self.text_chunks: List[str] = []
        self.thought_chunks: List[str] = []
        self.tool_calls: Dict[str, Dict[str, Any]] = {}
        self.latest_usage: Dict[str, Any] = {}
        self.session_title = ""

    def start(self, cwd: str) -> Dict[str, Any]:
        cmd = [self.agy_bin, "acp"]
        if self.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if self.process_per_session:
            cmd.append("--process-per-session")
        if self.sandbox:
            cmd.append("--sandbox")
        for directory in self.add_dirs:
            cmd.extend(["--add-dir", directory])

        popen_kwargs: Dict[str, Any] = {
            "cwd": cwd,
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
            raise GeminiClientError(f"Failed to launch '{self.agy_bin} acp': {exc}") from exc

        threading.Thread(target=self._drain_stderr, daemon=True).start()
        threading.Thread(target=self._read_stdout, daemon=True).start()

        init_result = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "gemini-subagent-acp", "version": CLIENT_VERSION},
            },
        )
        self.initialize_result = init_result
        self.agent_info = init_result.get("agentInfo") or {}
        self.agent_capabilities = init_result.get("agentCapabilities") or {}
        self.auth_methods = init_result.get("authMethods") or []

        auth_method = (os.environ.get("GEMINI_SUBAGENT_AUTH_METHOD") or "").strip()
        if auth_method:
            self.authenticate(auth_method)
        return init_result

    def authenticate(self, method_id: str) -> Dict[str, Any]:
        params: Dict[str, Any] = {"methodId": method_id}
        if method_id == "gemini-api-key":
            api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
            if api_key:
                # Verified live against agy 1.5.19: this key is camelCase apiKey,
                # unlike Devin's snake_case _meta.api_key.
                params["_meta"] = {"apiKey": api_key}
        try:
            return self.request("authenticate", params)
        except GeminiClientError as exc:
            raise GeminiClientError(
                f"ACP authenticate failed for method '{method_id}' ({exc}). Use 'agy acp --login' for Google auth "
                "or set GEMINI_API_KEY for gemini-api-key."
            ) from exc

    def _drain_stderr(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            for line in self.proc.stderr:
                stripped = line.rstrip("\r\n")
                with self._stderr_lock:
                    self._stderr_ring.append(stripped)
                if self.verbosity >= 3:
                    sys.stderr.write("[agy-stderr] " + stripped + "\n")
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
                        sys.stderr.write("[agy-acp] Non-JSON stdout line: " + raw + "\n")
                        sys.stderr.flush()
                    continue
                self._msg_queue.put(msg)
        except Exception:
            pass
        finally:
            self._msg_queue.put(None)

    def _send(self, payload: Dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise GeminiClientError("ACP process stdin is closed.")
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise GeminiClientError(self._format_crash("Broken pipe writing to agy acp")) from exc

    def notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _format_crash(self, prefix: str) -> str:
        with self._stderr_lock:
            tail = "\n".join(list(self._stderr_ring))
        if tail:
            return prefix + "\nRecent agy acp stderr:\n" + tail
        return prefix

    def request(
        self,
        method: str,
        params: Dict[str, Any],
        allow_cancel: bool = False,
        ignore_cancel: bool = False,
    ) -> Dict[str, Any]:
        if not ignore_cancel and not allow_cancel and self.cancel_requested.is_set():
            raise CancelledError("Interrupted before " + method + ".")

        req_id = self._next_id
        self._next_id += 1
        self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})

        cancel_sent = False
        cancel_deadline: Optional[float] = None

        while True:
            if not ignore_cancel and self.cancel_requested.is_set():
                if not allow_cancel:
                    raise CancelledError("Interrupted during " + method + ".")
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
                    raise GeminiClientError(
                        self._format_crash("agy acp exited with code %s during %s" % (self.proc.returncode, method))
                    )
                continue

            if msg is None:
                raise GeminiClientError(self._format_crash("agy acp closed stdout unexpectedly during " + method))

            if "id" in msg and "method" not in msg:
                if msg.get("id") == req_id:
                    if "error" in msg and msg.get("error") is not None:
                        err = msg.get("error") or {}
                        raise GeminiRpcError(method, err.get("code"), str(err.get("message") or ""))
                    result = msg.get("result") or {}
                    if allow_cancel and not ignore_cancel and (self.cancel_requested.is_set() or result.get("stopReason") == "cancelled"):
                        raise CancelledError("Turn cancelled.")
                    return result
            elif "id" in msg and "method" in msg:
                self._handle_server_request(msg)
            elif "method" in msg:
                self._handle_notification(msg)

    def _handle_server_request(self, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        if method == "session/request_permission":
            chosen_id = self._select_permission_option(params)
            if chosen_id is not None:
                result: Dict[str, Any] = {"outcome": {"outcome": "selected", "optionId": chosen_id}}
            else:
                result = {"outcome": {"outcome": "cancelled"}}
            self._send({"jsonrpc": "2.0", "id": req_id, "result": result})
            return

        # We deliberately do not advertise elicitation in clientCapabilities.
        # If an agent still sends it, answer immediately rather than deadlocking
        # a non-interactive turn. ACP v2 specifies -32601 for unsupported
        # client methods/capabilities.
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": "Unsupported client method: " + method},
            }
        )

    def _permission_tool_kind(self, params: Dict[str, Any]) -> str:
        tool_call = params.get("toolCall") or {}
        if not isinstance(tool_call, dict):
            tool_call = {}
        subject = params.get("subject") or {}
        if isinstance(subject, dict) and isinstance(subject.get("toolCall"), dict):
            tool_call = subject.get("toolCall") or tool_call
        return str(tool_call.get("kind") or tool_call.get("name") or "")

    @staticmethod
    def _choose_permission_option(options: Sequence[Dict[str, Any]], kinds: Sequence[str]) -> Optional[str]:
        for kind in kinds:
            for opt in options:
                if opt.get("kind") == kind and opt.get("optionId"):
                    return str(opt.get("optionId"))
        return None

    def _select_permission_option(self, params: Dict[str, Any]) -> Optional[str]:
        options = params.get("options") or []
        if not options:
            return None
        if self.cancel_requested.is_set():
            return None

        allow = False
        if self.skip_permissions:
            allow = True
        elif self.native_mode == "accept-edits" and self._permission_tool_kind(params) == "edit":
            # accept-edits approves workspace file edits only; shell/web/MCP
            # permission prompts remain denied in non-interactive use.
            allow = True

        if allow:
            chosen = self._choose_permission_option(options, ("allow_always", "allow_once"))
            if chosen is not None:
                return chosen
            return None

        chosen = self._choose_permission_option(options, ("reject_once", "reject_always"))
        if chosen is not None:
            return chosen
        return None

    def _handle_notification(self, msg: Dict[str, Any]) -> None:
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        if method != "session/update":
            return
        if not self._in_prompt:
            # session/load replays history as notifications; persistent turns use
            # session/resume, but this guard prevents accidental replay pollution.
            return

        update = params.get("update") or {}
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
                if self.verbosity >= 2 and self.stream_text:
                    sys.stderr.write(text)
                    sys.stderr.flush()

        elif kind in ("tool_call", "tool_call_update"):
            tc_id = str(update.get("toolCallId") or ("tc-%d" % len(self.tool_calls)))
            entry = self.tool_calls.setdefault(tc_id, {"toolCallId": tc_id})
            for key in ("title", "kind", "name", "status"):
                if update.get(key) is not None:
                    entry[key] = update.get(key)
            if update.get("locations") is not None:
                entry["locations"] = update.get("locations")
            if self.verbosity >= 1:
                title = str(entry.get("title") or entry.get("name") or entry.get("kind") or tc_id)
                status = str(entry.get("status") or "running")
                key_pair = (title, status)
                if self._last_tool_log.get(tc_id) != key_pair:
                    self._last_tool_log[tc_id] = key_pair
                    sys.stderr.write("[tool:%s] %s\n" % (status, title))
                    sys.stderr.flush()

        elif kind == "usage_update":
            self.latest_usage = {"used": update.get("used"), "size": update.get("size")}

        elif kind == "session_info_update":
            if update.get("title"):
                self.session_title = str(update.get("title"))

        elif kind in ("current_mode_update", "config_option_update") and self.verbosity >= 2:
            sys.stderr.write("[agy-acp] " + kind + "\n")
            sys.stderr.flush()

    def session_capabilities(self) -> Dict[str, Any]:
        caps = self.agent_capabilities.get("sessionCapabilities")
        if not isinstance(caps, dict):
            caps = self.agent_capabilities.get("session_capabilities")
        return caps if isinstance(caps, dict) else {}

    def supports_session_feature(self, name: str) -> bool:
        return name in self.session_capabilities()

    def _session_setup_params(self, cwd: str, additional_directories: Sequence[str]) -> Dict[str, Any]:
        params: Dict[str, Any] = {"cwd": cwd, "mcpServers": []}
        dirs = [os.path.realpath(os.path.expanduser(d)) for d in additional_directories]
        if dirs and self.supports_session_feature("additionalDirectories"):
            params["additionalDirectories"] = dirs
        return params

    def session_new(self, cwd: str, additional_directories: Sequence[str]) -> Dict[str, Any]:
        res = self.request("session/new", self._session_setup_params(cwd, additional_directories))
        self.active_session_id = str(res.get("sessionId") or "") or None
        return res

    def session_load(self, session_id: str, cwd: str, additional_directories: Sequence[str]) -> Dict[str, Any]:
        params = self._session_setup_params(cwd, additional_directories)
        params["sessionId"] = session_id
        res = self.request("session/load", params)
        self.active_session_id = session_id
        return res

    def session_resume(self, session_id: str, cwd: str, additional_directories: Sequence[str]) -> Dict[str, Any]:
        params = self._session_setup_params(cwd, additional_directories)
        params["sessionId"] = session_id
        if self.supports_session_feature("resume"):
            res = self.request("session/resume", params)
        else:
            res = self.request("session/load", params)
        self.active_session_id = session_id
        return res

    def session_set_mode(self, session_id: str, mode_id: str) -> None:
        self.request("session/set_mode", {"sessionId": session_id, "modeId": mode_id})

    def session_set_model(self, session_id: str, model_id: str) -> None:
        self.request("session/set_model", {"sessionId": session_id, "modelId": model_id})

    def session_set_config_option(self, session_id: str, config_id: str, value: str) -> Dict[str, Any]:
        return self.request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
        )

    def apply_model_selection(
        self,
        session_id: str,
        model_spec: str,
        effort_spec: str,
        effort_explicit: bool,
        session_setup: Dict[str, Any],
        allow_builtin_fallback: bool = False,
    ) -> Dict[str, Any]:
        config_options = session_setup.get("configOptions") or []
        models = session_setup.get("models") or {}
        try:
            selection = resolve_model_selection(model_spec, effort_spec, effort_explicit, config_options, models)
        except GeminiClientError:
            if allow_builtin_fallback and model_spec == DEFAULT_MODEL:
                selection = resolve_model_selection(FALLBACK_MODEL, effort_spec, effort_explicit, config_options, models)
                selection.setdefault("warnings", []).append(
                    "default model %s is unavailable on this plan; using %s" % (DEFAULT_MODEL, FALLBACK_MODEL)
                )
            else:
                raise

        for warning in selection.get("warnings") or []:
            sys.stderr.write("Warning: " + warning + "\n")
            sys.stderr.flush()

        model_id = str(selection.get("modelId") or "")
        try:
            self.session_set_model(session_id, model_id)
        except GeminiRpcError as exc:
            if exc.code != -32601:
                raise
            # Compatibility fallback for older agy builds before session/set_model.
            base = str(selection.get("base") or model_id)
            self.session_set_config_option(session_id, "model", base)
            effort = selection.get("effort")
            if effort:
                self.session_set_config_option(session_id, "thought_level", str(effort))
        return selection

    def session_prompt(self, session_id: str, prompt_text: str) -> Dict[str, Any]:
        self.text_chunks = []
        self.thought_chunks = []
        self.tool_calls = {}
        self._last_tool_log = {}
        self.latest_usage = {}
        self.session_title = ""
        self._in_prompt = True
        try:
            return self.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": [{"type": "text", "text": prompt_text}]},
                allow_cancel=True,
            )
        finally:
            self._in_prompt = False

    def session_list(self, cwd: Optional[str] = None) -> List[Dict[str, Any]]:
        all_sessions: List[Dict[str, Any]] = []
        seen_cursors: Set[str] = set()
        cursor: Optional[str] = None
        for _unused in range(50):
            params: Dict[str, Any] = {}
            if cwd:
                params["cwd"] = cwd
            if cursor:
                params["cursor"] = cursor
            res = self.request("session/list", params)
            all_sessions.extend(res.get("sessions") or [])
            next_cursor = res.get("nextCursor")
            if next_cursor is None or str(next_cursor) in seen_cursors:
                break
            seen_cursors.add(str(next_cursor))
            cursor = str(next_cursor)
        return all_sessions

    def session_close(self, session_id: str) -> None:
        self.request("session/close", {"sessionId": session_id}, ignore_cancel=True)

    def session_delete(self, session_id: str) -> None:
        self.request("session/delete", {"sessionId": session_id}, ignore_cancel=True)

    def shutdown(self) -> None:
        if not self.proc:
            return
        proc = self.proc
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=2.5)
            return
        except subprocess.TimeoutExpired:
            pass

        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.terminate()
                except Exception:
                    pass
        else:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            proc.wait(timeout=2.0)
            return
        except subprocess.TimeoutExpired:
            pass

        if os.name == "posix":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except Exception:
                    pass
        else:
            try:
                proc.kill()
            except Exception:
                pass
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass


def run_capture(cmd: Sequence[str], timeout: int = 15) -> Tuple[int, str, str]:
    try:
        res = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, check=False)
        return res.returncode, res.stdout or "", res.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def parse_models_output(output: str) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    for line in output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.lower().startswith("fetching"):
            continue
        if "\t" in stripped:
            model_id, name = stripped.split("\t", 1)
        else:
            parts = stripped.split(None, 1)
            if len(parts) != 2:
                continue
            model_id, name = parts
        rows.append({"modelId": model_id.strip(), "name": name.strip()})
    return rows


def cli_delete_conversation(agy_bin: str, sid: str) -> Tuple[bool, str]:
    """Delete one exact conversation through agy's supported CLI cleanup command."""
    rc, out, err = run_capture([agy_bin, "conversations", "clean", "--yes", sid], timeout=45)
    text = (out + err).strip()
    if rc == 0:
        return True, text
    if "not found" in text.lower():
        return True, text
    return False, text or ("agy conversations clean exited with code %s" % rc)


def remove_exact_brain_dir(data_dir: pathlib.Path, sid: str) -> Tuple[bool, str]:
    """Remove the exact per-session brain directory for an already managed/deleted session."""
    if not SESSION_ID_RE.match(sid or ""):
        return False, "unsafe session id; refusing brain cleanup"
    root = data_dir / "brain"
    try:
        root_real = root.resolve()
        target_real = (root / sid).resolve()
    except OSError as exc:
        return False, str(exc)
    if target_real.parent != root_real:
        return False, "resolved brain path escapes the agy brain root; refusing cleanup"
    if not target_real.exists():
        return True, ""
    if not target_real.is_dir():
        return False, "brain path exists but is not a directory; refusing cleanup"
    try:
        shutil.rmtree(str(target_real))
        return True, ""
    except OSError as exc:
        return False, str(exc)


def finalize_session_deletion(agy_bin: str, data_dir: pathlib.Path, state_dir: pathlib.Path, sid: str, already_deleted: bool = False) -> Tuple[bool, List[str]]:
    """Finish exact deletion for a managed session and remove pins/registration only on success."""
    messages: List[str] = []
    deleted = already_deleted
    if not deleted:
        deleted, message = cli_delete_conversation(agy_bin, sid)
        if message and not deleted:
            messages.append(message)
    if deleted:
        brain_ok, brain_error = remove_exact_brain_dir(data_dir, sid)
        if not brain_ok and brain_error:
            messages.append("brain cleanup warning: " + brain_error)
        clear_matching_pins(state_dir, sid)
        unregister_managed_session(state_dir, sid)
    return deleted, messages


def close_and_try_acp_delete(client: AcpClient, sid: str) -> bool:
    try:
        client.session_close(sid)
    except Exception:
        pass
    if not client.supports_session_feature("delete"):
        return False
    try:
        client.session_delete(sid)
        return True
    except Exception:
        return False


def cleanup_ephemeral_session(client: AcpClient, agy_bin: str, data_dir: pathlib.Path, state_dir: pathlib.Path, sid: str) -> None:
    acp_deleted = close_and_try_acp_delete(client, sid)
    client.shutdown()
    deleted, messages = finalize_session_deletion(agy_bin, data_dir, state_dir, sid, already_deleted=acp_deleted)
    if not deleted:
        sys.stderr.write("Warning: could not fully delete ephemeral agy session %s; it may remain in agy history.\n" % sid)
    for message in messages:
        sys.stderr.write("Warning: %s\n" % message)
    sys.stderr.flush()


def read_prompt(positional: List[str], prompt_file: str) -> str:
    prompt = " ".join(positional)
    if prompt_file and prompt:
        raise GeminiClientError("Specify either a prompt or --prompt-file, not both.")
    if prompt_file:
        pfile = pathlib.Path(prompt_file).expanduser()
        if pfile.is_dir():
            raise GeminiClientError(f"Prompt file is a directory: '{prompt_file}'")
        try:
            return pfile.read_text(encoding="utf-8")
        except OSError as exc:
            raise GeminiClientError(f"Prompt file is not readable: '{prompt_file}' ({exc})") from exc
    if prompt == "-" or (not prompt and not sys.stdin.isatty()):
        return sys.stdin.read()
    return prompt


def is_auth_like_error(exc: GeminiRpcError) -> bool:
    text = (exc.rpc_message or "").lower()
    needles = ("auth", "login", "credential", "unauthorized", "unauthenticated", "api key", "apikey", "permission denied")
    return any(needle in text for needle in needles)


def session_new_with_auth_fallback(client: AcpClient, cwd: str, add_dirs: Sequence[str]) -> Dict[str, Any]:
    try:
        return client.session_new(cwd, add_dirs)
    except GeminiRpcError as exc:
        api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
        explicit_auth = (os.environ.get("GEMINI_SUBAGENT_AUTH_METHOD") or "").strip()
        if api_key and not explicit_auth and is_auth_like_error(exc):
            client.authenticate("gemini-api-key")
            return client.session_new(cwd, add_dirs)
        raise


def make_payload(client: AcpClient, sid: str, prompt_res: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "sessionId": sid,
        "stopReason": prompt_res.get("stopReason"),
        "text": "".join(client.text_chunks),
        "thoughts": "".join(client.thought_chunks),
        "toolCalls": list(client.tool_calls.values()),
        "usage": prompt_res.get("usage") or client.latest_usage,
    }


def handle_turn(
    cmd: str,
    opts: Dict[str, Any],
    positional: List[str],
    agy_bin: str,
    data_dir: pathlib.Path,
    state_dir: pathlib.Path,
    cwd_real: str,
) -> int:
    if cmd == "resume" and not opts["target_session"]:
        if not positional:
            raise GeminiClientError('session_id is required. Usage: gemini-runner.sh resume <session_id> "<prompt>"')
        opts["target_session"] = positional.pop(0)

    prompt = read_prompt(positional, str(opts["prompt_file"]))
    if not prompt:
        raise GeminiClientError("Prompt is required (pass inline string, --prompt-file, or pipe via stdin).")

    native_mode, mapped_skip, canonical_mode = normalize_permission_mode(str(opts["permission_mode"]))
    skip_permissions = bool(opts["dangerously_skip_permissions"]) or mapped_skip
    sec_res = opts.get("security_resolution")
    if sec_res and sec_res.get("profile") == "strict-review":
        opts["sandbox"] = True
    ephemeral = bool(opts["ephemeral"])
    tag = str(opts["tag"])
    force_new = bool(opts["force_new"])
    target_session = str(opts["target_session"])
    pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
    pin_lock_path = pin_path.with_name(pin_path.name + ".lock")
    lock_stack = contextlib.ExitStack()

    if not ephemeral:
        lock_stack.enter_context(_file_lock(pin_lock_path))

    client = AcpClient(
        agy_bin=agy_bin,
        native_mode=native_mode,
        skip_permissions=skip_permissions,
        process_per_session=bool(opts["process_per_session"]),
        sandbox=bool(opts["sandbox"]),
        add_dirs=list(opts["add_dirs"] or []),
        verbosity=int(opts["verbosity"]),
        stream_text=not bool(opts["json_out"]),
    )

    def _on_signal(signum: int, _frame: Any) -> None:
        client.interrupt_signal = signum
        client.cancel_requested.set()

    _start_cancel_file_watcher(_cancel_file_for(opts.get("export_path")), lambda: _on_signal(15, None))
    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_term = signal.signal(signal.SIGTERM, _on_signal)

    created_new = False
    sid = ""
    pin_source = ""
    setup_res: Dict[str, Any] = {}
    selection: Dict[str, Any] = {}
    turn_start = time.monotonic()
    turn_started_wall = time.time()

    try:
        client.start(cwd_real)

        if not ephemeral:
            if cmd == "resume" or target_session:
                sid = normalize_session_id(target_session)
                pin_source = "explicit"
            elif not force_new:
                env_sid = (os.environ.get("GEMINI_SUBAGENT_SESSION_ID") or "").strip()
                if not tag and env_sid:
                    sid = normalize_session_id(env_sid)
                    pin_source = "env"
                elif pin_path.is_file():
                    candidate = read_pin(pin_path)
                    if candidate:
                        sid = candidate
                        pin_source = "pin"
                    else:
                        remove_pin(pin_path)

        loaded = False
        if sid:
            try:
                setup_res = client.session_resume(sid, cwd_real, list(opts["add_dirs"] or []))
                loaded = True
            except GeminiRpcError:
                if pin_source == "explicit":
                    raise
                if pin_source == "env":
                    sys.stderr.write("Warning: GEMINI_SUBAGENT_SESSION_ID='%s' could not be resumed; creating a new session.\n" % sid)
                    sys.stderr.flush()
                elif pin_source == "pin":
                    remove_pin(pin_path)
                sid = ""

        if not loaded:
            setup_res = session_new_with_auth_fallback(client, cwd_real, list(opts["add_dirs"] or []))
            sid = str(setup_res.get("sessionId") or "")
            if not sid:
                raise GeminiClientError("ACP session/new did not return a sessionId.")
            created_new = True
            if not ephemeral:
                register_managed_session(state_dir, sid)

        selection = client.apply_model_selection(
            sid,
            str(opts["model"]),
            str(opts["effort"]),
            bool(opts["effort_explicit"]),
            setup_res,
            allow_builtin_fallback=not bool(opts["model_explicit"]),
        )
        client.session_set_mode(sid, native_mode)
        turn_start = time.monotonic()
        turn_started_wall = time.time()
        prompt_res = client.session_prompt(sid, prompt)
        turn_elapsed_ms = (time.monotonic() - turn_start) * 1000.0

        payload = make_payload(client, sid, prompt_res)
        sel_model = selection.get("modelId")
        if sel_model:
            payload["model"] = str(sel_model)
        if selection.get("effort"):
            payload["effort"] = str(selection.get("effort"))
        payload["durationMs"] = round(turn_elapsed_ms, 1)
        payload["turnStartedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(turn_started_wall))
        payload["turnEndedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        security_policy.attach_security(
            payload,
            opts.get("security_resolution"),
            legacy_permission=canonical_mode,
        )
        refused = QUOTA_NOTICE.search(str(payload.get("text") or ""))
        if refused:
            payload["isError"] = True
            payload["exitCode"] = QUOTA_EXIT
        save_last_usage_snapshot(state_dir, sid, selection.get("modelId"), payload.get("usage"))
        full_text = str(payload.get("text") or "")
        if not opts["json_out"] and full_text and not full_text.endswith("\n"):
            sys.stdout.write("\n")
            sys.stdout.flush()

        if opts["json_out"]:
            print(json.dumps(payload, ensure_ascii=False, indent=2))

        if opts["export"]:
            export_dest = (
                pathlib.Path(str(opts["export_path"])).expanduser()
                if opts["export_path"]
                else (pathlib.Path(cwd_real) / ("gemini-export-%s.json" % sid))
            )
            _atomic_write_text(export_dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

        if not ephemeral:
            managed = created_new or session_is_managed(state_dir, sid)
            write_pin(
                pin_path,
                sid,
                cwd_real,
                tag,
                managed=managed,
                extra={
                    "model": selection.get("modelId"),
                    "effort": selection.get("effort"),
                    "permissionMode": canonical_mode,
                    "skipPermissions": skip_permissions,
                },
            )

        if refused:
            sys.stderr.write("gemini: quota refused: %s\n" % refused.group(0).strip())
            return QUOTA_EXIT
        return 0

    except CancelledError:
        sig = client.interrupt_signal or signal.SIGINT
        # Watchdog/operator kills must not erase the run from telemetry: persist whatever
        # the turn produced before dying. isError=true so closeout never mistakes the
        # partial text for a completed report; usage may be honestly absent.
        if opts["export"]:
            try:
                partial = make_payload(client, sid or "", {})
            except Exception:
                partial = {"text": "".join(getattr(client, "text_chunks", []) or [])}
            partial["sessionId"] = sid or None
            partial["stopReason"] = "cancelled"
            partial["durationMs"] = round((time.monotonic() - turn_start) * 1000.0, 1)
            partial["turnStartedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(turn_started_wall))
            partial["turnEndedAt"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            partial["isError"] = True
            partial["exitCode"] = 128 + sig
            partial["interrupted"] = True
            security_policy.attach_security(
                partial,
                opts.get("security_resolution"),
                legacy_permission=canonical_mode,
            )
            export_dest = (
                pathlib.Path(str(opts["export_path"])).expanduser()
                if opts["export_path"]
                else (pathlib.Path(cwd_real) / ("gemini-export-%s.json" % (sid or "interrupted")))
            )
            with contextlib.suppress(Exception):
                _atomic_write_text(export_dest, json.dumps(partial, ensure_ascii=False, indent=2) + "\n")
        return 128 + sig

    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        if sid:
            if ephemeral:
                cleanup_ephemeral_session(client, agy_bin, data_dir, state_dir, sid)
            else:
                try:
                    client.session_close(sid)
                except Exception:
                    pass
        client.shutdown()
        lock_stack.close()


def show_help(default_model: str, default_effort: str, default_perm: str) -> None:
    print(
        """Usage: gemini-runner.sh <command> [options] [arguments...]

Commands:
  ephemeral [options] "<prompt>"
      Run a one-shot task in an isolated ACP session and delete that managed
      conversation when the turn finishes. Does not touch workspace pins.
      Aliases: oneshot.

  run [options] "<prompt>"
      Reuse the pinned persistent session for this workspace/tag (or start and
      pin a new one if none exists). Aliases: send.

  continue [options] "<prompt>"
      Continue the pinned persistent session for this workspace/tag (starts and
      pins a new session if none exists yet). Aliases: -c.

  new [options] "<prompt>"
      Start a fresh persistent Gemini session for this workspace/tag and pin it.

  resume <session_id> [options] "<prompt>"
      Resume a specific Gemini session by ID and pin it for this workspace/tag.
      Aliases: -r.

  session [-C <dir>] [-t <tag>]
      Print the active pinned persistent session ID for this workspace/tag, or 'none'.
      Aliases: current.

  reset [-C <dir>] [-t <tag>]
      Detach/clear the workspace pin file without deleting the Gemini session.

  cleanup [-C <dir>] [-t <tag>] [<session_id>...] [--all]
      Delete only gemini-subagent-managed conversations and clear matching pins.
      Unmanaged interactive sessions are never deleted. Aliases: clean, close, rm, delete.

  list [-C <dir>] [--managed]
      List workspace sessions as JSON via ACP session/list. Aliases: ls.

  status [--json]
      Check agy version, ACP capabilities, Google/auth reachability, and models
      without creating a session. Aliases: doctor.

Options (for ephemeral, run, continue, new, resume):
  -m, --model <model>            Model ID/base (default: %s); supports model[effort]
  -E, --effort <level>           low|medium|high|xhigh|max (default: %s; max maps to xhigh when needed)
  -p, --permission-mode <mode>   auto|accept-edits|plan|default|bypass plus aliases
                                 agent-full-access|dangerous|workspace-write|smart|read-only|ask
                                 (required unless --security-profile is given; no default)
  --security-profile <name>      read-only|workspace-write|strict-review|unrestricted
                                 (instead of -p; see also --security-execution)
  -t, --tag <name>               Named persistent session slot within the workspace
  -f, --prompt-file <file>       Load prompt text from a file instead of argument
  -C, --cwd <dir>                Run inside <dir> (session is pinned per canonical dir)
  -v, --verbosity <0|1|2|3>      Output detail (1: tools, 2: thoughts/protocol, 3: raw stderr)
  -n, --new                      Force a new persistent session and update the pin
  -e, --ephemeral                Run one-shot session with automatic cleanup on exit
      --export[=<path>]          Export structured conversation result to JSON file
      --json                     Emit structured JSON result to stdout
      --process-per-session      Launch an isolated agy ACP worker per session
      --no-process-per-session   Use agy's normal in-process ACP session serving
      --dangerously-skip-permissions
                                 Pass agy's full permission bypass flag (implies bypass behavior)
      --sandbox                  Pass --sandbox to agy acp
      --add-dir <dir>            Add an additional workspace root (repeatable)
      --agy-bin <path>           Explicit path to agy executable (alias: --agy-path)
      --auth-method <method>     Explicit ACP authenticate method (usually unnecessary)
  -r, --resume <session_id>      Explicit session ID to resume
      --managed                  For list: list subagent-managed sessions across workspaces
      --                         End option parsing (useful before single-token '-' prompts)

Environment Variables:
  AGY_BIN                        Explicit path to agy executable
  GEMINI_SUBAGENT_MODEL          Default model (fallback: %s)
  GEMINI_SUBAGENT_EFFORT         Default effort (fallback: %s)
  GEMINI_SUBAGENT_PERMISSION_MODE Permission mode used when -p is omitted
  GEMINI_SUBAGENT_VERBOSITY      Default verbosity level 0-3 (fallback: 0)
  GEMINI_SUBAGENT_PROCESS_PER_SESSION 1/true to default to isolated worker processes
  GEMINI_SUBAGENT_SESSION_ID     Override pinned session ID externally (when --tag unset)
  GEMINI_SUBAGENT_SESSION_FILE   Override workspace pin file path (when --tag unset)
  GEMINI_SUBAGENT_AUTH_METHOD    Optional ACP auth method override
  GEMINI_API_KEY                 Optional Gemini Developer API key fallback auth
"""
        % (default_model, default_effort, default_model, default_effort)
    )


def parse_args(argv: List[str]) -> Tuple[str, Dict[str, Any], List[str]]:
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

    env_verbosity = (os.environ.get("GEMINI_SUBAGENT_VERBOSITY") or "").strip()
    default_verbosity = _parse_verbosity(env_verbosity) if env_verbosity else 0
    env_model = (os.environ.get("GEMINI_SUBAGENT_MODEL") or "").strip()
    env_effort = (os.environ.get("GEMINI_SUBAGENT_EFFORT") or "").strip()
    env_pps = (os.environ.get("GEMINI_SUBAGENT_PROCESS_PER_SESSION") or "").strip()

    opts: Dict[str, Any] = {
        "model": env_model or DEFAULT_MODEL,
        "model_explicit": bool(env_model),
        "effort": _parse_effort(env_effort) if env_effort else DEFAULT_EFFORT,
        "effort_explicit": bool(env_effort),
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
        "process_per_session": _parse_bool(env_pps) if env_pps else False,
        "dangerously_skip_permissions": False,
        "sandbox": False,
        "add_dirs": [],
        "agy_bin": None,
        "auth_method": "",
        "target_session": "",
        "cleanup_all": False,
        "managed_only": False,
    }
    positional: List[str] = []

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
                raise GeminiClientError(arg + " requires a model name.")
            opts["model"] = rest[i]
            opts["model_explicit"] = True
        elif arg.startswith("--model="):
            opts["model"] = arg.split("=", 1)[1]
            opts["model_explicit"] = True
        elif arg in ("-E", "--effort", "--reasoning-effort"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires an effort level.")
            opts["effort"] = _parse_effort(rest[i])
            opts["effort_explicit"] = True
        elif arg.startswith("--effort=") or arg.startswith("--reasoning-effort="):
            opts["effort"] = _parse_effort(arg.split("=", 1)[1])
            opts["effort_explicit"] = True
        elif arg in ("-p", "--permission", "--permission-mode"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a permission mode.")
            opts["permission_mode"] = rest[i]
        elif arg.startswith("--permission-mode=") or arg.startswith("--permission="):
            opts["permission_mode"] = arg.split("=", 1)[1]
        elif arg == "--security-profile":
            i += 1
            if i >= len(rest):
                raise GeminiClientError("--security-profile requires a profile name.")
            opts["security_profile"] = rest[i]
        elif arg.startswith("--security-profile="):
            opts["security_profile"] = arg.split("=", 1)[1]
        elif arg == "--security-execution":
            i += 1
            if i >= len(rest):
                raise GeminiClientError("--security-execution requires none, sandboxed, or unrestricted.")
            opts["security_execution"] = rest[i]
        elif arg.startswith("--security-execution="):
            opts["security_execution"] = arg.split("=", 1)[1]
        elif arg == "--security-json":
            i += 1
            if i >= len(rest):
                raise GeminiClientError("--security-json requires a JSON object.")
            opts["security_json"] = rest[i]
        elif arg.startswith("--security-json="):
            opts["security_json"] = arg.split("=", 1)[1]
        elif arg in ("-t", "--tag"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a tag name.")
            opts["tag"] = rest[i]
        elif arg.startswith("--tag="):
            opts["tag"] = arg.split("=", 1)[1]
        elif arg in ("-f", "--prompt-file"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a file path.")
            opts["prompt_file"] = rest[i]
        elif arg.startswith("--prompt-file="):
            opts["prompt_file"] = arg.split("=", 1)[1]
        elif arg in ("-C", "--cwd"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a directory path.")
            opts["cwd"] = rest[i]
        elif arg.startswith("--cwd="):
            opts["cwd"] = arg.split("=", 1)[1]
        elif arg in ("-v", "--verbosity"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a level (0-3).")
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
        elif arg == "--process-per-session":
            opts["process_per_session"] = True
        elif arg == "--no-process-per-session":
            opts["process_per_session"] = False
        elif arg == "--dangerously-skip-permissions":
            opts["dangerously_skip_permissions"] = True
        elif arg == "--sandbox":
            opts["sandbox"] = True
        elif arg == "--add-dir":
            i += 1
            if i >= len(rest):
                raise GeminiClientError("--add-dir requires a directory path.")
            opts["add_dirs"].append(rest[i])
        elif arg.startswith("--add-dir="):
            opts["add_dirs"].append(arg.split("=", 1)[1])
        elif arg in ("--agy-bin", "--agy-path"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a path.")
            opts["agy_bin"] = rest[i]
        elif arg.startswith("--agy-bin=") or arg.startswith("--agy-path="):
            opts["agy_bin"] = arg.split("=", 1)[1]
        elif arg == "--auth-method":
            i += 1
            if i >= len(rest):
                raise GeminiClientError("--auth-method requires a method ID.")
            opts["auth_method"] = rest[i]
        elif arg.startswith("--auth-method="):
            opts["auth_method"] = arg.split("=", 1)[1]
        elif arg in ("-r", "--resume"):
            i += 1
            if i >= len(rest):
                raise GeminiClientError(arg + " requires a session ID.")
            opts["target_session"] = rest[i]
        elif arg.startswith("--resume="):
            opts["target_session"] = arg.split("=", 1)[1]
        elif arg in ("--all", "--all-managed"):
            opts["cleanup_all"] = True
        elif arg == "--managed":
            opts["managed_only"] = True
        elif arg == "-":
            positional.append(arg)
        elif arg.startswith("-"):
            if any(ch.isspace() for ch in arg):
                positional.append(arg)
            else:
                raise GeminiClientError("Unknown option '%s'. Use '--' before single-token prompts starting with '-'." % arg)
        else:
            positional.append(arg)
        i += 1

    if opts["auth_method"]:
        os.environ["GEMINI_SUBAGENT_AUTH_METHOD"] = str(opts["auth_method"])

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        if opts["dangerously_skip_permissions"] and opts["permission_mode"] is None:
            opts["permission_mode"] = "bypass"
        try:
            sec_res, perm = security_policy.resolve_adapter_security(
                "gemini",
                permission_mode=opts.get("permission_mode"),
                security_profile=opts.get("security_profile"),
                security_execution=opts.get("security_execution"),
                security_json=opts.get("security_json"),
                cwd=opts.get("cwd") or os.getcwd(),
                binary=opts.get("agy_bin"),
            )
        except security_policy.SecurityPolicyError as exc:
            raise GeminiClientError(str(exc)) from exc
        opts["security_resolution"] = sec_res
        opts["permission_mode"] = perm
        normalize_permission_mode(str(opts["permission_mode"]))

    return cmd, opts, positional


def filter_sessions_for_cwd(sessions: Sequence[Dict[str, Any]], cwd_real: str) -> List[Dict[str, Any]]:
    wanted = _path_identity(cwd_real)
    rows: List[Dict[str, Any]] = []
    for row in sessions:
        row_cwd = row.get("cwd")
        if isinstance(row_cwd, str) and row_cwd and _path_identity(row_cwd) == wanted:
            rows.append(dict(row))
    return rows


def workspace_pin_map(state_dir: pathlib.Path, cwd_real: str) -> Dict[str, List[str]]:
    whash = workspace_hash(cwd_real)
    pins: Dict[str, List[str]] = {}
    if not state_dir.is_dir():
        return pins
    for pin_path in state_dir.glob(whash + "*.id"):
        sid = read_pin(pin_path)
        if not sid:
            continue
        name = pin_path.name
        tag = ""
        if name.startswith(whash + "__") and name.endswith(".id"):
            tag = name[len(whash) + 2 : -3]
        pins.setdefault(sid, []).append(tag)
    return pins


def all_pin_map(state_dir: pathlib.Path) -> Dict[str, List[str]]:
    pins: Dict[str, List[str]] = {}
    if not state_dir.is_dir():
        return pins
    for pin_path in state_dir.glob("*.id"):
        sid = read_pin(pin_path)
        if sid:
            meta = read_pin_metadata(pin_path)
            pins.setdefault(sid, []).append(str(meta.get("tag") or ""))
    return pins


def augment_rows(rows: Sequence[Dict[str, Any]], state_dir: pathlib.Path, cwd_real: Optional[str] = None) -> List[Dict[str, Any]]:
    pins = workspace_pin_map(state_dir, cwd_real) if cwd_real else all_pin_map(state_dir)
    managed = set(read_managed_sessions(state_dir))
    output: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        sid = str(item.get("sessionId") or "")
        item["managed"] = sid in managed or session_is_managed(state_dir, sid)
        item["pinned"] = sid in pins
        item["tags"] = sorted(pins.get(sid, []))
        output.append(item)
    return output


def session_exists_via_acp(client: AcpClient, sid: str) -> bool:
    if not sid:
        return False
    try:
        return any(str(row.get("sessionId") or "") == sid for row in client.session_list(None))
    except GeminiClientError:
        return False


def last_usage_cache_path(state_dir: pathlib.Path) -> pathlib.Path:
    return state_dir.parent / "last_usage.json"


def save_last_usage_snapshot(state_dir: pathlib.Path, sid: str, model_id: Any, usage: Any) -> None:
    if not isinstance(usage, dict) or not usage:
        return
    snap = {
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "sessionId": sid,
        "model": model_id,
        "usage": usage,
    }
    try:
        _atomic_write_text(last_usage_cache_path(state_dir), json.dumps(snap, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass


def load_last_usage_snapshot(state_dir: pathlib.Path) -> Dict[str, Any] | None:
    path = last_usage_cache_path(state_dir)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _fetch_agy_usage_windows(agy_bin: str) -> Tuple[List[Dict[str, Any]], str]:
    """Query `agy -p "/usage" --output-format json` — the plain-CLI quota surface that
    agy acp does not expose. Returns (windows, error). Zero token cost per agy docs."""
    rc, out, err = run_capture([agy_bin, "-p", "/usage", "--output-format", "json"], timeout=30)
    if rc != 0:
        return [], "agy /usage failed (rc=%s): %s" % (rc, (err or out).strip()[:200])
    try:
        data = json.loads(out)
    except ValueError:
        return [], "agy /usage did not emit JSON"
    groups = (((data.get("command") or {}).get("data") or {}).get("groups")) or []
    windows: List[Dict[str, Any]] = []
    for grp in groups:
        gname = str(grp.get("name") or "")
        gslug = "claude-gpt" if "claude" in gname.lower() or "gpt" in gname.lower() else "gemini"
        for b in grp.get("buckets") or []:
            frac = b.get("remaining_fraction")
            wname = str(b.get("window") or "")
            wkey = "five_hour" if wname == "5h" else wname
            win: Dict[str, Any] = {
                "name": "%s:%s" % (gslug, wkey),
                "group": gname,
                "windowDurationMins": 300 if wname == "5h" else (10080 if wname == "weekly" else None),
                "resetAt": b.get("reset_time") or None,
            }
            if isinstance(frac, (int, float)):
                rem = round(float(frac) * 100.0, 1)
                win["remainingPercent"] = rem
                win["usedPercent"] = round(max(0.0, 100.0 - rem), 1)
            else:
                win["disabled"] = True
            try:
                if win["resetAt"]:
                    win["resetAtUnix"] = int(datetime.fromisoformat(str(win["resetAt"]).replace("Z", "+00:00")).timestamp())
            except Exception:
                pass
            windows.append(win)
    return windows, ""


def build_gemini_quota_payload(
    state_dir: pathlib.Path,
    authenticated: bool,
    model_count: int | None = None,
    agy_bin: str = "agy",
) -> Dict[str, Any]:
    windows, usage_err = _fetch_agy_usage_windows(agy_bin)
    has_frac = any("remainingPercent" in w for w in windows)
    return {
        "subagent": "gemini",
        "available": has_frac,
        "source": "agy-cli-/usage" if windows else "agy-acp",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "authenticated": authenticated,
        "modelCount": model_count,
        "reason": None if has_frac else (usage_err or "agy /usage returned no quota windows"),
        "windows": windows,
        "lastTurnUsage": load_last_usage_snapshot(state_dir),
    }


def handle_quota(agy_bin: str, state_dir: pathlib.Path, json_out: bool, process_per_session: bool) -> int:
    rc_models, out_models, err_models = run_capture([agy_bin, "models"], timeout=30)
    models = parse_models_output(out_models + "\n" + err_models)
    authenticated = rc_models == 0 and bool(models)
    payload = build_gemini_quota_payload(state_dir, authenticated=authenticated, model_count=len(models), agy_bin=agy_bin)
    if json_out:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Subagent:  gemini (agy /usage)")
        print("Available: %s" % payload["available"])
        print("Auth:      %s (%d models)" % ("authenticated" if authenticated else "unauthenticated", len(models)))
        for w in payload.get("windows") or []:
            print("  %-22s remaining=%s reset=%s" % (w.get("name"), w.get("remainingPercent", w.get("disabled") and "disabled" or "?"), w.get("resetAt")))
        if payload.get("reason"):
            print("Reason:    " + str(payload["reason"]))
        last = payload.get("lastTurnUsage")
        if isinstance(last, dict):
            u = last.get("usage") or {}
            print("LastTurn:  %s tokens=%s (%s)" % (last.get("model"), u.get("totalTokens"), last.get("fetchedAt")))
    return 0 if authenticated else 1


def handle_status(agy_bin: str, state_dir: pathlib.Path, json_out: bool, process_per_session: bool) -> int:
    rc_version, out_version, err_version = run_capture([agy_bin, "--version"], timeout=8)
    cli_version = (out_version or err_version).strip() if rc_version == 0 else ""

    acp_error = ""
    init: Dict[str, Any] = {}
    client = AcpClient(agy_bin=agy_bin, process_per_session=process_per_session, stream_text=False)
    try:
        client.start(os.path.realpath(str(pathlib.Path.cwd())))
        init = client.initialize_result
    except GeminiClientError as exc:
        acp_error = str(exc)
    finally:
        client.shutdown()

    rc_models, out_models, err_models = run_capture([agy_bin, "models"], timeout=30)
    models = parse_models_output(out_models + "\n" + err_models)
    auth_state = "authenticated" if rc_models == 0 and models else "unauthenticated-or-unreachable"

    capabilities = (init.get("agentCapabilities") or {})
    session_caps = capabilities.get("sessionCapabilities") or capabilities.get("session_capabilities") or {}
    payload: Dict[str, Any] = {
        "transport": "native agy acp stdio JSON-RPC 2.0",
        "agyBin": agy_bin,
        "cliVersion": cli_version or None,
        "cliVersionExitCode": rc_version,
        "acpAgent": init.get("agentInfo") or None,
        "acpError": acp_error or None,
        "authState": auth_state,
        "authMethods": init.get("authMethods") or [],
        "sessionCapabilities": session_caps,
        "sessionDeleteSupported": "delete" in session_caps,
        "processPerSessionDefault": process_per_session,
        "models": models,
        "modelsExitCode": rc_models,
        "quota": build_gemini_quota_payload(state_dir, authenticated=(auth_state == "authenticated"), model_count=len(models), agy_bin=agy_bin),
    }
    if rc_models != 0 and (err_models or out_models):
        payload["modelsError"] = (err_models or out_models).strip()[-1000:]

    if json_out:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Transport: native agy acp stdio JSON-RPC 2.0")
        print("CLI:       %s (%s)" % (cli_version or "unknown", agy_bin))
        agent = init.get("agentInfo") or {}
        print("ACP:       %s %s" % (agent.get("name") or "unavailable", agent.get("version") or ""))
        print("Auth:      " + auth_state)
        print("Delete:    %s" % ("supported" if payload["sessionDeleteSupported"] else "not advertised (use agy conversations clean fallback)"))
        print("Models:    %d available" % len(models))
        for row in models:
            print("  %s  %s" % (row.get("modelId"), row.get("name")))
        if acp_error:
            print("ACP error: " + acp_error)
        if auth_state != "authenticated":
            print("Hint:      Run 'agy acp --login' for Google auth, or set GEMINI_API_KEY / GEMINI_SUBAGENT_AUTH_METHOD=gemini-api-key.")

    ok = rc_version == 0 and not acp_error and rc_models == 0 and bool(models)
    return 0 if ok else 1


def cleanup_sessions_main(
    client: AcpClient,
    agy_bin: str,
    data_dir: pathlib.Path,
    state_dir: pathlib.Path,
    ids: Sequence[str],
) -> Tuple[int, List[str], List[str]]:
    """Close sessions inside ACP, stop ACP, then exactly delete managed sessions."""
    deleted_ids: List[str] = []
    errors: List[str] = []
    pending: List[Tuple[str, bool]] = []

    for sid in ids:
        if not session_is_managed(state_dir, sid):
            errors.append("refusing to delete unmanaged Gemini session " + sid)
            continue
        acp_deleted = close_and_try_acp_delete(client, sid)
        pending.append((sid, acp_deleted))

    client.shutdown()

    cleaned = 0
    for sid, acp_deleted in pending:
        deleted, messages = finalize_session_deletion(agy_bin, data_dir, state_dir, sid, already_deleted=acp_deleted)
        if deleted:
            cleaned += 1
            deleted_ids.append(sid)
        else:
            errors.append("failed to delete managed Gemini session " + sid)
        errors.extend(messages)
    return cleaned, deleted_ids, errors


def main(argv: List[str]) -> int:
    try:
        cmd, opts, positional = parse_args(argv)
    except GeminiClientError as exc:
        sys.stderr.write("Error: %s\n" % exc)
        return 1

    default_model = (os.environ.get("GEMINI_SUBAGENT_MODEL") or "").strip() or DEFAULT_MODEL
    default_effort = (os.environ.get("GEMINI_SUBAGENT_EFFORT") or "").strip() or DEFAULT_EFFORT
    default_perm = (os.environ.get("GEMINI_SUBAGENT_PERMISSION_MODE") or "").strip() or DEFAULT_PERMISSION_MODE

    if cmd == "help":
        show_help(default_model, default_effort, default_perm)
        return 0

    try:
        agy_bin = resolve_agy_bin(opts.get("agy_bin"))
    except GeminiClientError as exc:
        sys.stderr.write("Error: %s\n" % exc)
        return 1

    data_dir = resolve_agy_data_dir()
    state_dir = resolve_state_dir()

    if opts.get("cwd"):
        if not pathlib.Path(str(opts["cwd"])).expanduser().is_dir():
            sys.stderr.write("Error: Directory does not exist: '%s'\n" % opts["cwd"])
            return 1
    cwd_real = canonical_cwd(str(opts.get("cwd") or "") or None)

    validated_add_dirs: List[str] = []
    for directory in opts.get("add_dirs") or []:
        expanded = pathlib.Path(str(directory)).expanduser()
        if not expanded.is_dir():
            sys.stderr.write("Error: Additional directory does not exist: '%s'\n" % directory)
            return 1
        validated_add_dirs.append(os.path.realpath(str(expanded)))
    opts["add_dirs"] = validated_add_dirs

    if cmd == "status":
        return handle_status(agy_bin, state_dir, bool(opts.get("json_out")), bool(opts.get("process_per_session")))

    if cmd == "quota":
        return handle_quota(agy_bin, state_dir, bool(opts.get("json_out")), bool(opts.get("process_per_session")))

    if cmd == "reset":
        pin_path = session_file_for_cwd(state_dir, cwd_real, str(opts["tag"]))
        pin_lock_path = pin_path.with_name(pin_path.name + ".lock")
        with _file_lock(pin_lock_path):
            remove_pin(pin_path)
        suffix = " (tag: %s)" % opts["tag"] if opts["tag"] else ""
        print("Session pin cleared for " + cwd_real + suffix)
        return 0

    if cmd == "list":
        client = AcpClient(
            agy_bin=agy_bin,
            process_per_session=bool(opts["process_per_session"]),
            stream_text=False,
        )
        try:
            client.start(cwd_real)
            rows = client.session_list(cwd_real)
            if opts.get("managed_only"):
                managed_ids = set(read_managed_sessions(state_dir))
                rows = [row for row in rows if str(row.get("sessionId") or "") in managed_ids]
            else:
                # agy 1.5.19 accepts cwd but does not actually filter server-side;
                # filter locally with realpath normalization for symlink correctness.
                rows = filter_sessions_for_cwd(rows, cwd_real)
            print(json.dumps(augment_rows(rows, state_dir, None if opts.get("managed_only") else cwd_real), ensure_ascii=False, indent=2))
            return 0
        except GeminiClientError as exc:
            sys.stderr.write("Error: %s\n" % exc)
            return 1
        finally:
            client.shutdown()

    if cmd == "session":
        tag = str(opts["tag"])
        env_sid = (os.environ.get("GEMINI_SUBAGENT_SESSION_ID") or "").strip()
        candidate = ""
        pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
        if not tag and env_sid:
            try:
                candidate = normalize_session_id(env_sid)
            except GeminiClientError:
                candidate = ""
        if not candidate and pin_path.is_file():
            candidate = read_pin(pin_path)
        if not candidate:
            print("none")
            return 0
        client = AcpClient(agy_bin=agy_bin, process_per_session=bool(opts["process_per_session"]), stream_text=False)
        try:
            client.start(cwd_real)
            if session_exists_via_acp(client, candidate):
                print(candidate)
            else:
                if candidate != env_sid:
                    remove_pin(pin_path)
                print("none")
            return 0
        except GeminiClientError as exc:
            sys.stderr.write("Error: %s\n" % exc)
            return 1
        finally:
            client.shutdown()

    if cmd == "cleanup":
        client = AcpClient(agy_bin=agy_bin, process_per_session=bool(opts["process_per_session"]), stream_text=False)
        cleaned = 0
        deleted_ids: List[str] = []
        errors: List[str] = []
        try:
            client.start(cwd_real)
            ids: List[str] = []
            unmanaged_detached: List[str] = []

            if opts["cleanup_all"]:
                ids = all_managed_session_ids(state_dir)
                if not ids and not opts.get("json_out"):
                    print("No managed sessions recorded.")
            elif positional:
                for raw_sid in positional:
                    try:
                        ids.append(normalize_session_id(raw_sid))
                    except GeminiClientError as exc:
                        errors.append(str(exc))
            else:
                tag = str(opts["tag"])
                env_sid = (os.environ.get("GEMINI_SUBAGENT_SESSION_ID") or "").strip()
                pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
                pin_lock_path = pin_path.with_name(pin_path.name + ".lock")
                sid = ""
                with _file_lock(pin_lock_path):
                    if not tag and env_sid:
                        try:
                            sid = normalize_session_id(env_sid)
                        except GeminiClientError:
                            sid = ""
                    elif pin_path.is_file():
                        sid = read_pin(pin_path)
                    if sid:
                        if session_is_managed(state_dir, sid):
                            ids.append(sid)
                        else:
                            remove_pin(pin_path)
                            unmanaged_detached.append(sid)
                    else:
                        suffix = " (tag: %s)" % tag if tag else ""
                        if not opts.get("json_out"):
                            print("No pinned session to clean up for " + cwd_real + suffix)

            if ids:
                cleaned, deleted_ids, clean_errors = cleanup_sessions_main(client, agy_bin, data_dir, state_dir, ids)
                errors.extend(clean_errors)
            else:
                client.shutdown()

            # Successful deletions unregister themselves and clear only their
            # matching pins. Failed deletions remain in managed metadata for retry.

            if opts.get("json_out"):
                print(
                    json.dumps(
                        {
                            "cleaned": cleaned,
                            "deletedSessionIds": deleted_ids,
                            "unmanagedDetached": unmanaged_detached,
                            "errors": errors,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                for sid in deleted_ids:
                    print("Cleaned up managed session: " + sid)
                for sid in unmanaged_detached:
                    print("Detached unmanaged session without deleting it: " + sid)
            for error in errors:
                sys.stderr.write("Error: %s\n" % error)
            return 1 if errors else 0
        except GeminiClientError as exc:
            sys.stderr.write("Error: %s\n" % exc)
            return 1
        finally:
            client.shutdown()

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            return handle_turn(cmd, opts, positional, agy_bin, data_dir, state_dir, cwd_real)
        except GeminiClientError as exc:
            sys.stderr.write("Error: %s\n" % exc)
            return 1

    sys.stderr.write("Unknown command: %s\n" % cmd)
    show_help(default_model, default_effort, default_perm)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
