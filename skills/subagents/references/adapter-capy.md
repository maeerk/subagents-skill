# capy adapter

Transport: capy cloud REST + SSE (`scripts/capy-client.py`, zero dependencies). Threads are durable cloud entities executing on the machine's paired dock device — unlike every other provider there is no local agent process.

## Specifics
- cancellation on every platform: touch `<export>.cancel` (or set `SUBAGENT_CANCEL_FILE`) — the client writes a partial export (`interrupted: true`) and exits; the unix-only alternative is SIGTERM, and wave-launch's watchdog does cancel-file first then signal
- auth: `CAPY_API_KEY` env (capy.ai → Settings → API). Device/project pinned by `capy-client.py setup` into `~/.config/capy-subagent/config.json`
- requires: `capy dock` installed and paired on the machine; the workspace folder must be in the dock's linked dirs (`capy dock dirs add <path>`)
- workspace mapping: projectless threads run in scratch worktrees at `~/.capy/worktrees/jam_<threadid>`; `linked` mode requires a capy project and is unused. Device agents hold full user fs permissions (verified live) — the client prepends a WORKING DIRECTORY routing header to every brief pointing at the real `-C` worktree, so cwd-local briefs apply unchanged
- ephemeral = create thread → stream `until=run` → export → archive thread. Persistent = pinned threadId in `~/.cache/capy-subagent/sessions/`, messaged across turns
- deletion safety: cleanup archives only exact thread ids present in `managed_sessions.list`; threads are never hard-deleted
- effort maps to capy `reasoningMode` (low→xhigh/max); `-p read-only|readonly|plan|ask|dontAsk` are **explicitly refused** (and unknown or empty `-p` values hard-error) because capy threads always run with full disk access on the paired dock — pass `-p auto` or `-p dangerous` to acknowledge write capability
- quota: credit-balance metered, not window-percentage. `capy quota` emits the normalized contract (balance in `credits`, monthly window best-effort)
- normalized security: only explicit `unrestricted` is supportable; `read-only`, `workspace-write`, and `strict-review` fail closed because execution is remote/full-access. With `SUBAGENT_DISPATCH_ID` (set by `wave-launch`) the thread-create `requestId` and first-message `clientKey` are deterministic UUIDv5 values recorded in export/pin metadata; ad-hoc direct calls still use random UUIDs

## Lanes
- **particle/particle-1**: free, unlimited, 1M context — the fleet's only non-windowed lane. No ZDR: never put sensitive code through it
- cheap catalog (Hy4-Flash $0.07/M in, DeepSeek/MiMo flashes ~$0.14/M) bill to credit balance — near-free for bulk mechanical work
- own subscriptions (ChatGPT/Copilot/SuperGrok) and API keys run at zero capy markup on every plan incl. Free
- free-with-ads models (GLM/DeepSeek `-ads`) are app-gated — API turns fail by design. Do not route them

## Field notes
- threads survive client disconnects entirely — the run is cloud-side; the stream is just a viewer. A killed client loses nothing: re-attach with the thread id
- cost telemetry: thread.usage credits are the measured dollar cost; token totals come from `/usage/series` per thread, best-effort — honest absence when the series shape doesn't yield them
- first-class telemetry: Usage API gives org windowed spend + per-thread token totals — the best usage surface in the fleet
- verified live 2026-12-12: particle-1 accepts API turns at $0.00; device execution real (file writes verified); `/docks` answers 403 DocksDisabled even after pairing (endpoint is not the device-thread path — ignore it); absolute-path editing works from scratch worktrees

## Post-review corrections (particle-1 cold review F1/F2, fixed same-day)

- unified flags hold on capy too: `-t` is tag, `-v` is verbosity 0-3 (env `CAPY_SUBAGENT_VERBOSITY`); stream timeout is `--timeout SEC` long-form only (default 7200s — **seconds**, fleet-uniform since the units unification; it was minutes before)
- **interruption semantics**: SIGTERM/SIGINT produces a graceful partial export (`interrupted: true, stopReason: cancelled, isError: true`, exit 143) — but **the cloud thread does not stop merely because the local observer exited**. The export is telemetry-only; the remote agent may keep working and consuming resources. Termination metadata therefore uses the final thread status: `idle`/`archived` can confirm cancellation, while `running`/unknown is `cancellation_failed` with remote execution `running`/`unknown`. After killing a capy lane, archive the orphaned thread once it settles (the explicit remote-stop mechanism). Conversely: the client dying never loses the work itself — re-attach via the thread id if the run mattered
- multi-turn lifecycle complete: `run` upserts (continue-or-create) by cwd+tag pin; `cleanup` takes an exact thread id, `--tag`, `-C`, or `--all`
- usage-series lag measured at ~5+ minutes live: immediate exports often carry null tokens; cost is exact (0.0 free lane) but token backfill is a known design gap

## Premature-settle bug (found and fixed 2026-12-12)
- Symptom: ephemeral runs ended after 25 s to 5 min with `stopReason: settled`, no report, thread status `working`/`waiting` in the export. 3 of 8 review lanes lost this way.
- Cause: the SSE stream closes while a long shell tool is running (thread status `waiting`), and the old client treated any stream close as completion, then archived the thread immediately, killing the agent mid-task.
- Fix in `capy-client.py` `stream_run`: re-attach from the saved cursor until `GET /threads/{id}` reports `idle` (confirmed twice, 3 s apart), `needsYou`, `archived` or the deadline. Export records `reattaches`, `incomplete`, `needsInput`; incomplete or needs-input exits non-zero and sets `isError`. Verified live: a 140 s + 60 s tool task finished with 36 re-attaches.
- Check for any Capy run: `provider_meta.status` must be `idle` and the report file must exist.
