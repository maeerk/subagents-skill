# subagents-skill

One unified, zero-dependency Agent Skill for delegating and orchestrating autonomous coding subagents across seven CLI engines — **Claude**, **Codex**, **Devin**, **Gemini**, **Junie**, **Capy**, and **OpenCode** — behind a single shell/Python interface and standalone wave launcher.

This is **orchestrated parallel execution**, not autonomous peer-to-peer collaboration: workers do not negotiate with one another. The orchestrator supplies separate worktrees and briefs, supervises lifecycles, and merges/reviews results.

Works with any Agent Skills–compatible host (Claude Code, Codex, Cursor, Antigravity, Gemini CLI, OpenCode).

## Supported engines

| Engine | CLI prerequisite | Transport | Auth | Cost tier | Read-only via `-p` |
|---|---|---|---|---|---|
| **claude** | `claude` | `claude -p` stream-json | claude.ai OAuth / `ANTHROPIC_API_KEY` | Subscription | Explicit `-p read-only` (classifier at `auto`) |
| **codex** | `codex` | `codex app-server` JSON-RPC 2.0 | `~/.codex` / `OPENAI_API_KEY` | Subscription | Yes (`-p auto` enforces read-only sandbox; verified `2026-12-25`) |
| **devin** | `devin` | `devin acp` JSON-RPC | browser login / `DEVIN_API_KEY` | Free `swe-*` / metered vendor models | Yes (`-p auto` auto-rejects prompts headless; verified `2026-12-25`) |
| **gemini** | `agy` | `agy acp` JSON-RPC | `agy` login / `GEMINI_API_KEY` | Subscription | Explicit `-p read-only` (`auto` writes; verified `2026-12-25`) |
| **junie** | `junie` | `junie --acp true` JSON-RPC | JetBrains account / `JUNIE_AUTH_TOKEN` | Free `junie-lite` (`2026-12-31` deadline) / sub | Explicit `-p read-only` (`auto` writes; verified `2026-12-25`) |
| **capy** | `capy` dock paired | REST + SSE cloud threads | `CAPY_API_KEY` + paired dock | Free `particle-1` / credits | **No** (refuses `-p read-only\|plan\|ask`; full disk access) |
| **opencode** | `opencode` (`1.19.6`) | `opencode run --format json` | none (Zen free) / optional BYOK | Rotating zero-cost catalog | Explicit `-p read-only` (`auto` writes; verified `2026-12-25`) |

No entry point has a permission default: every run needs a provider-native `-p MODE` (`--permission` on `wave-launch`) or a normalized `--security-profile PROFILE`. All engines fail closed on unknown or empty values. You only need the CLIs for the engines you intend to use. The table above is evidence about provider write mediation only — it is not a claim that a lane is safe for hostile/untrusted input.

## Install from GitHub

### Skills CLI (recommended)

```bash
# Install globally for your coding agents
npx skills add maeerk/subagents-skill -g

# Or install into the current project
npx skills add maeerk/subagents-skill
```

### Antigravity plugin

```bash
agy plugin install https://github.com/maeerk/subagents-skill
```

### Manual git clone (no Node.js required)

**macOS / Linux:**

```bash
git clone https://github.com/maeerk/subagents-skill.git ~/.local/share/subagents-skill
mkdir -p ~/.agents/skills
ln -s ~/.local/share/subagents-skill/skills/subagents ~/.agents/skills/subagents
```

**Windows (PowerShell):**

```powershell
git clone https://github.com/maeerk/subagents-skill.git "$env:LOCALAPPDATA\subagents-skill"
New-Item -ItemType Directory -Force "$env:USERPROFILE\.agents\skills" | Out-Null
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\subagents" `
  -Target "$env:LOCALAPPDATA\subagents-skill\skills\subagents"
```

## Quickstart

From inside the installed `skills/subagents/` directory (or using its full path):

```bash
# 1. Check auth, live quotas, and ranked recommendations (zero token cost)
python3 scripts/quota-summary.py --refresh
python3 scripts/quota-summary.py --recommend --size medium --require read-only --proprietary --json

# 2. List live model catalogs
scripts/codex-runner.sh models
scripts/devin-runner.sh models

# 3. Run an isolated ephemeral task
scripts/codex-runner.sh ephemeral -m gpt-6-luna -E high -p read-only \
  -C /path/to/worktree -f /tmp/brief.md --export=/tmp/exp.json

# 4. Run a persistent multi-turn session (clean up when done)
scripts/claude-runner.sh run -p accept-edits --tag worker-a -C /path/to/worktree "implement feature X"
scripts/claude-runner.sh continue -p accept-edits --tag worker-a "add unit tests"
scripts/claude-runner.sh cleanup --tag worker-a

# 5. Launch a detached parallel wave worker (standalone by default) and supervise
scripts/wave-launch --engine claude --model sonnet --effort high \
  --worktree /path/to/worktree --tag lane-a --brief /tmp/lane-a.brief.md \
  --permission accept-edits --timeout 5400
scripts/wave-launch --wait-any lane-a lane-b --stall-minutes 10
scripts/wave-status --json
```

On Windows, use the matching `scripts/<engine>-runner.ps1` and `scripts/wave-launch.ps1` scripts.

## Wave launching & supervision

`wave-launch` runs an ephemeral subagent **in the background** so you can launch multiple workers in parallel across separate git worktrees without writing your own `&` / `nohup` wrapper. Each launch returns immediately with a run ID and tracks its own files under `${SUBAGENTS_STAGE_DIR:-/tmp}`:

- `subagent-<tag>-<rid>.export.json` — structured turn result
- `subagent-<tag>-<rid>.runner.log` — runner output and errors
- `subagent-<tag>.report.md` — worker report (or extracted final answer for read-only lanes)
- `subagent-<tag>-<rid>.done` — completion sentinel (`rc`, `closeout`, `timeout_hit`, `quota_refused`, cancellation/execution state)
- `subagent-<tag>.lock/journal.json` — active write-ahead lifecycle journal (removed by the owning closeout after the terminal sentinel)

`wave-launch` requires an explicit security choice. Use `--security-profile read-only` for normalized write protection, `--security-profile strict-review` for the strict untrusted-input profile (requires the external boundary described below), or explicit legacy `--permission MODE` when provider-specific behavior is intentionally desired. Active or uncertain same-tag launches are refused before a duplicate worker is spawned.

Pass `--timeout SEC` for a cancel-file-first watchdog (then `SIGTERM` → `SIGKILL` on Unix, or `taskkill /T /F` on Windows). To monitor lanes, use `wave-launch --wait-any`, `wave-launch --wait-all`, or `wave-status` — they report `running`, `stalled`, `done`, `quota_refused`, `orphaned`, `dead`, `stale`, or `unknown` and **never auto-kill** a stalled worker. The wait modes announce stalls on stderr exit 2 on a tag that was never launched, and exit 3 when a capy lane's local process died and the remote thread is unaccounted for.

## Security model

A git worktree is **not** a security sandbox. It isolates checkout/merge state only; it does not restrict filesystem reads, inherited secrets, network access, processes, or execution outside the worktree. The normalized profiles in `scripts/security_policy.py` separate five dimensions: write access, filesystem read scope, network access, secrets access, and command execution.

| profile | meaning |
|---|---|
| `read-only` | cannot modify the assigned workspace; other dimensions are not guaranteed |
| `workspace-write` | writes limited to the assigned workspace |
| `strict-review` | no writes, reads limited to the worktree, network disabled, no secrets, and no command execution by default |
| `unrestricted` | explicit broad execution; no isolation claim |

Adapters either translate a profile into native provider configuration or reject it before launch. Exports report per-dimension evidence as `provider_enforced`, `declared` (your manifest says so; not checked), `best_effort`, or `unsupported`. `--security-json` may only tighten a profile. Provider mediation is defense-in-depth, not an independent OS boundary.

Command execution is its own setting. `--security-execution sandboxed` needs a manifest with `execution: sandboxed` and a passing probe (creating a file in `$HOME` must be refused), so start the runner inside the sandbox. `strict-review` defaults to `execution=none`. It requires `SUBAGENTS_ISOLATION_MANIFEST` pointing to a JSON v1 `subagents-external-isolation` manifest whose absolute `workspaceRoot` contains the lane cwd and not `$HOME`:

```json
{
  "type": "subagents-external-isolation",
  "version": 1,
  "backend": "container-or-vm-name",
  "workspaceRoot": "/absolute/path/to/worktree",
  "filesystemReadScope": "worktree",
  "filesystemWriteScope": "none",
  "networkAccess": "disabled",
  "secretsAccess": "none",
  "execution": "none"
}
```

The manifest is an integrator contract: the external orchestrator remains responsible for actually enforcing that OS/VM/container boundary. Capy cannot satisfy `strict-review` because execution occurs remotely on the paired dock/cloud outside the local boundary.

Quota routing is advisory only. `quota-summary.py --recommend --require read-only` emits normalized-security annotations and excludes unsupported engines, but the execution adapter/`wave-launch` preflight remains the enforcement point.

## Lifecycle and cancellation honesty

Same-tag dispatch is serialized by an atomic lock plus a write-ahead journal (`prepared` → `launched` → `running` → `completed`) containing closeout/runner PIDs and artifact paths. A safe retry of a dispatch that crashed while still `prepared` reuses its original rid in standalone mode; telemetry mode uses a fresh externally allocated telemetry id because no provider execution could have started. A completed lane never silently reuses its id. PID liveness is best-effort evidence, not identity proof, so unknown or remote uncertainty fails closed.

Exports, journals, sentinels, and `wave-status --json` distinguish cancellation honestly: `not_requested`, `cancel_requested` in live journals, `cancellation_confirmed`, or `cancellation_failed`, together with execution `running|stopped|unknown` and `executionScope` `local|remote`. Local process disappearance is never reported as proof that a remote Capy thread terminated; explicit archive/cleanup remains the remote-stop mechanism. A capy lane whose thread is not `idle`/`archived` keeps its tag lock until you run `scripts/wave-lifecycle release --stage-dir <dir> --tag <tag>`.

## Optional `agent-telemetry` integration

`wave-launch` runs completely standalone by default (`closeout=standalone` in the `.done` sentinel). If you separately install an `agent-telemetry` companion skill, pass `--telemetry` (or provide `--context "publication-safe one-liner"`) to wrap launches with `begin` / `finish` / `abandon` automatically. Force standalone mode at any time with `--no-telemetry` or `SUBAGENTS_TELEMETRY=0`.

## Requirements & platform support

- **Python 3.9+** (standard library only — zero pip/npm packages required)
- **macOS / Linux**: `bash` + provider CLIs (Linux verified end-to-end including cancel-file and `SIGTERM` partial exports)
- **Windows**: PowerShell + `.ps1` runners + `wave-launch.ps1` (architecturally supported with cooperative cancel-file + `taskkill /T /F` escalation; verify process behavior on your target Windows host)
- **OpenCode note**: pin to `1.19.6` (v2 changes `--dir`/`--variant`); on Linux, built-in Zen models are the supported free path (some `npm:` plugin providers break on Linux).

## Repository structure

```text
subagents-skill/
├── .github/workflows/ci.yml        # Automated unit & syntax checks (Python 3.9 & 3.12)
├── plugin.json                     # Antigravity plugin manifest
├── LICENSE                         # MIT License
├── README.md
├── tests/                          # Offline zero-token unittest suites
│   ├── test_permissions.py
│   ├── test_quota_recommend.py
│   ├── test_wave_lifecycle.py
│   └── test_wave_supervision.py
└── skills/
    └── subagents/
        ├── SKILL.md                # Main skill entry point (progressive disclosure)
        ├── scripts/
        │   ├── <engine>-runner.{sh,ps1}
        │   ├── <engine>-client.py / <engine>-acp-client.py
        │   ├── wave-launch{,.ps1}  # Detached parallel launcher (telemetry-optional)
        │   ├── wave-lifecycle      # Atomic lane locks + write-ahead journals
        │   ├── wave-status         # wait-any / wait-all / stall/liveness supervisor
        │   ├── security_policy.py  # Normalized security profiles + preflight CLI
        │   └── quota-summary.py    # Standalone quota overview & advisory router
        └── references/
            ├── orchestration.md    # Multi-worker wave, stall, review & merge playbook
            ├── adapter-<engine>.md # Per-engine quirks & field notes (7 files)
            └── <engine>-commands.md# Wire protocols & flag/permission mappings (7 files)
```

## License

MIT — see [LICENSE](LICENSE).
