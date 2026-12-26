# Junie ACP Reference & Flags

## Normalized security input

Execution commands accept `--security-profile read-only|workspace-write|strict-review|unrestricted`, optional `--security-execution none|sandboxed|unrestricted|any`, or `--security-json '<object>'`. Every execution needs one of these or an explicit `-p`; nothing is assumed. These normalized options are mutually exclusive with explicit legacy `-p/--permission`; the adapter resolves them before provider startup and either uses the native translation or exits 2 without creating a worker. The export's `security` object records the enforcement evidence. This does not make a git worktree a sandbox; see `../SKILL.md` for the external-boundary requirement.

## ACP Protocol Lifecycle (`junie --acp true`)

`scripts/junie-acp-client.py` communicates with `junie --acp true` over stdio using newline-delimited JSON-RPC 2.0:

1. **`initialize`**: capability negotiation; the client drains stderr concurrently so junie's chatter cannot deadlock the pipe.
2. **Session setup**:
   - New / ephemeral turns call **`session/new`** (`{ cwd, mcpServers: [] }`).
   - Persistent continuations try **`session/resume`** then fall back to **`session/load`**.
3. **Model/effort config**: `session/set_model` / effort configuration where the session advertises it (best-effort; junie-lite may ignore effort — a hint, not a contract).
4. **`session/prompt`**: streams `session/update` notifications (`agent_message_chunk`, `agent_thought_chunk`, tool calls, usage). The response's **`stopReason` is exported** — `end_turn` is normal completion; anything else means truncated/refused/cancelled and the orchestrator's completion check must treat the answer as incomplete.
5. **Cancellation & teardown**:
   - `SIGINT`/`SIGTERM` → `session/cancel` notification, then the client still **writes a partial export** (`isError: true`, exit 130/143) — a watchdog or operator kill never erases the run from telemetry.
   - Ephemeral sessions are closed and deleted in `finally`; the agent is a local process, so killing the client kills the agent (unlike capy).

## Permission Mode Mapping — write-probe verified 2026-12-25

| CLI `-p` | skip-permissions + native mode | Behavior headless |
|---|---|---|
| `auto`, `smart` | yes + `auto` | **approves EVERYTHING — writes files without asking (probe-verified)** |
| `accept-edits`, `workspace-write`, `code`, `edit` | no + `accept-edits` | approves `edit`-kind tool calls only; shell/web auto-rejected |
| `ask`, `plan`, `read-only`, `readonly` | no + native mode | permission requests auto-reject → effectively read-only; use for review lanes |
| `dangerous`, `bypass`, `yolo`, `agent-full-access` | yes + `bypass` | no mediation at all |

Unknown or empty `-p` values hard-error with the valid mode list. `junie-lite` free promotional access is treated as deadline `2026-12-31` until rechecked.

## Timeouts

- `--timeout SEC` bounds the in-band prompt wait (default **600** — short for real reviews; two production lanes died at 607s before this was configurable). In-band expiry exits **124** (GNU timeout convention) so closeouts can mark `timeout_hit=yes` even without a watchdog kill.
- `wave-launch --timeout SEC` passes `--timeout` in-band for junie and backstops it with a SIGTERM→SIGKILL watchdog at T+120s; other engines get the watchdog at T. SIGTERM is graceful: partial export, never silent death.
- cancellation on every platform: touch `<export>.cancel` (or set `SUBAGENT_CANCEL_FILE`) — the client writes a partial export (`interrupted: true`) and exits; the unix-only alternative is SIGTERM, and wave-launch's watchdog does cancel-file first then signal
- `JUNIE_SUBAGENT_TIMEOUT` env sets the client default.

## CLI safety: subcommand typo guard

An unknown first token within edit distance ≤2 of a real subcommand (`statsu`, `cleanpu`…) errors with a suggestion instead of silently launching a write-capable agent turn with the typo as its prompt — the incident class that caused a mistyped read-only command to edit files. Genuine one-word prompts escape via the explicit form: `junie-runner.sh ephemeral '<word> …'`.

## Session Pinning & Cleanup

- State dir: `${JUNIE_SUBAGENT_STATE_DIR:-~/.cache/junie-subagent}/sessions/`, pin files keyed by sha256 of `cwd[::tag]`.
- `new` errors if a pin exists (use `continue`, or `--force`); `continue` errors without one; `run` upserts.
- `cleanup [-C dir] [-t tag]` removes the pin; `--all` clears every pin. Junie sessions are local process state — there is no cloud lifecycle beyond this.
- `reset -C <dir> -t <tag>` removes the pin without other state changes.

## Telemetry shape

- Export: `sessionId`, `stopReason`, `text`, `thoughts`, `toolCalls`, `usage`, `costUSD` (0.0 on junie-lite), `durationMs`, `model`, `effort`, `provider: junie`.
- `usage` carries junie's sessionUpdate shape (`used`/`size`/`cost`) — context-window consumption, **not** fleet-normalized token semantics; cross-provider comparisons should treat junie token fields as absent.
