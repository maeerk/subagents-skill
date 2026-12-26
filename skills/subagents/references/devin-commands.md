# Devin ACP Reference & Flags

## Normalized security input

Execution commands accept `--security-profile read-only|workspace-write|strict-review|unrestricted`, optional `--security-execution none|sandboxed|unrestricted|any`, or `--security-json '<object>'`. Every execution needs one of these or an explicit `-p`; nothing is assumed. These normalized options are mutually exclusive with explicit legacy `-p/--permission`; the adapter resolves them before provider startup and either uses the native translation or exits 2 without creating a worker. The export's `security` object records the enforcement evidence. This does not make a git worktree a sandbox; see `../SKILL.md` for the external-boundary requirement.

## ACP Protocol Lifecycle (`devin acp`)

`scripts/devin-acp-client.py` communicates with `devin acp` over stdio using newline-delimited JSON-RPC 2.0 (`protocolVersion: 1`):

1. **`initialize`**: Negotiates capabilities (`loadSession`, `sessionCapabilities: { list, delete, close }`) while draining `devin acp` Rust `tracing` logs on `stderr` in a background ring-buffer thread to prevent 64 KB pipe deadlocks.
2. **Session setup**:
   - New / ephemeral turns call **`session/new`** (`{ cwd, mcpServers: [] }`), receiving the exact `sessionId` directly in the response.
   - Resumed / persistent turns call **`session/load`** (`{ sessionId, cwd, mcpServers: [] }`).
3. **`session/set_mode`**: Applies the requested permission mode (`bypass`, `accept-edits`, `smart`, `ask`, or `plan`).
4. **`session/prompt`**: Sends `[{"type": "text", "text": "<prompt>"}]`, streams `session/update` notifications (`agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`, `usage_update`), and answers server-initiated `session/request_permission` requests.
5. **Cancellation & teardown**:
   - On `SIGINT`/`SIGTERM`, sends **`session/cancel`** notification before cleanup.
   - Ephemeral turns call **`session/delete`** in `finally`.
   - Persistent turns call **`session/close`** in `finally` to release the daemon/DB lock (`held: false`) for subsequent turns or Devin Desktop.

## Permission Mode Mapping

| CLI `--permission-mode` | ACP `modeId` | Behavior |
|---|---|---|
| `dangerous`, `bypass`, `agent-full-access`, `full-access` | `bypass` | Auto-approves all tool calls & `session/request_permission` |
| `accept-edits`, `workspace-write`, `code` | `accept-edits` | Auto-approves `edit`-kind tool calls only; rejects other kinds |
| `smart` | `smart` | Auto-approves actions judged safe |
| `auto`, `ask`, `read-only`, `readonly` | `ask` | Read-only / headless prompts auto-reject (verified `2026-12-25`) |
| `plan` | `plan` | Planning mode without code edits |

Unknown or empty `-p` values hard-error with the valid mode list; missing preferred option kinds return `cancelled` (never falling back to `options[0]`).

## Session Pinning & Cleanup

- Pin file path: `${XDG_CACHE_HOME:-$HOME/.cache}/devin-subagent/sessions/<sha256>.id` (or `<sha256>__<tag>.id` when `-t|--tag <name>` is given).
- Subagent-created persistent session IDs are recorded in `managed_sessions.list`.
- Calling `devin-runner.sh cleanup`:
  - With no args (`cleanup [-C <dir>] [-t <tag>]`): deletes that workspace/tag's pinned session via ACP `session/delete` and removes its pin file.
  - With `<session_id>...`: deletes each listed session ID and removes matching pins.
  - With `--all` / `--all-managed`: deletes all subagent-managed sessions listed in `managed_sessions.list` and clears all workspace pin files without affecting interactive Devin Desktop sessions.

## Structured JSON Output (`--json`)

Passing `--json` outputs a single JSON object to stdout:

```json
{
  "sessionId": "clumsy-lunge",
  "stopReason": "end_turn",
  "text": "Final assistant response...",
  "thoughts": "Accumulated reasoning chunks...",
  "toolCalls": [
    { "toolCallId": "...", "title": "...", "kind": "...", "status": "completed" }
  ],
  "usage": {
    "totalTokens": 12740,
    "inputTokens": 12712,
    "outputTokens": 28,
    "cachedReadTokens": 384
  }
}
```

## Daemon & Process Model

- Pass `--process-model daemon` (or set `DEVIN_PROCESS_MODEL=daemon`) to share the warm background `devin daemon` across `acp` clients (`devin daemon status|start|stop`).
- Pass `--process-model in-process` to run the agent inside the `devin acp` child process without touching the daemon.
- Pass `--cloud` to proxy stdio ACP to Devin Cloud (`devin acp --cloud`); `--model` and `--agent-type` apply only to the local agent and are ignored in cloud mode.

## Models Overview

- **SWE-2.1 Max (`swe-2-1-max`)** *(default)*: free tier, maximum reasoning depth of the swe-2-1 family.
- **SWE-2 Max (`swe-2-max`):** 262K context, free tier, maximum reasoning depth (`swe-2-high` + `thought_level: max`).
- **SWE-2 High (`swe-2-high`):** 262K context, free tier, balanced speed and reasoning depth.
- **Claude Sonnet 4.6 (`claude-sonnet-4-6`):** General coding and fast code reviews.
- **Claude Opus 5.5 (`claude-opus-5-5-medium`):** Deep architectural planning and difficult debugging.
- **GPT-6.2 Astra (`gpt-6-2-astra-medium`):** Complex reasoning and cross-language migrations.
