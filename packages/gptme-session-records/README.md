# gptme-session-records

The session record ledger, analytics, grading and run-loop operations that used
to live in [gptme-sessions](../gptme-sessions/README.md). gptme-sessions keeps
the transcript reader (discover, read, search, index); this package holds
`SessionRecord`/`SessionStore`, signal extraction, judging, cost attribution
and the record CLI commands (gptme/gptme-contrib#3328).

The modules keep their old import paths: `gptme_sessions.store`,
`gptme_sessions.record`, `python -m gptme_sessions.journal_path` and the rest
resolve to the same module objects in `gptme_session_records`.

## Install

```bash
# Into the environment that already has gptme-sessions (the package ships no
# console script of its own, so `uv tool install` does not apply):
uv pip install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-session-records"
```

Tests live in `packages/gptme-sessions/tests` for now.
