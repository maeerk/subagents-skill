# subagents-skill

One unified, zero-dependency Agent Skill for delegating and orchestrating autonomous coding subagents across seven CLI engines — **Claude**, **Codex**, **Devin**, **Gemini**, **Junie**, **Capy**, and **OpenCode** — behind a single shell/Python interface and standalone wave launcher.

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

All 7 engines default to `-p auto` and fail closed on unknown `-p` values. You only need the CLIs for the engines you intend to use.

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
scripts/codex-runner.sh ephemeral -m gpt-6-luna -E high \
  -C /path/to/worktree -f /tmp/brief.md --export=/tmp/exp.json

# 4. Run a persistent multi-turn session (clean up when done)
scripts/claude-runner.sh run --tag worker-a -C /path/to/worktree "implement feature X"
scripts/claude-runner.sh continue --tag worker-a "add unit tests"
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
- `subagent-<tag>-<rid>.done` — completion sentinel (`rc`, `closeout`, `timeout_hit`, `quota_refused`)

Pass `--timeout SEC` for a cancel-file-first watchdog (then `SIGTERM` → `SIGKILL` on Unix, or `taskkill /T /F` on Windows). To monitor running lanes, use `wave-launch --wait-any`, `wave-launch --wait-all`, or `wave-status` — they report `running`, `done`, `stalled`, or `quota_refused` and **never auto-kill** a stalled worker.

### Optional `agent-telemetry` integration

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
│   └── test_wave_supervision.py
└── skills/
    └── subagents/
        ├── SKILL.md                # Main skill entry point (progressive disclosure)
        ├── scripts/
        │   ├── <engine>-runner.{sh,ps1}
        │   ├── <engine>-client.py / <engine>-acp-client.py
        │   ├── wave-launch{,.ps1}  # Detached parallel launcher (telemetry-optional)
        │   ├── wave-status         # wait-any / wait-all / stall-flag supervisor
        │   └── quota-summary.py    # Standalone quota overview & --recommend router
        └── references/
            ├── orchestration.md    # Multi-worker wave, stall, review & merge playbook
            ├── adapter-<engine>.md # Per-engine quirks & field notes (7 files)
            └── <engine>-commands.md# Wire protocols & flag/permission mappings (7 files)
```

## License

MIT — see [LICENSE](LICENSE).
