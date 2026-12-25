# adapter: opencode

- cancellation on every platform: touch `<export>.cancel` (or set `SUBAGENT_CANCEL_FILE`) — the client writes a partial export (`interrupted: true`) and exits; the unix-only alternative is SIGTERM, and wave-launch's watchdog does cancel-file first then signal
- transport: local subprocess `opencode run --format json` — JSONL event stream on stdout (step_start/text/reasoning/tool_use/step_finish)
- sessions: LOCAL sqlite in ~/.local/share/opencode — no cloud lifecycle; cleanup is pin hygiene only. continue via `--session <id>` (pinned per cwd+tag like the fleet)
- models: `opencode/<id>` — zen catalog at ~/.cache/opencode/models.json; **59 zero-cost entries in the stale cache, but only ~11 live ids as of 2026-12-13** — see availability note below (`deepseek-v4.1-flash-free`, `qwen4-max-free` 1M ctx, `kimi-k2.5-free`, `glm-5-free`, `muse-ember-1.1-free`, `hy4-flash-free` zero-retention claim, …). Catalog ROTATES — never hardcode beyond the default; `opencode-client.py models` lists current zero-cost ids
- default model: `opencode/deepseek-v4.1-flash-free` (positive external benchmark evidence)
- effort: `-E` passes to `--variant`; free models may ignore it — treat as best-effort hint, honest telemetry caveat
- permission: `-p read-only|readonly|plan|ask` omit `--auto` (edit/exec approvals cannot trigger headless); known write modes (`auto`, `smart`, `accept-edits`, `workspace-write`, `code`, `dangerous`, `bypass`, `agent-full-access`, `full-access`) pass `--auto`; unknown `-p` values hard-error with the valid list (verified `2026-12-25`)
- telemetry: immediate per-step tokens (input/output/reasoning/cache.read/cache.write) + cost in step_finish — NO lag (contrast capy). cache-vs-input inclusion unverified; adapter assumes additive-input, documented inference
- privacy: same class as capy free lanes — rotating provider terms, mostly may-train; hy4-flash-free claims zero retention. Nonsensitive mechanical work only
- verified live 2026-12-12: file read+write execution, exact-reply compliance, 38k tokens for trivial review, $0.00, ~16-40s wall

## Live catalog, silent hangs, calibration (found and fixed 2026-12-13)
- The "59 zero-cost models" claim came from the cached `~/.cache/opencode/models.json`, which is stale. The live list is `opencode models opencode` (11 ids on 2026-12-13). Cached ids not in the live list answer `Unexpected server error`. `opencode-client.py models` now intersects the cache with the live list.
- Some live ids accept a request and never answer (deepseek-v4.1-flash-free, hy4-flash-free, big-pickle, mimo-v2.6-flash-free, tidepool-alpha-free on 2026-12-13): one lane sat 29 min with zero events. The client now runs opencode with stdin closed and kills it after `OPENCODE_IDLE_SECONDS` (default 300) of silence; error events are reported with their message.
- Calibration (blind review of 4 sample files with 4 planted defects): muse-ember-1.1-free 3/4 in 55 s, 5 findings, no clear false positives; iceman-free 3/4 in 275 s, 5 findings, all real; flint-v1.1-free 2/4 in 545 s but 12 findings with about 4 pedantic false positives (verify before acting); nemotron-3.5-lightning-free 1/4 and declared defective files sound (do not use as reviewer); subq-savant-1.4-free ran 43 min and ended `length` with no report; nemotron-3.5-super-vl-free errored. The two best reviewers each found real defects that paid-family review rounds had missed.
- Re-run the calibration when the catalog changes; probe liveness first with a one-word prompt.

## Free usage cap (found 2026-12-13): the "unlimited" claim is wrong
- The zen gateway has an unpublished free-tier usage cap. After about 9 large review runs (about 1M tokens each) plus calibration, every free model answers HTTP 429 `FreeUsageLimitError: Free usage limit reached` with no reset time. The CLI retries that refusal silently for minutes and prints nothing on stdout, which looks exactly like a hung model (the 300 s watchdog only masked the cause).
- `opencode-client.py` now sends a 1-token preflight to the gateway before every run and fails fast with the real message; `opencode-client.py quota` reports `available:false, limitReached:true`. Skip with `OPENCODE_SKIP_PREFLIGHT=1`.
- Plan: spend the free allowance on narrow, high-value reviews (one scope per model), not on parallel full-module sweeps. Reasoning models read about 1M tokens per module-scale review.
- BYOK routes: `freeai/auto/*:free` — meta-router with automatic free-tier fallback, verified agent loop 2026-12-12; prefer it over direct zen ids when availability resilience matters more than model specificity
- BYOK free-route guidance: treat `freeai/auto/coding:free` and `freeai/auto/reasoning:free` as triage, draft, or small verified-slice lanes until calibrated on your own codebase; avoid uncalibrated free aggregator aliases for high-stakes reviews. Validate `-m` strings for trailing whitespace or typos.
