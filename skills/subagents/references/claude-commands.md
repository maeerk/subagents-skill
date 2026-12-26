# Claude Native CLI Reference & Flags

## Normalized security input

Execution commands accept `--security-profile read-only|workspace-write|strict-review|unrestricted`, optional `--security-execution none|sandboxed|unrestricted|any`, or `--security-json '<object>'`. Every execution needs one of these or an explicit `-p`; nothing is assumed. These normalized options are mutually exclusive with explicit legacy `-p/--permission`; the adapter resolves them before provider startup and either uses the native translation or exits 2 without creating a worker. The export's `security` object records the enforcement evidence. This does not make a git worktree a sandbox; see `../SKILL.md` for the external-boundary requirement.

## Verified CLI Surface (Claude Code 2.1.332)

`scripts/claude-client.py` invokes the native executable directly; there is no npm package, Agent SDK dependency, or ACP bridge. The verified non-interactive shape is:

```bash
claude \
  -p \
  --output-format stream-json \
  --verbose \
  --include-partial-messages \
  --prompt-suggestions=false \
  --permission-prompts none \
  --model sonnet \
  --effort high \
  [--permission-mode <mode> | --dangerously-skip-permissions] \
  [--no-session-persistence | --session-id <uuid> | --resume <uuid>]
```

The prompt is written to stdin and stdin is then closed. It is never placed in a positional CLI argument, so markdown, quotes, newlines, and leading `-` characters cannot be mistaken for flags.

Verified behaviors:

- `--output-format stream-json` with `-p` **requires `--verbose`**. Without it, Claude exits with: `Error: When using --print, --output-format=stream-json requires --verbose`.
- `--include-partial-messages` emits `stream_event` JSONL objects containing `content_block_delta` events, including `text_delta`, `thinking_delta`, `input_json_delta`, and signature deltas. The client uses text deltas for live stdout streaming and ignores signature deltas.
- Without `--include-partial-messages`, complete `assistant` messages are still emitted as they finish; the client supports both modes (`--no-partial-messages`).
- `--no-session-persistence` only works with `--print` and prevents a resumable transcript from being written. Claude can still create session-scoped runtime directories; the client removes those exact ephemeral UUID artifacts after the child exits.
- `--session-id <uuid>` requires a valid UUID. The client generates UUIDv4 values for new persistent sessions.
- `--resume <uuid>` resumes a persistent session. The client passes model, effort, and permission flags on every resume because not every launch flag is restored automatically.
- `--bare` is deliberately never used: it skips OAuth/keychain reads and would bypass the user's active claude.ai subscription login. Normal subscription auth is inherited automatically; `ANTHROPIC_API_KEY` also remains available through the native CLI.

## Stream-JSONL Event Schema (Observed)

Each stdout line is a self-contained JSON object. The schema is internal to Claude Code and may evolve, so the parser is permissive and ignores unknown event types.

Common event families:

| `type` | Important fields | Client handling |
|---|---|---|
| `system` / `init` | `session_id`, `cwd`, `model`, `permissionMode`, `tools`, `claude_code_version` | Captures the authoritative session UUID and initializes persistent pinning |
| `system` / `hook_started`, `hook_response` | hook name/output/status | Ignored for result output; not forwarded into clean JSON |
| `system` / `status`, `thinking_tokens` | progress/token estimates | Optional verbosity diagnostics only |
| `stream_event` / `content_block_start` | text, thinking, or tool-use block start | Tracks block kind and tool metadata |
| `stream_event` / `content_block_delta` | `text_delta`, `thinking_delta`, `input_json_delta` | Streams text; accumulates optional thoughts/tool input |
| `stream_event` / `message_delta`, `message_stop` | stop/usage details | Ignored in favor of the final `result` object |
| `assistant` | Anthropic message object with `content` blocks | Canonical fallback text and complete `tool_use` input |
| `user` | tool-result content blocks | Marks matching tool calls completed/failed |
| `rate_limit_event` | rate-limit window/utilization data | Captured internally; not included in the compatibility payload |
| `result` | `session_id`, `result`, `stop_reason`, `usage`, `modelUsage`, `total_cost_usd`, `is_error`, `permission_denials` | Final stop/usage/error source |

A minimal successful `result` object has this general shape:

```json
{
  "type": "result",
  "subtype": "success",
  "session_id": "573e16e1-291e-4712-81e4-fb11526334da",
  "result": "final assistant text",
  "stop_reason": "end_turn",
  "is_error": false,
  "num_turns": 1,
  "duration_ms": 2931,
  "total_cost_usd": 0.0225,
  "usage": {
    "input_tokens": 2,
    "output_tokens": 10,
    "cache_read_input_tokens": 3473,
    "cache_creation_input_tokens": 7088,
    "output_tokens_details": {"thinking_tokens": 0}
  },
  "modelUsage": {
    "claude-sonnet-5-5": {
      "inputTokens": 2,
      "outputTokens": 10,
      "cacheReadInputTokens": 3473,
      "cacheCreationInputTokens": 7088,
      "contextWindow": 1000000,
      "thinkingTokens": 0
    }
  }
}
```

## Permission Mode Mapping

The CLI's native `--permission-mode` choices are `acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk`, and `plan`. The runner accepts those values case-insensitively and also accepts cross-engine `devin`/`codex` aliases:

| Runner `--permission-mode` | Native Claude invocation | Behavior |
|---|---|---|
| `bypassPermissions`, `dangerous`, `bypass`, `agent-full-access`, `full-access` | `--dangerously-skip-permissions` | Bypasses all permission checks. Use only in trusted/isolated workspaces. |
| `acceptEdits`, `accept-edits`, `workspace-write`, `code` | `--permission-mode acceptEdits` | Reads and file edits/common filesystem operations proceed without prompts; other actions may be denied in non-interactive use. |
| `auto`, `smart`, `agent` | `--permission-mode auto` | Default. Claude's classifier reviews actions in the background and allows actions judged safe. |
| `dontAsk` | `--permission-mode dontAsk` | Native locked-down CI behavior: reads and pre-approved tools are allowed; actions that would prompt are denied. |
| `ask`, `read-only`, `readonly` | `--permission-mode dontAsk` | Compatibility alias for locked-down exploration. Because Claude has no literal `read-only` permission mode and user pre-approvals can still exist, this is best-effort rather than an absolute sandbox. |
| `manual`, `default` | `--permission-mode manual` | Manual/default mode; because the runner also passes `--permission-prompts none`, anything requiring a prompt is denied instead of blocking. |
| `plan` | `--permission-mode plan` | Planning/exploration mode without intentional edits. |

`--permission-prompts none` is always supplied so a non-interactive subagent cannot block waiting for a human permission prompt. This does not weaken `bypassPermissions` and makes `manual`/`dontAsk` deterministic.

## Persistent Session Pinning & Locking

State directory:

- POSIX: `${XDG_CACHE_HOME:-$HOME/.cache}/claude-subagent/sessions/`
- Windows: `%LOCALAPPDATA%\claude-subagent\sessions\` when available, otherwise the POSIX-style home cache path

For each canonical workspace path, the pin filename is:

```text
<sha256(canonical-cwd)>.id
<sha256(canonical-cwd)>__<sanitized-tag>.id   # with -t/--tag
```

A pin contains only the session UUID. A sibling `<pin>.meta.json` records the workspace, tag, creator, managed flag, and update time. A sibling `<pin>.lock` serializes concurrent persistent turns:

- POSIX: `fcntl.flock(..., LOCK_EX)`
- Windows: `msvcrt.locking(..., LK_NBLCK)` retry loop

Subagent-created persistent UUIDs are recorded in `managed_sessions.list`. Sessions resumed explicitly with `resume <uuid>` are pinned but are not automatically marked managed unless they were already created by this skill. This distinction is deliberate and prevents cleanup from deleting pre-existing interactive sessions.

## Claude Transcript & Artifact Layout

Claude stores project transcripts under:

```text
~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl
```

`<encoded-cwd>` is the absolute working directory with every non-alphanumeric character replaced by `-`; no repeated hyphens are collapsed. Examples:

- `/Users/alice/projects/my-app` -> `-Users-alice-projects-my-app`
- `/Users/alice/.agents/skills` -> `-Users-alice--agents-skills`

For converted names over 200 characters, Claude truncates the converted name and appends a hash. The client therefore uses the exact encoded path when possible and falls back to direct UUID scans/prefix candidates rather than relying exclusively on reversible path math. If `CLAUDE_CONFIG_DIR` and a valid `CLAUDE_CODE_PROJECT_DIR_NAME` are set, the custom project directory name is honored.

Session-scoped artifacts observed in Claude Code 2.1.x include:

```text
~/.claude/projects/<encoded-cwd>/<uuid>.jsonl       # transcript
~/.claude/projects/<encoded-cwd>/<uuid>/            # metadata/cache sidecar, when present
~/.claude/file-history/<uuid>/                      # file edit history, when edits occurred
~/.claude/session-env/<uuid>/                       # session environment state
~/.claude/tmp/claude-*/<encoded-cwd>/<uuid>/        # scratchpad/startup state
~/.claude/tmp/claude-*/*<uuid>*                     # direct cache state files (files only)
~/.claude/plans/*<uuid>*                            # plan artifacts, when present
~/.claude/tasks/<uuid>/, ~/.claude/uploads/<uuid>/  # exact UUID artifacts, when present
```

`claude purge` is not suitable for per-session cleanup because it deletes an entire project's Claude data. `claude rm <id>` is also not suitable because it targets background-session/worktree state and intentionally keeps the conversation transcript.

## Cleanup Safety Model

`cleanup` deletes exact UUID-named artifacts only after verifying ownership:

1. The UUID must appear in `managed_sessions.list`, or in a claude-subagent pin metadata file with `managed: true`.
2. The client scans known Claude artifact roots for paths whose names exactly match `<uuid>` / `<uuid>.jsonl` (plus plan filenames containing the UUID).
3. Only those exact paths are removed. Other sessions, other projects, project memory, global history, settings, backups, and interactive transcripts are left untouched.
4. Matching pin and metadata files are removed and the UUID is unregistered from `managed_sessions.list`.

Attempting to clean an unmanaged interactive session fails closed:

```text
Error: refusing to delete unmanaged Claude session <uuid>
```

`cleanup --all` iterates only `managed_sessions.list`, then clears claude-subagent pin files. It never scans or deletes arbitrary Claude sessions.

Ephemeral cleanup is different: the UUID is generated/observed for that one `--no-session-persistence` child, so exact session-scoped runtime artifacts may be removed immediately after process exit even though the UUID is not registered as a persistent managed session.

## Structured JSON Output (`--json`)

Passing `--json` emits one clean JSON object to stdout. Hook events, partial stream events, rate-limit noise, and raw transcripts are not interleaved.

```json
{
  "sessionId": "573e16e1-291e-4712-81e4-fb11526334da",
  "stopReason": "end_turn",
  "text": "final assistant text",
  "thoughts": "accumulated visible thinking deltas, when exposed by the model",
  "toolCalls": [
    {
      "toolCallId": "toolu_...",
      "title": "Read: /path/to/file",
      "kind": "read",
      "status": "completed"
    }
  ],
  "usage": {
    "totalTokens": 27414,
    "inputTokens": 2,
    "outputTokens": 16,
    "cachedReadTokens": 11297,
    "cachedWriteTokens": 16099,
    "thoughtTokens": 0,
    "modelContextWindow": 1000000,
    "costUSD": 0.065
  }
}
```

Without `--json`, assistant text streams to stdout as `text_delta` events arrive. Tool progress is available on stderr with `-v 1`, visible thinking/status with `-v 2`, and raw child stderr with `-v 3`.

## Process & Signal Handling

- POSIX children start in a new session/process group (`start_new_session=True`). Cancellation sends `SIGTERM` to the process group, escalates to `SIGKILL` if needed, and the runner exits `128 + signum`.
- Windows children use `CREATE_NEW_PROCESS_GROUP` when available; cancellation uses `CTRL_BREAK_EVENT` with terminate/kill fallback.
- Stderr is drained continuously in a background thread so large diagnostics cannot deadlock the child on a full pipe.
- Stdin is written in a background thread so large prompts cannot deadlock startup while stdout/stderr are being drained.

## Status, Session, and List Commands

- `status` runs `claude --version` and `claude auth status`, then reports CLI/auth/subscription state in text or JSON. It never prints `ANTHROPIC_API_KEY`.
- `session` emits a JSON object with `sessionId`, `status`, workspace, tag, pin path, managed state, and transcript path. `--text` prints only the UUID or `none` for shell compatibility.
- `list` emits a JSON array of workspace transcripts with UUID, title/slug, timestamps, size, managed/pinned flags, tags, and transcript path. `list --managed` lists all subagent-managed sessions across workspaces, including missing transcripts.
