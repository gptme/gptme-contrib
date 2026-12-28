# gptme-activity-summary

Daily, weekly and monthly work reports ("what did I get done?") for AI agents
and humans — built from journals, GitHub activity, agent session logs, posted
tweets, sent email, and ActivityWatch time tracking, with an LLM writing the
narrative.

**Status:** beta. Used daily to summarize an autonomous gptme agent's work;
human mode is newer and less exercised.

> **Supersedes [whatdidyougetdone](https://github.com/TimeToBuildBob/whatdidyougetdone)** —
> the human work-report use case lives here now, with ActivityWatch as the
> primary time-tracking source and GitHub as an optional overlay.

## Two modes

- **Agent mode** (default) — reads an agent workspace's `journal/`, plus GitHub
  activity, gptme and Claude Code session stats (via
  [gptme-sessions](../gptme-sessions/README.md), including per-model token/cost
  breakdowns), posted tweets and sent email. Summaries are saved as Markdown
  under `knowledge/summaries/{daily,weekly,monthly}/` in the workspace.
- **Human mode** (`--mode human`) — no agent workspace needed. Uses
  [ActivityWatch](https://activitywatch.net) as the primary source, with your
  GitHub activity as an optional overlay. If ActivityWatch isn't running, its
  data is skipped and GitHub-only reports still work.

Agent workspaces following the
[gptme-agent-template](https://github.com/gptme/gptme-agent-template) layout work
out of the box. The tweet and email sources read `tweets/posted/*.yml` and
`email/sent/*.md` — the latter is where [gptmail](../gptmail/README.md) stores
sent mail. Missing sources are skipped.

### Source formats (agent mode)

Files that do not match these shapes are skipped silently.

- **Journal**: `journal/YYYY-MM-DD/*.md` (one directory per day). The older flat
  layout, `journal/YYYY-MM-DD*.md`, is still read by `daily`.
- **Standup**: `standup` reads only the `journal/YYYY-MM-DD/` directories and takes
  each entry's `**Outcome**:` line (a leading `productive —`-style status prefix is
  dropped). `self-merges.md` is skipped.
- **Tweets**: `tweets/posted/tweet_YYYYMMDD_*.yml` or `reply_YYYYMMDD_*.yml`. The date
  in the filename selects the day; the file needs non-empty `text` and an ISO
  `created_at`. `type`, `in_reply_to` and `context.original_tweet.{author,text}` are
  optional.
- **Email**: `email/sent/*.md` with RFC 822 headers (`Subject:`, `To:`, `Date:`,
  optional `In-Reply-To:`), a blank line, then the body. A message without a parsable
  `Date:` header is skipped.
- **GitHub**: needs an authenticated `gh` (`gh auth status` must succeed); otherwise
  GitHub data is skipped.

Summaries build on each other: `weekly` reads the saved daily summaries for the week
and `monthly` reads the saved weekly summaries for each ISO week touching the month
(the `.json` file when present, else the `.md`). For a week without a weekly summary,
such as the one still running on the 1st, `monthly` reads its daily summaries for the
days in the month. Generate the dailies first (`smart`
or `backfill`); `weekly` with no dailies saved exits with an error.

## Install

The package depends on other gptme-contrib workspace packages
(`gptme-sessions`, `gptme-session-records`), so install it from a gptme-contrib checkout:

```bash
git clone https://github.com/gptme/gptme-contrib
cd gptme-contrib
uv sync --all-packages          # whole workspace, or:
uv sync --package gptme-activity-summary
uv run gptme-activity-summary --help
```

The examples below assume the workspace venv is active (or prefix them with
`uv run`).

LLM summaries use the Claude Code CLI (`claude -p`), so `claude` must be
installed and logged in. Use `--raw` to skip the LLM in human mode. GitHub
data uses the `gh` CLI, which must be authenticated.

## Usage

### Agent mode (journal-based)

Run from the agent workspace (or set `GPTME_WORKSPACE`):

```bash
gptme-activity-summary daily --date yesterday
gptme-activity-summary weekly --week last
gptme-activity-summary monthly --month last

# Daily, plus weekly on Mondays and monthly on the 1st — good for a daily timer
gptme-activity-summary smart --date yesterday

# Regenerate a range of daily summaries
gptme-activity-summary backfill --from 2026-09-01 --to 2026-09-07

# Limit GitHub data to specific repos (repeatable)
gptme-activity-summary daily --repo gptme/gptme --repo gptme/gptme-contrib
```

### Human mode (ActivityWatch + optional GitHub)

```bash
gptme-activity-summary daily --mode human --date yesterday
gptme-activity-summary daily --mode human --date yesterday --github-user your-github-username
gptme-activity-summary weekly --mode human --week last --github-user your-github-username
gptme-activity-summary monthly --mode human --month last --github-user your-github-username

# Select the machine when ActivityWatch has buckets from multiple hosts
gptme-activity-summary daily --mode human --aw-host my-laptop

# Print the source data without LLM summarization
gptme-activity-summary weekly --mode human --week last --github-user your-github-username --raw
```

ActivityWatch reports cover one host at a time. Without `--aw-host`, the sole
window-watcher host is selected automatically. If multiple window hosts exist,
the report lists them and asks you to choose; an unknown host also produces a
diagnostic instead of falling back to another machine. Window, AFK, and browser
buckets are matched to that same hostname. Host selection uses bucket metadata;
it does not combine machines into a single timeline.

Website totals derive domains from ordinary URL events with ActivityWatch's
URL-splitting transform before grouping, with the selected host's AFK filtering
when available.

Missing or ambiguous AFK data leaves window time unfiltered and explicitly
labelled as such. Missing or ambiguous browser data omits website totals. Multiple
buckets of the same watcher type on the selected host are skipped with a coverage
warning rather than merged or chosen arbitrarily. Raw reports and model inputs
include the selected hostname and coverage warnings. A report containing only
coverage diagnostics, with no application or GitHub activity, skips the model.

## Commands

| Command | Purpose | Key options |
|---------|---------|-------------|
| `daily` | One day | `--date` (`YYYY-MM-DD`, `today`, `yesterday`), `--mode`, `--github-user`, `--aw-host`, `--raw`, `--repo` |
| `weekly` | One ISO week | `--week` (`YYYY-Www`, `current`, `last`), same as above |
| `monthly` | One month | `--month` (`YYYY-MM`, `current`, `last`), same as above |
| `smart` | Daily + weekly/monthly when due | `--date`, `--repo` |
| `backfill` | Daily summaries for a date range | `--from` (required), `--to`, `--force`, `--repo` |
| `standup` | Standup context from recent journal outcomes | `--since` (`24h`, `3d`, ISO time), `--format json\|text`, `--limit`, `--include-low-signal` |
| `drift` | Compare dated intentions with AW category time, locally | `--intents`, `--days`, `--end`, `--source`, `--aw-host`, `--workspace`, `--limit`, `--format` |
| `stats` | Journal entry and existing-summary counts | — |

Global options: `-v/--verbose`, `--dry-run` (print without saving).

`--repo` defaults to the workspace's own `origin` repository plus the gptme
project repos.

## Intent and activity drift

`drift` compares **explicit category-share intentions** with complete UTC days
of ActivityWatch time. It runs locally, without a model, and prints candidate
questions with daily evidence. It does not send notifications or write files.
The intended consumer is a daily briefing that owns delivery and feedback.

Intent categories must belong to the source's known vocabulary. Window time uses
configured AW category rules (including categories with no time in the evaluated
window); agent-session time uses category labels from the selected host/workspace
in the 30 complete UTC days ending at `--end`. Unknown categories produce an
explicit abstention, never a zero-time finding. A known category with zero time
still produces a shortfall when the other coverage requirements pass. The
lookback supplies vocabulary only; it does not add time to the evaluated days.

Create a version-1 YAML intent ledger (the order is your priority order):

```yaml
version: 1
intents:
  - id: release-week
    statement: Give the release at least half my recorded work time
    category: [Work, Release]
    declared_on: 2026-12-01
    through: 2026-12-10
    min_share: 0.5
```

Ledger dates use **UTC**, matching the observation buckets. `declared_on` is the
UTC calendar date on which the intention was stated, not the user's local date;
convert the declaration time to UTC before recording its date. For example,
2026-12-03 at 21:00 in UTC-5 is 2026-12-04 in UTC: record
`declared_on: 2026-12-04`. That entire UTC day is excluded, so the first eligible
day is December 5. `through` is the inclusive final UTC date. The date-only ledger
does not infer a timezone or convert local dates.

Category paths match whole components and descendants, so
`[Work, Release]` includes `[Work, Release, Build]`, but not `[Work, Releases]`.
Shares are user-supplied fractions in `(0, 1]`; priorities or prose are never
silently converted into time targets. To re-plan, close the old `through` date
and append a new intention with a new id. Keep old records for context.

```bash
# Last three complete UTC days; --aw-host selects one machine
# The ledger below must have intentions applicable to the selected dates.
gptme-activity-summary drift --intents intents.yaml --aw-host laptop

# Read a longer window or print the questions and evidence as text
gptme-activity-summary drift --intents intents.yaml --days 7 --format text

# Agent sessions, scoped to an exact workspace label and host
gptme-activity-summary drift --intents intents.yaml --source agent-session \
  --aw-host workstation --workspace my-agent
```

For agent sessions, categories are **single-component watcher category labels**
(e.g. `[code]`). A hierarchical intent against this flat source explicitly
abstains. A category emitted in the scoped 30-day vocabulary can have zero time
in the evaluated days and still produce a shortfall. A label absent throughout
that lookback causes an unknown-category abstention: this source cannot distinguish
a typo from an intention neglected for the entire lookback. Use exact watcher
category labels; AW window-category settings do not define this flat vocabulary.
If the vocabulary was not loaded, the detector instead reports that the source
category vocabulary is unavailable. Time is summed **session time**, including concurrent sessions;
it can exceed 24 hours per day and does not measure human active time. Session
contents, model names, window titles and URLs are not included in drift output.

A finding requires at least three consecutive complete days after declaration,
and a share below the target on **every** eligible day in the requested window.
One off-day does not fire. The detector abstains on stale data (latest day more
than two days old), gaps, mixed hosts or time bases, less than one recorded hour
per day, over 20% uncategorized time, unavailable category rules or ambiguous
sources. Window time also needs AFK filtering. Optional browser coverage does
not affect category drift. All calculations use the category aggregation's own
total as the denominator, avoiding a second fetch for the same evidence.

`--end` selects the last observation day, while freshness is always measured
against the real current UTC date. Only yesterday and the day before are fresh;
older windows explicitly abstain. This command supplies current briefing
candidates. A historical replay mode is outside this initial interface.

JSON distinguishes `findings`, `silent` and `abstained`. Findings include the
original statement and dates, target, hostname, time basis, daily matched/total
seconds, observed shares and largest category. Missing observations never count
as zero effort. Totals describe recorded time, not unobserved work or outcomes.
The thresholds are conservative initial heuristics tested on synthetic cases;
they have not been calibrated against human feedback.

The default budget is two questions **per invocation** (`--limit 1..3`). A daily
interruption cap, seven-day dismissal suppression and endorsement tracking belong
to the delivering briefing and are not implemented by this primitive. Repeated
manual invocations can repeat questions. Human data needs the user's own intent
ledger and local AW access; no service or background collection is installed.

## Configuration

| Environment variable | Effect |
|----------------------|--------|
| `GPTME_WORKSPACE` | Agent workspace root (default: gptme's workspace detection, then the git root) |
| `AW_SERVER` | ActivityWatch server URL (default `http://localhost:5600`) |
| `GPTME_CC_FALLBACK_CREDS` | Colon-separated Claude credential files to try when the active subscription hits a permanent quota/auth failure |
| `GPTME_CC_CMD_PREFIX` | Command prefix for invoking `claude` (e.g. a credential wrapper) |
| `GPTME_ACTIVITY_SUMMARY_GPTME_FALLBACK` | Set to `1` to fall back to `gptme` (via OpenRouter) when all Claude attempts fail (e.g. quota exhausted). Off by default because it sends journal content to an external model |
| `GPTME_ACTIVITY_SUMMARY_GPTME_MODEL` | Model for the gptme fallback |

`AW_SERVER` accepts an absolute `http://` or `https://` URL with a hostname and
an optional port. If omitted, the port defaults to 80 for HTTP and 443 for
HTTPS. An empty path or `/` is allowed. Paths, credentials, query strings,
fragments, malformed URLs, and invalid ports are rejected; ActivityWatch data
is then treated as unavailable.

### Backend trace retention

Backend calls keep their traces; nothing is pruned automatically. The gptme
fallback stores each invocation under
`$XDG_STATE_HOME/gptme-activity-summary/gptme-*` (default
`~/.local/state/gptme-activity-summary/`), including the conversation plus
`stdout.log` and `stderr.log` (with partial output on timeout); the path is
logged before the child starts.

Claude calls require a CLI with `--session-id` support. Each attempt (retries
and alternate credential slots included) clears the parent session identity and
uses a fresh `--session-id`. Ordinary calls keep Claude's native project
trajectories; alternate credential slots run in private `claude-slot-*` state
directories, and only the temporary credential symlink is removed afterwards.

Traces may contain journal content and provider diagnostics — keep their
private permissions when archiving, and don't follow a conversation's
`workspace` symlink when copying them.

## License

MIT
