---
name: subagents
description: >-
  Use when delegating autonomous coding, refactoring, fixing, testing, reviewing,
  auditing, or parallel multi-worker orchestration in git worktrees across local CLI
  subagents — Claude (`claude`), Codex (`codex`), Devin (`devin acp`), Gemini
  (`agy acp`), Junie (`junie --acp true`, free `junie-lite` lane), Capy (`capy` —
  REST+SSE, free Particle-1 lane), or OpenCode (`opencode` — headless CLI, rotating
  zero-cost Zen and free BYOK routes). Provides one unified ephemeral/persistent runner
  interface, detached wave launching, live model catalogs, cross-engine quota checks,
  blind cross-family reviews, and stall/rate-limit recovery.
---

# subagents — unified delegation & orchestration

Seven CLI subagent lanes behind one zero-dependency Python 3.9+ contract, with standalone parallel wave launching and orchestration guardrails.

## 1. Unified single-worker interface

Runners live at `scripts/<engine>-runner.sh` (`.ps1` on Windows), relative to this skill directory, where `<engine>` ∈ `claude|codex|devin|gemini|junie|capy|opencode`. Always pass prompts via stdin (`-`) or `-f file` so Markdown is shell-safe.

```bash
R=scripts/<engine>-runner.sh

# Ephemeral one-shot (isolated, auto-cleaned — default for one-shot work)
"$R" ephemeral -m <model> -E <effort> -C /path/wt -f brief.md --export=/tmp/exp.json

# Persistent multi-turn (MUST clean up when done)
"$R" new "implement X" && "$R" continue "add tests"
"$R" run --tag worker-a "task" && "$R" continue --tag worker-a "next"
"$R" cleanup [--tag t | <id> | --all]   # managed sessions only; never interactive ones
"$R" reset                               # detach pin, keep session

# Introspection (uniform routing surface)
"$R" status [--json]                     # auth, version, readiness
"$R" quota --json                        # zero-cost quota windows
"$R" models                              # live on codex/devin/gemini/junie/opencode; static on claude
```

**Unified flags**: `-m model` (`model[effort]` on most) · `-E low|medium|high|xhigh|max` · `-p <perm>` · `-t tag` · `-f file` · `-C cwd` · `-v 0-3` · `--json` · `--export[=path]` · `-` stdin.
**Exceptions**: `devin` rejects `-E` (effort is embedded in the model ID); `capy` accepts `--timeout SEC` in long form only.

**Session semantics**: *ephemeral* runs delete their managed session on completion or cancellation; *persistent* runs pin a session ID per canonical cwd+tag in `~/.cache/<engine>-subagent/sessions/` with a per-pin lock.

## 2. Parallel waves, quota routing & supervision

Check live quotas or get ranked lane recommendations before launching a wave (zero token cost):

```bash
python3 scripts/quota-summary.py --refresh          # add --json for routing scripts
python3 scripts/quota-summary.py --recommend --size medium [--require read-only|write] [--proprietary] [--json]
```

`--recommend` ranks free lanes first, then subscription lanes by bottleneck headroom, and unknown/unreachable quota lanes last (`quota unknown`). It excludes `capy` on `--require read-only`, excludes `capy`/`opencode` free lanes on `--proprietary`, flags `swe-2-1-max`'s 1-lane throttle, and treats `junie-lite`'s free promotional period as deadline `2026-12-31` until rechecked.

Launch detached parallel workers and supervise them with `scripts/wave-launch` (`scripts/wave-launch.ps1` on Windows) and `scripts/wave-status`:

```bash
scripts/wave-launch --engine claude --model sonnet --effort high \
  --worktree /path/wt --tag lane-a --brief /tmp/lane-a.brief.md \
  --permission accept-edits \
  --timeout 5400

# Wait for the first finisher or all lanes (read-only; flag-only stall check, never auto-kills)
scripts/wave-launch --wait-any lane-a lane-b --stall-minutes 10
scripts/wave-launch --wait-all lane-a lane-b --json
scripts/wave-status --stall-minutes 10 --json
```

`wave-launch` is **standalone by default** (`closeout=standalone` in the `.done` sentinel) — it stages artifacts under `${SUBAGENTS_STAGE_DIR:-/tmp}`, runs detached with closed stdin, optional cancel-file-first watchdog timeout, final-answer report extraction for answer-in-text lanes, and quota-refusal detection (`rc=75` → `quota_refused=yes`). If the optional companion `agent-telemetry` skill is installed, pass `--telemetry` (or supply `--context`) to record runs automatically; see [references/orchestration.md](references/orchestration.md).

## 3. Provider matrix & verified `-p auto` safety

| | claude | codex | devin | gemini | junie | capy | opencode |
|---|---|---|---|---|---|---|---|
| default model | `haiku` | `gpt-6-luna` | `swe-2-1-max` | `gemini-4-hydrogen-medium` | `junie-lite` | `particle/particle-1` | `opencode/deepseek-v4.1-flash-free` (or `freeai/auto/*:free`) |
| effort default | `medium` | `medium` | (in model id) | `medium` | `high` | `high` | unset (best-effort `--variant`) |
| runner default `-p` | `auto` | `auto` (read-only) | `auto` (`ask`) | `auto` | `auto` | `auto` (full disk!) | `auto`→`--auto` |
| auth | claude.ai OAuth | `~/.codex` sub | per-connection browser | `agy` login | JetBrains account | `CAPY_API_KEY` + dock | none |
| cost / privacy | sub · confidential | sub · confidential | free `swe` / metered vendors · confidential | sub · confidential | free `junie-lite` (deadline `2026-12-31` until rechecked) / sub | free `particle` / credits · **cloud** | free rotating catalog · **external** |
| adapter notes | [claude](references/adapter-claude.md) | [codex](references/adapter-codex.md) | [devin](references/adapter-devin.md) | [gemini](references/adapter-gemini.md) | [junie](references/adapter-junie.md) | [capy](references/adapter-capy.md) | [opencode](references/adapter-opencode.md) |

OpenCode BYOK free routes (`freeai/auto/coding:free`, `freeai/auto/reasoning:free`, `freeai/auto/chat:free`, configured in `~/.config/opencode/opencode.jsonc`) act as meta-routers with automatic fallback when direct Zen models hit rate limits. Note: pin OpenCode to `1.19.6` (v2 changes `--dir`/`--variant`), and expect `npm:`-plugin providers to require direct Zen built-ins on Linux.

What `-p auto` (the default for both bare runners and `wave-launch`) **actually enforces** when verified by live write probes (`2026-12-25`):

| engine | `-p auto` in practice | safe for untrusted review lanes? |
|---|---|---|
| `codex` | read-only sandbox, enforced | **yes** — writes impossible |
| `devin` | ACP `ask` mode; permission prompts auto-reject headless | **yes** — effectively read-only |
| `claude` | classifier-mediated auto-approval | **no** — can approve writes/commands |
| `gemini` | native auto mode — writes files without asking | **no** |
| `junie` | skip-permissions + auto — approves everything | **no** |
| `opencode` | maps to `--auto` — approves everything | **no** |
| `capy` | `-p` ignored entirely — full disk access on paired dock | **no** — never, regardless of flags |

All 7 engines **fail closed** on unknown `-p` values (e.g., `-p read-olny` hard-errors with the valid list). For read-only lanes outside `codex`/`devin`, pass `-p read-only` explicitly. `capy` explicitly **refuses** `-p read-only`, `-p plan`, and `-p ask` because it ignores `-p` and always writes with full disk access — pass `-p auto` or `-p dangerous` to acknowledge write capability.

## 4. Core orchestration rules

- **Privacy first**: never send proprietary/sensitive code, secrets, or unreleased product details to `capy` or `opencode` free lanes. Strip credentials from every brief regardless of engine; use subscription lanes (`claude`, `codex`, `devin`) for confidential work.
- **Isolation & briefs**: one worker = one unique tag, one git worktree, one artifact prefix. Put briefs in files (`-f`), open with an expert persona, forbid push/publish/spend, and include concrete gate commands. Write lanes specify the exact report path; answer-in-text lanes (`-p read-only`, `codex`/`devin` `-p auto`) return the full report as final text (`wave-launch` saves it with `report_source=final-answer`).
- **Completion & progress**: a worker is finished only when `rc=0`, export JSON exists/parses with normal `stopReason` and no `isError`, report is non-empty, and worktree state matches the brief. Runner logs stay buffered at `-v 0`; judge progress via `git status` or set `-v 1|2` (`*_VERBOSITY=2`) when diagnosing.
- **Cancellation**: touch `<export>.cancel` (or `$SUBAGENT_CANCEL_FILE`) for portable cooperative cancel on any platform — clients emit a partial export (`interrupted: true, stopReason: "cancelled"`). Treat partial exports as incomplete. Killing a `capy` client does **not** stop its remote cloud thread.
- **Routing & independence**: query `scripts/quota-summary.py --refresh` and `<engine>-runner.sh models` before waves. Blind second reviews require **different vendor families** (two sessions or hosts of one family add capacity, not independence). Keep Devin free `swe-2-1-max` to **1 concurrent lane** (`ACP -32010` is a hidden throttle separate from daily/weekly quota). Calibrate new models on a small known-defect sample before trusting them for production reviews.

## 5. References (load on demand)

- [references/orchestration.md](references/orchestration.md) — full wave lifecycle, stall diagnosis, persistent sessions, blind review protocol, pacing, mid-wave quota exhaustion runbook, parallel merge discipline, hygiene, and optional `agent-telemetry` integration.
- Per-engine adapter field notes: `references/adapter-<engine>.md` (`claude`, `codex`, `devin`, `gemini`, `junie`, `capy`, `opencode`).
- Per-engine wire protocols & exact flag/permission mappings: `references/<engine>-commands.md`.
