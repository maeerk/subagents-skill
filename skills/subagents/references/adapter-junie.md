# junie adapter

Transport: JetBrains Junie over ACP (`junie --acp true`, stdio JSON-RPC) via `scripts/junie-acp-client.py`, zero dependencies. Local agent process, per-cwd+tag pinned sessions.

## Specifics
- auth: JetBrains account via `junie` CLI login, or `JUNIE_AUTH_TOKEN` / `-a`
- default model `junie-lite` — free lane on a JetBrains account (promotional deadline `2026-12-31` until rechecked); `junie-runner.sh models` lists the live catalog
- effort: `-E` maps to junie's reasoning levels; default `high` (`JUNIE_SUBAGENT_EFFORT`)
- ephemeral = new session → prompt → export → close+delete session. Persistent = pinned sessionId in the state dir, resumable via `continue`/`run`
- quota: `junie-runner.sh quota` — JetBrains AI credits window

## Permission semantics — write-probe verified 2026-12-25
- **`-p auto` approves EVERYTHING** — skip-permissions + native auto mode; a probe task wrote files with zero human approval (`2026-12-25`). Never point a default junie lane at a tree you cannot afford modified. Unknown `-p` values hard-error with the valid list.
- `-p read-only`/`plan`/`ask`: permission requests auto-reject headless → write-protected in probes; use for write-protected review lanes, but do not treat that as untrusted-input isolation
- `-p accept-edits`: approves only `edit`-kind tool calls; shell/web stay denied
- `dangerous`/`bypass`/`yolo`/`agent-full-access` → native bypass

## Safety behaviors (post-review fixes 2026-12-25)
- **typo guard**: an unknown first token within edit distance ≤2 of a subcommand (`statsu`, `cleanpu`) errors with a suggestion instead of silently launching an agent turn with the typo as its prompt — the incident class where a mistyped read-only command became a write-capable agent run. Escape hatch for genuine one-word prompts: explicit `ephemeral '<word> …'`
- **stopReason is exported**: the ACP prompt response's stopReason lands in the export (`end_turn` normal; anything else = truncated/refused/cancelled) and flows into telemetry ingestion — the orchestrator "normal stopReason" completion check now works for junie. Before this fix, cut-off answers were indistinguishable from success
- **timeouts**: client `--timeout SEC` (default 600, env `JUNIE_SUBAGENT_TIMEOUT`) bounds the prompt wait in-band. `wave-launch --timeout SEC` passes it in-band for junie and backstops every engine with a SIGTERM→SIGKILL watchdog (+120s grace where in-band applies); the sentinel records `timeout_hit=yes`. SIGTERM is graceful: the client writes a partial export with exit 130 rather than dying silently. Note the default 600s is short for real reviews — two production lanes died at 607s before this was configurable; pass `--timeout` for anything non-trivial

## Field notes
- sessions are local ACP processes — killing the client kills the agent (unlike capy)
- telemetry: `usage` carries junie's sessionUpdate shape (`used`/`size`/`cost`) — context-window consumption, not fleet-normalized token semantics
- sample-size warning: calibrate on your own tasks before relying on junie as a primary review lane
