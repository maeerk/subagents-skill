#!/usr/bin/env python3
"""Normalized security profiles for subagent execution adapters.

This module is the execution-layer policy contract.  It deliberately separates
write protection, filesystem readability, network access, secrets exposure, and
command execution.  Provider permission flags are only one possible enforcement
mechanism; strict-review additionally requires an external isolation manifest.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import pathlib
import platform
import shutil
import subprocess
import sys
import uuid
from typing import Any, Dict, Optional

ENGINES = ("claude", "codex", "devin", "gemini", "junie", "capy", "opencode")
PROFILES = ("read-only", "workspace-write", "strict-review", "unrestricted")
EXECUTION_VALUES = ("none", "sandboxed", "unrestricted", "any")

PROFILE_REQUIREMENTS: Dict[str, Dict[str, str]] = {
    "read-only": {
        "writeAccess": "none",
        "filesystemReadScope": "any",
        "networkAccess": "any",
        "secretsAccess": "any",
        "execution": "any",
    },
    "workspace-write": {
        "writeAccess": "workspace",
        "filesystemReadScope": "any",
        "networkAccess": "any",
        "secretsAccess": "any",
        "execution": "any",
    },
    "strict-review": {
        "writeAccess": "none",
        "filesystemReadScope": "worktree",
        "networkAccess": "disabled",
        "secretsAccess": "none",
        "execution": "none",
    },
    "unrestricted": {
        "writeAccess": "unrestricted",
        "filesystemReadScope": "unrestricted",
        "networkAccess": "unrestricted",
        "secretsAccess": "inherited",
        "execution": "unrestricted",
    },
}

DIMENSION_VALUES = {
    "writeAccess": {"none", "workspace", "unrestricted", "any"},
    "filesystemReadScope": {"worktree", "unrestricted", "any"},
    "networkAccess": {"disabled", "unrestricted", "any"},
    "secretsAccess": {"none", "inherited", "any"},
    "execution": set(EXECUTION_VALUES),
}

# "declared" is what an isolation manifest asserts: this module cannot check it.
LEVEL_RANK = {
    "unsupported": 0,
    "best_effort": 1,
    "provider_enforced": 2,
    "declared": 3,
    "not_required": 4,
}

# Lower is stricter. --security-json may tighten a profile, never loosen it.
STRICTNESS = {
    "writeAccess": {"none": 0, "workspace": 1, "unrestricted": 2, "any": 2},
    "filesystemReadScope": {"worktree": 0, "unrestricted": 1, "any": 1},
    "networkAccess": {"disabled": 0, "unrestricted": 1, "any": 1},
    "secretsAccess": {"none": 0, "inherited": 1, "any": 1},
    "execution": {"none": 0, "sandboxed": 1, "unrestricted": 2, "any": 2},
}

# Each env var counts as an explicit permission choice when -p is omitted.
ENV_PERMISSION = {
    "claude": "CLAUDE_SUBAGENT_PERMISSION_MODE",
    "codex": "CODEX_PERMISSION_MODE",
    "devin": "DEVIN_PERMISSION_MODE",
    "gemini": "GEMINI_SUBAGENT_PERMISSION_MODE",
    "junie": "JUNIE_SUBAGENT_PERM",
}

CLAUDE_READ_TOOLS = "Bash,Read,Glob,Grep"
CLAUDE_WRITE_TOOLS = CLAUDE_READ_TOOLS + ",Edit,Write"

VERSION_COMMANDS = {
    "claude": ("claude", ["--version"]),
    "codex": ("codex", ["--version"]),
    "devin": ("devin", ["--version"]),
    "gemini": ("agy", ["--version"]),
    "junie": ("junie", ["--version"]),
    "opencode": ("opencode", ["--version"]),
}

UNRESTRICTED_NATIVE = {
    "claude": "bypass",
    "codex": "agent-full-access",
    "devin": "bypass",
    "gemini": "bypass",
    "junie": "dangerous",
    "opencode": "auto",
    "capy": "auto",
}

# Conservative native write-mediation capabilities.  These say nothing about
# confidentiality, network access, or OS isolation; they only describe the
# provider/runtime mediation of write-like tool calls.
NATIVE_WRITE = {
    "codex": {
        "none": ("read-only", "provider_enforced", "Codex read-only OS sandbox mediated by app-server"),
        "workspace": ("workspace-write", "provider_enforced", "Codex workspace-write OS sandbox mediated by app-server"),
    },
    "devin": {
        "none": ("read-only", "provider_enforced", "ACP ask/plan permission requests are rejected by the execution client"),
    },
    "gemini": {
        "none": ("read-only", "provider_enforced", "ACP default/plan permission requests are rejected by the execution client"),
    },
    "junie": {
        "none": ("read-only", "provider_enforced", "ACP permission requests are rejected by the execution client"),
    },
    "opencode": {
        "none": ("read-only", "provider_enforced", "headless run omits --auto, so edit/exec approvals cannot be granted"),
    },
    # Claude is special-cased because modern --restricted mode is materially
    # stronger than the historical dontAsk alias.  probe_claude_restricted()
    # decides whether provider_enforced is available.
    "claude": {
        "none": ("read-only", "best_effort", "dontAsk denies prompts but older/pre-restricted configurations may retain pre-approved tools"),
    },
    "capy": {},
}

# Whether the adapter can plausibly prevent shell/command execution when strict
# execution=none is requested.  This is provider-mediated, not OS-independent.
EXECUTION_NONE = {
    "claude": ("best_effort", "legacy dontAsk may still allow preapproved execution tools"),
    "codex": ("unsupported", "Codex read-only sandbox still permits read-only shell execution"),
    "devin": ("provider_enforced", "ACP execute/shell permission requests are rejected in read-only mode"),
    "gemini": ("provider_enforced", "ACP execute/shell permission requests are rejected in read-only mode"),
    "junie": ("provider_enforced", "ACP execute/shell permission requests are rejected in read-only mode"),
    "opencode": ("provider_enforced", "without --auto, exec approvals cannot be granted headlessly"),
    "capy": ("unsupported", "remote full-access execution cannot be constrained by the local client"),
}

_VERSION_CACHE: Dict[str, Optional[str]] = {}
_CLAUDE_RESTRICTED_CACHE: Dict[str, Optional[bool]] = {}


class SecurityPolicyError(ValueError):
    """Raised for malformed security requests or invalid isolation manifests."""


def _dim(level: str, mechanism: str, independence: str, notes: str = "") -> Dict[str, Any]:
    return {
        "level": level,
        "mechanism": mechanism,
        "independence": independence,
        "notes": notes,
    }


def not_required_dim() -> Dict[str, Any]:
    return _dim("not_required", "no guarantee requested", "none")


def unsupported_dim(reason: str) -> Dict[str, Any]:
    return _dim("unsupported", "no satisfying mechanism", "none", reason)


def validate_execution(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    val = str(value).strip().lower()
    if val not in EXECUTION_VALUES:
        raise SecurityPolicyError(
            f"invalid security execution '{value}' (expected one of: {', '.join(EXECUTION_VALUES)})"
        )
    return val


def requirements_for_profile(profile: str, execution: Optional[str] = None) -> Dict[str, str]:
    key = (profile or "").strip().lower()
    if key not in PROFILE_REQUIREMENTS:
        raise SecurityPolicyError(
            f"invalid security profile '{profile}' (expected one of: {', '.join(PROFILES)})"
        )
    req = dict(PROFILE_REQUIREMENTS[key])
    ex = validate_execution(execution)
    if ex:
        req["execution"] = ex
    return req


def parse_security_json(raw: str, execution: Optional[str] = None) -> tuple[str, Dict[str, str]]:
    """Parse --security-json. Accepts either a full object or a bare requirements object."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SecurityPolicyError(f"invalid --security-json: {exc}") from exc
    if not isinstance(data, dict):
        raise SecurityPolicyError("--security-json must be a JSON object")
    profile = str(data.get("profile") or "strict-review").strip().lower()
    overrides = data.get("requirements", data)
    if not isinstance(overrides, dict):
        raise SecurityPolicyError("--security-json requirements must be an object")
    req = requirements_for_profile(profile, execution)
    for key, value in overrides.items():
        if key in ("profile", "requirements"):
            continue
        if key not in DIMENSION_VALUES:
            raise SecurityPolicyError(f"unknown security requirement '{key}'")
        val = str(value).strip().lower()
        if val not in DIMENSION_VALUES[key]:
            raise SecurityPolicyError(
                f"invalid {key} '{value}' (expected one of: {', '.join(sorted(DIMENSION_VALUES[key]))})"
            )
        base = PROFILE_REQUIREMENTS[profile][key]
        if STRICTNESS[key][val] > STRICTNESS[key][base]:
            hint = "; relax command execution with --security-execution" if key == "execution" else ""
            raise SecurityPolicyError(
                f"--security-json may only tighten profile {profile}: {key}={val} is looser than {base}{hint}"
            )
        req[key] = val
    ex = validate_execution(execution)
    if ex:
        req["execution"] = ex
    return profile, req


def _within(child: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _home(env: Dict[str, str]) -> pathlib.Path:
    return pathlib.Path(env.get("HOME") or pathlib.Path.home())


def probe_write_outside(env: Dict[str, str]) -> Optional[str]:
    """Return why a sandbox claim failed, or None when a write to $HOME was blocked.

    This can only disprove a sandbox, and it tests the current process, so the runner
    has to be started inside the boundary.
    """
    home = _home(env)
    if not home.is_dir():
        return f"cannot probe the sandbox: $HOME {home} is not a directory"
    target = home / f".subagents-sandbox-probe-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except PermissionError:
        return None
    except OSError as exc:
        if exc.errno == errno.EROFS:
            return None
        return f"cannot probe the sandbox: {exc.strerror}"
    os.close(fd)
    target.unlink()
    return f"a file could be created in $HOME ({home}), so no sandbox confines this process"


def load_isolation_manifest(env: Optional[Dict[str, str]] = None, cwd: Optional[str] = None) -> Dict[str, Any]:
    """Load and validate the external isolation contract, if one is declared.

    Returns {"present": bool, "valid": bool, ...}; absence is not malformed.
    """
    env = os.environ if env is None else env
    path_s = (env.get("SUBAGENTS_ISOLATION_MANIFEST") or "").strip()
    if not path_s:
        return {"present": False, "valid": False, "errors": ["no external isolation manifest declared"]}
    result: Dict[str, Any] = {"present": True, "valid": False, "path": path_s, "errors": []}
    try:
        path = pathlib.Path(path_s).expanduser().resolve()
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        result["errors"].append(f"cannot read/parse isolation manifest: {exc}")
        return result
    if not isinstance(data, dict):
        result["errors"].append("isolation manifest must be a JSON object")
        return result
    if data.get("type") != "subagents-external-isolation":
        result["errors"].append("manifest type must be 'subagents-external-isolation'")
    if data.get("version") != 1:
        result["errors"].append("manifest version must be 1")
    root_s = str(data.get("workspaceRoot") or "")
    if not root_s:
        result["errors"].append("manifest missing workspaceRoot")
        root = None
    else:
        try:
            expanded = pathlib.Path(root_s).expanduser()
            root = expanded.resolve()
            if not expanded.is_absolute():
                result["errors"].append("manifest workspaceRoot must be an absolute path")
            if _within(_home(env).resolve(), root):
                result["errors"].append("manifest workspaceRoot must not contain $HOME")
        except Exception:
            root = None
            result["errors"].append("manifest workspaceRoot is not a valid path")
    if cwd and root is not None:
        try:
            cwd_real = pathlib.Path(cwd).expanduser().resolve()
            if not _within(cwd_real, root):
                result["errors"].append(f"cwd {cwd_real} is outside manifest workspaceRoot {root}")
        except Exception as exc:
            result["errors"].append(f"cannot validate cwd against workspaceRoot: {exc}")
    for key, allowed in (
        ("filesystemReadScope", {"worktree", "unrestricted"}),
        ("filesystemWriteScope", {"none", "ephemeral", "workspace", "unrestricted"}),
        ("networkAccess", {"disabled", "unrestricted"}),
        ("secretsAccess", {"none", "inherited"}),
        ("execution", {"none", "sandboxed", "unrestricted"}),
    ):
        val = str(data.get(key) or "").strip().lower()
        if val not in allowed:
            result["errors"].append(f"manifest {key} must be one of: {', '.join(sorted(allowed))}")
    result["manifest"] = data
    result["valid"] = not result["errors"]
    return result


def _manifest_satisfies_write(manifest: Dict[str, Any], requirement: str) -> bool:
    val = str(manifest.get("filesystemWriteScope") or "").strip().lower()
    if requirement == "none":
        return val in ("none", "ephemeral")
    if requirement == "workspace":
        return val in ("none", "ephemeral", "workspace")
    if requirement in ("unrestricted", "any"):
        return True
    return False


def probe_version(engine: str, binary: Optional[str] = None, timeout: float = 1.5) -> Optional[str]:
    """Best-effort provider version probe; never required for policy success."""
    if engine == "capy":
        return "capy-cloud-api"
    key = f"{engine}:{binary or ''}"
    if key in _VERSION_CACHE:
        return _VERSION_CACHE[key]
    exe = binary or shutil.which(VERSION_COMMANDS.get(engine, (engine,))[0])
    out = None
    if exe:
        args = [exe] + list(VERSION_COMMANDS.get(engine, (engine, ["--version"]))[1])
        try:
            proc = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, timeout=timeout, check=False)
            line = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and line:
                out = line[0].strip()[:160]
        except Exception:
            out = None
    _VERSION_CACHE[key] = out
    return out


def probe_claude_restricted(binary: Optional[str] = None, timeout: float = 2.0) -> Optional[bool]:
    """Return whether claude advertises --restricted and --strict-mcp-config."""
    exe = binary or shutil.which("claude")
    if not exe:
        return None
    if exe in _CLAUDE_RESTRICTED_CACHE:
        return _CLAUDE_RESTRICTED_CACHE[exe]
    ans = None
    try:
        proc = subprocess.run([exe, "--help"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, timeout=timeout, check=False)
        text = proc.stdout or ""
        ans = "--restricted" in text and "--strict-mcp-config" in text
    except Exception:
        ans = None
    _CLAUDE_RESTRICTED_CACHE[exe] = ans
    return ans


def _sandbox_problem(external: Dict[str, Any], write_requirement: str, env: Dict[str, str]) -> Optional[str]:
    """Why a sandboxed shell cannot be granted, or None when it can."""
    if not external.get("present"):
        return "a shell needs an external sandbox: set SUBAGENTS_ISOLATION_MANIFEST"
    if not external.get("valid"):
        return "invalid external isolation manifest: " + "; ".join(external.get("errors") or [])
    manifest = external["manifest"]
    if str(manifest.get("execution") or "").strip().lower() != "sandboxed":
        return "the manifest does not declare execution=sandboxed"
    if not _manifest_satisfies_write(manifest, write_requirement):
        return (f"manifest filesystemWriteScope={manifest.get('filesystemWriteScope')} "
                f"does not confine writes to {write_requirement}")
    return probe_write_outside(env)


def _write_capability(engine: str, requirement: str, external: Dict[str, Any], cwd: Optional[str],
                      claude_restricted: Optional[bool]) -> tuple[Optional[str], Dict[str, Any]]:
    if requirement in ("any", "unrestricted"):
        return UNRESTRICTED_NATIVE.get(engine), not_required_dim()
    if engine == "capy":
        return None, unsupported_dim("capy threads execute remotely with full user filesystem access")
    native = None
    outcome = unsupported_dim(f"native {engine} modes do not enforce writeAccess={requirement}")
    if engine == "claude" and requirement in ("none", "workspace"):
        if claude_restricted is True:
            native = "read-only" if requirement == "none" else "accept-edits"
            mech = "Claude --restricted/--strict-mcp-config confines built-in file tools and removes command execution tools"
            outcome = _dim("provider_enforced", mech, "provider")
        else:
            outcome = unsupported_dim("Claude --restricted support is unavailable or unverified")
    else:
        entry = NATIVE_WRITE.get(engine, {}).get(requirement)
        native = entry[0] if entry else None
        if entry:
            outcome = _dim(entry[1], entry[2], "provider")

    # External containment can strengthen or supply write confinement for local engines.
    manifest = external.get("manifest") if external.get("valid") else None
    if manifest and _manifest_satisfies_write(manifest, requirement):
        outcome = _dim(
            "declared",
            f"external {manifest.get('backend', 'isolation')} boundary filesystemWriteScope={manifest.get('filesystemWriteScope')}",
            "external",
            "provider mode remains defense-in-depth inside the declared boundary",
        )
        if native is None:
            # Writable workers still need a write-capable native mode inside the external boundary.
            if requirement == "workspace":
                native = {
                    "claude": "accept-edits",
                    "devin": "accept-edits",
                    "gemini": "accept-edits",
                    "junie": "accept-edits",
                    "opencode": "auto",
                    "codex": "workspace-write",
                }.get(engine)
            elif requirement == "none":
                native = "read-only"
    return native, outcome


def _external_dimension(external: Dict[str, Any], key: str, requirement: str) -> Dict[str, Any]:
    if requirement in ("any", "unrestricted", "inherited") and key != "secretsAccess":
        return not_required_dim()
    if requirement == "any":
        return not_required_dim()
    if not external.get("present"):
        return unsupported_dim("requires an external isolation manifest")
    if not external.get("valid"):
        return unsupported_dim("invalid external isolation manifest: " + "; ".join(external.get("errors") or []))
    man = external["manifest"]
    actual = str(man.get(key) or "").strip().lower()
    ok = False
    if key == "filesystemReadScope":
        ok = requirement == "worktree" and actual == "worktree"
    elif key == "networkAccess":
        ok = requirement == "disabled" and actual == "disabled"
    elif key == "secretsAccess":
        ok = requirement == "none" and actual == "none"
    if ok:
        return _dim("declared", f"external {man.get('backend', 'isolation')} boundary {key}={actual}", "external")
    return unsupported_dim(f"external manifest has {key}={actual or 'missing'}, required {requirement}")


def resolve_security(
    engine: str,
    *,
    profile: Optional[str] = None,
    execution: Optional[str] = None,
    security_json: Optional[str] = None,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    binary: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve a normalized request into native configuration plus enforcement evidence."""
    eng = (engine or "").strip().lower()
    if eng not in ENGINES:
        raise SecurityPolicyError(f"unknown engine '{engine}' (expected one of: {', '.join(ENGINES)})")
    if profile and security_json:
        raise SecurityPolicyError("--security-profile and --security-json are mutually exclusive")
    if security_json:
        prof, req = parse_security_json(security_json, execution)
    else:
        prof = (profile or "").strip().lower()
        req = requirements_for_profile(prof, execution)
    env = os.environ if env is None else env
    external = load_isolation_manifest(env=env, cwd=cwd)
    claude_restricted = probe_claude_restricted(binary) if eng == "claude" else None

    dimensions: Dict[str, Any] = {}
    errors = []
    native, write_outcome = _write_capability(eng, req["writeAccess"], external, cwd, claude_restricted)
    dimensions["writeAccess"] = dict(write_outcome, requirement=req["writeAccess"])
    if write_outcome["level"] == "unsupported" and req["writeAccess"] not in ("any", "unrestricted"):
        errors.append(f"writeAccess {req['writeAccess']}: {write_outcome.get('notes') or 'unsupported'}")

    for key in ("filesystemReadScope", "networkAccess", "secretsAccess"):
        requirement = req[key]
        if requirement in ("any", "unrestricted", "inherited"):
            outcome = not_required_dim()
        elif eng == "capy":
            outcome = unsupported_dim("capy executes remotely outside the local filesystem/network/secrets boundary")
        elif prof == "strict-review" or security_json:
            outcome = _external_dimension(external, key, requirement)
        else:
            outcome = unsupported_dim(f"profile {prof} does not provide {key}")
        dimensions[key] = dict(outcome, requirement=requirement)
        if outcome["level"] == "unsupported" and requirement not in ("any", "unrestricted", "inherited"):
            errors.append(f"{key} {requirement}: {outcome.get('notes') or 'unsupported'}")

    # Command execution is its own capability. A shell that could get around a write
    # restriction is only granted inside a sandbox that passes the write probe.
    ex_req = req["execution"]
    write_restricted = req["writeAccess"] in ("none", "workspace")
    wants_shell = ex_req == "sandboxed" or (ex_req == "unrestricted" and write_restricted)
    shell_granted = False
    if eng == "capy" and (wants_shell or ex_req == "none"):
        ex_outcome = unsupported_dim("remote capy execution cannot satisfy a local execution constraint")
    elif wants_shell:
        problem = _sandbox_problem(external, req["writeAccess"], env)
        if not problem and eng == "claude" and write_restricted and claude_restricted is not True:
            problem = "claude --restricted support is unavailable or unverified"
        if problem:
            ex_outcome = unsupported_dim(problem)
        else:
            shell_granted = True
            ex_outcome = _dim("declared", "external sandbox; a write to $HOME was blocked", "external")
    elif ex_req in ("any", "unrestricted"):
        ex_outcome = not_required_dim()
    elif external.get("valid") and str(external["manifest"].get("execution") or "").lower() == "none":
        ex_outcome = _dim("declared", "external isolation boundary disables command execution", "external")
    else:
        level, note = EXECUTION_NONE.get(eng, ("unsupported", "no execution-disable capability"))
        if eng == "claude" and claude_restricted is True:
            level, note = "provider_enforced", "Claude --restricted removes built-in command/code execution tools"
        ex_outcome = _dim(level, note, "provider" if level == "provider_enforced" else "none")
    dimensions["execution"] = dict(ex_outcome, requirement=ex_req)
    if ex_outcome["level"] == "unsupported":
        errors.append(f"execution {ex_req}: {ex_outcome.get('notes') or 'unsupported'}")

    # claude keeps --restricted whenever writes are limited, and gets Bash back only for a
    # granted shell. Other engines need their full mode to run commands at all.
    launch: Dict[str, Any] = {"restricted": eng == "claude" and write_restricted}
    if shell_granted:
        if eng == "claude":
            native = {"none": "read-only", "workspace": "accept-edits"}.get(req["writeAccess"], native)
            if write_restricted:
                launch["tools"] = CLAUDE_READ_TOOLS if req["writeAccess"] == "none" else CLAUDE_WRITE_TOOLS
                launch["allowedTools"] = "Bash"
        elif eng != "codex":
            native = UNRESTRICTED_NATIVE[eng]

    # strict-review always requires the external boundary for its isolation dimensions.
    if prof == "strict-review" and not external.get("valid"):
        if not external.get("present"):
            errors.append("strict-review requires SUBAGENTS_ISOLATION_MANIFEST declaring an external OS/VM/container boundary")
        else:
            errors.extend("external isolation manifest: " + e for e in external.get("errors") or [])
    if eng == "capy" and prof == "strict-review":
        errors.append("capy cannot satisfy strict-review because execution is remote and full-access")

    if native is None and req["writeAccess"] in ("any", "unrestricted"):
        native = UNRESTRICTED_NATIVE.get(eng)
    supported = not errors and native is not None
    if native is None and not errors:
        errors.append("no native permission translation available")
        supported = False

    resolution = {
        "engine": eng,
        "profile": prof,
        "requirements": req,
        "supported": supported,
        "errors": errors,
        "nativePermission": native,
        "launch": launch,
        "dimensions": dimensions,
        "externalBoundary": {
            "required": prof == "strict-review",
            "present": bool(external.get("present")),
            "valid": bool(external.get("valid")),
            "path": external.get("path"),
            "errors": external.get("errors") or [],
        },
        "platform": sys.platform,
        "os": platform.system().lower(),
        "providerVersion": probe_version(eng, binary=binary),
    }
    return resolution


def attach_termination(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Attach structured terminal cancellation/execution honesty to an export payload.

    Provider clients can only certify what their own terminal export proves. In
    particular, a remote Capy thread is not stopped merely because its local observer
    client exited; the final thread status decides whether cancellation is confirmed.
    """
    provider_meta = payload.get("provider_meta") if isinstance(payload.get("provider_meta"), dict) else {}
    transport = str(provider_meta.get("transport") or "")
    remote = transport == "capy-cloud-api" or payload.get("provider") == "capy"
    remote_status = provider_meta.get("status")
    interrupted = bool(payload.get("interrupted"))

    if not interrupted:
        cancellation = "not_requested"
        execution = "stopped"
    elif remote:
        status = str(remote_status or "").lower()
        if status in ("idle", "archived"):
            cancellation = "cancellation_confirmed"
            execution = "stopped"
        elif status in ("running", "working", "active"):
            cancellation = "cancellation_failed"
            execution = "running"
        else:
            cancellation = "cancellation_failed"
            execution = "unknown"
    else:
        # Local clients write interrupted exports only after their cooperative cancellation
        # path produced a terminal partial result. wave-launch remains the outer authority.
        cancellation = "cancellation_confirmed"
        execution = "stopped"

    payload["termination"] = {
        "cancellation": cancellation,
        "execution": execution,
        "executionScope": "remote" if remote else "local",
        "localObserverExited": True,
        "remoteStatus": remote_status if remote else None,
    }
    return payload


def attach_security(payload: Dict[str, Any], resolution: Optional[Dict[str, Any]], *, legacy_permission: Optional[str] = None) -> Dict[str, Any]:
    """Attach a compact machine-readable security report to an export payload."""
    if resolution:
        payload["security"] = {
            "profile": resolution.get("profile"),
            "requirements": resolution.get("requirements"),
            "nativePermission": resolution.get("nativePermission"),
            "supported": resolution.get("supported"),
            "dimensions": resolution.get("dimensions"),
            "externalBoundary": resolution.get("externalBoundary"),
            "platform": resolution.get("platform"),
            "providerVersion": resolution.get("providerVersion"),
        }
    else:
        payload["security"] = {
            "profile": None,
            "legacyPermission": legacy_permission,
            "guarantee": "legacy provider-specific permission mode; no normalized security profile requested",
            "externalBoundary": {"required": False, "present": False, "valid": False},
            "platform": sys.platform,
        }
    attach_termination(payload)
    return payload



def resolve_adapter_security(
    engine: str,
    *,
    permission_mode: Optional[str],
    security_profile: Optional[str] = None,
    security_execution: Optional[str] = None,
    security_json: Optional[str] = None,
    cwd: Optional[str] = None,
    binary: Optional[str] = None,
) -> tuple[Optional[Dict[str, Any]], str]:
    """The single gate every execution entry point passes before a provider is touched.

    permission_mode is the command-line -p value, or None when it was not given. Returns
    (normalized_resolution_or_None, native_permission_mode). Nothing defaults: a run needs
    -p, the engine's permission env var, or a security profile.
    """
    for flag, value in (("--security-profile", security_profile),
                        ("--security-execution", security_execution),
                        ("--security-json", security_json)):
        if value is not None and not str(value).strip():
            raise SecurityPolicyError(f"{flag} requires a non-empty value")
    if security_profile is None and security_json is None:
        if security_execution is not None:
            raise SecurityPolicyError("--security-execution requires --security-profile or --security-json")
        if permission_mode is not None:
            return None, str(permission_mode)
        env_name = ENV_PERMISSION.get(engine)
        from_env = (os.environ.get(env_name) or "").strip() if env_name else ""
        if from_env:
            return None, from_env
        env_hint = f" (or set {env_name})" if env_name else ""
        raise SecurityPolicyError(
            f"no permission chosen: pass -p MODE or --security-profile PROFILE{env_hint}"
        )
    if permission_mode is not None:
        raise SecurityPolicyError(
            "ambiguous security configuration: pass either legacy -p/--permission or "
            "--security-profile/--security-json, not both"
        )
    res = resolve_security(
        engine,
        profile=security_profile,
        execution=security_execution,
        security_json=security_json,
        cwd=cwd,
        binary=binary,
    )
    if not res.get("supported"):
        detail = "; ".join(res.get("errors") or ["unsupported security profile"])
        raise SecurityPolicyError(f"{engine} cannot satisfy security profile {res.get('profile')}: {detail}")
    return res, str(res.get("nativePermission"))


def capabilities(engine: Optional[str] = None, cwd: Optional[str] = None) -> Dict[str, Any]:
    engines = [engine] if engine else list(ENGINES)
    out = {}
    for eng in engines:
        rows = {}
        for prof in PROFILES:
            try:
                res = resolve_security(eng, profile=prof, cwd=cwd)
                rows[prof] = {
                    "supported": res["supported"],
                    "nativePermission": res.get("nativePermission"),
                    "errors": res.get("errors") or [],
                    "writeEnforcement": res["dimensions"]["writeAccess"]["level"],
                }
            except Exception as exc:
                rows[prof] = {"supported": False, "errors": [str(exc)], "writeEnforcement": "unsupported"}
        out[eng] = rows
    return out


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Validate normalized subagent security profiles.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    chk = sub.add_parser("check", help="resolve and validate one engine/profile")
    chk.add_argument("--engine", required=True, choices=ENGINES)
    chk.add_argument("--profile", choices=PROFILES)
    chk.add_argument("--execution", choices=EXECUTION_VALUES)
    chk.add_argument("--security-json")
    chk.add_argument("--cwd")
    chk.add_argument("--binary")
    chk.add_argument("--json", action="store_true")
    cap = sub.add_parser("capabilities", help="print conservative profile capability matrix")
    cap.add_argument("--engine", choices=ENGINES)
    cap.add_argument("--cwd")
    cap.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "check":
            res = resolve_security(
                args.engine,
                profile=args.profile,
                execution=args.execution,
                security_json=args.security_json,
                cwd=args.cwd,
                binary=args.binary,
            )
            if args.json:
                print(json.dumps(res, indent=2, sort_keys=True))
            else:
                if res["supported"]:
                    print(f"supported: {args.engine} {args.profile} -> -p {res['nativePermission']}")
                else:
                    print(f"unsupported: {args.engine} {args.profile}", file=sys.stderr)
                    for err in res["errors"]:
                        print(f"  - {err}", file=sys.stderr)
            return 0 if res["supported"] else 2
        data = capabilities(engine=args.engine, cwd=args.cwd)
        if args.json:
            print(json.dumps(data, indent=2, sort_keys=True))
        else:
            for eng, rows in data.items():
                print(f"{eng}:")
                for prof, row in rows.items():
                    state = "yes" if row["supported"] else "no"
                    print(f"  {prof}: {state} ({row.get('writeEnforcement', 'unsupported')})")
        return 0
    except SecurityPolicyError as exc:
        print(f"security policy error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
