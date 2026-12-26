# opencode wire reference

Transport: local subprocess — `opencode run` spawns the agent runtime, emits a JSONL event stream on stdout with `--format json`, exits at turn end. No network control plane, no auth handshake for zero-cost zen models. Binary at `~/.opencode/bin/opencode` — install pinned: `curl -fsSL https://opencode.ai/install | bash -s -- --version 1.19.6`. **Do not install unpinned**: v2.x breaks the cli shape this client depends on (`--dir` gone, `--variant` folded into `provider/model#variant`) — adaptation is a tracked follow-up, not done. Linux caveat: the `npm:`-plugin providers (freeai, nvidia — every BYOK route) fail in opencode's linux build with upstream `Unexpected server error` even though the same config works on mac — verified 2026-12-25, not a fleet bug; zen built-ins are the only linux free path until upstream fixes it.

## Normalized security input

Execution commands accept `--security-profile read-only|workspace-write|strict-review|unrestricted`, optional `--security-execution none|sandboxed|unrestricted|any`, or `--security-json '<object>'`. Every execution needs one of these or an explicit `-p`; nothing is assumed. These normalized options are mutually exclusive with explicit legacy `-p/--permission`; the adapter resolves them before provider startup and either uses the native translation or exits 2 without creating a worker. The export's `security` object records the enforcement evidence. This does not make a git worktree a sandbox; see `../SKILL.md` for the external-boundary requirement.

## Invocation surface used
| flag | purpose |
|---|---|
| `-m opencode/<model>` | model selection — the `opencode/` provider prefix routes to the zen catalog |
| `--format json` | machine-readable event stream (vs default human formatting) |
| `--dir <cwd>` | working directory — the agent's project root |
| `--auto` | auto-approve permissions not explicitly denied — the only headless-viable write mode |
| `--variant <effort>` | provider-specific reasoning effort — free models may ignore it |
| `--session <id>` / `-c` | continue an existing session (persistent multi-turn) |
| `--timeout SEC` is client-side | no native turn deadline — the client kills the subprocess at its own limit (seconds, fleet-uniform; default 7200s) |

## Event stream rules
- one JSON object per line: `step_start`, `text`, `reasoning`, `tool_use`, `step_finish`; ignore anything unparseable
- `text` parts carry reply fragments — concatenate within a turn; `reasoning` parts are thinking traces
- `step_finish` is the telemetry payload: `part.tokens.{input,output,reasoning,total,cache.{read,write}}` + `part.cost` + `part.reason` — **immediate, no lag** (contrast capy's minutes-late usage series). Multi-step turns emit several — sum them
- `sessionID` appears on every event — capture it for continuation pinning
- first invocation after install can be slow (runtime/catalog init); concurrent first-runs corrupt each other — serialize the first probe

## Catalog mechanics
- the zen catalog caches at `~/.cache/opencode/models.json` — provider `opencode`, per-model `cost.{input,output,cacheRead,cacheWrite}`; zero on all four = the free rotating set (cache showed 59 entries on 2026-12-12 but is stale — the live `opencode models opencode` list had 11 ids on 2026-12-13; intersect before trusting)
- **the free catalog rotates** — ids appear and vanish without notice; a hardcoded id that rotated out answers a server error, not a useful message. `opencode-client.py models` reads the live zero-cost list; treat model selection as a lookup, not a constant
- sessions are local sqlite rows in `~/.local/share/opencode/opencode.db` — no cloud lifecycle, no archival; cleanup is pin hygiene only

## Contract quirks (verified live 2026-12-12)
- no login needed for zero-cost models; paid models need provider keys the lane never uses
- headless without `--auto`: edit/exec permission requests can never resolve — `-p read-only|readonly|plan|ask` omit `--auto` as the effective read-only modes; unknown `-p` values hard-error (verified `2026-12-25`)
- macOS has no GNU `timeout` — enforce deadlines in the client, never in shell wrappers
- token semantics: cache.read/write are separate buckets; whether input includes cache reads is unverified — adapter assumes additive (input = fresh metered share), documented inference

## Availability reality + kilo gateway (verified live 2026-12-12)

- **catalog presence ≠ availability**: of the advertised zero-cost ids, rapid-probe found only `deepseek-v4.1-flash-free` and `muse-ember-1.1-free` actually serving; `nemotron-3-ultra-free`, `qwen4-max-free`, `glm-5-free`, `kimi-k2.5-free`, `minimax-m2.5-free` all answered server-error at probe hour. Free lanes are best-effort capacity — **probe before waves, rotate on server-error, never assume a model because the catalog lists it**
- kilo gateway (`https://api.kilo.ai/api/gateway`) is genuinely keyless via direct curl — but **401s on ANY Authorization header**, including the junk bearer opencode's openai-compatible provider always sends; anonymous use requires omitting auth entirely
- opencode BYOK config for kilo exists at `~/.config/opencode/opencode.jsonc` but is blocked by opencode's `@ai-sdk/openai-compatible` runtime dependency failing to install ("ReleaseError: token mismatch" in opencode.log) — left in place as a latent integration; revisit when the dep install succeeds
- kilo's marginal value while nemotron/muse-ember families ride inside zen anyway: redundancy if zen's catalog thins + the 200 req/hr per-IP pool as an independent rate-limit budget

## BYOK providers wired (verified live 2026-12-12)

- **freeai** (`~/.config/opencode/opencode.jsonc`): OpenAI-compatible free-tier meta-router — `freeai/auto/coding:free`, `auto/reasoning:free`, `auto/chat:free`. Bearer auth native (no kilo-style 401 problem). **Agent loop verified**: read+write tools execute, correct file work, 12k tokens trivial task, $0.00. Value-add over direct zen: automatic fallback across free providers when one is capacity-dry — the probe-then-rotate discipline as a service. Rate budget: 100 req/min, no daily cap. Privacy: standard aggregator shape (proxy sees plaintext, upstream free tier may train — FreeAI names which providers do); nonsensitive work only
- **kilo**: config present but blocked (opencode npm dep install fails; keyless gateway 401s on any bearer) — latent, not operational
- invoking: `-m "freeai/auto/coding:free"` — the client's norm_model passes slash-bearing ids through unchanged
