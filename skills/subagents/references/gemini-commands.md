# Gemini/Antigravity ACP Reference & Operational Notes

This file records behavior verified live against `agy` **1.5.19** on macOS. The client is intentionally compatible with agy 1.5.15+ but treats live capabilities as authoritative.

## Normalized security input

Execution commands accept `--security-profile read-only|workspace-write|strict-review|unrestricted`, optional `--security-execution none|sandboxed|unrestricted|any`, or `--security-json '<object>'`. Every execution needs one of these or an explicit `-p`; nothing is assumed. These normalized options are mutually exclusive with explicit legacy `-p/--permission`; the adapter resolves them before provider startup and either uses the native translation or exits 2 without creating a worker. The export's `security` object records the enforcement evidence. This does not make a git worktree a sandbox; see `../SKILL.md` for the external-boundary requirement.

## Transport Lifecycle (`agy acp`)

`scripts/gemini-acp-client.py` starts `agy acp` as a child process and speaks newline-delimited JSON-RPC 2.0 over stdio using `protocolVersion: 1`:

1. **`initialize`** with `clientCapabilities: {}`.
2. **`session/new`** for ephemeral/new persistent sessions, or **`session/resume`** for existing persistent sessions.
3. **`session/set_model`** for exact composite model/effort selection (`session/set_config_option` fallback for older builds).
4. **`session/set_mode`** for the native execution mode.
5. **`session/prompt`** with `[{"type":"text","text":"..."}]` and streamed `session/update` notifications.
6. **`session/close`** after persistent turns and before cleanup. On interruption, **`session/cancel`** is sent first.

The client drains `stderr` in a daemon thread/ring buffer while reading stdout in a second thread, preventing pipe deadlocks and preserving diagnostics for crash messages.

## Live `initialize` Findings

Observed response:

- `agentInfo`: `{"name":"Antigravity ACP Server","version":"1.5.19"}`
- `agentCapabilities.sessionCapabilities` (also duplicated as snake_case `session_capabilities`):
  - `resume: {}`
  - `close: {}`
  - `load: {}`
  - `list: {}`
  - `additionalDirectories: {}`
  - **No `delete` capability**
- `loadSession: true` / `load_session: true`
- `promptCapabilities`: `image: true`, `audio: false`, `embeddedContext: true`
- `_meta.antigravity`: `tier: true`, `systemPrompt.append: true`
- `authMethods`:
  - `oauth-personal` — Log in with Google
  - `oauth-business` — Log in with Gemini Enterprise
  - `gemini-api-key` — Gemini Developer API key
  - `agent-platform` — Gemini Enterprise Agent Platform / ADC

`session/new` works with the existing local Google/Antigravity login without an explicit `authenticate` call. For API-key auth, agy 1.5.19 expects `_meta.apiKey` (camelCase) or `GEMINI_API_KEY`; calling `authenticate` with `methodId: "gemini-api-key"` and no key returns `-32602` with `GEMINI_API_KEY is not set; pass an API key in _meta.apiKey...`.

## `agy acp` Flags Verified

`agy acp --help` in 1.5.19 exposes, among others:

- `--dangerously-skip-permissions` — verified live: permission prompts disappear and file writes proceed without `session/request_permission`.
- `--process-per-session` — verified live: after `session/new`, agy spawns a child worker command of the form `agy acp --worker --gemini_dir=.gemini --app_data_dir=antigravity-cli ...`.
- `--add-dir` — repeatable workspace-root flag.
- `--sandbox` — terminal sandbox restrictions.
- `--app-data-dir` — must be a relative app-data directory name such as `antigravity-cli`; an absolute path fails with `must not be absolute`.

There are **no** `--model`, `--effort`, or `--mode` flags on `agy acp` itself; those are applied per session over ACP.

## Models, Effort, and Config Options

`session/new` / `session/resume` responses contain:

- `sessionId`
- `models.availableModels[]` and `models.currentModelId`
- `modes.availableModes[]` and `modes.currentModeId`
- `configOptions[]` with exact IDs:
  - `model` — base values such as `gemini-4-neon`, `gemini-4-carbon`, `gemini-4-hydrogen`
  - `thought_level` — live values `low`, `medium`, `high`, `xhigh`
  - `mode` — `default`, `accept-edits`, `auto`, `plan`
- `_meta.antigravity.tier` account metadata

Observed Gemini 4 composite model IDs include:

- `gemini-4-neon-low|medium|high|xhigh`
- `gemini-4-carbon-low|medium|high`
- `gemini-4-argon-low|medium|high`
- `gemini-4-hydrogen-low|medium|high|xhigh`

Other observed IDs: `gemini-pro-orchestrator-neon`, `gemini-pro-orchestrator`, `gemini-pro-orchestrator-argon`, `gemini-3.8-flash-low|medium|high`, `claude-opus-5-5-low|medium|high`, `claude-sonnet-5-5-low|medium|high`, `gpt-oss-120b-medium`.

Verified behavior:

- `session/set_model` exists and accepts exact composite IDs. Setting `gemini-4-neon-xhigh` changes both config `model=gemini-4-neon` and `thought_level=xhigh`; after reload `models.currentModelId` is `gemini-4-neon-xhigh`.
- `session/set_config_option` with `configId: "model"` also accepts either a base (`gemini-4-hydrogen`) or composite (`gemini-4-hydrogen-high`) value.
- `session/set_config_option` with `configId: "thought_level", value: "max"` returns `-32602`: `Thinking level "max" is not offered for model ...` for Neon/Hydrogen. The client therefore accepts `max` at the CLI boundary but maps it to `xhigh` unless a future live model list advertises a `-max` composite.
- Invalid `session/set_model` model IDs return `-32602: Unknown model ID: ...`.

## Modes and Permission Behavior

Native `modes.availableModes` are exactly:

| Mode ID | Meaning in agy |
|---|---|
| `default` | Ask before edits and commands according to permission settings |
| `accept-edits` | Approve workspace file edits without asking |
| `auto` | Approve edits and safe commands; ask before irreversible/risky actions |
| `plan` | Plan carefully before executing a task |

`session/set_mode` with `modeId: "bypass"` returns `-32602: Unknown mode: bypass`. Therefore the client implements `bypass`, `dangerous`, `agent-full-access`, and `full-access` as:

- launch `agy acp --dangerously-skip-permissions`
- use native `auto` as the underlying session mode

Alias mapping:

| CLI mode/alias | Native mode | skip flag |
|---|---:|---:|
| `bypass`, `dangerous`, `agent-full-access`, `full-access` | `auto` | yes |
| `accept-edits`, `workspace-write`, `code` | `accept-edits` | no |
| `auto`, `smart`, `agent` | `auto` | no |
| `plan` | `plan` | no |
| `default`, `ask`, `manual`, `read-only` | `default` | no |

Verified permission request shape in a fresh app-data profile using default/review permissions:

```json
{
  "method": "session/request_permission",
  "params": {
    "sessionId": "...",
    "toolCall": {
      "sessionUpdate": "tool_call",
      "status": "pending",
      "kind": "edit",
      "name": "write_file",
      "title": "File .agy-permission-isolated.tmp",
      "toolCallId": "call_..."
    },
    "options": [
      {"optionId":"allow","name":"Allow","kind":"allow_once"},
      {"optionId":"deny","name":"Deny","kind":"reject_once"}
    ]
  }
}
```

Non-interactive client policy:

- bypass/skip mode chooses `allow_always` then `allow_once` when offered.
- `accept-edits` allows only tool calls whose kind is `edit`; command/web/MCP prompts are rejected.
- all other modes choose `reject_once`/`reject_always` when offered.
- if no matching safe option exists, the client returns outcome `cancelled` rather than blocking.

This intentionally does not approve risky/irreversible operations in native `auto` mode: agy already executes safe operations without asking, so a prompt reaching the client is precisely the case that should require explicit bypass intent in a non-interactive subagent.

No live `elicitation/create` request was observed when `clientCapabilities` does not advertise elicitation. The client nevertheless answers it and every unknown server-initiated request immediately with `-32601`, so non-interactive turns cannot deadlock waiting for a human.

## Prompt Notifications and Usage

During `session/prompt`, observed `session/update` kinds include:

- `available_commands_update`
- `session_info_update` (`title`)
- `usage_update` (`used`, `size`, observed context size `1048576`)
- `tool_call` / `tool_call_update`
- `agent_message_chunk`
- `agent_thought_chunk` (observed on deeper/planning turns)
- `current_mode_update`
- `config_option_update`

Tool call updates include fields such as `toolCallId`, `title`, `kind` (`execute`, `edit`, `read`, etc.), `name` (`run_command`, `write_file`, ...), `status` (`in_progress`, `pending`, `completed`), `args`, `rawInput`, `locations`, `content`, and `rawOutput`. The JSON payload intentionally retains the compact cross-agent shape (`toolCallId`, `title`, `kind`, `name`, `status`, optional `locations`) rather than embedding potentially huge raw tool output.

A normal prompt response is:

```json
{
  "stopReason": "end_turn",
  "usage": {
    "inputTokens": 15796,
    "outputTokens": 105,
    "cachedReadTokens": 11500,
    "cachedWriteTokens": 0,
    "thoughtTokens": 55,
    "totalTokens": 27401
  }
}
```

## Cancellation

Verified live: sending a `session/cancel` notification while `session/prompt` is running quickly completes the prompt request with:

```json
{"stopReason":"cancelled"}
```

The client sends this notification on `SIGINT`/`SIGTERM`, waits briefly for the response, then closes or deletes the session and terminates the child process group if needed. Exit status is `130` for SIGINT and `143` for SIGTERM.

## `session/load` vs `session/resume`

Verified live after a completed turn:

- **`session/load`** succeeds and replays historical `session/update` notifications, including `user_message_chunk` and `agent_message_chunk`.
- **`session/resume`** succeeds with the same setup response shape but emits **no historical replay notifications**.

The client uses `session/resume` for persistent turns and additionally ignores notifications while no prompt is active, so old transcript chunks cannot contaminate new output.

Missing sessions have different observed errors:

- `session/load`: `-32002: Session not found: <id>`
- `session/resume`: `-32603: Failed to read session <id>; retry, or load it with session/load`

## `session/list`, cwd, and Pagination Quirks

Observed rows have the shape:

```json
{
  "sessionId": "...",
  "cwd": "/path/or/symlink",
  "title": "...",
  "updatedAt": "2026-11-28T09:49:16Z"
}
```

Live 1.5.19 quirks verified on macOS:

- `session/list` accepted `cwd` but returned sessions for other directories anyway; server-side filtering was ineffective in the probe.
- No `nextCursor` was returned (even with 20+ rows), and bogus/empty cursor values were ignored rather than rejected.
- A session created with cwd `/tmp/sample-agy-link` (a symlink) stored that literal symlink path in `SessionInfo.cwd`.
- The same session loaded successfully with the canonical cwd, symlink cwd, and symlink cwd plus trailing slash.

The client therefore performs local realpath-based filtering for `list` and uses canonical realpaths for pins. It still supports cursor pagination defensively and breaks on repeated cursors.

`additionalDirectories` was accepted in `session/new` in the live probe, but the returned `SessionInfo` did not echo it. The client passes additional roots both through ACP when advertised and through `agy acp --add-dir` when requested.

## Session Storage and Cleanup

Observed default CLI storage under `~/.gemini/antigravity-cli/`:

- `conversations/<session-id>.db` plus possible SQLite `-wal`/`-shm` files
- `annotations/<session-id>.pbtxt`
- `brain/<session-id>/` with `scratch`, `.user_uploaded`, `.system_generated`
- shared indexes/state such as `conversation_summaries.db`, `jetbox_summaries_proto.pb`, `history.jsonl`, and `presence/`

Verified live:

- ACP `session/delete` returns `-32601: Method not found: session/delete` and is not advertised.
- `agy conversations clean --dry-run <id>` exactly matches one conversation and reports its size/title.
- `agy conversations clean --yes <id1> <id2>` deletes exact IDs, including conversation DBs, annotations, and summary/index entries.
- In 1.5.19 this command can leave an empty/per-session `brain/<id>` directory behind; the client removes that exact directory only for sessions already established as gemini-subagent-managed.

Because `session/delete` is unavailable, cleanup is intentionally conservative:

1. Ephemeral sessions are always created by the current subagent invocation and may be deleted exactly.
2. Persistent sessions created by this client are recorded in `managed_sessions.list` and pin metadata.
3. `cleanup` refuses explicit IDs that are not managed. An unmanaged pinned/resumed session may be detached, but its conversation is never deleted.
4. Cleanup first sends `session/close`, uses future ACP `session/delete` if advertised, then falls back to exact-ID `agy conversations clean --yes <id>`.
5. Only after successful deletion does the client remove matching pins, managed-session registration, and the exact `brain/<id>` directory.

The client never bulk-deletes `~/.gemini/antigravity-cli`, never edits SQLite state directly, and never touches interactive/user-created sessions.

## Structured JSON Output (`--json`)

Passing `--json` emits one object:

```json
{
  "sessionId": "ecbc76e7-ca69-4240-9922-af57f62abcb4",
  "stopReason": "end_turn",
  "text": "Final assistant response...",
  "thoughts": "Accumulated thought chunks...",
  "toolCalls": [
    {"toolCallId":"call_...","title":"printf RAW_UPDATE_OK","kind":"execute","name":"run_command","status":"completed"}
  ],
  "usage": {
    "inputTokens": 15796,
    "outputTokens": 105,
    "cachedReadTokens": 11500,
    "cachedWriteTokens": 0,
    "thoughtTokens": 55,
    "totalTokens": 27401
  }
}
```

`--export[=<path>]` writes the same schema atomically, defaulting to `gemini-export-<session-id>.json` in the workspace.

## Status Command

`status` / `doctor` intentionally avoids `session/new`, so it cannot leak empty sessions. It checks:

1. `agy --version`
2. ACP `initialize` capabilities/version/auth methods
3. `agy models` for authenticated model availability

Use `status --json` for machine-readable output.
