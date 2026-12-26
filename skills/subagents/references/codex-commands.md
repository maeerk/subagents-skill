# Codex Native App-Server Reference & Flags

## Normalized security input

Execution commands accept `--security-profile read-only|workspace-write|strict-review|unrestricted`, optional `--security-execution none|sandboxed|unrestricted|any`, or `--security-json '<object>'`. Every execution needs one of these or an explicit `-p`; nothing is assumed. These normalized options are mutually exclusive with explicit legacy `-p/--permission`; the adapter resolves them before provider startup and either uses the native translation or exits 2 without creating a worker. The export's `security` object records the enforcement evidence. This does not make a git worktree a sandbox; see `../SKILL.md` for the external-boundary requirement.

## Protocol Lifecycle (`codex app-server`)

`scripts/codex-client.py` communicates directly with the Rust `codex` binary (`codex app-server --stdio`, or `codex app-server proxy` when `--process-model daemon` is used) over newline-delimited JSON-RPC 2.0:

1. **`initialize` + `initialized`**: Negotiates `experimentalApi: true` while draining `stderr` in a background ring-buffer thread.
2. **Authentication (`account/read`)**:
   - Synchronously verifies active `~/.codex` ChatGPT subscription credentials (`codex login --device-auth`).
   - Falls back to `account/login/start` (`{ type: "apiKey", apiKey }`) when `CODEX_API_KEY` or `OPENAI_API_KEY` is provided and no subscription session is active.
3. **Model & Effort Discovery (`model/list`)**:
   - Dynamically inspects available models and `supportedReasoningEfforts` (including model-specific levels such as `ultra` on `gpt-5.6-terra`).
   - Effort precedence: explicit `--effort` > embedded `model[effort]` / `model-effort` shorthand > default `high` on new threads > existing `reasoningEffort` on resumed threads.
4. **Thread Setup**:
   - Ephemeral turns call **`thread/start`** with **`ephemeral: true`**, so Codex never materializes session rollout files on disk.
   - New persistent turns call **`thread/start`** with `ephemeral: false` and immediately record the UUID in the workspace pin and `managed_sessions.list`.
   - Resumed persistent turns call **`thread/resume`** with `excludeTurns: true` (fast metadata-only attach without replaying history).
5. **Turn Execution (`turn/start` -> `turn/completed`)**:
   - Streams `item/agentMessage/delta` and `item/plan/delta` to stdout (unless `--json`), reasoning deltas (`item/reasoning/*`) and tool progress (`item/started`, `item/completed`) to stderr according to `-v`, and token telemetry from `thread/tokenUsage/updated`.
   - Defensively handles server-initiated approval/input requests (`item/commandExecution/requestApproval`, `item/fileChange/requestApproval`, `item/permissions/requestApproval`, `item/tool/requestUserInput`, `mcpServer/elicitation/request`) so non-interactive runs never deadlock.
6. **Cancellation & Cleanup**:
   - On `SIGINT`/`SIGTERM`, sends **`turn/interrupt`** before exiting with `128 + signum`.
   - Releases threads cleanly with **`thread/unsubscribe`** after each turn.
   - `cleanup` calls **`thread/delete`** (permanent deletion, with `codex delete --force <uuid>` CLI fallback) and clears matching workspace pins.

## Permission Mode Mapping

Both Codex modes and cross-engine `devin` aliases are supported:

| CLI `--permission-mode` | `sandbox` / `sandboxPolicy` | `approvalPolicy` | `collaborationMode` | Behavior |
|---|---|---|---|---|
| `agent-full-access`, `full-access`, `dangerous`, `bypass` | `danger-full-access` | `never` | `default` | Unrestricted workspace, host, and network access |
| `workspace-write`, `accept-edits`, `code` | `workspace-write` (`writableRoots: [cwd]`) | `never` | `default` | Edits workspace freely; blocks outside writes & network |
| `agent`, `auto-review`, `smart` | `workspace-write` (`approvalsReviewer: auto_review`) | `on-request` | `default` | Codex Auto Review subagent evaluates escalations |
| `read-only`, `readonly`, `ask`, `auto` | `read-only` | `never` | `default` | Read-only exploration; declines write/exec approvals (verified `2026-12-25`) |
| `plan` | `read-only` | `never` | `plan` | Planning collaboration mode without code edits |

## Daemon vs. In-Process Mode

- `--process-model in-process` (default): Launches an isolated `codex app-server --stdio` child process per invocation and reaps its process group on exit.
- `--process-model daemon` (or `CODEX_PROCESS_MODEL=daemon`): Ensures `codex app-server daemon start` is running and connects via `codex app-server proxy` for warm startup across calls.

## Structured JSON Output (`--json`)

```json
{
  "sessionId": "01a22126-dd4c-7361-9e22-8378b1775fa7",
  "stopReason": "end_turn",
  "text": "Final assistant response...",
  "thoughts": "Accumulated reasoning summary...",
  "toolCalls": [
    { "toolCallId": "...", "title": "Run go test ./...", "kind": "execute", "status": "completed" }
  ],
  "usage": {
    "totalTokens": 14471,
    "inputTokens": 14464,
    "cachedReadTokens": 11520,
    "cachedWriteTokens": 0,
    "outputTokens": 7,
    "thoughtTokens": 0,
    "modelContextWindow": 258400
  }
}
```
