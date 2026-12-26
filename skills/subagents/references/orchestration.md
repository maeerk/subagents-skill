# Subagent orchestration playbook

Detailed multi-worker workflow guidance for the `subagents` skill. This is orchestrated parallel execution, not autonomous peer collaboration: workers do not communicate or negotiate with one another; the orchestrator supplies isolation, briefs, supervision, review, and merging. Single-worker CLI flags, provider defaults, normalized security profiles, and the write-protection matrix live in [../SKILL.md](../SKILL.md); per-engine wire protocols live in `references/<engine>-commands.md`.

## 1. Wave execution & completion lifecycle

Use `scripts/wave-launch` (`scripts/wave-launch.ps1` on Windows) for parallel detached workers — never hand-rolled launch boilerplate:

```bash
scripts/wave-launch --engine claude --model sonnet --effort high \
  --worktree /path/to/wt --tag lane-a --brief /tmp/lane-a.brief.md \
  --permission accept-edits \
  --timeout 5400

# For a normalized write-protected review lane instead:
# scripts/wave-launch ... --security-profile read-only
```

`wave-launch` runs **standalone by default** (no telemetry dependency). It requires an explicit security choice (`--security-profile/--security-json` or legacy `--permission`; never both), preflights normalized security before launch, creates a unique run id (`r-<timestamp>-<hex>`), writes a per-launch closeout script, launches the worker detached with closed stdin, enforces an optional cancel-file-first watchdog timeout, extracts the final answer if an answer-in-text worker succeeds without writing a report file, and writes a `.done` sentinel containing:

```text
rid=... tag=... rc=... closeout=standalone timeout_hit=no quota_refused=no
export=... report=... report_source=worker|final-answer|none log=...
cancellation=not_requested|cancellation_confirmed|cancellation_failed
execution_state=running|stopped|unknown remote_status=...
execution_scope=local|remote local_observer_exited=yes
```

Why this shape matters:
- One worker = one unique filesystem-safe tag, one run id, **one git worktree**, and one artifact prefix (`/tmp/subagent-<tag>-<rid>.*` or `$TMPDIR` / `%TEMP%`).
- The launcher first creates `subagent-<tag>.lock/journal.json`, a write-ahead lifecycle journal (`prepared` → `launched` → `running` → `completed`) with closeout/runner PIDs and artifact paths. Metadata and the wave index are written before spawning where possible.
- An active or uncertain same-tag launch exits 2 before spawning a duplicate worker. A retry of a dispatch that crashed while still `prepared` reuses its original standalone rid, which also lets Capy derive stable idempotency keys; telemetry mode uses a fresh externally allocated telemetry id because no provider execution could have started. A completed lane never silently reuses the id.
- The owning closeout releases the lock only after writing the terminal sentinel. PID liveness is best-effort (PID reuse is possible), so unknown state is conservative rather than automatically reusable.
- Stale artifacts for that tag/rid are cleared before launch, so a missing, stale, or unparseable export is a real instrumentation failure — never evidence of a successful empty run.
- `--dry-run` prints the generated closeout script path without launching the worker.
- Do not hand-background raw `*-runner.sh` processes without a closeout script and sentinel.

### Brief contract

Put every brief in a file (`-f` / `--brief`) and include:
1. **Expert persona**: open by defining the role and domain lens (e.g., principal security auditor, staff systems engineer, accessibility reviewer) so the worker anchors on the right standards and failure modes.
2. **Standing rules**: no `git push`, no publishing, no paid spend, no editing outside the assigned worktree, strip credentials from prompts.
3. **Scope and declined list**: what to read first, exact edits or finding IDs, and an explicit list of files/areas *not* to touch.
4. **Verify-before-acting clause**: instruct workers to verify claimed findings against the code before changing anything; rejection with evidence is a valid outcome.
5. **Gate commands & output format**: required test/build commands (report exact counts as integers, never adjectives), plus report instructions:
   - **Write lanes**: name the exact report path (`/tmp/subagent-<tag>.report.md`).
   - **Answer-in-text lanes** (`-p read-only`, `codex`/`devin` `-p auto`, or review-shaped `capy` runs): ask for the full report as the final assistant message and name *no* report file — a rejected write can terminate a headless turn (notably on `opencode`) before the final answer is produced. `wave-launch` saves the final text to the report path (`report_source=final-answer`).

### Wake-up, stall detection & completion criteria

After launching a wave, supervise lanes using `scripts/wave-launch --wait-any` / `--wait-all` (or `scripts/wave-status` directly):

```bash
scripts/wave-launch --wait-any lane-a lane-b --stall-minutes 10
scripts/wave-launch --wait-all lane-a lane-b --json
scripts/wave-status --stall-minutes 10          # running/stalled/done/quota_refused/orphaned/dead/stale/unknown
```

`wave-status` is strictly read-only: if a running lane shows no log or export growth for `--stall-minutes` (default `10`), it flags `stalled=yes` (`state=stalled`) and **never auto-kills or writes `.cancel`**. The wait modes announce each stall once on stderr and keep waiting. A tag that was never launched shows `state=unknown`, and waiting on one exits 2. A capy lane whose local process died without a result also shows `unknown`; a wait that ends on it exits 3. `orphaned` means a runner PID appears alive after its closeout supervisor died; `dead` means recorded local PIDs are gone before a terminal sentinel; `stale` means only non-active lifecycle artifacts remain. Cancel-file escalation remains an explicit operator decision.

`stalled=yes` means *quiet*, not *dead*: log growth comes from tool calls, so one long command or a long stretch of reasoning also trips it. `opencode` prints nothing until its run ends (its client kills a silent CLI after `OPENCODE_IDLE_SECONDS`, default 300), so its flag carries no signal. Check the worktree before acting.

A worker is complete **only when all four hold**:
1. The sentinel reports `rc=0`.
2. The export JSON exists, is fresh from this launch, parses cleanly, has a normal terminal `stopReason` for that engine (commonly `end_turn` or `completed`), and does not set `isError: true`.
3. The report artifact exists and is non-empty (on a write lane, `report_source=final-answer` means the worker skipped writing the report file — inspect why).
4. The worktree state matches the brief.

**Process disappearance is never completion.** Set hard timeouts appropriate to task size (heavy slices: 1–3 h; full sequential test suites: 20–30 min). A timeout means *stalled*, not finished: inspect the log, export, worktree, and session before deciding whether to continue, relaunch, or escalate.

### Cancellation & interruption semantics

Every client watches `<export>.cancel` (or `$SUBAGENT_CANCEL_FILE`) from turn start. Touching that file requests graceful cooperative cancellation on **every platform** (and is the only cancellation path for detached processes on Windows). On Unix, `wave-launch` touches `<export>.cancel` first, sends `SIGTERM`, waits 20 s, then sends `SIGKILL`.

Interrupted runs emit a partial export (`stopReason: "cancelled"`, `interrupted: true`, `isError: true`, exit 130/143). Treat partial exports as incomplete work, never finished output. Exports, journals, sentinels, and `wave-status --json` also expose structured termination state: cancellation (`not_requested`, live `cancel_requested`, `cancellation_confirmed`, `cancellation_failed`), execution (`running`, `stopped`, `unknown`), scope (`local`, `remote`), local-observer exit, and remote status where applicable.

- **Junie timeout quirk**: `junie-acp-client.py` defaults to a 600 s in-band timeout. `wave-launch --timeout SEC` passes `--timeout SEC` in-band to Junie and sets the outer watchdog to `SEC + 120`.
- **Capy cloud-thread quirk**: killing the local client writes a partial export, but **does not stop the remote cloud thread**. Local process disappearance is therefore never remote termination proof. The final Capy thread status (`idle`/`archived` versus `running`/unknown) decides whether cancellation is reported as confirmed or failed; when uncertain, the lane keeps its tag lock and a relaunch is refused until you run `scripts/wave-lifecycle release --stage-dir <dir> --tag <tag>`. Archive the orphaned thread once it settles — explicit archive/cleanup is currently the remote-stop mechanism — or re-attach by thread ID if the work mattered.
- **Capy idempotent dispatch**: when launched through `wave-launch`, `SUBAGENT_DISPATCH_ID` is the wave rid. Capy derives its thread-create `requestId` and first-message `clientKey` deterministically from that id, the working directory and the message, and records both in export/pin metadata. Direct ad-hoc calls without dispatch metadata still use random UUIDs.

## 2. Diagnosing stalled workers

`wave-launch` defaults each lane to verbosity `1`, which logs one line per tool call; a level you set yourself wins. Bare runners default to `0`, where the log stays empty until the final report. Use `git -C <wt> status --short` and `git -C <wt> log` for passive progress checks, or set the engine's variable (`CLAUDE_SUBAGENT_VERBOSITY=2`, `CODEX_VERBOSITY=2`, `DEVIN_VERBOSITY=2`, `GEMINI_SUBAGENT_VERBOSITY=2`, `JUNIE_VERBOSITY=2`, `CAPY_SUBAGENT_VERBOSITY=2`) before launching to add status/errors to the log at zero extra subagent token cost. Read the log only when diagnosing — polling it continuously wastes orchestrator context.

When a worker sits near 0 CPU with no worktree edits:
1. **Inspect the process tree**: `ps -fp <pid>` and `pgrep -P <pid> | xargs ps -fp` to distinguish an idle CLI from a stuck child command (tests, builds, `git` lock).
2. **Inspect open descriptors**: `lsof -p <pid>` — an open `TCP` socket (`ESTABLISHED`/`CLOSE_WAIT`) points to a hung API/ACP stream; a child waiting on stdin/pipe points to a blocked approval prompt under closed stdin.
3. **Check quota & artifacts**: run `scripts/quota-summary.py` (zero cost) to rule out throttling/exhaustion, check `git -C <wt> status` for partial edits, and inspect the runner log for buffered errors.
4. **Recover cleanly**: terminate the hung worker, confirm it exited, preserve any usable partial diff, and clean up its session before relaunching.

Common recovery actions:
- Transient "connection error, send a message to continue" → resume with `continue -t <tag>` and a short verify-state-and-finish prompt.
- ACP "authenticate failed/timed out" → confirm process exit, run `<engine>-runner.sh cleanup --tag <tag>`, then relaunch fresh.

## 3. Persistent / multi-turn sessions

Default to `ephemeral` for isolated one-shots. Use persistent sessions (`new`, `run`, `continue` with `--tag <tag>`) when follow-up turns benefit from retaining context (e.g., implement → address review feedback → re-run tests).

- Managed session IDs are pinned per canonical cwd + tag in `~/.cache/<engine>-subagent/sessions/` with a per-pin lock.
- Follow-up turns should send a short verify-state-and-continue prompt rather than restating the whole brief.
- Always run `<engine>-runner.sh cleanup --tag <tag>` once the work is accepted or abandoned; `cleanup` touches only managed sessions and never interactive user sessions.

## 4. Routing, privacy, and calibration

Choose lanes from live data, never stale memory:

```bash
python3 scripts/quota-summary.py --refresh --json
python3 scripts/quota-summary.py --recommend --size medium [--require read-only|write] [--proprietary] [--json]
scripts/<engine>-runner.sh models
```

`--recommend` treats a reading as unknown when its window has already reset, measures `gemini` on the Gemini pool only, and falls back from a capped Zen tier to `freeai` but never to `kilo` (configured, not operational). With `--require read-only` it emits normalized-security annotations (`recommendedSecurityProfile`, enforcement level/notes) and excludes engines that cannot satisfy the normalized profile, but this is routing advice only: `wave-launch`/adapter preflight is the enforcement boundary.

- **Privacy tiers (hard boundary)**: free/cloud routes have weaker confidentiality guarantees. `capy` threads execute via a cloud control plane, and `opencode` free Zen / BYOK upstream providers may retain or train on prompts. **Never send proprietary/sensitive code, secrets, or unreleased product details to `capy` or `opencode` free lanes.** Strip credentials from every brief regardless of engine. Use subscription lanes (`claude`, `codex`, `devin`) when confidentiality matters.
- **Vendor-family independence**: two sessions of one model family (or two hosts serving the same vendor family, such as Antigravity's Claude pool alongside a Claude subscription) add *capacity*, not *independence*. Independent review requires different vendor families.
- **Devin free `swe-*` concurrency cap**: `ACP -32010: Reached free model rate limit` is a hidden rolling throttle separate from Pro `daily`/`weekly` quota windows (those windows can still show healthy headroom). Keep `swe-2-1-max` to **1 concurrent lane**, avoid immediate parallel relaunches at the reset timestamp (observed to escalate cooldowns), and spread bulk work across other engines while waiting. Devin-hosted third-party vendor models are metered — confirm spend approval before using them.
- **Calibrate before trusting a new engine/model**: run a blind read-only task on 3–4 small files with known planted defects (plus a "say so if a file is clean" clause). Score real recall versus invented findings before routing production reviews to it. Re-calibrate when rotating free catalogs change.
- **Keep orchestrator context small**: read verdict headings and summary tables first (`grep -E '^## .*Verdict'`), then open only flagged finding sections.

## 5. Blind reviewers & auditors

- Run a **blind** second engine from a different vendor family on the same artifact; never show either reviewer the other's report. Agreement across independent engines is high signal; verify any single-engine finding directly against the code/artifact before acting.
- Give reviewers the exact commit SHA in a **frozen, detached worktree** (`git worktree add --detach <dir> <sha>`). Symlinking `node_modules` freezes source files only; use an immutable dependency copy for high-stakes audits.
- **Generated-artifact freshness gate**: before review, run a clean rebuild (not a warm incremental cache — for static sites or generated artifacts, run the full clean + generate path), and record the commit, artifact hash/mtime, and rebuild result in every reviewer brief.
- Enforce **severity discipline**: nits never block; request edits only for blocker/should-fix issues (every edit invalidates prior sign-off). Require a fixed verdict format (item + version + verdict, numbered findings with exact locations and replacements, summary table).
- Combine multiple audit lenses in one session (with separate verdict headings) when quota is tight; dedicate separate sessions only for highest-stakes lenses.
- After a fix pass, run a **narrow diff re-review** only on the changed hunks. Record final sign-offs only after the last fix pass.
- Note that read-only sandboxes (notably `codex -p read-only`) may block IPC sockets used by some test/build runners; ask for the report in stdout and run mechanical gates yourself.

## 6. Pacing & mid-wave quota exhaustion runbook

`scripts/quota-summary.py` computes a stateless per-day budget for long windows (`weekly`, `monthly`):
- `dailyBudgetPercent` = `remainingPercent ÷ max(daysToReset, 1)` — recomputed on every call; on the final day before reset, the full remainder is available.
- `pace` = `underused` / `on-pace` / `overspent` (10+ percentage points above or below an even burn to reset).

Short windows (`five_hour`, `daily`) are rate limits — `remainingPercent` is the whole story. Reserve ~25% of every scarce weekly/monthly window for the narrow re-reviews that fix rounds trigger, until the final day before reset.

Budget by observed job size: heavy `xhigh`/`max` large-repo audits consume a noticeable slice of a weekly/monthly window (typically ~6–10% on entry tiers), while narrow `high` re-reviews cost ~2–3%. Run at most 2 heavy (`xhigh`/`max`) jobs in parallel, measure the first pair, then size the rest. Batch small fixes before launching the next review round so mid-round edits do not invalidate snapshots.

### Mid-wave exhaustion runbook

1. **Stop launching immediately.** Do not start retry loops while original workers may still be running.
2. **Check live quota state**: `python3 scripts/quota-summary.py --refresh` and record remaining percentages and `resetAt` timestamps in your wave notes.
3. **Classify every lane** from the wave index (`$WAVE_INDEX`, default `/tmp/subagent-wave-index.tsv`): `complete`, `partial`, `empty`, or `still-running`. Confirm process exit before touching any lane.
4. **Close out and preserve partial work**: save usable diffs or commits, record produced artifacts, and clean up dead sessions. Never relaunch into a dirty worktree without a verify-state prompt.
5. **Wait for reset or explicit spend approval**: resume only after the meter confirms headroom past `resetAt` (or the user approves a paid fallback).
6. **Retry at most once automatically** per worker. The retry prompt must list what already exists, what to verify first, and what not to redo. If switching engines, pick one that preserves vendor-family independence.

## 7. Parallel worktrees without merge pain

- **One git worktree per worker** (`git worktree add -b <branch> ../<dir> <base>`). Never point two write workers at the same worktree. Remember that the worktree is only merge/checkout isolation: it does not confine filesystem reads, secrets, network access, or subprocesses. Use normalized security plus an external OS/VM/container boundary for untrusted input.
- **One disposable resource set per worker**: assign unique container names, temp dirs, and port blocks (e.g., 10 ports each). Workers must touch only their own processes/containers and clean them up at exit.
- **Single owner for shared code**: assign shared engine/schema/validator files to exactly one lane; instruct other lanes to report `DEFERRED` with a proposal rather than editing shared files concurrently.
- **Sequential merges**: merge one lane at a time into the integration branch, regenerate derived artifacts, and re-pin snapshot/characterization hashes after each merge.
- **Conflict resolution**: one appointed resolver (or the orchestrator) handles conflicts — never blind `ours`/`theirs`. After resolving, regenerate artifacts, run the affected gates, and re-review conflict hunks plus any semantically affected surfaces.
- **Full sequential gates**: run the full sequential test/build suite on the integration branch after merging, not just per-lane checks.

## 8. Hygiene

- Put "no push, no publish, no paid spend, no personal names/emails in prompts" in every brief.
- Clean up each session immediately after its report is saved, not in end-of-project sweeps.
- Remove finished worktrees, disposable containers, and scratch files only after inspection and merge.
- **zsh word-splitting caveat**: unquoted `$ids` is a single argument in zsh. When bulk-cleaning IDs, loop with `while read -r id` in bash or use `${=ids}` in zsh.

## 9. Optional `agent-telemetry` integration

`wave-launch` works standalone with zero telemetry dependencies. If you separately install the companion `agent-telemetry` skill (for anonymised execution/token/quota research and reporting):
- Pass `--telemetry` (or set `SUBAGENTS_TELEMETRY=1`), or simply supply `--context "publication-safe one-liner"` (auto-enables telemetry when `agent-telemetry` is found via `AGENT_TELEMETRY_RUNNER`, `PATH`, sibling `../../agent-telemetry/`, or `~/.agents/skills/agent-telemetry/`).
- Force standalone mode anytime with `--no-telemetry` or `SUBAGENTS_TELEMETRY=0`.
- When telemetry is active, `wave-launch` runs `begin` before launch, derives embedded effort for Devin, tags exit code `75` as `--quota-refused`, passes `--from-report` to `finish` (parsing the **last** fenced `json` block containing integer keys `testsPassed`, `testsFailed`, `buildsOk`, `buildsFailed`, or `interventions`), and falls back to `abandon` if no export was written.
- Close the loop after each wave by judging outcomes (`agent-telemetry judge --ids ... --accepted|--partial|--rejected`) and clearing pending runs (`agent-telemetry status`). For non-OpenCode quota refusals (such as Devin `-32010`), tag manually with `--quota-refused` instead of `--rejected`.
