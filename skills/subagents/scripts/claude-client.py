#!/usr/bin/env python3
"""
claude-client.py - Zero-dependency native client for the Claude Code CLI (`claude -p`).

Uses the installed native `claude` executable directly with `--output-format stream-json`,
Python standard-library process management, subscription/OAuth authentication inherited from
the user's normal Claude Code login, zero-transcript ephemeral one-shot turns, persistent
multi-turn sessions resumed by UUID, safe managed-session artifact cleanup, graceful signal
handling, and structured JSON output.
"""

from __future__ import annotations

import collections
import contextlib
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid as uuidlib

try:
    import security_policy
except ModuleNotFoundError:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    import security_policy
from typing import Any, Callable, Iterator

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]


DEFAULT_MODEL = "haiku"
DEFAULT_EFFORT = "medium"
DEFAULT_PERMISSION_MODE = "auto"

EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
EFFORT_VALUE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
BRACKET_EFFORT_RE = re.compile(r"^(.+)\[([A-Za-z0-9][A-Za-z0-9_-]{0,31})\]$")
PROJECT_PATH_CHAR_RE = re.compile(r"[^A-Za-z0-9]")

PERMISSION_MODE_MAP: dict[str, str] = {
    "bypasspermissions": "bypassPermissions",
    "dangerous": "bypassPermissions",
    "bypass": "bypassPermissions",
    "agent-full-access": "bypassPermissions",
    "full-access": "bypassPermissions",
    "acceptedits": "acceptEdits",
    "accept-edits": "acceptEdits",
    "workspace-write": "acceptEdits",
    "code": "acceptEdits",
    "auto": "auto",
    "smart": "auto",
    "agent": "auto",
    "dontask": "dontAsk",
    "dont-ask": "dontAsk",
    "ask": "dontAsk",
    "read-only": "dontAsk",
    "readonly": "dontAsk",
    "manual": "manual",
    "default": "manual",
    "plan": "plan",
}


class ClaudeClientError(RuntimeError):
    """Raised when the Claude CLI cannot be started or does not produce a valid result."""


class CancelledError(RuntimeError):
    """Raised when execution is interrupted by SIGINT/SIGTERM."""


def resolve_claude_bin(explicit_path: str | None = None) -> str:
    """Resolve the native `claude` CLI executable."""
    for raw in (explicit_path, os.environ.get("CLAUDE_BIN"), os.environ.get("CLAUDE_PATH")):
        cand_str = (raw or "").strip()
        if not cand_str:
            continue
        found_env = shutil.which(cand_str)
        if found_env:
            return found_env
        cand_path = pathlib.Path(cand_str)
        if cand_path.is_file() and os.access(cand_path, os.X_OK):
            return str(cand_path)
        raise ClaudeClientError(
            f"Configured claude binary '{cand_str}' does not exist or is not executable."
        )

    for name in ("claude", "claude.exe", "claude.cmd"):
        found = shutil.which(name)
        if found:
            return found

    candidates = [
        pathlib.Path.home() / ".local" / "bin" / "claude",
        pathlib.Path("/usr/local/bin/claude"),
        pathlib.Path("/opt/homebrew/bin/claude"),
    ]
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.extend(
            [
                pathlib.Path(local_appdata) / "Programs" / "claude" / "claude.exe",
                pathlib.Path(local_appdata) / "claude" / "claude.exe",
            ]
        )
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(pathlib.Path(appdata) / "npm" / "claude.cmd")

    for cand in candidates:
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    raise ClaudeClientError("claude binary not found. Ensure 'claude' is in PATH or set CLAUDE_BIN.")


def resolve_state_dir() -> pathlib.Path:
    xdg_cache = os.environ.get("XDG_CACHE_HOME")
    if xdg_cache:
        return pathlib.Path(xdg_cache) / "claude-subagent" / "sessions"
    local_app_data = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app_data:
        return pathlib.Path(local_app_data) / "claude-subagent" / "sessions"
    return pathlib.Path.home() / ".cache" / "claude-subagent" / "sessions"


def resolve_claude_config_dir() -> pathlib.Path:
    configured = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    return pathlib.Path.home() / ".claude"


def resolve_projects_dir(config_dir: pathlib.Path) -> pathlib.Path:
    configured = (os.environ.get("CLAUDE_PROJECTS_DIR") or "").strip()
    if configured:
        return pathlib.Path(configured).expanduser()
    return config_dir / "projects"


def canonical_cwd(cwd: str | None = None) -> str:
    path = pathlib.Path(cwd).expanduser() if cwd else pathlib.Path.cwd()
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
    override = (os.environ.get("CLAUDE_SUBAGENT_SESSION_FILE") or "").strip()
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


def read_managed_sessions(state_dir: pathlib.Path) -> list[str]:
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


def normalize_session_id(raw: str) -> str:
    value = (raw or "").strip()
    try:
        return str(uuidlib.UUID(value))
    except (ValueError, AttributeError, TypeError) as exc:
        raise ClaudeClientError(f"Invalid Claude session UUID '{raw}'.") from exc


def read_pin(pin_path: pathlib.Path) -> str:
    try:
        first = pin_path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return ""
    try:
        return normalize_session_id(first)
    except ClaudeClientError:
        return ""


def write_pin(state_dir: pathlib.Path, pin_path: pathlib.Path, sid: str, cwd_real: str, tag: str, managed: bool) -> None:
    del state_dir
    _atomic_write_text(pin_path, f"{sid}\n")
    metadata = {
        "sessionId": sid,
        "cwd": cwd_real,
        "tag": tag,
        "managed": bool(managed),
        "createdBy": "claude-subagent",
        "updatedAt": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
    }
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
            if meta.get("sessionId") == sid and meta.get("createdBy") == "claude-subagent" and meta.get("managed"):
                return True
    return False


def encode_project_path(cwd_real: str) -> str:
    custom_name = (os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME") or "").strip()
    if (
        custom_name
        and (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", custom_name)
        and custom_name.lower()
        not in {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
    ):
        return custom_name
    return PROJECT_PATH_CHAR_RE.sub("-", cwd_real)


def project_dirs_for_cwd(projects_dir: pathlib.Path, cwd_real: str) -> list[pathlib.Path]:
    encoded = encode_project_path(cwd_real)
    direct = projects_dir / encoded
    if len(encoded) <= 200:
        return [direct]
    matches: list[pathlib.Path] = []
    if projects_dir.is_dir():
        prefix = encoded[:200]
        try:
            for child in projects_dir.iterdir():
                if child.is_dir() and child.name.startswith(prefix):
                    matches.append(child)
        except OSError:
            pass
    return matches or [direct]


def transcript_path_for_session(projects_dir: pathlib.Path, cwd_real: str, sid: str) -> pathlib.Path:
    return project_dirs_for_cwd(projects_dir, cwd_real)[0] / f"{sid}.jsonl"


def find_session_transcript(projects_dir: pathlib.Path, cwd_real: str, sid: str) -> pathlib.Path | None:
    direct = transcript_path_for_session(projects_dir, cwd_real, sid)
    if direct.is_file():
        return direct
    if not projects_dir.is_dir():
        return None
    try:
        children = list(projects_dir.iterdir())
    except OSError:
        return None
    for project_dir in children:
        if not project_dir.is_dir():
            continue
        candidate = project_dir / f"{sid}.jsonl"
        if candidate.is_file():
            return candidate
    return None


def _iso_utc(timestamp: float) -> str:
    return datetime.datetime.fromtimestamp(timestamp, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _tail_lines(path: pathlib.Path, max_lines: int = 40, max_bytes: int = 262144) -> list[str]:
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            end = size
            data = b""
            while end > 0 and len(data) < max_bytes and data.count(b"\n") <= max_lines:
                start = max(0, end - 8192)
                fh.seek(start)
                data = fh.read(end - start) + data
                end = start
        return data.decode("utf-8", errors="replace").splitlines()[-max_lines:]
    except OSError:
        return []


def transcript_metadata(path: pathlib.Path) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    try:
        stat = path.stat()
    except OSError:
        return meta
    meta["sizeBytes"] = stat.st_size
    meta["updatedAt"] = _iso_utc(stat.st_mtime)

    first_lines: list[str] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(80):
                line = fh.readline()
                if not line:
                    break
                first_lines.append(line.rstrip("\n"))
    except OSError:
        pass

    first_timestamp = ""
    for line in first_lines:
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("sessionId") and not meta.get("sessionId"):
            meta["sessionId"] = obj.get("sessionId")
        if obj.get("customTitle") and not meta.get("title"):
            meta["title"] = obj.get("customTitle")
        if obj.get("agentName") and not meta.get("agentName"):
            meta["agentName"] = obj.get("agentName")
        if obj.get("mode") and not meta.get("mode"):
            meta["mode"] = obj.get("mode")
        if obj.get("cwd") and not meta.get("cwd"):
            meta["cwd"] = obj.get("cwd")
        if obj.get("timestamp") and not first_timestamp:
            first_timestamp = str(obj.get("timestamp"))
        if obj.get("slug") and not meta.get("slug"):
            meta["slug"] = obj.get("slug")

    if first_timestamp:
        meta["createdAt"] = first_timestamp

    for line in reversed(_tail_lines(path)):
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if obj.get("timestamp"):
            meta["updatedAt"] = str(obj.get("timestamp"))
        if obj.get("cwd") and not meta.get("cwd"):
            meta["cwd"] = obj.get("cwd")
        if obj.get("slug") and not meta.get("slug"):
            meta["slug"] = obj.get("slug")
        break

    return meta


def find_session_artifacts(config_dir: pathlib.Path, projects_dir: pathlib.Path, sid: str) -> list[pathlib.Path]:
    found: set[pathlib.Path] = set()

    if projects_dir.is_dir():
        try:
            project_children = list(projects_dir.iterdir())
        except OSError:
            project_children = []
        for project_dir in project_children:
            if not project_dir.is_dir():
                continue
            for candidate in (project_dir / f"{sid}.jsonl", project_dir / sid):
                if candidate.exists() or candidate.is_symlink():
                    found.add(candidate)

    for subdir in ("file-history", "session-env", "tasks", "uploads"):
        candidate = config_dir / subdir / sid
        if candidate.exists() or candidate.is_symlink():
            found.add(candidate)

    tmp_root = config_dir / "tmp"
    if tmp_root.is_dir():
        try:
            tmp_children = list(tmp_root.glob("claude-*"))
        except OSError:
            tmp_children = []
        for claude_tmp in tmp_children:
            if not claude_tmp.is_dir():
                continue
            try:
                project_children = list(claude_tmp.iterdir())
            except OSError:
                continue
            for project_tmp in project_children:
                if project_tmp.is_file() and sid in project_tmp.name:
                    found.add(project_tmp)
                    continue
                if project_tmp.is_symlink() and sid in project_tmp.name:
                    found.add(project_tmp)
                    continue
                if not project_tmp.is_dir():
                    continue
                if project_tmp.name == sid:
                    found.add(project_tmp)
                    continue
                candidate = project_tmp / sid
                if candidate.exists() or candidate.is_symlink():
                    found.add(candidate)

    plans_dir = config_dir / "plans"
    if plans_dir.is_dir():
        try:
            for candidate in plans_dir.iterdir():
                if candidate.is_file() and sid in candidate.name:
                    found.add(candidate)
        except OSError:
            pass

    return sorted(found, key=lambda p: str(p))


def _remove_exact_path(path: pathlib.Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def remove_session_artifacts(config_dir: pathlib.Path, projects_dir: pathlib.Path, sid: str) -> tuple[list[str], list[str]]:
    removed: list[str] = []
    errors: list[str] = []
    for path in find_session_artifacts(config_dir, projects_dir, sid):
        if path.name not in (sid, f"{sid}.jsonl") and sid not in path.name:
            errors.append(f"refused unexpected artifact path: {path}")
            continue
        parent = path.parent
        try:
            _remove_exact_path(path)
            removed.append(str(path))
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            continue
        try:
            grandparent = parent.parent
            if (
                parent.name != sid
                and grandparent.name.startswith("claude-")
                and parent.exists()
                and not any(parent.iterdir())
            ):
                parent.rmdir()
        except OSError:
            pass
    return removed, errors


def split_model_and_effort(model_spec: str) -> tuple[str, str | None]:
    match = BRACKET_EFFORT_RE.match(model_spec.strip())
    if match:
        return match.group(1).strip(), match.group(2).strip().lower()
    return model_spec.strip(), None


def _parse_effort(raw: str) -> str:
    val = raw.strip().lower()
    if not EFFORT_VALUE_RE.match(val):
        raise ClaudeClientError(
            f"Invalid effort '{raw}': use one of {', '.join(EFFORT_LEVELS)}."
        )
    if val not in EFFORT_LEVELS:
        raise ClaudeClientError(f"Invalid effort '{raw}': expected one of {', '.join(EFFORT_LEVELS)}.")
    return val


def resolve_permission_mode(raw: str) -> str:
    key = (raw or "").strip().lower()
    if key in PERMISSION_MODE_MAP:
        return PERMISSION_MODE_MAP[key]
    valid = sorted(set(PERMISSION_MODE_MAP.values()))
    raise ClaudeClientError(
        f"Invalid permission mode '{raw}'. Native modes: {', '.join(valid)}; "
        "aliases include dangerous, bypass, agent-full-access, accept-edits, workspace-write, "
        "smart, agent, ask, read-only, and plan."
    )


def tool_kind(tool_name: str) -> str:
    if tool_name in ("Bash", "PowerShell", "Shell"):
        return "execute"
    if tool_name in ("Edit", "Write", "NotebookEdit", "MultiEdit"):
        return "edit"
    if tool_name in ("Read", "Glob", "Grep", "LS"):
        return "read"
    if tool_name in ("WebFetch", "WebSearch"):
        return "web"
    return "other"


def tool_title(tool_name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return tool_name
    if tool_name in ("Bash", "PowerShell", "Shell") and tool_input.get("command"):
        command = str(tool_input.get("command")).replace("\n", " ").strip()
        return f"{tool_name}: {command[:96]}"
    for key in ("file_path", "path", "pattern", "url", "prompt"):
        if tool_input.get(key):
            return f"{tool_name}: {str(tool_input[key])[:96]}"
    return tool_name


def normalize_usage(result_obj: dict[str, Any]) -> dict[str, Any]:
    usage = result_obj.get("usage") if isinstance(result_obj.get("usage"), dict) else {}
    input_tokens = int(usage.get("input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    output_details = usage.get("output_tokens_details") if isinstance(usage.get("output_tokens_details"), dict) else {}
    thought_tokens = int(output_details.get("thinking_tokens") or 0)

    context_window = None
    cost_usd = result_obj.get("total_cost_usd")
    model_usage = result_obj.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        first = next(iter(model_usage.values()))
        if isinstance(first, dict):
            context_window = first.get("contextWindow")

    normalized: dict[str, Any] = {
        "totalTokens": input_tokens + output_tokens + cache_read + cache_write,
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "cachedReadTokens": cache_read,
        "cachedWriteTokens": cache_write,
        "thoughtTokens": thought_tokens,
    }
    if context_window is not None:
        normalized["modelContextWindow"] = context_window
    if cost_usd is not None:
        normalized["costUSD"] = cost_usd
    return normalized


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


class ClaudePrintRunner:
    """Streaming stdout/stderr supervisor for one `claude -p` child process."""

    def __init__(
        self,
        claude_bin: str,
        cwd: str,
        model: str,
        effort: str,
        permission_mode: str,
        verbosity: int = 0,
        stream_text: bool = True,
        include_partial: bool = True,
        on_session_init: Callable[[str], None] | None = None,
        restricted: bool = False,
        tools: str | None = None,
        allowed_tools: str | None = None,
    ) -> None:
        self.claude_bin = claude_bin
        self.cwd = cwd
        self.model = model
        self.effort = effort
        self.permission_mode = permission_mode
        self.verbosity = verbosity
        self.stream_text = stream_text
        self.include_partial = include_partial
        self.on_session_init = on_session_init
        self.restricted = restricted
        self.tools = tools
        self.allowed_tools = allowed_tools

        self.proc: subprocess.Popen[str] | None = None
        self.interrupt_signal: int | None = None
        self.cancel_requested = threading.Event()
        self._terminate_lock = threading.Lock()
        self._termination_started = False
        self.stderr_tail: collections.deque[str] = collections.deque(maxlen=120)
        self.nonjson_stdout: list[str] = []

        self.session_id = ""
        self.init_obj: dict[str, Any] = {}
        self.result_obj: dict[str, Any] | None = None
        self.rate_limit: dict[str, Any] | None = None
        self.text_chunks: list[str] = []
        self.assistant_text_fallback: list[str] = []
        self.thought_chunks: list[str] = []
        self.assistant_thought_fallback: list[str] = []
        self.tool_calls: collections.OrderedDict[str, dict[str, Any]] = collections.OrderedDict()
        self.stream_blocks: dict[int, dict[str, Any]] = {}
        self.returncode: int | None = None
        self._session_callback_done = False

    def build_command(self, session_id: str, resume: bool, ephemeral: bool) -> list[str]:
        cmd = [
            self.claude_bin,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--prompt-suggestions=false",
            "--permission-prompts",
            "none",
            "--model",
            self.model,
            "--effort",
            self.effort,
        ]
        if self.include_partial:
            cmd.append("--include-partial-messages")
        if ephemeral:
            cmd.append("--no-session-persistence")
        elif resume:
            cmd.extend(["--resume", session_id])
        else:
            cmd.extend(["--session-id", session_id])

        if self.permission_mode == "bypassPermissions":
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend(["--permission-mode", self.permission_mode])
        if self.restricted:
            cmd.extend(["--restricted", "--strict-mcp-config"])
        if self.tools:
            cmd.extend(["--tools", self.tools])
        if self.allowed_tools:
            cmd.extend(["--allowedTools", self.allowed_tools])
        return cmd

    def start_process(self, cmd: list[str]) -> None:
        kwargs: dict[str, Any] = {
            "cwd": self.cwd,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            raise ClaudeClientError(f"Failed to start claude: {exc}") from exc

    def request_cancel(self, signum: int) -> None:
        self.interrupt_signal = signum
        self.cancel_requested.set()
        self.terminate_process_tree(force=False)

    def terminate_process_tree(self, force: bool = False) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        with self._terminate_lock:
            if self._termination_started and not force:
                return
            self._termination_started = True
            try:
                if os.name == "nt":
                    if force:
                        try:
                            subprocess.run(
                                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=2,
                                check=False,
                            )
                        except Exception:
                            proc.kill()
                    else:
                        try:
                            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
                        except (AttributeError, OSError):
                            proc.terminate()
                else:
                    sig = signal.SIGKILL if force else signal.SIGTERM
                    try:
                        os.killpg(proc.pid, sig)
                    except (ProcessLookupError, PermissionError):
                        pass
                    except OSError:
                        if force:
                            proc.kill()
                        else:
                            proc.terminate()
            except Exception:
                pass

    def _write_stdin(self, prompt_text: str) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None:
            return
        try:
            proc.stdin.write(prompt_text)
            proc.stdin.flush()
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                self.stderr_tail.append(line)
                if self.verbosity >= 3:
                    sys.stderr.write(line)
                    sys.stderr.flush()
        except (OSError, ValueError):
            pass

    def _record_tool_use(self, block: dict[str, Any]) -> None:
        tool_id = str(block.get("id") or "")
        if not tool_id:
            return
        name = str(block.get("name") or "tool")
        tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
        entry = self.tool_calls.get(tool_id, {})
        entry.update(
            {
                "toolCallId": tool_id,
                "title": tool_title(name, tool_input),
                "kind": tool_kind(name),
                "status": entry.get("status") or "pending",
                "toolName": name,
            }
        )
        if tool_input:
            entry["input"] = tool_input
        self.tool_calls[tool_id] = entry
        if self.verbosity >= 1 and entry.get("_reported") != True:
            sys.stderr.write(f"[tool] {entry['title']}\n")
            sys.stderr.flush()
            entry["_reported"] = True

    def _finish_tool_result(self, block: dict[str, Any]) -> None:
        tool_id = str(block.get("tool_use_id") or "")
        if not tool_id:
            return
        entry = self.tool_calls.setdefault(
            tool_id,
            {
                "toolCallId": tool_id,
                "title": "tool",
                "kind": "other",
                "status": "pending",
                "toolName": "tool",
            },
        )
        entry["status"] = "failed" if block.get("is_error") else "completed"
        if self.verbosity >= 1:
            sys.stderr.write(f"[tool:{entry['status']}] {entry.get('title', 'tool')}\n")
            sys.stderr.flush()

    def _handle_stream_event(self, obj: dict[str, Any]) -> None:
        event = obj.get("event") if isinstance(obj.get("event"), dict) else {}
        event_type = event.get("type")
        index = event.get("index")
        if isinstance(index, int):
            block_state = self.stream_blocks.setdefault(index, {})
        else:
            block_state = {}

        if event_type == "content_block_start":
            block = event.get("content_block") if isinstance(event.get("content_block"), dict) else {}
            block_type = block.get("type")
            block_state["kind"] = block_type
            if block_type == "tool_use":
                block_state["inputJson"] = ""
                self._record_tool_use(block)
                tool_id = str(block.get("id") or "")
                if tool_id in self.tool_calls and isinstance(index, int):
                    self.tool_calls[tool_id]["_streamIndex"] = index
        elif event_type == "content_block_delta":
            delta = event.get("delta") if isinstance(event.get("delta"), dict) else {}
            delta_type = delta.get("type")
            if delta_type == "text_delta":
                text = str(delta.get("text") or "")
                if text:
                    self.text_chunks.append(text)
                    if self.stream_text:
                        sys.stdout.write(text)
                        sys.stdout.flush()
            elif delta_type == "thinking_delta":
                thinking = str(delta.get("thinking") or "")
                if thinking:
                    self.thought_chunks.append(thinking)
                    if self.verbosity >= 2:
                        sys.stderr.write(thinking)
                        sys.stderr.flush()
            elif delta_type == "input_json_delta":
                block_state["inputJson"] = str(block_state.get("inputJson") or "") + str(delta.get("partial_json") or "")
        elif event_type == "content_block_stop":
            input_json = block_state.get("inputJson")
            if input_json and isinstance(index, int):
                try:
                    parsed_input = json.loads(input_json)
                except json.JSONDecodeError:
                    parsed_input = None
                if isinstance(parsed_input, dict):
                    for entry in self.tool_calls.values():
                        if entry.get("_streamIndex") == index:
                            entry["input"] = parsed_input
                            entry["title"] = tool_title(str(entry.get("toolName") or "tool"), parsed_input)
                            break
        elif event_type == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self.rate_limit = self.rate_limit or {}

    def _handle_line(self, line: str) -> None:
        stripped = line.strip()
        if not stripped:
            return
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            self.nonjson_stdout.append(line)
            if self.verbosity >= 3:
                sys.stderr.write(f"[claude stdout] {line}")
                sys.stderr.flush()
            return

        obj_type = obj.get("type")
        if obj_type == "system":
            subtype = obj.get("subtype")
            if subtype == "init":
                self.init_obj = obj
                sid = str(obj.get("session_id") or "")
                if sid:
                    self.session_id = sid
                    if self.on_session_init and not self._session_callback_done:
                        self._session_callback_done = True
                        self.on_session_init(sid)
            elif subtype == "status" and self.verbosity >= 2:
                status = obj.get("status")
                if status:
                    sys.stderr.write(f"[status] {status}\n")
                    sys.stderr.flush()
            return

        if obj_type == "stream_event":
            self._handle_stream_event(obj)
            return

        if obj_type == "assistant":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    block_type = block.get("type")
                    if block_type == "text":
                        text = str(block.get("text") or "")
                        if text:
                            self.assistant_text_fallback.append(text)
                            if not self.include_partial and self.stream_text:
                                sys.stdout.write(text)
                                sys.stdout.flush()
                    elif block_type == "thinking":
                        thinking = str(block.get("thinking") or "")
                        if thinking:
                            self.assistant_thought_fallback.append(thinking)
                    elif block_type == "tool_use":
                        self._record_tool_use(block)
            return

        if obj_type == "user":
            message = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        self._finish_tool_result(block)
            return

        if obj_type == "rate_limit_event":
            info = obj.get("rate_limit_info")
            if isinstance(info, dict):
                self.rate_limit = info
            return

        if obj_type == "result":
            self.result_obj = obj
            return

    def full_text(self) -> str:
        if self.text_chunks:
            return "".join(self.text_chunks)
        return "".join(self.assistant_text_fallback)

    def full_thoughts(self) -> str:
        if self.thought_chunks:
            return "".join(self.thought_chunks)
        return "".join(self.assistant_thought_fallback)

    def run(self, prompt_text: str, session_id: str = "", resume: bool = False, ephemeral: bool = False) -> dict[str, Any]:
        turn_started_wall = time.time()
        cmd = self.build_command(session_id, resume=resume, ephemeral=ephemeral)
        if self.verbosity >= 3:
            redacted = " ".join(cmd)
            sys.stderr.write(f"[exec] {redacted}\n")
            sys.stderr.flush()

        self.start_process(cmd)
        assert self.proc is not None

        stdin_thread = threading.Thread(target=self._write_stdin, args=(prompt_text,), daemon=True)
        stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        stdin_thread.start()
        stderr_thread.start()

        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._handle_line(line)
        except (OSError, ValueError):
            pass

        try:
            self.returncode = self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.terminate_process_tree(force=True)
            try:
                self.returncode = self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.returncode = -1

        stdin_thread.join(timeout=1)
        stderr_thread.join(timeout=1)

        if self.cancel_requested.is_set() or self.interrupt_signal:
            raise CancelledError(f"Interrupted by signal {self.interrupt_signal or signal.SIGINT}")

        stderr_text = "".join(self.stderr_tail).strip()
        if self.returncode not in (0, None) and self.result_obj is None:
            detail = stderr_text or "".join(self.nonjson_stdout).strip() or "no output"
            raise ClaudeClientError(f"claude exited with code {self.returncode}: {detail[-4000:]}")
        if self.result_obj is None:
            detail = stderr_text or "stream ended before a result event"
            raise ClaudeClientError(f"claude did not produce a stream-json result: {detail[-4000:]}")

        result_obj = self.result_obj
        usage = normalize_usage(result_obj)
        stop_reason = (
            result_obj.get("stop_reason")
            or result_obj.get("terminal_reason")
            or result_obj.get("subtype")
            or "unknown"
        )
        return {
            "sessionId": self.session_id or str(result_obj.get("session_id") or session_id),
            "stopReason": stop_reason,
            "text": self.full_text(),
            "thoughts": self.full_thoughts(),
            "toolCalls": [self._public_tool_call(tc) for tc in self.tool_calls.values()],
            "usage": usage,
            "isError": bool(result_obj.get("is_error")),
            "model": self.init_obj.get("model"),
            # Wall-clock duration, uniform with the other provider clients: the CLI's
            # internal duration_ms excludes process spawn/auth/teardown, which would
            # bias cross-provider active-time comparisons. The CLI-internal value is
            # preserved separately for provider-internals analysis.
            "durationMs": round((time.time() - turn_started_wall) * 1000.0, 1),
            "cliDurationMs": result_obj.get("duration_ms"),
            "turnStartedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(turn_started_wall)),
            "turnEndedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "numTurns": result_obj.get("num_turns"),
            "permissionDenials": result_obj.get("permission_denials") or [],
            "rateLimit": self.rate_limit,
            "returncode": self.returncode,
            "rawResultSubtype": result_obj.get("subtype"),
        }

    @staticmethod
    def _public_tool_call(entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "toolCallId": entry.get("toolCallId"),
            "title": entry.get("title"),
            "kind": entry.get("kind"),
            "status": entry.get("status"),
        }

    def shutdown_process(self) -> None:
        proc = self.proc
        if proc is not None and proc.poll() is None:
            self.terminate_process_tree(force=False)
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.terminate_process_tree(force=True)


def show_help(default_model: str, default_effort: str, default_perm: str) -> None:
    print(
        f"""Usage: claude-runner.sh <command> [options] [arguments...]

Commands:
  ephemeral [options] "<prompt>"
      Run a one-shot task with --no-session-persistence. Does not write a resumable
      transcript or touch workspace pins. Aliases: oneshot.

  run [options] "<prompt>"
      Reuse the pinned persistent session for this workspace/tag (or start & pin
      a new one if none exists). Aliases: send.

  continue [options] "<prompt>"
      Continue the pinned persistent session for this workspace/tag (starts & pins
      a new session if none exists yet). Aliases: -c.

  new [options] "<prompt>"
      Start a fresh persistent Claude session with a generated UUIDv4 and pin it.

  resume <session_uuid> [options] "<prompt>"
      Resume a specific Claude session UUID and pin it for this workspace/tag.
      Aliases: -r.

  session [-C <dir>] [-t <tag>] [--text]
      Print the active pinned persistent session as JSON (or only the UUID with --text).
      Aliases: current.

  reset [-C <dir>] [-t <tag>]
      Detach/clear the workspace pin file without deleting the Claude session.

  cleanup [-C <dir>] [-t <tag>] [<session_uuid>...] [--all]
      Delete only claude-subagent-managed session artifacts and clear matching pins.
      Unmanaged/interactive sessions are refused. Aliases: clean, close, rm, delete.

  list [-C <dir>] [--managed]
      List workspace sessions as JSON; --managed lists all subagent-managed sessions.
      Aliases: ls.

  status [--json]
      Check native claude CLI version and Claude authentication/subscription state.
      Aliases: doctor.

Options (for ephemeral, run, continue, new, resume):
  -m, --model <model>            Model alias or full model ID (default: {default_model})
                                 Supports shorthand like sonnet[high]
  -E, --effort <level>           Effort: low|medium|high|xhigh|max
                                 (default: {default_effort}; alias: --reasoning-effort)
  -p, --permission-mode <mode>   Native: bypassPermissions|acceptEdits|auto|dontAsk|manual|plan
                                 Aliases: dangerous|bypass|agent-full-access|accept-edits|
                                 workspace-write|code|smart|agent|ask|read-only
                                 (required unless --security-profile is given; no default)
  --security-profile <name>      read-only|workspace-write|strict-review|unrestricted
                                 (instead of -p; see also --security-execution)
  -t, --tag <name>               Named persistent session slot within the workspace
  -f, --prompt-file <file>       Load prompt text from a file instead of argument
  -C, --cwd <dir>                Run inside <dir> (session is pinned per canonical dir)
  -v, --verbosity <0|1|2|3>      Output detail (1: tools, 2: thoughts/status, 3: raw stderr)
  -n, --new                      Force a new persistent session and update the pin
  -e, --ephemeral                Run one-shot ephemeral session without touching pins
      --export[=<path>]          Export structured conversation result to JSON file
      --json                     Emit structured JSON result to stdout
      --no-partial-messages      Do not request token/text delta stream events
      --claude-bin <path>        Explicit path to claude executable (alias: --claude-path)
  -r, --resume <session_uuid>    Explicit session UUID to resume
      --managed                  For list: list subagent-managed sessions across workspaces
      --text                     For session: print only the UUID or 'none'
      --                         End option parsing (useful before single-token '-' prompts)

Environment Variables:
  CLAUDE_BIN / CLAUDE_PATH       Explicit path to claude executable
  CLAUDE_SUBAGENT_MODEL          Default model (fallback: {DEFAULT_MODEL})
  CLAUDE_SUBAGENT_EFFORT         Default effort (fallback: {DEFAULT_EFFORT})
  CLAUDE_SUBAGENT_PERMISSION_MODE Permission mode used when -p is omitted
  CLAUDE_SUBAGENT_VERBOSITY      Default verbosity level 0-3 (fallback: 0)
  CLAUDE_SUBAGENT_SESSION_ID     Override pinned session UUID externally (when --tag unset)
  CLAUDE_SUBAGENT_SESSION_FILE   Override workspace pin file path (when --tag unset)
  CLAUDE_CONFIG_DIR              Override ~/.claude for artifact lookup/cleanup
  CLAUDE_PROJECTS_DIR            Override ~/.claude/projects for transcript lookup
  ANTHROPIC_API_KEY              Optional API-key auth; normal claude.ai OAuth/keychain login
                                 is otherwise inherited (the client never passes --bare)
"""
    )


def _parse_verbosity(raw: str) -> int:
    try:
        level = int(raw)
    except ValueError as exc:
        raise ClaudeClientError(f"Invalid verbosity level '{raw}': expected integer 0-3.") from exc
    if level < 0 or level > 3:
        raise ClaudeClientError(f"Invalid verbosity level '{raw}': expected 0, 1, 2, or 3.")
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

    env_verbosity = (os.environ.get("CLAUDE_SUBAGENT_VERBOSITY") or "").strip()
    default_verbosity = _parse_verbosity(env_verbosity) if env_verbosity else 0

    env_effort = (os.environ.get("CLAUDE_SUBAGENT_EFFORT") or "").strip()
    default_effort = _parse_effort(env_effort) if env_effort else DEFAULT_EFFORT

    opts: dict[str, Any] = {
        "model": (os.environ.get("CLAUDE_SUBAGENT_MODEL") or "").strip() or DEFAULT_MODEL,
        "model_explicit": False,
        "effort": default_effort,
        "effort_explicit": False,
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
        "include_partial": True,
        "claude_bin": None,
        "target_session": "",
        "cleanup_all": False,
        "managed_only": False,
        "text_out": False,
        "refresh": False,
    }
    positional: list[str] = []

    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--":
            positional.extend(rest[i + 1 :])
            break
        if arg in ("-h", "--help"):
            return "help", opts, []
        if arg in ("-m", "--model"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise ClaudeClientError(f"{arg} requires a non-empty model name.")
            opts["model"] = rest[i]
            opts["model_explicit"] = True
        elif arg.startswith("--model="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise ClaudeClientError("--model requires a non-empty model name.")
            opts["model"] = val
            opts["model_explicit"] = True
        elif arg in ("-E", "--effort", "--reasoning-effort"):
            i += 1
            if i >= len(rest):
                raise ClaudeClientError(f"{arg} requires a level ({'|'.join(EFFORT_LEVELS)}).")
            opts["effort"] = _parse_effort(rest[i])
            opts["effort_explicit"] = True
        elif arg.startswith("--effort=") or arg.startswith("--reasoning-effort="):
            opts["effort"] = _parse_effort(arg.split("=", 1)[1])
            opts["effort_explicit"] = True
        elif arg in ("-p", "--permission", "--permission-mode"):
            i += 1
            if i >= len(rest):
                raise ClaudeClientError(f"{arg} requires a permission mode.")
            opts["permission_mode"] = rest[i]
        elif arg.startswith("--permission-mode=") or arg.startswith("--permission="):
            opts["permission_mode"] = arg.split("=", 1)[1]
        elif arg == "--security-profile":
            i += 1
            if i >= len(rest):
                raise ClaudeClientError("--security-profile requires a profile name.")
            opts["security_profile"] = rest[i]
        elif arg.startswith("--security-profile="):
            opts["security_profile"] = arg.split("=", 1)[1]
        elif arg == "--security-execution":
            i += 1
            if i >= len(rest):
                raise ClaudeClientError("--security-execution requires none, sandboxed, or unrestricted.")
            opts["security_execution"] = rest[i]
        elif arg.startswith("--security-execution="):
            opts["security_execution"] = arg.split("=", 1)[1]
        elif arg == "--security-json":
            i += 1
            if i >= len(rest):
                raise ClaudeClientError("--security-json requires a JSON object.")
            opts["security_json"] = rest[i]
        elif arg.startswith("--security-json="):
            opts["security_json"] = arg.split("=", 1)[1]
        elif arg in ("-t", "--tag"):
            i += 1
            if i >= len(rest):
                raise ClaudeClientError(f"{arg} requires a tag name.")
            opts["tag"] = rest[i]
        elif arg.startswith("--tag="):
            opts["tag"] = arg.split("=", 1)[1]
        elif arg in ("-f", "--prompt-file"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise ClaudeClientError(f"{arg} requires a non-empty file path.")
            opts["prompt_file"] = rest[i]
        elif arg.startswith("--prompt-file="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise ClaudeClientError("--prompt-file requires a non-empty file path.")
            opts["prompt_file"] = val
        elif arg in ("-C", "--cwd"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise ClaudeClientError(f"{arg} requires a non-empty directory path.")
            opts["cwd"] = rest[i]
        elif arg.startswith("--cwd="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise ClaudeClientError("--cwd requires a non-empty directory path.")
            opts["cwd"] = val
        elif arg in ("-v", "--verbosity"):
            i += 1
            if i >= len(rest):
                raise ClaudeClientError(f"{arg} requires a level (0-3).")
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
        elif arg == "--no-partial-messages":
            opts["include_partial"] = False
        elif arg in ("--claude-bin", "--claude-path"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise ClaudeClientError(f"{arg} requires a non-empty executable path.")
            opts["claude_bin"] = rest[i]
        elif arg.startswith("--claude-bin=") or arg.startswith("--claude-path="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise ClaudeClientError("--claude-bin requires a non-empty executable path.")
            opts["claude_bin"] = val
        elif arg in ("-r", "--resume"):
            i += 1
            if i >= len(rest) or not rest[i].strip():
                raise ClaudeClientError(f"{arg} requires a non-empty session UUID.")
            opts["target_session"] = rest[i]
        elif arg.startswith("--resume="):
            val = arg.split("=", 1)[1]
            if not val.strip():
                raise ClaudeClientError("--resume requires a non-empty session UUID.")
            opts["target_session"] = val
        elif arg in ("--all", "--all-managed"):
            opts["cleanup_all"] = True
        elif arg == "--managed":
            opts["managed_only"] = True
        elif arg == "--text":
            opts["text_out"] = True
        elif arg == "--refresh":
            opts["refresh"] = True
        elif arg == "-":
            positional.append(arg)
        elif arg.startswith("-"):
            if any(ch.isspace() for ch in arg):
                positional.append(arg)
            else:
                raise ClaudeClientError(
                    f"Unknown option '{arg}'. Use '--' before single-token prompts starting with '-'."
                )
        else:
            positional.append(arg)
        i += 1

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            sec_res, perm = security_policy.resolve_adapter_security(
                "claude",
                permission_mode=opts.get("permission_mode"),
                security_profile=opts.get("security_profile"),
                security_execution=opts.get("security_execution"),
                security_json=opts.get("security_json"),
                cwd=opts.get("cwd") or os.getcwd(),
                binary=opts.get("claude_bin"),
            )
        except security_policy.SecurityPolicyError as exc:
            raise ClaudeClientError(str(exc)) from exc
        opts["security_resolution"] = sec_res
        opts["permission_mode"] = resolve_permission_mode(str(perm))

    return cmd, opts, positional


def read_prompt(positional: list[str], prompt_file: str) -> str:
    prompt = " ".join(positional)
    if prompt_file and prompt:
        raise ClaudeClientError("Specify either a prompt or --prompt-file, not both.")
    if prompt_file:
        pfile = pathlib.Path(prompt_file).expanduser()
        if pfile.is_dir():
            raise ClaudeClientError(f"Prompt file is a directory: '{prompt_file}'")
        try:
            return pfile.read_text(encoding="utf-8")
        except OSError as exc:
            raise ClaudeClientError(f"Prompt file is not readable: '{prompt_file}' ({exc})") from exc
    if prompt == "-" or (not prompt and not sys.stdin.isatty()):
        return sys.stdin.read()
    return prompt


def resolve_model_and_effort(opts: dict[str, Any]) -> tuple[str, str]:
    model, embedded_effort = split_model_and_effort(str(opts["model"]))
    if not model:
        raise ClaudeClientError("Model must not be empty.")
    effort = str(opts["effort"])
    if embedded_effort and not opts.get("effort_explicit"):
        effort = _parse_effort(embedded_effort)
    return model, effort


def _iso_utc_claude(unix_ts: Any) -> str | None:
    if not isinstance(unix_ts, (int, float)) or unix_ts <= 0:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(unix_ts))


def rate_limit_cache_path(state_dir: pathlib.Path) -> pathlib.Path:
    return state_dir.parent / "rate_limits.json"


def parse_usage_slash_text(text: str) -> list[dict[str, Any]]:
    """Parse the human-readable `/usage` slash-command output into normalized windows.

    `claude -p "/usage"` executes the slash command CLIENT-SIDE: verified zero input
    tokens, zero output tokens, zero cost — a live quota read needs no model turn at
    all. Lines look like:
      Current session: 2% used · resets Dec 6 at 2:09pm (Europe/Madrid)
      Current week (all models): 82% used · resets Dec 7 at 6:59am (Europe/Madrid)
    Newer builds insert a pace segment before the reset, which must not hide it:
      Current week (all models): 41% used · day 2 of 7 · resets Dec 21 at 7am (Europe/Madrid)
    """
    import re as _re
    windows: list[dict[str, Any]] = []
    pat = _re.compile(
        r"^Current (session|week(?: \(([^)]+)\))?):\s*([0-9]+(?:\.[0-9]+)?)% used"
        # optional pace segments ("21m of 5h", "day 2 of 7") may precede the reset
        r"(?:(?:\s*·\s*(?!resets)[^·\n]+?)*\s*·\s*resets ([A-Z][a-z]{2} \d+ at \d+(?::\d+)?(?:am|pm)) \(([^)]+)\))?",
        _re.MULTILINE,
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    for m in pat.finditer(text or ""):
        kind, subkind, used_s, reset_s, tzname = m.group(1), m.group(2), m.group(3), m.group(4), m.group(5)
        try:
            used = float(used_s)
        except (TypeError, ValueError):
            continue
        if kind == "session":
            wname, dur = "five_hour", 300
        else:
            label = (subkind or "").strip().lower()
            wname, dur = ("seven_day", 10080) if label in ("all models", "") else ("week_" + _re.sub(r"[^a-z0-9]+", "_", label).strip("_"), 10080)
        reset_unix = None
        if reset_s and tzname:
            try:
                from zoneinfo import ZoneInfo
                # strptime refuses %d without a year directive — parse with the year inline.
                year = now.year
                fmt = "%b %d at %I:%M%p %Y" if ":" in reset_s else "%b %d at %I%p %Y"
                naive = datetime.datetime.strptime(f"{reset_s} {year}", fmt)
                candidate = naive.replace(tzinfo=ZoneInfo(tzname))
                if candidate.astimezone(datetime.timezone.utc) < now - datetime.timedelta(days=1):
                    candidate = candidate.replace(year=year + 1)
                reset_unix = int(candidate.timestamp())
            except Exception:
                reset_unix = None
        windows.append({
            "name": wname,
            "remainingPercent": round(max(0.0, 100.0 - used), 1),
            "usedPercent": used,
            "resetAtUnix": reset_unix,
            "resetAt": _iso_utc_claude(reset_unix),
            "windowDurationMins": dur,
            "status": None,
        })
    return windows


def normalize_claude_quota(
    rate_limit: dict[str, Any] | None,
    fetched_at: str | None = None,
    source: str = "claude-stream-json-cache",
    plan: str | None = None,
) -> dict[str, Any]:
    if not isinstance(rate_limit, dict) or not rate_limit:
        return {
            "subagent": "claude",
            "available": False,
            "source": source,
            "fetchedAt": fetched_at,
            "plan": plan,
            "reason": "No cached rate_limit_event yet; run any turn or 'quota --refresh' (zero-cost /usage read).",
            "windows": [],
        }

    windows: list[dict[str, Any]] = []
    unified = rate_limit.get("unifiedWindows")
    if isinstance(unified, dict) and unified:
        for wname, wobj in unified.items():
            if not isinstance(wobj, dict):
                continue
            util = wobj.get("utilization")
            used_pct = round(float(util) * 100.0, 1) if isinstance(util, (int, float)) else None
            rem_pct = round(max(0.0, 100.0 - used_pct), 1) if used_pct is not None else None
            reset_unix = wobj.get("resetsAt")
            windows.append(
                {
                    "name": str(wname),
                    "remainingPercent": rem_pct,
                    "usedPercent": used_pct,
                    "resetAtUnix": reset_unix,
                    "resetAt": _iso_utc_claude(reset_unix),
                    "status": wobj.get("status"),
                }
            )

    return {
        "subagent": "claude",
        "available": bool(windows) or bool(rate_limit.get("status")),
        "source": source,
        "fetchedAt": fetched_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "plan": plan,
        "status": rate_limit.get("status"),
        "rateLimitType": rate_limit.get("rateLimitType"),
        "isUsingOverage": rate_limit.get("isUsingOverage"),
        "overageStatus": rate_limit.get("overageStatus"),
        "windows": windows,
        "rawRateLimit": rate_limit,
    }


def save_rate_limit_snapshot(state_dir: pathlib.Path, rate_limit: dict[str, Any], plan: str | None = None) -> None:
    if not isinstance(rate_limit, dict) or not rate_limit:
        return
    snap = {
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "plan": plan,
        "rateLimit": rate_limit,
    }
    try:
        _atomic_write_text(rate_limit_cache_path(state_dir), json.dumps(snap, ensure_ascii=False, indent=2) + "\n")
    except OSError:
        pass


def load_rate_limit_snapshot(state_dir: pathlib.Path) -> dict[str, Any]:
    path = rate_limit_cache_path(state_dir)
    if not path.is_file():
        return normalize_claude_quota(None)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return normalize_claude_quota(
                data.get("rateLimit") if isinstance(data.get("rateLimit"), dict) else None,
                fetched_at=data.get("fetchedAt"),
                source="claude-stream-json-cache",
                plan=data.get("plan"),
            )
    except (OSError, json.JSONDecodeError):
        pass
    return normalize_claude_quota(None)


def make_payload(result: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sessionId": result.get("sessionId") or "",
        "stopReason": result.get("stopReason") or "unknown",
        "text": result.get("text") or "",
        "thoughts": result.get("thoughts") or "",
        "toolCalls": result.get("toolCalls") or [],
        "usage": result.get("usage") or {},
    }
    # Additive telemetry fields (present in the internal result dict; harmless for consumers
    # of the compatibility shape, needed for accurate usage research).
    for key in ("isError", "model", "durationMs", "numTurns", "permissionDenials", "turnStartedAt", "turnEndedAt"):
        if result.get(key) is not None:
            payload[key] = result[key]
    if isinstance(result.get("rateLimit"), dict) and result["rateLimit"]:
        payload["rateLimits"] = normalize_claude_quota(result["rateLimit"], source="claude-stream-json")
    return payload


def handle_turn(
    cmd: str,
    opts: dict[str, Any],
    positional: list[str],
    claude_bin: str,
    state_dir: pathlib.Path,
    cwd_real: str,
    config_dir: pathlib.Path,
    projects_dir: pathlib.Path,
) -> int:
    if cmd == "resume" and not opts["target_session"]:
        if not positional:
            raise ClaudeClientError('session_uuid is required. Usage: claude-runner.sh resume <session_uuid> "<prompt>"')
        opts["target_session"] = positional.pop(0)

    prompt = read_prompt(positional, str(opts["prompt_file"]))
    if not prompt:
        raise ClaudeClientError("Prompt is required (pass inline string, --prompt-file, or pipe via stdin).")

    ephemeral = bool(opts["ephemeral"])
    tag = str(opts["tag"])
    force_new = bool(opts["force_new"])
    target_session = str(opts["target_session"])
    pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
    lock_stack = contextlib.ExitStack()

    sid = ""
    pin_source = ""
    created_new = False

    if not ephemeral:
        pin_lock_path = pin_path.with_name(f"{pin_path.name}.lock")
        lock_stack.enter_context(_file_lock(pin_lock_path))

        if cmd == "resume" or target_session:
            sid = normalize_session_id(target_session)
            pin_source = "explicit"
        elif not force_new:
            env_sid = (os.environ.get("CLAUDE_SUBAGENT_SESSION_ID") or "").strip()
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

        if sid and pin_source != "explicit":
            if find_session_transcript(projects_dir, cwd_real, sid) is None:
                sys.stderr.write(f"Warning: pinned Claude session {sid} no longer exists; creating a new session.\n")
                sys.stderr.flush()
                if pin_source == "pin":
                    remove_pin(pin_path)
                sid = ""

    if not ephemeral and not sid:
        sid = str(uuidlib.uuid4())
        created_new = True

    model, effort = resolve_model_and_effort(opts)

    def _on_session_init(observed_sid: str) -> None:
        if ephemeral or not sid:
            return
        try:
            normalized_observed = normalize_session_id(observed_sid)
        except ClaudeClientError:
            return
        if normalized_observed != sid:
            sys.stderr.write(
                f"Warning: Claude reported session {normalized_observed}, expected {sid}; pinning the reported ID.\n"
            )
            sys.stderr.flush()
        pin_id = normalized_observed
        if created_new:
            register_managed_session(state_dir, pin_id)
        managed = created_new or session_is_managed(state_dir, pin_id)
        write_pin(state_dir, pin_path, pin_id, cwd_real, tag, managed=managed)

    launch = (opts.get("security_resolution") or {}).get("launch") or {}
    runner = ClaudePrintRunner(
        claude_bin=claude_bin,
        cwd=cwd_real,
        model=model,
        effort=effort,
        permission_mode=str(opts["permission_mode"]),
        verbosity=int(opts["verbosity"]),
        stream_text=not bool(opts["json_out"]),
        include_partial=bool(opts["include_partial"]),
        on_session_init=_on_session_init,
        restricted=bool(launch.get("restricted")),
        tools=launch.get("tools"),
        allowed_tools=launch.get("allowedTools"),
    )

    def _on_signal(signum: int, _frame: Any) -> None:
        runner.request_cancel(signum)

    _start_cancel_file_watcher(_cancel_file_for(opts.get("export_path")), lambda: runner.request_cancel(15))
    prev_int = signal.signal(signal.SIGINT, _on_signal)
    prev_term = signal.signal(signal.SIGTERM, _on_signal)

    outer_turn_wall = time.time()
    try:
        result = runner.run(
            prompt,
            session_id=sid,
            resume=bool(sid and not created_new),
            ephemeral=ephemeral,
        )
    except CancelledError:
        sig = runner.interrupt_signal or signal.SIGINT
        # Watchdog/operator kills must not erase the run from telemetry: persist whatever
        # the turn produced before dying. isError=true so closeout never mistakes the
        # partial text for a completed report; usage may be honestly absent.
        if opts["export"]:
            def _safe(fn, default):
                try:
                    return fn()
                except Exception:
                    return default
            partial_result = {
                "sessionId": runner.session_id or "",
                "stopReason": "cancelled",
                "text": _safe(runner.full_text, ""),
                "thoughts": _safe(runner.full_thoughts, ""),
                "toolCalls": _safe(lambda: [runner._public_tool_call(tc) for tc in runner.tool_calls.values()], []),
                "usage": _safe(lambda: normalize_usage(runner.result_obj) if runner.result_obj else {}, {}),
                "isError": True,
                "model": (runner.init_obj or {}).get("model") if getattr(runner, "init_obj", None) else None,
                "durationMs": round((time.time() - outer_turn_wall) * 1000.0, 1),
                "turnStartedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(outer_turn_wall)),
                "turnEndedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "exitCode": 128 + sig,
                "interrupted": True,
            }
            partial = make_payload(partial_result)
            security_policy.attach_security(
                partial,
                opts.get("security_resolution"),
                legacy_permission=str(opts.get("permission_mode") or ""),
            )
            partial["isError"] = True
            partial["exitCode"] = 128 + sig
            partial["interrupted"] = True
            export_dest = (
                pathlib.Path(opts["export_path"]).expanduser()
                if opts["export_path"]
                else (pathlib.Path(cwd_real) / f"claude-export-{runner.session_id or 'interrupted'}.json")
            )
            try:
                _atomic_write_text(export_dest, json.dumps(partial, ensure_ascii=False, indent=2) + "\n")
            except Exception:
                pass
        return 128 + sig
    finally:
        signal.signal(signal.SIGINT, prev_int)
        signal.signal(signal.SIGTERM, prev_term)
        runner.shutdown_process()
        if ephemeral and runner.session_id:
            remove_session_artifacts(config_dir, projects_dir, runner.session_id)
        lock_stack.close()

    if isinstance(result.get("rateLimit"), dict) and result["rateLimit"]:
        save_rate_limit_snapshot(state_dir, result["rateLimit"])

    full_text = str(result.get("text") or "")
    if not opts["json_out"] and full_text and not full_text.endswith("\n"):
        sys.stdout.write("\n")
        sys.stdout.flush()

    payload = make_payload(result)
    security_policy.attach_security(
        payload,
        opts.get("security_resolution"),
        legacy_permission=str(opts.get("permission_mode") or ""),
    )
    if opts["json_out"]:
        print(json.dumps(payload, ensure_ascii=False, indent=2))

    if opts["export"]:
        export_dest = (
            pathlib.Path(str(opts["export_path"])).expanduser()
            if opts["export_path"]
            else (pathlib.Path(cwd_real) / f"claude-export-{payload['sessionId']}.json")
        )
        _atomic_write_text(export_dest, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")

    if result.get("isError") or (result.get("returncode") not in (0, None)):
        detail = result.get("text") or result.get("rawResultSubtype") or "claude reported an error"
        sys.stderr.write(f"Error: {detail}\n")
        return 1
    return 0


def run_capture(cmd: list[str], timeout: int = 10, cwd: str | None = None) -> tuple[int, str, str]:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
        return res.returncode, res.stdout or "", res.stderr or ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def handle_quota(
    claude_bin: str,
    state_dir: pathlib.Path,
    config_dir: pathlib.Path,
    projects_dir: pathlib.Path,
    cwd_real: str,
    refresh: bool,
    json_out: bool,
) -> int:
    if refresh:
        # Zero-cost path first: `claude -p "/usage"` executes the slash command
        # client-side — verified 0 input/output tokens, $0 cost — yet returns live
        # quota. The haiku turn remains only as a fallback if the text ever stops parsing.
        quota_payload = None
        rc_u, out_u, err_u = run_capture(
            [claude_bin, "-p", "/usage", "--output-format", "json"], timeout=60, cwd=cwd_real
        )
        if rc_u == 0 and out_u:
            try:
                usage_doc = json.loads(out_u)
            except json.JSONDecodeError:
                usage_doc = {}
            sid = usage_doc.get("session_id")
            if sid:
                remove_session_artifacts(config_dir, projects_dir, sid)
            wins = parse_usage_slash_text(usage_doc.get("result") or "")
            if wins:
                quota_payload = {
                    "subagent": "claude",
                    "available": True,
                    "source": "claude-slash-usage",
                    "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "plan": None,
                    "windows": wins,
                }
        if quota_payload is None:
            runner = ClaudePrintRunner(
                claude_bin=claude_bin,
                cwd=cwd_real,
                model="haiku",
                effort="low",
                permission_mode="dontAsk",
                verbosity=0,
                stream_text=False,
                include_partial=False,
            )
            res = runner.run("OK", session_id="", resume=False, ephemeral=True)
            runner.shutdown_process()
            if runner.session_id:
                remove_session_artifacts(config_dir, projects_dir, runner.session_id)
            if isinstance(res.get("rateLimit"), dict) and res["rateLimit"]:
                save_rate_limit_snapshot(state_dir, res["rateLimit"])
                quota_payload = normalize_claude_quota(res["rateLimit"], source="claude-stream-json-refresh")
            else:
                quota_payload = load_rate_limit_snapshot(state_dir)
    else:
        quota_payload = load_rate_limit_snapshot(state_dir)

    if json_out:
        print(json.dumps(quota_payload, ensure_ascii=False, indent=2))
    else:
        print(f"Subagent:  claude ({quota_payload.get('source')})")
        print(f"Available: {quota_payload.get('available')}")
        if quota_payload.get("fetchedAt"):
            print(f"FetchedAt: {quota_payload['fetchedAt']}")
        for w in quota_payload.get("windows") or []:
            print(
                f"Window[{w['name']}]: {w.get('remainingPercent')}% remaining "
                f"({w.get('usedPercent')}% used, status={w.get('status')}, resets {w.get('resetAt') or w.get('resetAtUnix')})"
            )
        if quota_payload.get("reason"):
            print(f"Reason:    {quota_payload['reason']}")
    return 0


def handle_status(claude_bin: str, state_dir: pathlib.Path, json_out: bool) -> int:
    rc_version, out_version, err_version = run_capture([claude_bin, "--version"], timeout=5)
    cli_version = (out_version or err_version).strip() if rc_version == 0 else ""

    rc_auth, out_auth, err_auth = run_capture([claude_bin, "auth", "status"], timeout=10)
    auth: dict[str, Any] = {}
    try:
        parsed = json.loads(out_auth)
        if isinstance(parsed, dict):
            auth = parsed
    except json.JSONDecodeError:
        pass

    logged_in = bool(auth.get("loggedIn"))
    api_key_configured = bool((os.environ.get("ANTHROPIC_API_KEY") or "").strip())
    authenticated = logged_in or api_key_configured

    payload = {
        "transport": "native claude CLI (-p --output-format stream-json)",
        "claudeBin": claude_bin,
        "cliVersion": cli_version or None,
        "cliVersionExitCode": rc_version,
        "authState": "authenticated" if authenticated else "unauthenticated",
        "authMethod": auth.get("authMethod") or ("apiKey" if api_key_configured else None),
        "apiProvider": auth.get("apiProvider"),
        "subscriptionType": auth.get("subscriptionType"),
        "planTier": auth.get("planTier"),
        "loginExpiresAt": auth.get("loginExpiresAt"),
        "storedClaudeAiLogin": auth.get("storedClaudeAiLogin"),
        "apiKeyConfigured": api_key_configured,
        "projectsDirectory": auth.get("projectsDirectory"),
        "configDirectory": auth.get("configDirectory"),
        "email": auth.get("email"),
        "orgName": auth.get("orgName"),
        "authStatusExitCode": rc_auth,
        "quota": load_rate_limit_snapshot(state_dir),
    }
    if not auth and (out_auth or err_auth):
        payload["authStatusError"] = (err_auth or out_auth).strip()[-1000:]

    if json_out:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Transport: native claude CLI (-p --output-format stream-json)")
        print(f"CLI:       {cli_version or 'unknown'} ({claude_bin})")
        print(f"Auth:      {'authenticated' if authenticated else 'unauthenticated'}")
        if logged_in:
            method = auth.get("authMethod") or "unknown"
            plan = auth.get("subscriptionType") or auth.get("planTier") or "unknown-plan"
            email = auth.get("email") or ""
            print(f"Account:   {method} / {plan}{f' <{email}>' if email else ''}")
            if auth.get("loginExpiresAt"):
                print(f"Expires:   {auth['loginExpiresAt']}")
        elif api_key_configured:
            print("Account:   ANTHROPIC_API_KEY configured")
        if auth.get("projectsDirectory"):
            print(f"Projects:  {auth['projectsDirectory']}")
        if not authenticated:
            print("Hint:      Run 'claude auth login' for claude.ai subscription auth or set ANTHROPIC_API_KEY.")
    return 0 if authenticated else 1


def workspace_pin_map(state_dir: pathlib.Path, cwd_real: str) -> dict[str, list[str]]:
    whash = workspace_hash(cwd_real)
    pins: dict[str, list[str]] = {}
    if not state_dir.is_dir():
        return pins
    for pin_path in state_dir.glob(f"{whash}*.id"):
        sid = read_pin(pin_path)
        if not sid:
            continue
        name = pin_path.name
        tag = ""
        if name.startswith(f"{whash}__") and name.endswith(".id"):
            tag = name[len(whash) + 2 : -3]
        pins.setdefault(sid, []).append(tag)
    return pins


def all_pin_map(state_dir: pathlib.Path) -> dict[str, list[pathlib.Path]]:
    pins: dict[str, list[pathlib.Path]] = {}
    if not state_dir.is_dir():
        return pins
    for pin_path in state_dir.glob("*.id"):
        sid = read_pin(pin_path)
        if sid:
            pins.setdefault(sid, []).append(pin_path)
    return pins


def list_workspace_sessions(state_dir: pathlib.Path, projects_dir: pathlib.Path, cwd_real: str) -> list[dict[str, Any]]:
    project_dirs = project_dirs_for_cwd(projects_dir, cwd_real)
    managed = set(read_managed_sessions(state_dir))
    pins = workspace_pin_map(state_dir, cwd_real)
    rows: list[dict[str, Any]] = []
    transcripts: list[pathlib.Path] = []
    for project_dir in project_dirs:
        if not project_dir.is_dir():
            continue
        try:
            transcripts.extend(project_dir.glob("*.jsonl"))
        except OSError:
            continue
    transcripts = sorted(set(transcripts))
    if not transcripts:
        return rows
    for transcript in transcripts:
        sid = transcript.name[: -len(".jsonl")]
        try:
            sid = normalize_session_id(sid)
        except ClaudeClientError:
            continue
        meta = transcript_metadata(transcript)
        meta_cwd = meta.get("cwd")
        if isinstance(meta_cwd, str) and meta_cwd and _path_identity(meta_cwd) != _path_identity(cwd_real):
            continue
        tags = sorted(pins.get(sid, []))
        row = {
            "sessionId": sid,
            "cwd": meta.get("cwd") or cwd_real,
            "title": meta.get("title"),
            "agentName": meta.get("agentName"),
            "slug": meta.get("slug"),
            "mode": meta.get("mode"),
            "createdAt": meta.get("createdAt"),
            "updatedAt": meta.get("updatedAt"),
            "sizeBytes": meta.get("sizeBytes"),
            "managed": sid in managed or session_is_managed(state_dir, sid),
            "pinned": sid in pins,
            "tags": tags,
            "transcriptPath": str(transcript),
        }
        rows.append(row)
    rows.sort(key=lambda row: str(row.get("updatedAt") or ""), reverse=True)
    return rows


def list_managed_sessions(state_dir: pathlib.Path, projects_dir: pathlib.Path) -> list[dict[str, Any]]:
    pins = all_pin_map(state_dir)
    rows: list[dict[str, Any]] = []
    for sid in read_managed_sessions(state_dir):
        transcript = find_session_transcript(projects_dir, "", sid)
        meta = transcript_metadata(transcript) if transcript else {}
        rows.append(
            {
                "sessionId": sid,
                "cwd": meta.get("cwd"),
                "title": meta.get("title"),
                "createdAt": meta.get("createdAt"),
                "updatedAt": meta.get("updatedAt"),
                "sizeBytes": meta.get("sizeBytes"),
                "managed": True,
                "pinned": sid in pins,
                "transcriptExists": transcript is not None,
                "transcriptPath": str(transcript) if transcript else None,
            }
        )
    rows.sort(key=lambda row: str(row.get("updatedAt") or ""), reverse=True)
    return rows


def cleanup_managed_session(
    state_dir: pathlib.Path,
    config_dir: pathlib.Path,
    projects_dir: pathlib.Path,
    sid: str,
) -> tuple[bool, list[str], list[str]]:
    if not session_is_managed(state_dir, sid):
        return False, [], [f"refusing to delete unmanaged Claude session {sid}"]
    removed, errors = remove_session_artifacts(config_dir, projects_dir, sid)
    clear_matching_pins(state_dir, sid)
    unregister_managed_session(state_dir, sid)
    return not errors, removed, errors


def main(argv: list[str]) -> int:
    try:
        cmd, opts, positional = parse_args(argv)
    except ClaudeClientError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    default_model = (os.environ.get("CLAUDE_SUBAGENT_MODEL") or "").strip() or DEFAULT_MODEL
    default_effort = (os.environ.get("CLAUDE_SUBAGENT_EFFORT") or "").strip() or DEFAULT_EFFORT
    default_perm = (os.environ.get("CLAUDE_SUBAGENT_PERMISSION_MODE") or "").strip() or DEFAULT_PERMISSION_MODE

    if cmd == "help":
        show_help(default_model, default_effort, default_perm)
        return 0

    try:
        claude_bin = resolve_claude_bin(opts.get("claude_bin"))
    except ClaudeClientError as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    state_dir = resolve_state_dir()
    config_dir = resolve_claude_config_dir()
    projects_dir = resolve_projects_dir(config_dir)

    if opts.get("cwd"):
        if not pathlib.Path(str(opts["cwd"])).expanduser().is_dir():
            sys.stderr.write(f"Error: Directory does not exist: '{opts['cwd']}'\n")
            return 1
    cwd_real = canonical_cwd(str(opts.get("cwd") or "") or None)

    if cmd == "status":
        return handle_status(claude_bin, state_dir, bool(opts.get("json_out")))

    if cmd == "quota":
        return handle_quota(
            claude_bin,
            state_dir,
            config_dir,
            projects_dir,
            cwd_real,
            bool(opts.get("refresh")),
            bool(opts.get("json_out")),
        )

    if cmd == "reset":
        pin_path = session_file_for_cwd(state_dir, cwd_real, str(opts["tag"]))
        remove_pin(pin_path)
        suffix = f" (tag: {opts['tag']})" if opts["tag"] else ""
        print(f"Session pin cleared for {cwd_real}{suffix}")
        return 0

    if cmd == "list":
        if opts.get("managed_only"):
            rows = list_managed_sessions(state_dir, projects_dir)
        else:
            rows = list_workspace_sessions(state_dir, projects_dir, cwd_real)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if cmd == "session":
        tag = str(opts["tag"])
        env_sid = (os.environ.get("CLAUDE_SUBAGENT_SESSION_ID") or "").strip()
        candidate = ""
        source = ""
        if not tag and env_sid:
            try:
                candidate = normalize_session_id(env_sid)
                source = "env"
            except ClaudeClientError:
                candidate = ""
        pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
        if not candidate and pin_path.is_file():
            candidate = read_pin(pin_path)
            source = "pin" if candidate else ""
        transcript = find_session_transcript(projects_dir, cwd_real, candidate) if candidate else None
        active = bool(candidate and transcript)
        if candidate and not transcript and source == "pin":
            remove_pin(pin_path)
        payload = {
            "sessionId": candidate if active else None,
            "status": "active" if active else "none",
            "cwd": cwd_real,
            "tag": tag or None,
            "source": source or None,
            "managed": session_is_managed(state_dir, candidate) if candidate else False,
            "transcriptExists": transcript is not None,
            "transcriptPath": str(transcript) if transcript else None,
            "pinPath": str(pin_path),
        }
        if opts.get("text_out"):
            print(candidate if active else "none")
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if cmd == "cleanup":
        cleaned = 0
        errors: list[str] = []
        removed_paths: list[str] = []

        def clean_one(raw_sid: str) -> bool:
            nonlocal cleaned
            try:
                sid = normalize_session_id(raw_sid)
            except ClaudeClientError as exc:
                errors.append(str(exc))
                return False
            ok, removed, clean_errors = cleanup_managed_session(state_dir, config_dir, projects_dir, sid)
            removed_paths.extend(removed)
            errors.extend(clean_errors)
            if ok:
                cleaned += 1
                if not opts.get("json_out"):
                    print(f"Cleaned up managed session: {sid}")
            return ok

        if opts["cleanup_all"]:
            ids = read_managed_sessions(state_dir)
            for msid in ids:
                clean_one(msid)
            with _state_lock(state_dir):
                (state_dir / "managed_sessions.list").unlink(missing_ok=True)
                if state_dir.is_dir():
                    for pf in state_dir.glob("*.id"):
                        remove_pin(pf)
            if cleaned == 0 and not errors and not opts.get("json_out"):
                print("Cleared workspace pins (no managed sessions recorded).")
        elif positional:
            for raw_sid in positional:
                clean_one(raw_sid)
        else:
            tag = str(opts["tag"])
            env_sid = (os.environ.get("CLAUDE_SUBAGENT_SESSION_ID") or "").strip()
            pin_path = session_file_for_cwd(state_dir, cwd_real, tag)
            sid = ""
            if not tag and env_sid:
                sid = env_sid
            elif pin_path.is_file():
                sid = read_pin(pin_path)
            if sid:
                clean_one(sid)
            else:
                suffix = f" (tag: {tag})" if tag else ""
                if not opts.get("json_out"):
                    print(f"No pinned session to clean up for {cwd_real}{suffix}")

        if opts.get("json_out"):
            print(
                json.dumps(
                    {
                        "cleaned": cleaned,
                        "removedPaths": removed_paths,
                        "errors": errors,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        for error in errors:
            sys.stderr.write(f"Error: {error}\n")
        return 1 if errors else 0

    if cmd in ("ephemeral", "run", "continue", "new", "resume"):
        try:
            return handle_turn(
                cmd,
                opts,
                positional,
                claude_bin,
                state_dir,
                cwd_real,
                config_dir,
                projects_dir,
            )
        except ClaudeClientError as exc:
            sys.stderr.write(f"Error: {exc}\n")
            return 1

    sys.stderr.write(f"Unknown command: {cmd}\n")
    show_help(default_model, default_effort, default_perm)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
