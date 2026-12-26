# capy wire reference

Transport: HTTPS REST + SSE against `https://api.capy.ai/api/v1`. Auth: `Authorization: Bearer $CAPY_API_KEY` on every request. Errors are tagged JSON — match `_tag`, not prose. 429s carry `retryAfterSeconds`; thread creation takes a caller-minted `requestId` for idempotent retry.

Every execution needs an explicit `-p auto|dangerous` (or `--security-profile unrestricted`); nothing is assumed.

## Normalized security input

Execution commands accept the uniform normalized-security flags, but Capy can satisfy only explicit `unrestricted`: read-only-like and strict profiles exit 2 because threads execute remotely with full user filesystem access. With `SUBAGENT_DISPATCH_ID` (set by `wave-launch`) or `--dispatch-id`, the caller-minted thread `requestId` and first-message `clientKey` are deterministic UUIDv5 values and are recorded in export/pin metadata; direct ad-hoc calls use random UUIDs.

## Endpoints used
| endpoint | purpose |
|---|---|
| `POST /threads` | create: `{requestId, projectId?, message, model:{modelId,reasoningMode}, device:{deviceId, workspace:{kind:"linked",root}}}` |
| `GET /threads/{id}` | status poll: working/waiting/idle/failed/archived |
| `POST /threads/{id}/message` | `{text, delivery?, clientKey}` — interrupt by default, `queue` to wait |
| `GET /threads/{id}/stream?until=run` | SSE for one run: status/run/turn/assistant/tool_call/transcript/heartbeat/error/done |
| `POST /threads/{id}/archive` | ephemeral cleanup |
| `GET /docks` | enumerate paired devices |
| `GET /models` | live catalog: id, billing, route, reasoningModes |
| `GET /usage/balance` | credit balance |
| `GET /usage`, `/usage/series` | windowed org usage, per-thread token export |

## SSE frame rules
- `transcript` frames are the record; `assistant`/`tool_call` frames are live previews — replace previews when the matching transcript entry commits (by `callId`)
- frames carry `id:` cursors; reconnect with `Last-Event-ID` to resume exactly. `until=run` closes with `done` after the run
- key re-verified every 15s; heartbeat every 15s — client idle timeouts must exceed that
- the stream never carries tool arguments/results or model reasoning — only the one-line tool summaries and reply text

## Contract quirks (from community API notes + spec)
- response schemas are `additionalProperties: false` — decode leniently, read only what you need
- right after create/reply a thread can read `idle` before pickup — wait ~2s before first poll/stream
- `device.workspace`: `{kind:"linked", root}` edits in place (root must be in the dock's linked dirs); `{kind:"worktree", ...}` makes capy-managed worktrees under `~/.capy/worktrees`
- model defaults chain: personal → service_user → org → platform; a named model that cannot run answers `ModelSelection.Rejected` and never falls back
