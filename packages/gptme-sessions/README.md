# gptme-sessions

Session tracking and analytics for AI coding agents: discover trajectories from gptme, Claude
Code, Codex, Copilot CLI, Pi and Antigravity CLI (`agy`), extract productivity signals (commits, file writes, errors,
token usage, cost), and keep an append-only JSONL ledger you can query, grade and audit.

**Status:** beta, actively developed. The `SessionRecord`/`SessionStore` API and the core CLI
(`sync`, `query`, `stats`, `post-session`) are stable in practice; analysis commands evolve
faster.

## Why / when to use it

Once an agent runs many sessions — often across several harnesses and models — you need to answer
questions like *which model/backend actually ships work?*, *how many sessions were no-ops?*,
*what did last week cost?* or *which session wrote this line?* `gptme-sessions` normalises each
harness's native trajectory format into one record schema (harness, provider, model, run type,
category, outcome, duration, tokens, cost, deliverables) so those questions are one command away.

Related:

- [gptme-runloops](../gptme-runloops/README.md) — runs the sessions this package records
- [gptme-dashboard](../gptme-dashboard/README.md) — shows session stats from this store in a web UI
- [gptme-usage](../gptme-usage/README.md) — model registry and cost math (optional `cost` extra)

## Install

Not published on PyPI. Install from the repository:

```bash
uv tool install "git+https://github.com/gptme/gptme-contrib#subdirectory=packages/gptme-sessions"
# or, from a clone of gptme-contrib:
uv pip install -e packages/gptme-sessions
```

Extras: `shell-parse` (tree-sitter-bash for more robust commit/heredoc detection) and `cost`
(depends on [gptme-usage](../gptme-usage/README.md), also not on PyPI — install it from the repo
first).

## Quickstart

```bash
gptme-sessions discover --since 7d    # find trajectories on this machine (read-only)
gptme-sessions discover --since 30d --cc-newest 100  # open only the newest Claude Code transcripts
gptme-sessions active --json          # running sessions now: one row per top-level session, subagents nested
gptme-sessions sync --since 14d       # import them into the store (idempotent, deduplicates)
gptme-sessions                        # 30-day summary
gptme-sessions query --model opus --since 7d
```

The store lives in `~/.local/share/gptme-sessions/` (override with `GPTME_SESSIONS_DIR` or
`--sessions-dir`).

## PR deliverables

Gptme and Codex signal extraction emits `pull_request` deliverables for PR URLs
returned by a matching `gh pr create` tool call, with `gh_pr_create` action evidence.
This covers gptme's `shell` and native `gh` tools and Codex's `exec_command` and
JS-wrapped `exec` calls. Codex shell-session polling via `write_stdin` retains the
creation association, including polls inside later `exec` cells. Sequential
`text(await tools.NAME({...}));` calls pair with their individual printed results,
so a neighboring command cannot contribute its PR URL. Multiple-command scripts
using variables, loops or reordered prints are not paired by guesswork. A structured
running-session result from custom `exec` retains the association too. Non-empty
stdin invalidates that association. Custom `exec` results require
a parsed zero exit code before credit; `Script completed` alone confirms the JS
wrapper finished, not that its shell command succeeded. Duplicate result URLs are
counted once per session. A shell creation must stand alone or follow only a silent
`cd /absolute/path` command; arbitrary preceding commands can print unrelated PR
URLs into the same output and are conservatively excluded.

Read-only `gh pr view` calls, push invitations (`/pull/new/branch`), dry runs,
unmatched results, and explicitly failed commands are not credited as PR creation.
Records from before this was credited can be backfilled if they have no deliverables
yet; `sync --signals` alone may skip records that already have an outcome:

```bash
gptme-sessions regrade --harness gptme --outcome all --since 7d
gptme-sessions regrade --harness codex --outcome all --since 7d
```

`regrade` does not add to a list that already has entries: a record that holds a commit
does not gain the PR. It also updates the outcome and fills in other missing fields,
while preserving manual annotations and process-level failures. Back up the store
before a broad historical refresh.

## Codex signal semantics (2026-12-26)

Signals now use the same `codex_results` decoder as transcripts and live events.
A failed script, a command that could not run, or any nonzero command exit counts
as one failed tool result, including arrays and `Promise.allSettled` results.
A later successful command no longer hides an earlier failure. Truncated results
cannot establish successful PR creation. Decoded command text also fixes commit
subjects containing escaped JSON and avoids crediting rebase rewrites as new work.

This changes Codex heuristic grades even for unchanged trajectories: the error
rate penalties in `grade_signals` can increase, while recovered commits and PRs
can increase delivery credit. Consumers comparing grades or fitting rewards must
use one extractor version across the comparison window, or keep the deployment
of this change as a boundary. The date above describes the semantics change;
the actual boundary is when the consumer installs the commit. `regrade` does not
refresh the stored grades of a historical window for this: it updates the outcome,
fills in missing deliverables and duration, and leaves a stored `trajectory_grade`
as it is, because that grade can use evidence the transcript lacks.

To compare across the boundary, use the grade from the transcript alone. Each
recorded session and each `regrade --outcome all` keeps it in the grade history as
`transcript_grade`, with the extractor version:

```bash
gptme-sessions grades versions
gptme-sessions grades diff --dimension transcript_grade --from V1 --to V2
```

A session from before the history has no `transcript_grade` for the old version
unless it was regraded while that version was installed.

## Native gptme child sessions

`read_session_tree()` and signal extraction resolve native gptme children from
sibling `subagent-*/conversation.jsonl` directories in the parent's logs root.
Each child must carry an absolute `parent_logdir` in `subagent-meta.json` that
matches its parent directory. Nested children are resolved by the same identity;
missing or malformed metadata is not guessed from names or modification times.
This works for both retained per-run logs roots and legacy logs roots.

Child tokens, tools, duration and mutation classification feed the parent's
`subagent_summary`; the parent's model identity remains its own. Incomplete
children with retained transcripts are counted, not silently dropped. Existing
Claude Code flat/workflow layouts remain supported.

## Python API

```python
from pathlib import Path
from gptme_sessions import SessionRecord, SessionStore

store = SessionStore(sessions_dir=Path("state/sessions"))  # default: GPTME_SESSIONS_DIR or ~/.local/share/gptme-sessions

store.append(SessionRecord(
    harness="pi",
    provider="openai-codex",
    model="gpt-5.6-luna",
    run_type="autonomous",
    category="code",
    outcome="productive",
    stop_reason="stop",
    cost_usd=0.0004264,
    duration_seconds=2400,
    deliverables=["abc123"],
))

recent = store.query(model="gpt-5.6-luna", since_days=7)
stats = store.stats()
print(f"Success rate: {stats['success_rate']:.0%}")
```

Also exported: `post_session()` (the full record-a-session pipeline), `extract_from_path()` /
`extract_signals*()` (per-harness signal extraction), `discover_*_sessions()`, and
`normalize_model()`. Build agent-specific features (journal parsing, backfills) on top of these.

For trailer-first attribution, callers may supply
`post_session(repo_commits={"owner/repo": [full_sha, ...]})` independently of
workspace-range `deliverables`. The caller must verify each commit's
`Git-Session-Id` matches the immutable session ID. These discoveries recover
truncated output and count as `session_trailer_owned`. A full `sha` discovered
in multiple mirrors counts once. Its detail carries `repo` when the repository
is unique or a recorded checkout identifies it. Otherwise the detail carries
sorted `repo_candidates`. A single repository spelling is preserved. Conflicting
case variants use their lowercase key. An ambiguous abbreviation stays in the raw signals
and each verified full SHA gets its own detail. An observation in an unrelated
checkout stays separate as evidence. Its matching prefix does not earn another
commit in the grade. Foreign trailers still win.
Pass `commit_files` and `bookkeeping_path_prefixes` to retain bookkeeping-only
commit weighting. Excluding a foreign trajectory commit also recomputes grade
and productivity from the remaining signals.

## CLI

### Recording sessions

```bash
# Record a session at the end of an agent run: extract signals, determine outcome, append
gptme-sessions post-session --harness gptme --model opus \
  --trajectory ~/.local/share/gptme/logs/2026-03-07-foo/conversation.jsonl

# Reasoning telemetry: --reasoning-profile is the semantic intent (routine|default|deep);
# --reasoning-effort is the backend-native level (free-form; filled from the trajectory if omitted)
gptme-sessions post-session --harness claude-code --model <model> \
  --reasoning-profile deep --reasoning-effort high --trajectory ~/.claude/projects/x/id.jsonl

# Or import whatever is on disk
gptme-sessions sync --since 14d
gptme-sessions sync --no-signals # fast index-only import (placeholder durations/tokens)
gptme-sessions sync --dry-run

# Amend a record after the fact (ID prefix match)
gptme-sessions annotate a1b2c3d4 --outcome productive --add-deliverable pr#42
gptme-sessions annotate a1b2 --duration 3600 --token-count 50000
# Spend outside model calls (e.g. media generation on another key); `cost`
# reports it separately from model spend, plus a combined total
gptme-sessions annotate a1b2 --extra-cost media=2.40 --extra-cost tts=0.30
```

`post-session --harness` accepts `gptme`, `claude-code`, `codex`, `copilot-cli`, `pi` and `agy`.
`append` still exists but is deprecated in favour of `post-session`/`sync`.

### Querying

```bash
gptme-sessions stats
gptme-sessions show a1b2 --json
gptme-sessions query --run-type autonomous --outcome productive --json
gptme-sessions export --format csv --category code --model opus -o sessions.csv
gptme-sessions runs --since 14d     # duration distribution, NOOP rates, trends
gptme-sessions cost --days 7 --by-model
gptme-sessions compare --since 7d --roll-up --json  # after sync --comparison
gptme-sessions search "rate limit" --days 30
```

`--since` accepts sub-day windows and natural phrasing (`30m`, `2h`, `7d`, `2w`,
`"2 hours ago"`, `all`).

### Reasoning and prompt analysis

Both commands scan local trajectories directly. They make no model calls and
write no index. The default window covers sessions discovered in the last
seven calendar days including today. Pass JSONL paths or gptme session
directories to choose the corpus explicitly. Recognized child logs are
excluded because forks can include the parent's entire history. Both reports
skip Claude Code turns marked with `isSidechain` or `agentId` even in a parent log. Use
`--terms N` or `--examples N` only locally, as both can reveal private text.

```bash
gptme-sessions reasoning --days 14 --harness claude-code
gptme-sessions reasoning session.jsonl --match 'not sure' --topic 'compiler' --examples 3
gptme-sessions reasoning --model flash --terms 8 --json
gptme-sessions prompts --days 7
gptme-sessions prompts --days 365 --monthly --json
gptme-sessions prompts --aw export.json --aw-host laptop --json
```

Both reports count unique analyzed files after filtering. Files from other
harnesses count under `harness_filtered` before child or turn exclusions.
A matching file with only excluded turns still contributes to prompt
exclusion counts. Reasoning additionally separates files with no matching
model from unreadable, unsupported or empty files. In both JSON reports,
`files` plus the sum of `file_exclusions` accounts for every supplied path,
including duplicates. An empty file has no parsed rows. A reasoning input
with rows but no observation units counts under `no_observations`.
The prompt report's `excluded` also includes individual turn exclusions.

#### Reading a transcript

```bash
gptme-sessions transcript session.jsonl --json
gptme-sessions transcript session.jsonl --messages-only --include-reasoning
```

The Python entry point is `read_transcript(path, include_reasoning=True)`.
For new analysis, use that API or `read_transcript_source(path)` from
`gptme_sessions.transcript_source` when you need the native records.
All three commands use the same parent selection, Claude UUID handling,
Codex event fallback and Pi active branch. Pi session costs still cover
the whole tree. Explicit transcript reads can open a child file directly.
For Codex, event text fills roles missing a response-item stream.
Injected setup alone does not count as a user stream. Legacy events
and completed message items with identical text and role in the same
recorded second are paired one for one. Repeats within one stream survive.

The flag adds `is_reasoning` messages for recorded Claude Code and Pi
thinking blocks, Codex summaries and gptme reasoning fields or leading
think blocks. Existing agy and Grok reasoning events remain available as
before. A summary-only agy wrapper has no recorded thinking. A tool example
inside a leading gptme think block is excluded from tool calls even when
the flag is off. Reasoning-only gptme turns retain position, time and usage
with empty text by default. The flag also shows recorded partial text from
an unfinished think block. Aggregate analysis excludes that partial text.
Transcripts contain private text and tool arguments.
Use the aggregate commands for reports.

#### Reading the reasoning report

Compare like tasks within the same harness and source. A unit is an assistant
response for Claude Code (adjacent blocks sharing message ID and usage), gptme or Pi (active branch),
an agy planner step, or a Codex reasoning item. Codex exposes summaries here.
Other readers use recorded thinking fields or leading gptme think blocks.
Any of these may be abbreviated. An empty marker or positive usage without
text counts as hidden. Unmarked responses may have no reasoning or no record.

- Signals use small English phrase lists. Repetition counts toward hits.
  Nearby topics count hits with a topic within 100 characters on either side.
  A mention can be quoted, negated or unrelated to the harness. Compare
  the post-tool breakdown for Claude Code, agy and Pi. An error means at
  least one result explicitly failed. Other results may lack a status.
- Only likely interjections such as “Wow, that worked!” count toward enthusiasm.
  The separate `wow_mentions` breakdown also covers identifiers, nearby Warcraft
  vocabulary, mixed-case WoW and ambiguous mentions. Casing alone cannot
  establish a game reference. Use `--match wow` for raw substring matches.
- Each 40-word passage goes to its most frequently mentioned topic. Ties
  go to mixed and unmatched passages to other. The topic token estimates
  (`topics.*.tokens` in JSON) split each metered response in proportion to these
  visible word counts. The estimates sum to usage on text-bearing responses.
  Hidden portions can bias them. Signal buckets cover whole matching responses
  and can overlap. A dash or null means no usable measurement.
- Codex usage comes from the last cumulative total. It stays separate from
  topic estimates, with mixed-model totals left unattributed. With `--model`,
  `unattributed_tokens` covers the entire mixed session whenever any model
  matches. Totals can overlap across filtered runs. Words count
  runs of Unicode word characters. Language, tokenizer, task mix and visibility
  all affect comparisons. The counts measure wording, not mental states.

#### Reading the prompt report

`human` means explicit human origin in Claude Code or user provenance in
interactive Codex. Typed inputs without origin, interactive Codex without
provenance and agy user inputs are `likely`. Unmarked gptme and Pi inputs
remain `unknown`. These are submission labels. They cannot establish who
wrote pasted text. Marked paste bodies are excluded from word counts.
Injected context, scheduled events, SDK prompts and tool results are counted
separately. Structured replies count as events without treating the serialized
answer as prose. Unattributed structured replies retain their unknown source
and contribute no human activity time. A follow-up after a question is a
candidate answer.

`question_followups` groups those inputs by overlapping English cues in
the agent's final question or structured question set. It reports input
counts, words, short standalone assents such as “yes” and “go ahead”, and
design cues in the following input. A question about committing and cleaning
up counts under both delivery and migration. Use `following_questions` for
the total. Structured replies contribute counts only. Unanswered questions,
offers without a trailing question mark and questions followed by more
prose can be missed. These counts cannot establish causation or consent.

Delegation counts come from parent tool calls. Initial assignments and later
messages are separate, grouped by the calling model. Opaque arguments supply
counts only. Style cues count prompts with matching words, once per category.
Use JSON for the complete breakdown and per-group activity evidence.

Design cues flag prior work, reuse, placement, retirement and redesign.
Each cue counts at most once per input. Overlap is possible. Review the
surrounding conversation before treating a cue as a correction.
`--monthly` groups inputs by UTC month within each harness and source.
Timestamps without an offset (common in gptme) keep their recorded month
and have unknown ActivityWatch evidence. Supply the recording device's
zone with e.g. `--naive-timezone Europe/Paris` to resolve these to UTC
for both reports. Run different source zones separately. Explicit offsets
take precedence. Skipped and repeated local times at clock changes stay
unresolved.
It reports inputs, distinct files, words and design cues. Inputs without a
usable timestamp are undated. A file can contribute to several months.
Absent months indicate missing observations. Discovery selects files, so
long sessions may include inputs outside the discovery window.

`--aw` accepts a combined ActivityWatch JSON export or a read-only Python
aw-server v2 SQLite database. Select the input device with `--aw-host`.
A terminal app and non-AFK interval on that host corroborate activity.
Missing or conflicting records stay unknown. The time proxy counts active
terminal seconds in the union of the minutes preceding human-labelled
submissions and structured replies. The reply subset overlaps the total.
This includes unrelated terminal work and misses other apps, remote devices
and time spent thinking away from the keyboard. It never changes source labels.

### Searching and citing transcripts

```bash
gptme-sessions index                              # build or update; re-reads only changed files
gptme-sessions index --root codex=~/arena/run1    # this run scans that root instead of the default codex root
gptme-sessions search 'why "merge queue" draft'   # ranked excerpts, each with a citation
gptme-sessions read 2026-03-01-dancing-fish:42    # verbatim turns around that citation
gptme-sessions read a1b2c3d4 --around 42 --window 5
gptme-sessions read a1b2c3d4:0 --find "merge queue"  # jump inside a long turn
gptme-sessions schema                             # tables, columns, counts, sample rows
gptme-sessions sql "SELECT harness, count(*) FROM sessions GROUP BY 1"
```

`index` puts every discovered transcript (gptme, Claude Code, Codex, Copilot, Pi, agy) into a SQLite
FTS5 database, one row per turn. It is a cache of the transcripts on disk. `--rebuild`
is safe at any time; deleting the file is safe only while every indexed session still has its **complete** transcript on disk.
A Claude Code session continued after `prune` does not: its recreated file holds only the new segment,
while the sealed prefix lives only in the index (see below).
`index` reads only transcripts on disk, so the rows of a session whose transcript is gone (removed by `prune`, or
removed some other way and kept by `index --archive`) live only in the index. `--rebuild` carries them across, but deleting the file loses them, even when a bundle still holds the bytes. After `prune --receipt` there may be no local copy at all.
It also indexes Claude Code subagents and gptme eval runs, which `discover` and `sync` leave out.

If a Claude Code UUID session continues after `prune`, its recreated file holds only the
new segment. The index keeps the sealed prefix and numbers the live turns after it; later
edits replace only that live suffix. Rebuilds carry both segments across, and another prune
makes the suffix part of the retained prefix. Deleting the recreated file yourself drops its
turns from the index unless a bundle given with `--archive` holds them; the sealed prefix stays.
A restored complete transcript replaces the
combined row normally. A combined prefix is retained as last-good indexed text: no single
sealed member holds all of it, so it is not re-normalized from just one bundle. Deleting the
index still loses it. Date/title-named gptme paths do not get this UUID continuation rule.

- **Location**: `~/.local/share/gptme-sessions-index/index.db`, or `GPTME_SESSIONS_INDEX`. The file
  is 0600 and is refused inside a git work tree, because it holds full transcript text.
  Existing non-index files are never overwritten, even with `--rebuild`. An unrecognizable
  corrupt index must be moved aside explicitly before rebuilding.
- **Rebuilds**: a `--rebuild` or a version change without an in-place upgrade is built in
  `index.db.new` next to the index and swapped in when complete, so `search`, `read` and `sql`
  keep answering from the old index meanwhile. They print a note when it is from an older version, because turn numbers can
  change with the rebuild; an index older than `MIN_READABLE_VERSION` is refused. That needs room for two indexes (three where the disk refuses
  hard links). A run that stops part-way leaves the
  file and the next `index` run continues it, or starts over if the old index was changed since
  (by `prune`, say); `--rebuild` always starts over.
  Unless you pass `--rebuild`, a rebuild also reads every transcript the old index holds, so `--days`
  never leaves you with a shorter index.
- **Upgrades in place**: a version that only changes how some harnesses are read says so in
  `index_upgrade.UPGRADES`. Then `index` reads just those sessions again, in the
  live index, and needs no second file. Turns that read the same as before are not written again. A run that stops part-way is continued, also when a further
  version arrives in between. The stored version stays old until the run finishes. A
  transcript that cannot be read keeps its old turns, as in any `index` run. Failed upgrade
  reads, including parser errors, stay due and are retried on later runs even if the file has
  not changed, without holding the version back; archived sessions wait for a run
  that can read their bundles. Until then `search` shows their old turns, but searches and reads
  limited to given sources treat them like a changed file. In-place upgrades keep existing ledger fields when no records
  are supplied, unlike rebuilds. An unrelated or unreadable file at an archived path is tried
  again on each run: keeping the archived fingerprint is necessary to find its sealed bundle,
  rather than replacing that fingerprint with the unrelated file's.
- **Citations**: `<session_id>:<seq>`, where `seq` is the turn's position in the normalized
  transcript. `search` prints them and `read` accepts them. They stay valid while a transcript is
  only appended to; a rewritten transcript can shift them, so keep the quote next to the citation.
  When copies share a session id, indexed search, `read` and SQL use `<transcript_path>:<seq>`.
- **Which sessions count**: `sessions` has `parent_session_id` and `parent_reason` (`subagent` or
  `fork`), `kind` (`work`, `eval`, `test` or `unknown`) and `host`. Every subagent is a session of its
  own. If gptme saved the kind when the conversation started (`GPTME_RUN_KIND`), `kind_source` is
  `recorded`. Otherwise it is `inferred`: a `gptme-evals-` name means `eval`, a pytest
  temp directory as workspace means `test`, and a name that only starts with `test` stays `unknown`. A
  subagent of an eval or test counts as one too. `host` is this machine for transcripts in its own log
  directories, the `host` of the [configured root](#extra-roots-configtoml) for copies, and otherwise empty.
  `search` and `refs` leave evals out; `--kind eval`, `--kind all` and `--no-subagents` change that, and
  `search` prints how many sessions that covered, within `--harness` and `--days`. SQL sees every row, so filter it yourself:
  `SELECT kind, host, parent_session_id, count(*) FROM sessions GROUP BY 1, 2, 3`.
- **`search`**: with an index, every word must occur in the same turn, `"quoted phrases"` match in
  order, and there is no default day window. If no turn has every word it shows partial matches and
  says so. Without an index, or with `--scan`/`--case-sensitive`, it is the substring scan of the
  last 30 days. The index only knows what the last `index` run saw; `search` prints when that was.
- **`read`**: verbatim except that long base64 runs are replaced by their length.
- **`sql`**: one statement on a read-only connection whose authorizer denies writes, `ATTACH` and
  state-changing pragmas, with a time limit and row/value caps. `turns_fts.rowid = turns.id`.

### Sealing finished transcripts

```bash
gptme-sessions seal --out ~/archive/sessions --older-than 14 --dry-run   # count only
gptme-sessions seal --out ~/archive/sessions --older-than 14
```

`seal` packs transcripts with no writes for `--older-than` days into xz-compressed tar bundles
(new bundle past `--max-bundle-mb` uncompressed). Each bundle gets a read-only
`<bundle>.manifest.json` listing every member's original path, size, sha256, mtime and inode.
Transcripts already listed in a manifest under `--out` are skipped, and a file that changes while it
is read is left out. Sealing deletes nothing: the raw transcripts stay where they are.

Bundles hold the native files, not a converted copy. They include what the harness keeps with a
session: Claude Code's `<session-id>/` directory (subagent and workflow transcripts, large tool
results), and for gptme the rest of the session directory except `workspace`. The manifest lists
these under `session_files`, apart from the transcripts in `members`. `index --archive` and `prune`
act on `members` only, so pruning leaves the raw side files in place. gptme's eval runs
(`gptme-evals-*`), which the other commands leave out, are sealed too. Bundles sealed before this
lack both; the next `seal` adds them. `--json` counts side files apart, under `session_files`.

### Archived sessions

```bash
gptme-sessions index --archive ~/archive/sessions   # repeatable; the directories passed to 'seal --out'
```

When a transcript has left the disk, the index had read it in that place, and a sealed bundle holds
the exact file the index read (same size, mtime and inode, and the member's sha256 still verifies),
`index --archive` keeps the session's turns, refs and citations and sets
`sessions.archived_at`. `search`, `read` and `sql` work on it as before. A session with no such
bundle is dropped, as it always was. A transcript that reappears on disk is re-read and is no longer
archived, so a copy restored from the bundle carries its own inode, mtime and bytes. When that copy
is deleted again, the sealed member is matched to the row by its size and by the session the sealed
transcript holds, not by the fingerprint of the file that was just indexed. A copy of the sealed
size is then marked archived again and its text re-read from the bundle; that goes for an edited copy
too, and as long as the edit kept the size the sealed text replaces it. A copy of another size, such
as a session that was restored and then resumed, matches no member and is dropped from the index;
the bundle still holds the sealed file. A sealed Codex rollout that Codex later compresses to
`.jsonl.zst`, or back when it is resumed, stays one session. An unreadable manifest is an error
rather than a silent drop, and when the bundle itself cannot be read or verified (an unmounted
drive, a damaged file) the rows stay and the next run checks again. For a restored copy whose
identity cannot yet be checked, its indexed fingerprint stays unchanged until the bundle is
readable.
The next `index --archive` checks identity before accepting the sealed member: a restored session
is archived, and an unrelated session at the same path is dropped without mixing their rows.
A restored native agy session is re-read from both verified sealed members, including
fields restored from its full companion; equal-length edits to either copy do not survive
as archived text. Fallback pairs come from one sealing, not a mix of different bundles.
Until the bundle that could not be read is readable again, a run that names other directories
keeps the session too.

An `--archive` directory with no manifest (an unmounted drive, or a `seal --out` directory that has
sealed nothing yet) cannot vouch for anything. While any indexed session has no transcript on disk
and no mark, `index --archive` (rebuild included) refuses before touching the index and says so;
nothing is dropped. Drop `--archive` until the first `seal` has written a bundle.

`index --rebuild` and version changes without an in-place upgrade replace the index, which holds
the only copy of an archived session's rows. Every session whose transcript is gone is first
copied into the new index
(columns the two versions share); the old one stays in place until the new one is complete. When `--archive` is given, each
carried session is then re-read from its bundle (sha256 verified) so a parser change reaches it; a
session whose bundle no longer verifies keeps its carried rows. Values that came from beside the
transcript (the model in a gptme session directory, the repo of a bare `gh` command) are kept when
the re-read cannot find them any more.

### Replacing raw transcripts with their bundle

```bash
gptme-sessions prune --local-bundle ~/archive/sessions/sessions-X.tar.xz            # dry run
gptme-sessions prune --local-bundle ~/archive/sessions/sessions-X.tar.xz --apply
```

`prune --local-bundle` (repeatable) first re-reads every member of the given bundles against its
manifest sha256; one mismatch removes nothing. A raw transcript is then removed only if it still is
the sealed file (size, mtime, inode and sha256) and the index holds that same version, so run
`index` first. Its session is marked archived and stays searchable. The bundle becomes the only copy
of the bytes on this host. Eval runs (`gptme-evals-*`) are indexed too, so they are removed like any other transcript.

All hard links go together. When a transcript has a link outside the bundle, name its directory with
`--link-dir`; if a link is still not found, the transcript stays. The reported bytes are the
allocated blocks, counted once per inode. Keep passing `--archive` to `index` so a later parser
change can re-read the pruned sessions.

### Pruning by receipt

```bash
gptme-sessions prune --receipt /path/to/receipt.json            # dry run
gptme-sessions prune --receipt /path/to/receipt.json --apply
```

A receipt says that something outside gptme-sessions, such as an off-host backup, holds a copy.
gptme-sessions only reads it and never writes one:

```json
{"version": 1, "files": [{"path": "/abs/path.jsonl", "size": 1234, "sha256": "..."}]}
```

A listed file is removed only if its size and sha256 match now and it is either a transcript the
index is up to date with or a sealed bundle. A transcript with a write in the last `--older-than`
days (default 7, as in `seal`) stays: the backup may have copied a session that is still running,
and a harness that appends after the file is unlinked would lose those turns. Anything else is kept and reported,
including a listed symlink, which does not vouch for its target. Hard links follow
the rules above. Pruned sessions stay searchable. Once neither a raw file nor a bundle is left, a
later parser change cannot re-read them, so their rows are carried across unchanged. A pruned
bundle's manifest is renamed to `*.manifest.json.removed`: it stays as the record of what the
bundle held, but no longer counts as a seal, so transcripts it covered that are still on disk can be
sealed again.

### Scoped index API for tool integrations

`session_index.search_index` and `read_turns` accept optional `sources` and
`exclude_roles` keyword arguments. `sources` maps **canonical absolute `Path`s**
to the expected indexed `(size, mtime_ns)` fingerprints. Use the public
`session_index.source_fingerprint(path)` helper after authorizing a source:
it includes full-log companions for native agy logs, unlike `path.stat()`.
Companion detection may inspect the source, so this is not an authorization
helper. `None` keeps the CLI's
unrestricted cached-snapshot behavior; `{}` authorizes no sources. The caller
must enforce its own logs root, harness, symlink and test-session policy before
building this allowlist. It is not safe to filter just the top search results.

Scoped search applies the source/fingerprint and role predicates **before ranked
session selection and LIMIT**, including partial-match fallback. A temporary
SQLite relation supports large allowlists without one SQL placeholder per path.
A continued archived session has combined turn coordinates that differ from its
live file. Scoped calls raise `SessionIndexError` for these sources so the caller
can use its native-scan fallback; unscoped cached search/read still includes the
archived prefix and uses combined citations.

Scoped snippets always cite `<exact_source_path>:<normalized_seq>`, even for a
currently unique session ID. `IndexSearch.source_fingerprints` carries the indexed
fingerprint for each returned source. This does not convert normalized seq into
an original-message offset.

Scoped reads accept only exact allowed source paths, not IDs, record aliases or
prefixes. Search/read lookups and indexed fingerprints use one SQLite read
snapshot. Live size/mtime and canonical-path checks detect source changes before
and after fetching; stale reads raise `SessionIndexError` rather than silently
reading another generation. Citation reads inspect only the cited allowed source,
not every other source in the supplied mapping. A source changing during scoped
search aborts that query with `SessionIndexError`; retry with a refreshed scope,
or use the caller's explicit native fallback, rather than treating it as zero
hits or returning an incomplete ranking. These are best-effort local mutation checks, not a
cryptographic or atomic filesystem/database snapshot guarantee. Rebuild and search
again after a stale receipt. Excluded roles are omitted without renumbering seq;
a citation centered on an excluded turn is refused. Character offsets still page
the stored rendered turn. No core chats adapter or automatic reindex is installed
by this backend API.

### Threads

```bash
gptme-sessions threads --since 7d --json   # each session's best predecessor + thread id
gptme-sessions thread a1b2                  # one session's ancestry and descendants
```

`threads` mines evidence links between sessions (parent ids, journal mentions,
cited commits, shared tasks/PRs) and keeps each session's single strongest link
to an earlier one, so each tree is a thread of work (`gptme_sessions.threads`).
Journals named by `journal_path` are digested for references; relative paths
resolve against `--journal-root` (default: the record's project dir).
`--agent` names the agent the records belong to; `--min-weight` and
`--coherence` tune link strength and the topic-coherence penalty.

### All commands

| Group | Commands |
|-------|----------|
| Record | `post-session`, `sync`, `annotate`, `append` (deprecated), `stamp-attempt-kind` |
| Inspect | `stats` (also the default with no subcommand), `query`, `show`, `export`, `runs`, `yield`, `cost`, `cost-attribution`, `compare` |
| Search | `index`, `search`, `read`, `sql`, `schema`, `launches` |
| Trajectories | `reasoning`, `prompts`, `discover`, `signals PATH` (productivity signals, grade, `--usage`), `transcript PATH` (normalised transcript), `replay TARGET` (terminal replay) |
| Classify & grade | `classify`, `classify-stats`, `auto-tag`, `judge`, `regrade`, `repair-grades` |
| Maintenance | `dedup` (merge duplicate records), `rotate` (archive records older than `--keep-days`, default 30) |
| Provenance | `blame`, `refs`, `threads`, `thread ID` |

Run `gptme-sessions <command> --help` for options.

`judge` scores autonomous-session journal entries (`journal/YYYY-MM-DD/autonomous-session-*.md`)
for goal alignment (0.0–1.0 plus a one-line reason) with an LLM; the default model is Claude
Haiku via `ANTHROPIC_API_KEY`, and other provider-prefixed models route through gptme when it is
installed. `--update-store` writes scores back to matching records.

Set `GPTME_SESSIONS_JUDGE_MODEL` before starting the process to override the default
for the judge APIs and CLI (an explicit `--model` still takes precedence). For example,
`GPTME_SESSIONS_JUDGE_MODEL=openrouter/anthropic/claude-haiku-5.5` selects the cheaper
OpenRouter route for short prompts. This route requires the optional `gptme` package
and an OpenRouter key; it does not replace the Anthropic-direct default for other installs.
The working judge resolves `OPENROUTER_API_KEY_JUDGE`, then
`OPENROUTER_API_KEY_LLM_JUDGE`, then shared `OPENROUTER_API_KEY`, checking the
process environment before gptme configuration. It never borrows an isolated
`OPENROUTER_API_KEY_EVAL`: journal/session material is working context even when
used for measurement. If no permitted key resolves, the OpenRouter judge returns
no score before initialization or inference. This key-purpose boundary does not
attest the provider's effective data policy; retain provider/account privacy
controls separately. Non-OpenRouter routes are unchanged.

### Direct launches (`launch`, `launches`)

`gptme-sessions launch -- claude -p "…" --session-id UUID` runs the command and appends a
`start` row before it and an `end` row after to a local JSONL ledger
(`$GPTME_SESSIONS_LAUNCH_LEDGER`, else `$XDG_DATA_HOME/gptme-sessions/launches.jsonl`). A row has
the host, the caller's harness and session id (from the harness's own environment variable), the
child's harness and, when the launcher chose it (`claude --session-id`, `gptme --name`), the
child's session id, whether persistence was off, and how it ended. It never has the arguments,
the prompt or the environment. Mail, issue assignments and quoted commands are not launches: only
the wrapper writes a row.

`gptme-sessions index` loads the local ledger and any `launch_ledgers` listed in
[config.toml](#extra-roots-configtoml) into the `launches` table. Use that config list for ledgers
copied from other hosts that should be read on every incremental run and rebuild.
`--launch-ledger PATH` (repeatable) replaces both the local and configured ledgers **for that run
only**, like `--root`; it does not save the paths or retain launches absent from those inputs.
Ledger inputs are read before any index changes. A missing `--launch-ledger` path, an unreadable
file, or invalid UTF-8 stops the build without clearing the index. A configured ledger that does not
exist, for example because its host has not synced yet, is skipped with a warning and counted in
`launches_skipped`; its launches are absent from the index until a later run finds the file. The local
ledger may be absent quietly, on a host that has not used the launcher.

A launch is never a session. The table holds only what the ledgers say; the state and the
transcript are worked out from the indexed sessions each time `launches` runs. A transcript and
its launch can arrive in either order, and an interrupted build cannot leave a launch pointing
at another session:

- A transcript is linked only when exactly one session on the launch's host has the harness and
  the child id that the launcher recorded. Time and directory are never used, so two launches in
  parallel cannot be swapped. A launch that could not start is never linked. Explicit transcript
  paths outside known local/configured roots have no host evidence; configure a root's `host`
  before expecting those copied transcripts to link. Merely indexing bytes here does not make
  their origin this machine.
- Caller harness and session IDs remain observations in `launches`. Indexing a launch does not
  write or clear `sessions.parent_session_id` or `parent_reason`, or normalize Codex caller IDs.
  Native ancestry, session counts, `--no-subagents` and `coverage` are unchanged. Integrating launch
  evidence into session ancestry remains open in [gptme/gptme-contrib#4263](https://github.com/gptme/gptme-contrib/issues/4263);
  launch browsing and transcript linkage alone do not complete that requirement.
- `gptme-sessions launches [--state S] [--since 7d] [--json]` lists launches by state:
  `linked`; `failed` (could not start; a command that ran and exited nonzero is not failed);
  `running` (a start row and no valid end row: still running, the wrapper died, or end recording
  failed; this is not a process-liveness check); `no-transcript` (persistence off);
  `unresolved` (ended and the child id was never known, as with `codex exec`, even on a remote host);
  `pending` (child id known, ended on a configured **other host**, transcript not seen yet);
  `unmatched` (id known, nothing indexed has it); `ambiguous`.
- Partial ledgers retain the evidence they contain. An end-only row can link a transcript but
  keeps `started_at = null` (`?` in text). `--since` filters the observed start time, so it excludes
  end-only rows; they sort after known starts. Wall-clock times are observations, not a duration
  model: an end before a start can reflect a clock adjustment and is not rejected.
- Malformed JSON, non-object rows, rows with another schema or fields outside their allowed form
  are skipped and counted in `index --json` (`launches_skipped`); blank lines are ignored. A launch
  whose rows disagree on identity or end payload is rejected and counted once. End status must
  agree with whether an exit code exists (`failed` has none); `ok` requires zero and `nonzero`
  requires a nonzero code.

Blind spots: a CLI started without the wrapper leaves no row, and the index cannot tell it from
a session started by hand. A launch whose child id the launcher cannot know (Codex, Grok) has no
link and shows as `unresolved`. The wrapper does not read through `ssh`: for a remote launch name
the target and the child yourself,

```bash
gptme-sessions launch --host far --child-harness claude-code --child-session-id UUID -- \
  ssh far claude -p "…" --session-id UUID
```

and sync `far`'s transcripts into a [configured root](#extra-roots-configtoml) with `host = "far"`.
The launch shows as `pending` until the transcript arrives there, then as `linked`. The ledger
records the target host as given, not the caller's own host.

### Session provenance (`blame`)

`blame` answers *"which AI session produced this line / commit?"* by correlating git
author-dates with session time windows from the store.

```bash
gptme-sessions blame src/watchdog.py
gptme-sessions blame src/watchdog.py --line 42
gptme-sessions blame src/watchdog.py --limit 5 --json
gptme-sessions blame gptme/gptme-contrib#1252          # PR/issue ref; needs an authenticated gh CLI
gptme-sessions blame src/hello.py --records /path/to/session-records.jsonl
```

A runnable, self-contained demo lives in
[`examples/sessions-blame/`](examples/sessions-blame/README.md).

### Reverse lookup (`refs`)

`refs` answers *"which local sessions touched `owner/repo#N`, how, when, and how do I jump back into one?"* offline from the transcript index (`session_refs` table). Unlike `blame`, it sees reviewers, mergers, CI fixers and readers, not only commit authors.

```bash
gptme-sessions refs gptme/gptme#123
gptme-sessions refs https://github.com/gptme/gptme/pull/123/files --since 7d --min-action viewed
gptme-sessions refs gptme/gptme#123 --gh     # opt-in gh call for head repository + branch (including forks)
gptme-sessions refs --session <session-id>   # everything one session touched
gptme-sessions refs gptme/gptme#123 --json
```

Limits: `refs` only sees trajectories on **this host** and is only as fresh as the last `gptme-sessions index` run. Bare `gh` commands whose working directory is gone or ambiguous at index time, and those with `-R "$REPO"` unless the same command sets `REPO=owner/repo` once, are stored with `repo IS NULL` and reported in the footer rather than guessed. Compound shell calls have no per-command output provenance: creation URLs and checkout branches are recovered only from a single command's paired result. An argument built with `cat` (`--body "$(cat <<'EOF' ...)"`) does not make a call compound. Commands inside substitutions are indexed as attempted actions with unknown success, without borrowing the outer command's output. An implicit PR head is not inferred from a prior push destination: use an explicit `--head` in the recorded creation command, or opt into `refs --gh` to resolve the head repository and branch.

Abandoned-work SQL example (sessions that acted on a PR that no indexed session ever merged):

```sql
SELECT r.repo || '#' || r.number AS ref,
       count(DISTINCT r.session_key) AS sessions,
       max(r.ts) AS last_ts
FROM session_refs r
WHERE r.repo IS NOT NULL AND r.number IS NOT NULL
  AND r.action IN ('created', 'pushed', 'reviewed', 'commented', 'edited')
  AND NOT EXISTS (
    SELECT 1 FROM session_refs m
    WHERE m.repo = r.repo AND m.number = r.number AND m.action = 'merged' AND m.ok = 1
  )
GROUP BY r.repo, r.number
ORDER BY last_ts DESC
LIMIT 20;
```

### Journal path pre-allocation

Concurrent launches can share a short session label, so the journal basename is not
unique on its own. `journal_path` reserves the file before the session is dispatched,
using `O_EXCL` creation plus a run-owned reservation record:

```bash
python -m gptme_sessions.journal_path --journal-dir journal --run-type autonomous \
  --label ab12 --uuid "$SESSION_UUID"
# -> /path/to/journal/2026-11-07/autonomous-session-ab12.md
```

- A colliding label moves to a UUID-suffixed candidate instead of opening another
  run's journal.
- A re-dispatched run (same `--uuid`, run type and label) reuses the exact path
  it already owns, including after UTC midnight when `--date` is omitted. An
  explicit `--date` scopes lookup to that date. Lookup and allocation share a
  persistent namespace lock so midnight-straddling callers cannot split a run.
- An existing journal with no reservation record is treated as historical and never
  adopted, so a new session cannot overwrite it.
- The file is created empty; the session writes it.
- Paths are normalized to absolute paths, so equivalent relative/absolute inputs
  share retry identity.

Allocation uses a persistent POSIX `flock` file per candidate to serialize threads
and processes. Ownership is published atomically **after** exclusive journal
creation. If an allocator crashes before publication, its unowned empty file is
conservatively skipped on retry; after publication, the reservation is reusable.
Lock files must not be removed while allocators can be running. This helper
requires POSIX `flock` support (Linux/macOS).

Reservations default to
`<journal-dir>/../state/session-journal-reservations/<journal-dir-name>` so sibling
journal trees have independent owner namespaces. Paths use the resolved journal
directory name. The location can be moved with `--reservation-dir`; give independent
journal trees distinct explicit reservation directories. Corrupt or mismatched
reservation metadata fails closed (exit 1) rather than guessing. Historical lookup
validates the complete owner record before skipping another run; retries find
existing owned suffixes before attempting newly available canonical paths.

`--date` must be a valid `YYYY-MM-DD` calendar date. Run type, label and UUID must
be non-empty filename components without path separators or NUL. Invalid inputs
fail before any directories or journal files are created.

### Dispatch provenance (`dispatch_cause`)

`dispatch_cause` answers *"what launched this session?"* — a worker spawn, an event, a
scheduled slot, a task claim, or systemd — and records it before the agent runs, so a
runner that dies before `post_session` still leaves provenance.

```bash
python -m gptme_sessions.dispatch_cause --workspace .                    # print the cause
python -m gptme_sessions.dispatch_cause --workspace . --refresh          # re-infer from this env
python -m gptme_sessions.dispatch_cause --workspace . --record-start     # also append the start ledger
python -m gptme_sessions.dispatch_cause --workspace . --trigger          # spawn|dispatch|timer|unknown
```

A dispatcher exports the printed JSON as `AGENT_DISPATCH_CAUSE`, and `post_session`
records it with no further wiring. Inference is identifier-only — event payloads and
dispatcher prompt text stay in the stores that already own them.

| Variable | Meaning |
|---|---|
| `AGENT_DISPATCH_CAUSE` | Explicit JSON cause; wins unless `--refresh` is passed |
| `AGENT_DISPATCH_KIND` / `AGENT_DISPATCH_ID` | Spawn kind (`worker`, `fanout`, `fanout-btb`) and its id |
| `AGENT_PARENT_SESSION_ID` | Recorded as `parent_session_id`; never inferred |
| `AGENT_SESSION_ID`, `AGENT_RECEIPT_SESSION_ID` | Session id for the start ledger |

Explicit spawn kinds take precedence over event, PM and task-selection variables
that a child may inherit. Fanout retains its selected `task` as context while its
cause kind/id identify the spawn; workers clear inherited task context. Without an
explicit spawn kind, event, PM, task and systemd inference keep that order.

Legacy `BOB_*` spellings remain read as aliases (gptme/gptme-contrib#1724). Inference
also recognises dispatcher-owned protocols that are not agent-branded: `CASCADE_*`
selection state, `EVENT_ID`/`EVENT_URL`/`EVENT_TRIGGER_TYPE`, `PM_DISPATCH_ID` with
`PM_WORK_FILE`, and systemd's `INVOCATION_ID`. A `systemd` cause classifies as
`unknown` rather than `timer`: an invocation id proves a service ran, not that a
timer fired it.

### Accepted-outcome yield (`yield`)

`yield` answers *"which dispatch sources produce work someone else accepts?"* It
groups sessions by `dispatch_cause.kind`, extracts each session's items, and joins
them to outcomes the host supplies. The package never calls GitHub or reads a task
tracker: deciding acceptance is the host's job.

```bash
gptme-sessions yield --since 14d --outcomes outcomes.jsonl [--outcomes more.jsonl] [--json]
```

- **Items**: `task:<id>` from `dispatch_cause.task`, else `pr:<owner/repo#n>`
  (lowercase) from `dispatch_cause.pr`, else the PR URLs in `deliverables`. A session
  with none is *unkeyed*: a coverage gap, never zero yield.
- **Outcomes file**: JSONL rows `{"item": KEY, "outcome": LABEL}`; the last row per
  item wins, and an item with no row is `pending`. Unknown labels are an error.
- **Labels**: `accepted` (someone other than the agent acted on it), `durable` (the
  agent's own lasting work, e.g. a self-merge), `zero`, `harmful`, `closed` — these
  five are *decided* — plus `unverified` (e.g. merged, merger unknown) and `pending`.
- **Per source**: `sessions`, `keyed_sessions`, `unkeyed_sessions`, `coverage`,
  `items`, `outcomes`, `decided`, `accepted_yield` (accepted / decided) and
  `sessions_per_accepted`, which divides *all* of the source's sessions and so is a
  cost ceiling.

## What a transcript keeps from its source

`read_transcript` messages and the ATIF exports built from them carry what the harness
recorded. A field that is absent was not recorded; it is never filled with a zero or a guess.

| Harness | Usage per reply | Model per reply | Compaction | Approval | Parent session |
|---|---|---|---|---|---|
| Claude Code | yes, with reasoning tokens | yes | trigger, tokens before/after | yes | subagent |
| Codex | yes, with reasoning tokens | yes | summary text, if readable | not read | subagent, fork |
| Antigravity | yes | yes | not read | not read | not read |
| Pi | yes, with cost | yes | tokens before | not read | not read |
| gptme | yes, with cost | yes | not read | not read | subagent |
| Grok | yes | no | not read | not read | not read |
| Copilot | no | no | not read | not read | not read |

- These are fields on existing messages. The one exception is a reply that showed nothing (hidden
  reasoning, an empty content list): it becomes an empty message with `usage_only` set, which
  holds its usage. `SESSION#turn` numbers skip those (`SessionTranscript.turns`), so citations do
  not move. Empty messages the reader always emitted, such as a cut-off gptme reasoning turn,
  stay turns.
- A message that reached Claude Code while it was working (a background job result, a subagent
  report, something typed) has `mid_turn` set, and `origin` says who sent it. It did not start a
  turn, so leave it out when counting prompts or wakes. Its place is where the agent received it;
  its timestamp is when it was queued, which can be earlier than the message before it.
- A Codex parent is the parent's thread ID, which is the end of its rollout file name. A Codex
  trajectory is exported under the whole file name stem, so match the parent by that suffix.
- `input_tokens` on a message excludes cached tokens; ATIF counts them in. Codex usage is
  per reply; the cumulative session total stays with the ledger's own extractors.
- A compaction is attached to the message after it; several in a row share that message, and ATIF
  gets a step for each. One that ends the transcript has no such
  message and is not represented.
- ATIF v2 actions also get a `canonical` type, derived from the tool name and arguments by the
  `atif` package. The recorded name and arguments are kept beside it.

## Package layers

The package has two sides. Only the first is a dependency of gptme core and the session
adapters:

- **Transcript layer (no session-records).** Finds harness session files and reads them:
  `config`, `discovery`, `trajectory` (`parse_trajectory`, `detect_format`, and `read_trajectory_tail`
  for the last records of a file), `transcript`
  (`read_transcript`), `transcript_source`, `session_tree`, `search`, `session_index`,
  `github_refs`, `shell_dirs`, `shell_parse`, `codex_results`, `codex_exec`, the per-harness readers
  `agy`/`agy_transcript`/`pi`/`pi_transcript`, `source_evidence`, and the `atif`/`letta` exporters. It never writes a
  session-record, and it imports nothing from the other side. `session_index` keeps a
  SQLite index of transcripts that `gptme-sessions index` can rebuild from disk, except the
  rows of pruned sessions, which only the index holds. `archive` and `archived_rows`
  (sealed bundles, and the rows kept for sessions that left the disk) belong here too.
  The layer does write files: `seal` writes bundles and their manifests, and `prune` deletes
  raw transcripts and bundles once a verified bundle or a receipt holds a copy. Both are
  reader CLI commands.
- **Records, analytics and run-loop ops (write).** The session-record ledger (`record`,
  `store`), grading and analysis (`signals`, `judge`, `classification`, `harm_detect`, `spans`,
  `cost`, `attribution`, `blame`) and agent run-loop helpers (`post_session`, `journal_path`,
  `dispatch_cause`, `thompson_sampling`, `lesson_events`). Every command that writes lives
  here except the transcript layer's `index`, `seal` and `prune`, which only touch the index,
  bundles, their manifests and transcripts. The ledger writers are `post-session`, `sync`, `annotate`,
  `append`, `regrade`, `repair-grades`, `rotate`, `dedup`, `stamp-attempt-kind`, `auto-tag`,
  `judge --update-store` and `classify --update-store`. Commands that only write an output file (`export --output`,
  `cost-attribution --output-jsonl/--output-markdown`) are reports, not ledger writers.

`tests/test_transcript_layer_imports.py` enforces the boundary. `import gptme_sessions`
loads only the transcript layer; names from the other side (`SessionStore`, `post_session`,
`grade_signals`, ...) are imported on first use, so a build that vendors or imports the
reader never loads them (`tests/test_package_lazy_exports.py`). Old import paths
(`gptme_sessions.signals.parse_trajectory`, `detect_format`, `extract_usage_pi`,
`_codex_output_metadata`, `_command_words`) keep working.

The write side lives in the separate
[gptme-session-records](../gptme-session-records/README.md) package. Its modules keep their
`gptme_sessions.<name>` import paths through an alias (`gptme_sessions/_moved.py`), which
also falls back to the sibling source directory of a checkout that has not installed the new
package yet. A reader-only install (gptme-sessions without gptme-session-records) runs the
reader commands and prints an install hint for the record commands. Loggers of the moved
modules are named `gptme_session_records.<name>`.

## Where trajectories are discovered

| Harness | Default location | Override |
|---------|------------------|----------|
| gptme | `~/.local/share/gptme/logs` | `GPTME_LOGS_DIR` |
| Claude Code | `~/.claude/projects` | `CLAUDE_HOME` (uses `$CLAUDE_HOME/projects`); extra roots via `GPTME_CC_EXTRA_PROJECTS_DIRS` |
| Codex | `~/.codex/sessions` | `CODEX_SESSIONS_DIR` |
| Copilot CLI | `~/.copilot/session-state` | `COPILOT_STATE_DIR` |
| Pi (native v3) | `~/.pi/agent/sessions` | `PI_CODING_AGENT_SESSION_DIR`, else `sessionDir` in Pi's `settings.json`, else `$PI_CODING_AGENT_DIR/sessions` |
| Antigravity CLI (`agy`, native) | `~/.gemini/antigravity-cli/brain/<uuid>/.system_generated/logs/transcript.jsonl` | `AGY_BRAIN_DIR` |

### Extra roots (`config.toml`)

To cover sessions outside the default locations, such as folders copied from another host, list them
in `~/.config/gptme-sessions/config.toml` (`XDG_CONFIG_HOME` applies; `GPTME_SESSIONS_CONFIG` names
another file):

```toml
# Directories of sealed bundles, as with `index --archive`.
archives = ["~/agent-archive/sealed/laptop"]

# Read on every index run, in addition to this host's local launch ledger.
launch_ledgers = ["~/agent-archive/raw/laptop/launches.jsonl"]

# Scanned in addition to this host's default location. Each path is the directory that holds the
# sessions, not a parent of it. No globs.
[[roots]]
harness = "claude-code"   # gptme, claude-code, codex, copilot-cli, pi or agy
path = "~/agent-archive/raw/laptop/.claude/projects"
host = "laptop"           # optional: the machine these came from, for `sessions.host`

[[roots]]
harness = "codex"
path = "~/agent-archive/raw/laptop/.codex/sessions"
```

`discover`, `sync`, `search`, `index` and `seal` all use these roots. `--root` replaces them, like
the defaults, for its harness. `index` refuses to run while a listed root is missing or empty, whatever
`--root` says: the sessions in it would look deleted and be dropped from the index. It also stops on
a mistake in the file, such as an unknown key or harness; the other commands log a warning and use
the defaults.

Grok Build trajectories are parsed by the signal/transcript extractors but are not auto-discovered.

`read_transcript` also reads Cursor's conversation JSON files, and `discover_cursor_sessions` finds
them under `~/.cursor`. They are not part of `discover`, `sync` or the transcript index, and Cursor's
SQLite store is not read.

Discovery and sync never modify or delete trajectories: a record keeps the source
`trajectory_path` but does not own the file, so keep (or back up) your trajectories. For Pi,
print-mode streams and unsupported session versions are skipped with a warning rather than
recorded as false no-ops, and a session Pi is still writing is read up to its last complete line.

For agy, the session id is the brain directory's full UUID. Fields the compact log marks in
`truncated_fields` are restored from the matching step in `transcript_full.jsonl`, and the index
re-reads a session when only that companion changes. Native results carry no call IDs, so tool
results are not paired with calls and git commits are not inferred. agy records no price, so
cost stays unknown. A runner-wrapper log (`session_meta` with `harness: "agy"`) retains
recorded `stream_event` text and completed tool calls/results when passed explicitly;
older summary-only wrappers retain the prompt and response. Wrapper tool pairs use the
recorded conversation/step identity, with the first active timestamp for the call
(completion time if absent) and completion timestamp for its result. Wrappers are not
auto-discovered.

### Behavior counters

`post-session` adds one row per session to `behavior-counters.jsonl` beside the session records: slow
searches, minutes left at the end, blocked waiting, failed tool calls and auto-compactions, with the
start time, run type, model, harness and harness version. The phrase that limits a session and the
queue commands differ per agent, so set your own; all are regular expressions:

```toml
[behavior]
enabled = true   # the default; false writes no rows
deadline_pattern = 'Stop by (\d\d):(\d\d) UTC'   # hour and minute; without a match, no "stopped early"
duration_pattern = 'You have ~?(\d+) minutes'   # instead, for prompts that give a length and no clock time
queue_pattern = 'gptodo (?:next|ready|status)'
```

After you change a phrase, the next `backfill` counts the older sessions again.

## Records and storage

Records are append-only JSONL (`session-records.jsonl`, one object per line); `rotate` moves old
records into monthly archive files.

```jsonl
{"session_id":"a1b2c3d4","timestamp":"2026-08-31T12:00:00+00:00","harness":"pi","provider":"openai-codex","model":"gpt-5.6-luna","run_type":"autonomous","category":"code","outcome":"productive","stop_reason":"stop","cost_usd":0.0004264,"duration_seconds":2400,"deliverables":["abc123"]}
```

Field notes:

- `session_id` is the record identity. Autonomous launchers should pass their
  existing immutable full run UUID to `post_session(session_id=...)` and carry
  the compact operator label separately as `session_label`. The label may
  repeat; never use it for joins, updates, or commit-trailer ownership.
  Legacy short-ID records remain readable without relabelling or deduplication.
  Attempt-kind stamping refuses a four-hex ID spanning distinct timestamps.
- `cc_session_uuid` is the Claude-native UUID, distinct from the outer run ID.
  `post_session(harness_session_id=...)` (or `CC_SESSION_ID`) persists it and
  checks parent `sessionId`/`session_id` fields before extraction. Missing,
  foreign or mixed IDs reject the trajectory: usage and work signals stay
  unset, `trajectory_path` is cleared, and `trajectory_rejection` retains the
  rejected path, expected ID and observed IDs. Process failure evidence is
  preserved. `sync --signals` and `regrade` also refuse foreign evidence when
  refreshing records with a native UUID. Legacy records without one retain
  their existing behaviour; these checks do not infer identity from model names.
- `session_label` is optional display metadata, independent of the harness's
  native session ID and any trajectory-binding sentinel. This API does not
  allocate a second run ID or migrate existing launcher consumers.

- `model` is the requested model, normalised via an alias table (`claude-opus-4-6` → `opus`,
  `anthropic/claude-sonnet-4-5` → `sonnet`); models without an alias just lose a known provider
  prefix (`openrouter/<org>/`, `anthropic/`, `openai/`, `openai-subscription/`, `xai/`), e.g.
  `openrouter/moonshotai/kimi-k3` → `kimi-k3`. `served_model` records what the provider reported serving,
  when the trajectory includes it.
- `cost_usd` is the USD-equivalent cost reported by the harness. Under OAuth/subscription access
  it can be a nominal API-equivalent value, not an incremental charge. Missing cost is `null`; a
  reported `0.0` is kept as a real observation.
- Token usage is stored alongside the record (input, output, cache-read, cache-creation, total),
  plus `sys_prompt_tokens` (first observed prompt) and `context_peak_tokens` (largest per-call
  prompt) where the trajectory allows, so analytics don't need to reparse trajectories.

## Development

```bash
uv run pytest packages/gptme-sessions/tests/ -v
```

The Pi parser is pinned to a specific upstream Pi session contract. After upgrading Pi or
refreshing fixtures, run the drift check (downloads Pi's release source; network failures are
errors, not passes):

```bash
cd packages/gptme-sessions && uv run python3 scripts/check_pi_compat.py
```


### Repeatable ATIF adapter and search comparison

`scripts/compare-atif-parity.py` (repository root) compares the native reader,
native accounting extractors and maintained ATIF adapters on the same immutable
local snapshots. It supports `claude-code`, `codex` and `antigravity-cli` manifests.
It is an offline research command for #3891; it changes no parser selection,
production index, native archive or ledger. The standalone script can import both
reader and records packages without adding a records dependency to the reader.

Use a Python 3.12+ environment with `atif[adapters,pydantic]==2.0.0`,
`gptme-sessions` and `gptme-session-records` installed. A private JSON manifest is
a list of objects with `harness`, absolute snapshot `path` and `expected_sha256`.
Give each distinct source its own content-addressed path. Keep the manifest and
snapshots outside git, including when several harness files share a basename.

```bash
python3 scripts/compare-atif-parity.py --manifest /private/snapshots/manifest.json \
  --output /tmp/atif-parity-aggregate.json
```

The report contains counts, source hashes, usage counters, single-pass timing
observations and CLI validation exits. It also compares eight fixed queries,
globally and per harness, using the production FTS schema/tokenizer/renderer and
search function. A visible-text ATIF flattening and an ATIF-with-reasoning control
expose membership/ranking and row-identity differences. They are experimental
views: an ATIF ordinal is not a native transcript citation. When one side falls back
to partial matches and the other has an exact match, `match_mode_comparable` is false and
the overlap and order metrics are null, since they would compare different match modes. No transcript text or
snippets enter the report; temporary indexes stay in a private temporary directory.
Parser errors print their exception class only, since detailed errors may quote
private records. A source change during the run fails the comparison.

Snapshots are read from bytes, so an `antigravity-cli` run does not restore fields
the compact log truncated from `transcript_full.jsonl`; native and ATIF both see the
truncated text. Each search is capped at 100 sessions, so a session ranked past the cap
on one side can appear as a native-only miss.

Timing fields have different interface costs and are not a controlled benchmark.
Schema validation does not establish accounting, lineage or search fidelity.
Run the comparison again after changing a reader or the installed ATIF version;
retain native formats as the archive of record.
