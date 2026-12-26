# gptme-session-records

The session record ledger, analytics, grading and run-loop operations that used
to live in [gptme-sessions](../gptme-sessions/README.md). gptme-sessions keeps
the transcript reader (discover, read, search, index); this package holds
`SessionRecord`/`SessionStore`, signal extraction, judging, cost attribution
and the record CLI commands (gptme/gptme-contrib#3328).

The modules keep their old import paths: `gptme_sessions.store`,
`gptme_sessions.record`, `python -m gptme_sessions.journal_path` and the rest
resolve to the same module objects in `gptme_session_records`.

## Versions and uv workspaces

Release it together with gptme-sessions. It uses some of the reader's private
(underscore) names, so it accepts only the gptme-sessions minor version it was
written for (`<0.4`). Renaming or removing one of those names needs a new
gptme-sessions minor version, and a new bound here.

In a uv workspace that links this package or gptme-sessions, tell uv where
gptme-usage comes from. It is not on PyPI, and `uv lock` resolves the `cost`
extra even when nothing asks for it. In the workspace root's `pyproject.toml`:

```toml
[tool.uv.sources]
# if packages/gptme-usage is linked too:
gptme-usage = { workspace = true }
# if it is not:
# gptme-usage = { git = "https://github.com/gptme/gptme-contrib", subdirectory = "packages/gptme-usage" }
```

## Install

```bash
# Into the environment that already has gptme-sessions (the package ships no
# console script of its own, so `uv tool install` does not apply):
uv pip install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-session-records"
```

## Logging after the split

Moved modules use the `gptme_session_records` logger hierarchy, including when
imported through a legacy `gptme_sessions` alias. For example, configure
`logging.getLogger("gptme_session_records.post_session")` for post-session
messages, or `logging.getLogger("gptme_session_records")` for all record modules.
A level or handler attached only to `gptme_sessions` no longer controls those
messages; keep it too if you also want transcript-reader logging. The import
aliases preserve module identity, not the old logger names.

Tests live in `packages/gptme-sessions/tests` and this package's `tests/`.
The wheel-install tests build packages and resolve third-party dependencies.
They skip when uv explicitly disables the network or reports a transport
failure; package build, import and dependency-declaration errors still fail.
