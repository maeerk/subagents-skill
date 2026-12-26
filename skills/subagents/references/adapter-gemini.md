# gemini adapter

Transport: `agy acp` JSON-RPC (`scripts/gemini-acp-client.py`). Models: LIVE account-specific via `agy models` — includes claude-opus/sonnet-5.5 shared-pool lanes.

## Specifics
- auth: local agy login; `agy acp --login` once if needed; `GEMINI_API_KEY` fallback
- composite ids (`gemini-4-neon-high`); `max`→`xhigh` mapping when no max variant; fallback `gemini-4-carbon-medium`
- permission `auto` = native auto mode (writes files without asking — use explicit `-p read-only` or normalized `--security-profile read-only` when write protection is required; this does not by itself establish untrusted-input isolation)
- deletion: agy 1.5.x lacks ACP session/delete — exact-ID `agy conversations clean --yes <id>` for managed sessions only, brain/<id> removed
- persistent resume uses `session/resume` (no transcript replay); flags: `--process-per-session`, `--add-dir`, `--sandbox`

## Field notes
- separate pools on one host: gemini windows AND claude-gpt windows — extra capacity, not independence
- high fresh-token appetite — strong lens, watch token/window burn
- `--model` on raw agy CLI takes DISPLAY names not slugs — the client handles translation
- **Quota refusal** arrives as ordinary answer text with `end_turn`. The client turns a turn that ends on `⚠ Individual quota reached.` into exit `75` with `isError: true` (seen live `2026-12-26`).
