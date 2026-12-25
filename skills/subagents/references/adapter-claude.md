# claude adapter

Transport: native `claude -p` stream-json (`scripts/claude-client.py`). Models: haiku/sonnet/opus — catalog is genuinely 3 aliases, hence static-curated.

## Specifics
- auth: active claude.ai OAuth/keychain; `ANTHROPIC_API_KEY` fallback. Never pass `--bare` (skips keychain)
- permission modes: `bypass|acceptEdits|auto|dontAsk|manual|plan` (+ devin/codex aliases)
- ephemeral = `--no-session-persistence`, artifact removal per ephemeral UUID
- deletion safety: cleanup refuses unmanaged UUIDs; `claude purge`/`rm` deliberately unused (too broad / keeps transcripts)
- `quota --refresh` is zero-cost: `/usage` executes client-side (verified 0 tokens); haiku fallback if format breaks

## Field notes
- same family as a claude orchestrator — weak independence as reviewer; use for cheap mechanical jobs when the weekly window is healthy
- windows: `five_hour` + `seven_day`; the weekly is the scarce one
