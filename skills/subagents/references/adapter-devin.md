# devin adapter

Transport: `devin acp` JSON-RPC (`scripts/devin-acp-client.py`). Models: LIVE — `devin models` 1000+ lanes with pricing.

## Specifics
- auth: per-connection, never persists — `devin-browser` method silent ~1s when signed in; headless `DEVIN_API_KEY`. Never scrape sessions.db or use `devin -p`
- permission no default; `auto` (ACP `ask`, prompts auto-reject headless — verified `2026-12-25`); `accept-edits` approves `edit`-kind calls only; `read-only`/`readonly`/`plan`/`smart`/`dangerous`/`bypass`/`agent-full-access`; unknown `-p` values hard-error
- ephemeral auto-deletes via `session/delete` at turn end; persistent uses `session/load` + `session/close` unlock
- extras: `--agent-type summarizer|review|codemap`, `--cloud` (ignores model)
- quota: daily AND weekly windows + operational throttle — `quota --json` free (45s cache). The service omits a used-up window's percentage and sends only its reset time; the client reads that as 0% (seen `2026-12-25`). `quota-summary.py --recommend` then lists devin last instead of excluding it, since the free `swe-*` throttle is separate

## Field notes
- swe families FREE — the bulk-workhorse lanes; vendor models metered (ask owner once)
- `gpt-6-luna-xhigh` ≈$0.1/$0.5 per 1M = cheap extra codex-family lane when codex window spent (same family!)
- free lanes throttle under parallelism: **do not abuse `swe-*`** — run **1 `swe-2-1-max` at a time** (2 parallel runs hit the rolling bucket ~40m in), spread bulk work across `swe-2-1-high`/`medium` and other free lanes (`opencode`, `capy`, `junie`), and verify report file not exit code
- hidden rate limit: `ACP session/prompt error (-32010): Reached free model rate limit` is **separate from Pro `daily`/`weekly` quota windows** (`quota --json` can show 96% daily / 39% weekly left while `swe-*` is locked out for minutes to 15h+). Heavy multi-day streaks trigger long locks; relaunching immediately at reset escalates cooldowns (15m → 1h15m → instant trips). Stop launching `swe-*` on hit, respect the stated UTC reset, route elsewhere meanwhile, retry at most **one** lane after reset, and tag the abandoned rid with `--quota-refused` (not auto-tagged)
- "connection error" → `continue` verify-state prompt; "authenticate failed" → cleanup+relaunch fresh
