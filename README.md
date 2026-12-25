# subagents-skill

One unified, zero-dependency Agent Skill for delegating and orchestrating autonomous coding subagents across seven CLI engines — **Claude**, **Codex**, **Devin**, **Gemini**, **Junie**, **Capy**, and **OpenCode** — behind a single shell/Python interface and standalone wave launcher.

Works with any Agent Skills–compatible host (Claude Code, Codex, Cursor, Antigravity, Gemini CLI, OpenCode).

## Supported engines

| Engine | CLI prerequisite | Transport | Auth | Cost tier | Read-only via `-p` |
|---|---|---|---|---|---|
| **claude** | `claude` | `claude -p` stream-json | claude.ai OAuth / `ANTHROPIC_API_KEY` | Subscription | Explicit `-p read-only` (classifier at `auto`) |
| **codex** | `codex` | `codex app-server` JSON-RPC 2.0 | `~/.codex` / `OPENAI_API_KEY` | Subscription | Yes (`-p auto` enforces read-only sandbox) |
| **devin** | `devin` | `devin acp` JSON-RPC | browser login / `DEVIN_API_KEY` | Free `swe-*` / metered vendor models | Yes (`-p auto` auto-rejects prompts headless) |
| **gemini** | `agy` | `agy acp` JSON-RPC | `agy` login / `GEMINI_API_KEY` | Subscription | Explicit `-p read-only` (`auto` writes) |
| **junie** | `junie` | `junie --acp true` JSON-RPC | JetBrains account / `JUNIE_AUTH_TOKEN` | Free `junie-lite` / subscription | Explicit `-p read-only` (`auto` writes) |
| **capy** | `capy` dock paired | REST + SSE cloud threads | `CAPY_API_KEY` + paired dock | Free `particle-1` / credits | **No** (`-p` ignored; full disk access) |
| **opencode** | `opencode` (`1.19.6`) | `opencode run --format json` | none (Zen free) / optional BYOK | Rotating zero-cost catalog | Explicit `-p read-only` (`auto` writes) |

You only need the CLIs for the engines you intend to use.

## Install from GitHub

Replace `<owner>` with the GitHub user or organization hosting this repository.

### Skills CLI (recommended)

```bash
# Install globally for your coding agents
npx skills add <owner>/subagents-skill -g

# Or install into the current project
npx skills add <owner>/subagents-skill
```

### Antigravity plugin

```bash
agy plugin install https://github.com/<owner>/subagents-skill
```

### Manual git clone (no Node.js required)

**macOS / Linux:**

```bash
git clone https://github.com/<owner>/subagents-skill.git ~/.local/share/subagents-skill
mkdir -p ~/.agents/skills
ln -s ~/.local/share/subagents-skill/skills/subagents ~/.agents/skills/subagents
```

**Windows (PowerShell):**

```powershell
git clone https://github.com/<owner>/subagents-skill.git "$env:LOCALAPPDATA\subagents-skill"
New-Item -ItemType Directory -Force "$env:USERPROFILE\.agents\skills" | Out-Null
New-Item -ItemType Junction -Path "$env:USERPROFILE\.agents\skills\subagents" `
  -Target "$env:LOCALAPPDATA\subagents-skill\skills\subagents"
```

## Quickstart

From inside the installed `skills/subagents/` directory (or using its full path):

```bash
# 1. Check auth and live quotas across installed engines (zero token cost)
python3 scripts/quota-summary.py --refresh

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

# 5. Launch a detached parallel wave worker (standalone by default)
scripts/wave-launch --engine claude --model sonnet --effort high \
  --worktree /path/to/worktree --tag lane-a --brief /tmp/lane-a.brief.md \
  --permission accept-edits --timeout 5400
```

On Windows, use the matching `scripts/<engine>-runner.ps1` and `scripts/wave-launch.ps1` scripts.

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
├── plugin.json                     # Antigravity plugin manifest
├── LICENSE                         # MIT License
├── README.md
└── skills/
    └── subagents/
        ├── SKILL.md                # Main skill entry point (progressive disclosure)
        ├── scripts/
        │   ├── <engine>-runner.{sh,ps1}
        │   ├── <engine>-client.py / <engine>-acp-client.py
        │   ├── wave-launch{,.ps1}  # Detached parallel launcher (telemetry-optional)
        │   └── quota-summary.py    # Standalone cross-engine quota & pacing table
        └── references/
            ├── orchestration.md    # Multi-worker wave, stall, review & merge playbook
            ├── adapter-<engine>.md # Per-engine quirks & field notes (7 files)
            └── <engine>-commands.md# Wire protocols & flag/permission mappings (7 files)
```

## License

MIT — see [LICENSE](LICENSE).
