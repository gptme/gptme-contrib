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

## Regrade after pruning

`gptme-sessions regrade` re-extracts signals from available transcripts. If a
record has no transcript path or its file is gone, including after an intentional
prune, it reports `not regraded: transcript missing` and preserves the entire
record. These skips are counted separately from regraded and already-correct
records, including with `--outcome all`; `--dry-run` also lists the affected
sessions individually. Regrade does not currently look for the transcript in a
sealed bundle.

## Compare harness runs

Use an isolated store for a benchmark so its population is explicit:

```bash
gptme-sessions --sessions-dir ./comparison-store sync --comparison --since all \
  --root codex=./codex-logs --root claude-code=./cc-logs --root gptme=./gptme-logs
gptme-sessions --sessions-dir ./comparison-store compare --since all --roll-up --json
```

`sync --comparison` joins Codex `parent_thread_id`, `forked_from_id`, and nested
`source.subagent.thread_spawn.parent_thread_id` metadata to the parent's ledger
ID. A `forked_from_id` fallback requires subagent evidence; manual forks
remain independent runs. The comparison excludes replayed history before Codex's explicit
`subagent_history_start_ordinal` boundary, handling continued or reset token
counters. Links are also added to records imported earlier; `compare`
adds those that involve archived records for its report. `compare --roll-up`
reports one row per recorded root, summing each descendant once. Embedded
Claude Code/gptme children are extracted separately before combining their
usage; a child's cumulative stream summary cannot replace its parent. A Claude
Code team is one run: the lead's row contains its teammates, which get no row of
their own.
`wall_seconds` is the run's elapsed span; `session_seconds` sums session time,
including overlapping sessions. Only children present in the store or embedded
transcripts count. `missing_subagent_count` flags descendants known from the
extractor's tree summary but absent from the report; their root totals stay
unknown. Do not filter out children when preparing a run's store.

Each row separates `billed_usd` (gptme's logged per-message cost),
`reported_usd` (also includes nominal Claude Code stream result totals),
`list_price_usd`, `subscription_equivalent_usd`, and operator-annotated
`extra_cost_usd`. Unknown coverage stays `null`, including a roll-up with an
unpriced member. Only `sync --comparison` stores the
`comparison_metrics` this needs. They grow with the number of requests (about
11 KB for a typical Claude Code session), which is why a plain `sync` leaves them
out. Run it again after a session went on: it reads every scanned session anew.
`compare` itself never rewrites the ledger or source logs.

List-price estimates use `gptme-usage` when installed. Supply exact model rates
with `--pricing rates.json` for models absent from its table, non-Anthropic
models in Claude Code, or request-level long-context tiers. This example uses
illustrative USD-per-million rates, not a maintained vendor price list:

```json
{
  "my-model": {
    "input": 8,
    "cache_read": 0.4,
    "output": 40,
    "long_context_threshold": 200000,
    "long_context": {"input": 16, "cache_read": 0.8, "output": 60}
  }
}
```

Optional `cache_write` and `cache_write_1h` rates price cache creation; absent
rates with observed writes stay unknown. So does a transcript that doesn't say
how long its writes were kept, unless both rates are given and equal. Long-context pricing requires complete
per-request usage/context evidence. Aggregate-only stream summaries with no
request breakdown cannot establish which tier applied, nor, when a session used
several models, how much each of them used: the list price stays unknown.

`--subscription-monthly-usd 200` explicitly assumes the selected Codex sessions
share one account. It converts the plan price to a week (`monthly × 12 × 7 /
365.25`), observes changes in the **10080-minute window**, and allocates each
account-wide increment once by overlapping sessions' list-price shares. This
is a lower-bound estimate, not an invoice: only increments between two samples
that every overlapping session fully spans are charged, so usage in the gap
between sequential sessions (which may be other work on the account) is left
uncharged rather than billed to the next run. Whole-percent counters are coarse,
and missing/reset/conflicting windows or unknown prices leave the estimate
unknown. So does a selected Codex session without comparison data: when it ran
isn't known, so it may own part of any increment. No subscription price is assumed by default.

`tools` contains top-level `tool_calls`, separate static Codex
`nested_tool_calls`, `subagent_spawns`, `compactions`, and `image_views`.
Nested counts describe direct `tools.name(...)` call sites in submitted code,
not runtime executions: loops, skipped branches, aliases and generated code
cannot be reconstructed from rollout text. Spawn/image counters include these
sites and count attempts. They do not prove successful spawns or image reads.
