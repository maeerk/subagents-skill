# codex adapter

Transport: `codex app-server` JSON-RPC 2.0 (`scripts/codex-client.py`). Models: LIVE catalog via `model/list` — query at routing time, ids drift.

## Specifics
- auth: `~/.codex` subscription zero-config; `CODEX_API_KEY`/`OPENAI_API_KEY` fallback
- effort validated live (`low|medium|high|xhigh|max`; some models expose `ultra` — skip)
- permission: `agent-full-access` (danger-full-access+never) default; `workspace-write|agent|read-only|plan`
- ephemeral = `ephemeral:true` zero-disk thread; SIGINT sends `turn/interrupt`
- deletion: `thread/delete` permanent, `codex delete --force` fallback
- `--process-model in-process|daemon` — daemon shares the warm background server

## Field notes
- one `-E max` large-repo audit ≈ 10% of a Go window; 6 parallel died with nothing — ≤2 heavy jobs, measure first
- effort guide: max=subtle correctness audits, xhigh=exact-text/narrow re-review, high=routine triage
- `-p read-only` can't write or run tsx (IPC EPERM) — require report as stdout
- redirect stderr separately: usage-limit errors hide there while stdout truncates
- false positives happen — verify claimed defects before acting
