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

Seven CLI subagent lanes behind one zero-dependency Python 3.9+ contract, with standalone parallel wave launching and orchestration guardrails. This is orchestrated parallel execution, not autonomous peer collaboration: workers do not talk to each other; the orchestrator owns isolation, supervision, review, and merging.

## 1. Unified single-worker interface

Runners live at `scripts/<engine>-runner.sh` (`.ps1` on Windows), relative to this skill directory, where `<engine>` ∈ `claude|codex|devin|gemini|junie|capy|opencode`. Always pass prompts via stdin (`-`) or `-f file` so Markdown is shell-safe.

```bash
R=scripts/<engine>-runner.sh

# Ephemeral one-shot (isolated, auto-cleaned — default for one-shot work)
"$R" ephemeral -m <model> -E <effort> -p <perm> -C /path/wt -f brief.md --export=/tmp/exp.json

# Persistent multi-turn (MUST clean up when done)
"$R" new -p <perm> "implement X" && "$R" continue -p <perm> "add tests"
"$R" run -p <perm> --tag worker-a "task" && "$R" continue -p <perm> --tag worker-a "next"
"$R" cleanup [--tag t | <id> | --all]   # managed sessions only; never interactive ones
"$R" reset                               # detach pin, keep session

# Introspection (uniform routing surface)
"$R" status [--json]                     # auth, version, readiness
"$R" quota --json                        # zero-cost quota windows
"$R" models                              # live on codex/devin/gemini/junie/opencode; static on claude
```

**Unified flags**: `-m model` (`model[effort]` on most) · `-E low|medium|high|xhigh|max` · `-p <perm>` · normalized `--security-profile/--security-execution/--security-json` (mutually exclusive with explicit `-p`; every run needs one of the two, including `continue`) · `-t tag` · `-f file` · `-C cwd` · `-v 0-3` · `--json` · `--export[=path]` · `-` stdin.
**Exceptions**: `devin` rejects `-E` (effort is embedded in the model ID); `capy` accepts `--timeout SEC` in long form only.

**Session semantics**: *ephemeral* runs delete their managed session on completion or cancellation; *persistent* runs pin a session ID per canonical cwd+tag in `~/.cache/<engine>-subagent/sessions/` with a per-pin lock.

## 2. Parallel waves, quota routing & supervision

Check live quotas or get ranked lane recommendations before launching a wave (zero token cost):

```bash
python3 scripts/quota-summary.py --refresh          # add --json for routing scripts
python3 scripts/quota-summary.py --recommend --size medium [--require read-only|write] [--proprietary] [--json]
```

`--recommend` ranks free lanes first, then subscription lanes by bottleneck headroom, and unknown/unreachable quota lanes last (`quota unknown`, including cached readings whose window has already reset). Readings over an hour old state their age. A used-up window excludes a lane, except `devin`, which is listed last because its free `swe` models may still work. It excludes `capy` on `--require read-only`, excludes `capy`/`opencode` free lanes on `--proprietary`, flags `swe-2-1-max`'s 1-lane throttle, and treats `junie-lite`'s free promotional period as deadline `2026-12-31` until rechecked.

Launch detached parallel workers and supervise them with `scripts/wave-launch` (`scripts/wave-launch.ps1` on Windows) and `scripts/wave-status`:

```bash
scripts/wave-launch --engine claude --model sonnet --effort high \
  --worktree /path/wt --tag lane-a --brief /tmp/lane-a.brief.md \
  --permission accept-edits \
  --timeout 5400

# Wait for the first finisher or all lanes (read-only; stalls are announced on stderr, never auto-killed;
# a tag that was never launched exits 2,
# and a capy lane whose local process died without a result exits 3)
scripts/wave-launch --wait-any lane-a lane-b --stall-minutes 10
scripts/wave-launch --wait-all lane-a lane-b --json
scripts/wave-status --stall-minutes 10 --json
```

`wave-launch` is **standalone by default** (`closeout=standalone` in the `.done` sentinel) — it stages artifacts under `${SUBAGENTS_STAGE_DIR:-/tmp}`, requires an explicit security choice, uses an atomic same-tag dispatch lock plus write-ahead lifecycle journal, runs detached with closed stdin, enforces an optional cancel-file-first watchdog timeout, extracts final-answer reports for answer-in-text lanes, and detects quota refusal (`rc=75` → `quota_refused=yes`). If the optional companion `agent-telemetry` skill is installed, pass `--telemetry` (or supply `--context`) to record runs automatically; see [references/orchestration.md](references/orchestration.md).

## 3. Security profiles, provider permissions, and threat model

A provider permission mode is not a security guarantee. It is only one possible enforcement mechanism. The execution layer normalizes security as independent dimensions:

- write access (`none`, `workspace`, `unrestricted`)
- filesystem read scope (`worktree`, `unrestricted`)
- network access (`disabled`, `unrestricted`)
- secrets access (`none`, `inherited`)
- command execution (`none`, `sandboxed`, `unrestricted`)

Normalized profiles:

| profile | meaning |
|---|---|
| `read-only` | no writes to the assigned workspace; read/network/secrets/execution are not automatically confined |
| `workspace-write` | writes limited to the assigned workspace |
| `strict-review` | no writes, worktree-only reads, network disabled, no inherited secrets, and `execution=none` unless explicitly relaxed |
| `unrestricted` | explicit broad/write-capable execution with no isolation claim |

Use them through execution adapters or `wave-launch`:

```bash
scripts/wave-launch ... --security-profile read-only
scripts/wave-launch ... --security-profile strict-review --security-execution none
# or deliberately choose provider-specific legacy behavior:
scripts/wave-launch ... --permission accept-edits
```

**No entry point has a permission default.** Runners and `wave-launch` need `-p MODE` / `--permission MODE` (provider-native, not translated) or `--security-profile` / `--security-json` on every run, never both. A runner also accepts its engine's permission env var (`CLAUDE_SUBAGENT_PERMISSION_MODE`, `CODEX_PERMISSION_MODE`, `DEVIN_PERMISSION_MODE`, `GEMINI_SUBAGENT_PERMISSION_MODE`, `JUNIE_SUBAGENT_PERM`), which a profile overrides. `wave-launch` preflights a profile before any worker process or remote thread is created. `--security-json` may only tighten a profile.

Exports include a `security` object with the native translation plus per-dimension evidence (`provider_enforced`, `declared`, `best_effort`, `unsupported`). `provider_enforced` means the provider mediated the operation, not an independent OS/VM/container boundary. `declared` means your isolation manifest says so and nothing here checked it. A git worktree is checkout isolation only.

**Isolation manifest.** `SUBAGENTS_ISOLATION_MANIFEST` names a v1 `subagents-external-isolation` JSON document. Its `workspaceRoot` must be absolute, contain the lane cwd and not contain `$HOME`. `networkAccess: disabled` has to exclude the model provider's endpoint, and `secretsAccess: none` the CLI's own login, or no CLI can run. `strict-review` always requires a manifest; you remain responsible for enforcing it. Capy never satisfies `strict-review`.

**Command execution (shell)** is its own setting, `--security-execution none|sandboxed|unrestricted|any`:

- `sandboxed` needs a manifest with `execution: sandboxed` **and** a passing probe: the runner tries to create a file in `$HOME` and must be refused. Start the runner inside the sandbox. A container with a writable `$HOME` fails the probe, so mount it read-only.
- When it passes, the engine gets a mode that can run commands, with writes confined by your sandbox: claude keeps `--restricted` and adds Bash; devin, gemini, junie and opencode run in their full mode.
- `unrestricted` shell on a write-limited profile needs the same sandbox.
- Live-checked `2026-12-26` under macOS `sandbox-exec`: claude, devin, junie and opencode ran a command, and devin, junie and opencode were refused a `$HOME` write (claude's was not tried; gemini was out of quota). The sandbox has to leave writable the CLI's own state folders (such as `~/.devin`, `~/.config/devin`, `~/.local/share/devin`), temp folders, and here also `~/Library` and `~/.cache`.
- Without a sandbox, claude has no shell under `read-only` or `workspace-write`. An implementer that has to run tests needs a sandbox or `--permission`.

Conservative profile support matrix (dynamic probe: `python3 scripts/security_policy.py capabilities --json`; Claude depends on its installed `--restricted` support):

| engine | read-only, no external boundary | workspace-write, no external boundary | strict-review + valid external boundary |
|---|---|---|---|
| claude | yes, provider-enforced when `--restricted` is present | yes when `--restricted` is present, without a shell | yes |
| codex | yes, provider-enforced | yes, provider-enforced | yes |
| devin | yes, provider-enforced | no without an external write boundary | yes |
| gemini | yes, provider-enforced | no without an external write boundary | yes |
| junie | yes, provider-enforced | no without an external write boundary | yes |
| opencode | yes, provider-enforced | no without an external write boundary | yes |
| capy | no | no | no |

A valid external boundary declaring `execution=none` is why Codex can satisfy strict-review even though Codex's own read-only sandbox still permits read-only shell execution: the integrator is asserting that the outside boundary blocks command execution. If that assertion is false, the manifest must not be used.

Legacy `-p auto` write-probe evidence (`2026-12-25`, host/provider versions of that date; re-probe after upgrades):

| engine | `-p auto` in practice | write protection at `-p auto`? |
|---|---|---|
| `codex` | read-only sandbox, provider-enforced | yes — writes blocked in the probe |
| `devin` | ACP `ask` mode; permission prompts auto-reject headless | yes — effectively write-protected |
| `claude` | classifier-mediated auto-approval | no — can approve writes/commands |
| `gemini` | native auto mode — writes files without asking | no |
| `junie` | skip-permissions + auto — approves everything | no |
| `opencode` | maps to `--auto` — approves everything | no |
| `capy` | `-p` ignored entirely — full disk access on paired dock | no — never, regardless of flags |

This matrix is only about write protection. It does **not** establish worktree-only reads, secrets safety, network isolation, or safety for hostile/untrusted input. All 7 engines fail closed on unknown or empty `-p` values. `capy` explicitly refuses read-only-like legacy modes because it cannot honor them; only explicit write-capable legacy modes or the explicit normalized `unrestricted` profile are accepted.

## 4. Core orchestration rules

- **Privacy first**: never send proprietary/sensitive code, secrets, or unreleased product details to `capy` or `opencode` free lanes. Strip credentials from every brief regardless of engine; use subscription lanes (`claude`, `codex`, `devin`) for confidential work.
- **Isolation & briefs**: one worker = one unique tag, one git worktree, one artifact prefix; active/uncertain same-tag dispatches are refused rather than clobbering shared report/meta files. A worktree is merge isolation, not a security boundary — choose a normalized profile and, for untrusted input, an external sandbox. Put briefs in files (`-f`), open with an expert persona, forbid push/publish/spend, and include concrete gate commands. Write lanes specify the exact report path; answer-in-text lanes (`-p read-only`, normalized `--security-profile read-only`, `codex`/`devin` `-p auto`) return the full report as final text (`wave-launch` saves it with `report_source=final-answer`).
- **Completion & progress**: a worker is finished only when `rc=0`, export JSON exists/parses with normal `stopReason` and no `isError`, report is non-empty, and worktree state matches the brief. `wave-launch` runs lanes at verbosity 1 so tool calls reach the log; bare runners stay silent at `-v 0`. Judge progress via `git status`, and set `*_VERBOSITY=2` when diagnosing.
- **Cancellation**: touch `<export>.cancel` (or `$SUBAGENT_CANCEL_FILE`) for portable cooperative cancel on any platform — clients emit a partial export (`interrupted: true, stopReason: "cancelled"`). A capy lane whose thread is not `idle`/`archived` keeps its tag lock: release it with `scripts/wave-lifecycle release --stage-dir <dir> --tag <tag>` once you know the thread is gone. Exports/sentinels distinguish `cancellation_confirmed` from `cancellation_failed` and execution `stopped` from `unknown`; treat partial exports as incomplete. Killing a `capy` client does **not** stop its remote cloud thread, and local observer exit is never remote termination proof.
- **Routing & independence**: query `scripts/quota-summary.py --refresh` and `<engine>-runner.sh models` before waves. Router security output is advisory metadata only — adapters enforce or reject at execution. Blind second reviews require **different vendor families** (two sessions or hosts of one family add capacity, not independence). Keep Devin free `swe-2-1-max` to **1 concurrent lane** (`ACP -32010` is a hidden throttle separate from daily/weekly quota). Calibrate new models on a small known-defect sample before trusting them for production reviews.

## 5. References (load on demand)

- [references/orchestration.md](references/orchestration.md) — full wave lifecycle, stall diagnosis, persistent sessions, blind review protocol, pacing, mid-wave quota exhaustion runbook, parallel merge discipline, hygiene, and optional `agent-telemetry` integration.
- Per-engine adapter field notes: `references/adapter-<engine>.md` (`claude`, `codex`, `devin`, `gemini`, `junie`, `capy`, `opencode`).
- Per-engine wire protocols & exact flag/permission mappings: `references/<engine>-commands.md`.
