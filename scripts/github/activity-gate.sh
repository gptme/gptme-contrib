#!/usr/bin/env bash
# GitHub activity gate — lightweight pre-check for monitoring scripts.
#
# Checks GitHub for actionable activity (PR updates, CI failures, notifications)
# using state-tracked timestamps to avoid re-reporting old items.
#
# Exit codes:
#   0 = actionable work found (work items printed to stdout)
#   1 = no actionable work found (nothing printed)
#   2 = usage error, or the scan crashed (nothing printed)
#
# Usage:
#   activity-gate.sh --author AUTHOR [--org ORG] [--repo EXTRA_REPO]... [--state-dir DIR]
#   (--org and --repo are mutually exclusive or combinable; at least one is required)
#
# Examples:
#   # Check gptme org + specific extra repo
#   activity-gate.sh --author TimeToBuildBob --org gptme --repo ErikBjare/bob
#
#   # Check specific repos only (no org scan — saves GraphQL budget)
#   activity-gate.sh --author TimeToBuildBob --repo gptme/gptme --repo gptme/gptme-contrib
#
#   # Use as a gate before spawning an LLM session
#   if work=$(./activity-gate.sh --author MyBot --org myorg); then
#       echo "Work found, spawning session..."
#       echo "$work"
#   else
#       echo "Nothing to do."
#   fi
#
# Design notes & gotchas:
#
#   State tracking: Each check type uses files in STATE_DIR to remember what
#   it last saw. On first run, all items are seeded (state created) but NOT
#   reported — only changes after the first run trigger output.
#
#   PR update filtering: Not all updatedAt bumps are worth a session.
#   We skip: (1) the AUTHOR's own comments (self-triggered), and
#   (2) comments that @-mention someone other than AUTHOR (e.g. "@greptileai
#   review" — human talking to a bot, not to us). Bot reviews (Greptile etc.)
#   ARE allowed through — they contain actionable feedback.
#
#   GitHub comment types: `gh pr list --json comments` returns issue-style
#   comments only (the general discussion thread). Inline review comments
#   (left on specific lines of code) only appear in `latestReviews`. Both
#   can bump updatedAt, so we check both and compare timestamps.
#
#   CI failure dedup: Tracked by a hash of all check conclusions. Re-triggers
#   only when CI state actually changes (e.g. new failure, or failure resolves).
#   Caveat: pending/in-progress checks have empty conclusions that change when
#   they complete, causing a state change even if the final result is the same.
#
#   Merge conflicts: NOT state-tracked (intentionally). A conflicting PR should
#   nag every run until resolved.
#
#   Assigned issues: resolution is keyed on the LAST ACTOR, not the timestamp
#   watermark used elsewhere. An assigned issue keeps surfacing until AUTHOR is
#   the last commenter — so it does NOT follow the "seed on first sight, don't
#   report" rule above (first sight with someone else holding the ball emits
#   immediately). This self-heals dropped sessions: a watermark would mark the
#   issue handled the moment it emitted, so one missed session silenced it
#   forever. Re-nag cooldown (1h) prevents flooding. Each run refreshes the
#   assigned-issue list so updatedAt and the comment count are current, and
#   reuses a comment body only while that pair still matches. GitHub timestamps
#   are one-second precision, so a reply in the same second only moves the count.
#
#   Greptile score sweep: Proactively finds PRs with low Greptile scores (< 5/5)
#   that need code fixes. Greptile updates comments in-place, so updatedAt never
#   bumps — without this sweep, low-scored PRs sit indefinitely. State-tracked
#   by score + HEAD SHA with 1-hour cooldown. Costs 1 extra REST API call per
#   open PR (issue comments endpoint). HEAD SHA comes from fetch_pr_data().
#
#   Notifications: Filters for actionable reasons (review_requested, mention,
#   assign, author, comment). State-tracked by notification ID + updated_at:
#   follow-ups on the same thread reuse the same ID but advance updated_at, so
#   the gate re-emits when updated_at advances. State files store the last-seen
#   updated_at timestamp. State files accumulate in STATE_DIR/notif-*.state.
#   GitHub notifications clear when marked as read upstream, so old state files
#   become inert.
#
#   Maintainer fix requests: a whole-line `@TimeToBuildBob fix` comment from an
#   OWNER/MEMBER/COLLABORATOR forces a reviewer_needs_fix item for that PR even
#   when every organic route is quiet (clean AI verdict, Greptile 5/5, or inside
#   the 1h cooldown). Served-ness is derived from GitHub — the 👀 reaction we post
#   on the trigger comment IS the watermark, so exactly one item is emitted per
#   trigger comment and no state file can drift. See check_fix_requests().
#
#   Item grouping: This gate emits one item per event (a PR can produce separate
#   pr_update, ci_failure, and merge_conflict items). Callers that dispatch
#   per-item sessions should group items by repo#number before dispatching to
#   avoid redundant sessions investigating the same PR/issue independently.
#
#   Merge readiness: Finds PRs with CLEAN mergeStateStatus, MERGEABLE status,
#   and acceptable Greptile score (>= 5 or no review). Unlike other checks,
#   first-time discovery DOES emit immediately — merge-ready PRs are actionable.
#   State-tracked with 12-hour cooldown; re-emits on HEAD SHA change.
#
#   API efficiency: cached PR data is fetched once per repo via fetch_pr_data()
#   and shared across the state-tracked checks (PR updates, CI failures,
#   Greptile sweep). Merge-sensitive checks (merge conflicts, merge-ready) use
#   a short-TTL fetch (GH_CACHE_TTL_LIVE_PR, default 180s) instead of bypassing
#   cache entirely, keeping merge-conflict detection fresh within ~4 minutes.
#   This reduces gh pr list calls from 3N to ~1.5N on average (where N = number
#   of repos), while cutting uncached live-PR calls by ~50%.
#   The repo list from discover_repos() is cached for 1 hour.
#
#   Parallelism: Per-repo work runs concurrently (up to 8 repos at once).
#   State files are repo-prefixed, so there's no cross-repo contention.
#   Results are collected via temp files. On a 13-repo org, this reduces
#   wall-clock time from ~27s to ~7s.
#
#   Subshell note: Several checks pipe into `while read` loops, which run in
#   subshells. Variable modifications inside these loops don't propagate to the
#   parent. This is fine because output is captured via stdout, not variables.

set -euo pipefail

# Marker stamped on every comment by Bob's self-hosted AI reviewer
# (ErikBjare/bob#1122). It posts through Bob's user account rather than a
# GitHub App, so without this its reviews are indistinguishable from the agent
# talking to itself and get silenced by the self-trigger guard. Matches both
# the summary comment (`<!-- bob-ai-review {...} -->`) and inline findings
# (`<!-- bob-ai-review-finding -->`). The reviewer stamps summary comments at
# the end, so this marker cannot be anchored to the first line.
AI_REVIEW_MARKER_RE='^<!-- bob-ai-review(-finding| \{.*\}) -->$'

# Head-scoped marker PM writes when a path-policy head is classified
# `human_merge_required`. Defined once so the grep/jq matchers cannot drift.
PM_HUMAN_MERGE_MARKER="${PM_HUMAN_MERGE_MARKER:-bob-pm-human-merge-required}"

# --- Parse args ---
AUTHOR=""
ORG=""
EXTRA_REPOS=()
STATE_DIR="/tmp/github-activity-gate-state"
FORMAT="markdown"  # markdown (human-readable) or jsonl (one JSON object per work item)

while [[ $# -gt 0 ]]; do
    case $1 in
        --author) AUTHOR="$2"; shift 2 ;;
        --org) ORG="$2"; shift 2 ;;
        --repo) EXTRA_REPOS+=("$2"); shift 2 ;;
        --state-dir) STATE_DIR="$2"; shift 2 ;;
        --format) FORMAT="$2"; shift 2 ;;
        -h|--help)
            echo "Usage: $0 --author AUTHOR [--org ORG] [--repo EXTRA_REPO]... [--state-dir DIR] [--format FORMAT]"
            echo ""
            echo "Checks GitHub for actionable activity. Exits 0 with work items on stdout"
            echo "if activity found, exits 1 silently if nothing to do."
            echo ""
            echo "Options:"
            echo "  --author    GitHub username to check PRs/issues for (required)"
            echo "  --org       GitHub org to scan all repos from (optional if --repo provided)"
            echo "  --repo      Repo to check, e.g. owner/repo (can be repeated; replaces --org if no org given)"
            echo "  --state-dir Directory for state tracking files (default: /tmp/github-activity-gate-state)"
            echo "  --format    Output format: 'markdown' (default) or 'jsonl' (one JSON object per item)"
            echo ""
            echo "JSONL format: {\"type\":\"pr_update|ci_failure|merge_ready|reviewer_needs_fix|reviewer_needs_improvement|assigned_issue|notification\","
            echo "               \"source\":\"greptile|ai-review|human\" (reviewer_needs_* only), \"severity\":\"major|minor\" (reviewer_needs_* only),"
            echo "               \"repo\":\"owner/repo\", \"number\":123, \"title\":\"...\", \"detail\":\"...\"}"
            exit 0
            ;;
        *) echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done

if [ -z "$AUTHOR" ]; then
    echo "Error: --author is required" >&2
    exit 2
fi
# The bot account is almost always the same identity as --author: comments are
# posted via `gh` auth (the running agent's handle), which is what forks pass as
# --author. Default BOT_USERNAME to it so a fork does not have to know to set a
# second identity variable. Override BOT_USERNAME only when the posting account
# genuinely differs from the author being polled. (Bob passes
# --author TimeToBuildBob, so this reproduces the old hardcoded default exactly.)
BOT_USERNAME="${BOT_USERNAME:-$AUTHOR}"
if [ -z "$ORG" ] && [ ${#EXTRA_REPOS[@]} -eq 0 ]; then
    echo "Error: --org or at least one --repo is required" >&2
    exit 2
fi

if [ "$FORMAT" != "markdown" ] && [ "$FORMAT" != "jsonl" ]; then
    echo "Error: --format must be 'markdown' or 'jsonl'" >&2
    exit 2
fi

mkdir -p "$STATE_DIR"

# --- Functions ---

# Portable hash function (works on both Linux and macOS)
portable_hash() {
    if command -v md5sum &>/dev/null; then
        md5sum | cut -c1-16
    elif command -v shasum &>/dev/null; then
        shasum -a 256 | cut -c1-16
    else
        # Fallback: use cksum (POSIX, always available)
        cksum | cut -d' ' -f1
    fi
}

# --- Issue/PR comment reads: one canonical, cacheable request shape ---
# Every comment read in this script goes through these helpers so the request
# argv is identical (`gh api repos/R/issues/N/comments?per_page=100 --paginate`)
# — the same shape PM's own handoff probes use. Bob's gh wrapper replays a
# paginated comments list when a cheap conditional GET of issues/N 304s, but
# it keys the replay on the full argv: three different `--jq` filters per PR
# meant three cache entries and three full refetches whenever the PR moved, and
# `--slurp` reads bypassed the replay cache entirely (measured 2026-10-02: ~200
# of ~360 core REST calls per PM gate run were these reads). Filters now run
# locally on the flattened list instead of via `gh --jq`.
#
# Echoes one flat JSON array of comments (oldest first). `flatten` accepts both
# gh's concatenated per-page arrays and an already-slurped array of pages.
# Returns non-zero when the API call or parse fails.
#
# One run asks about the same thread from several checks (Greptile score, AI
# verdict, maintainer handoff), so a run reads each thread once: 39 of 163 reads
# in a measured run were repeats. The memo lives in the run's own temp dir and
# goes with it, and is dropped before the notification checks; a failed read is
# not kept.
# shellcheck source=activity-gate-comments-cache.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-comments-cache.sh"
# shellcheck source=activity-gate-assigned-state.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-assigned-state.sh"

# Args: repo number [expected_updated_at] [expected_count]
# With expected_count, a list of another length is returned but not cached: the
# comments call can lag the issue list, and the old comments would then be
# served under the new activity key until the TTL.
fetch_issue_comments_json() {
    local repo=$1 number=$2 expected_updated_at=${3:-} expected_count=${4:-} raw memo=""
    [ "$expected_updated_at" = "null" ] && expected_updated_at=""
    if [ -n "${PARALLEL_TMPDIR:-}" ]; then
        # Dot-prefixed: the result collector globs $PARALLEL_TMPDIR/*. "__" keeps
        # a-b/c and a/b-c apart: an owner login cannot contain an underscore.
        memo="$PARALLEL_TMPDIR/.comments-${repo//\//__}-${number}"
        # A fresh decision must not inherit a memo populated from disk, but
        # repeated fresh reads can still share this run's live snapshot.
        if [ "${ACTIVITY_GATE_BYPASS_COMMENTS_CACHE:-0}" = "1" ]; then
            memo="${memo}-live"
        elif [ -n "$expected_updated_at" ]; then
            memo="${memo}-${expected_updated_at//[^A-Za-z0-9_.-]/_}"
        fi
        if [ -s "$memo" ]; then
            cat "$memo"
            return 0
        fi
    fi
    if declare -F _activity_gate_cache_read >/dev/null 2>&1 \
            && _activity_gate_cache_read comments "$repo" "$number" "${GH_CACHE_TTL_COMMENTS:-0}" "$memo" "$expected_updated_at"; then
        return 0
    fi
    raw=$(gh api "repos/${repo}/issues/${number}/comments?per_page=100" --paginate 2>/dev/null) \
        || return 1
    raw=$(printf '%s' "$raw" | jq -cs 'flatten' 2>/dev/null) || return 1
    if declare -F _activity_gate_cache_write >/dev/null 2>&1 \
            && { [ -z "$expected_count" ] || [ "$(printf '%s' "$raw" | jq 'length')" = "$expected_count" ]; }; then
        _activity_gate_cache_write comments "$repo" "$number" "${GH_CACHE_TTL_COMMENTS:-0}" "$raw" "$expected_updated_at"
    fi
    if [ -n "$memo" ]; then
        # BASHPID, not $$: parallel repo subshells share $$.
        { printf '%s\n' "$raw" > "$memo.$BASHPID" && mv "$memo.$BASHPID" "$memo"; } 2>/dev/null \
            || rm -f "$memo.$BASHPID" 2>/dev/null || true
    fi
    printf '%s\n' "$raw"
}

# Echoes one flat JSON array of submitted PR reviews. A single page
# (per_page=100) is a plain conditional GET the wrapper can answer with a 304;
# only a full first page pays for the paginated walk.
fetch_pr_reviews_json() {
    local repo=$1 number=$2 raw count memo=""
    if [ -n "${PARALLEL_TMPDIR:-}" ]; then
        memo="$PARALLEL_TMPDIR/.reviews-${repo//\//__}-${number}"
        if [ -s "$memo" ]; then
            cat "$memo"
            return 0
        fi
    fi
    if declare -F _activity_gate_cache_read >/dev/null 2>&1 \
            && _activity_gate_cache_read reviews "$repo" "$number" "${GH_CACHE_TTL_REVIEWS:-0}" "$memo"; then
        return 0
    fi
    raw=$(gh api "repos/${repo}/pulls/${number}/reviews?per_page=100" 2>/dev/null) || return 1
    raw=$(printf '%s' "$raw" | jq -cs 'flatten' 2>/dev/null) || return 1
    count=$(printf '%s' "$raw" | jq 'length' 2>/dev/null) || return 1
    if [ "${count:-0}" -ge 100 ]; then
        raw=$(gh api "repos/${repo}/pulls/${number}/reviews?per_page=100" --paginate 2>/dev/null) \
            || return 1
        raw=$(printf '%s' "$raw" | jq -cs 'flatten' 2>/dev/null) || return 1
    fi
    if declare -F _activity_gate_cache_write >/dev/null 2>&1; then
        _activity_gate_cache_write reviews "$repo" "$number" "${GH_CACHE_TTL_REVIEWS:-0}" "$raw"
    fi
    if [ -n "$memo" ]; then
        { printf '%s\n' "$raw" > "$memo.$BASHPID" && mv "$memo.$BASHPID" "$memo"; } 2>/dev/null \
            || rm -f "$memo.$BASHPID" 2>/dev/null || true
    fi
    printf '%s' "$raw"
}

# Emit a work item in the configured format.
# Args: type repo number title detail
emit_item() {
    local type=$1 repo=$2 number=$3 title=$4 detail=${5:-} source=${6:-} severity=${7:-}
    if [ "$FORMAT" = "jsonl" ]; then
        jq -cn --arg t "$type" --arg r "$repo" --argjson n "$number" --arg title "$title" \
            --arg d "$detail" --arg src "$source" --arg sev "$severity" \
            'if $src != "" then {type: $t, source: $src, severity: $sev, repo: $r, number: $n, title: $title, detail: $d}
             else {type: $t, repo: $r, number: $n, title: $title, detail: $d} end'
    else
        local label
        case "$type" in
            pr_update)              label="PR" ;;
            ci_failure)             label="CI FAIL" ;;
            assigned_issue)         label="Issue" ;;
            notification)           label="Notification" ;;
            master_ci_failure)      label="MASTER CI" ;;
            merge_conflict)         label="CONFLICT" ;;
            reviewer_needs_fix)     label="REVIEW FIX${source:+ ($source)}" ;;
            reviewer_needs_improvement) label="REVIEW${source:+ ($source)}" ;;
            merge_ready)            label="MERGE READY" ;;
            *)                      label="$type" ;;
        esac
        echo "$repo — $label #$number: $title ($detail)"
    fi
}

discover_repos() {
    # When --org is omitted, only EXTRA_REPOS (--repo flags) are scanned.
    if [ -z "$ORG" ]; then
        for r in "${EXTRA_REPOS[@]}"; do echo "$r"; done
        return
    fi

    # Cache repo list for 1 hour by default — org membership rarely changes.
    # Override with GH_CACHE_TTL_REPO (seconds).
    local cache_file="$STATE_DIR/repo-list-${ORG}.cache"
    local cache_max_age="${GH_CACHE_TTL_REPO:-3600}"

    if [ -f "$cache_file" ]; then
        local cache_age
        local mtime
        mtime=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || echo "")
        if [ -z "$mtime" ]; then
            echo "WARN: stat failed on cache file, skipping cache" >&2
            rm -f "$cache_file"
        else
            cache_age=$(( $(date +%s) - mtime ))
            if [ "$cache_age" -lt "$cache_max_age" ]; then
                cat "$cache_file"
                for r in "${EXTRA_REPOS[@]}"; do echo "$r"; done
                return
            fi
        fi
    fi

    local repos
    repos=$(gh repo list "$ORG" --limit 50 --json nameWithOwner --jq '.[].nameWithOwner' 2>/dev/null || true)
    if [ -n "$repos" ]; then
        echo "$repos" > "$cache_file"
    fi
    echo "$repos"
    for r in "${EXTRA_REPOS[@]}"; do echo "$r"; done
}

# Per-repo GraphQL response cache. Project monitoring runs every 2 minutes
# across 50 repos, so the old defaults implied roughly 750 PR-data fetches/hr
# plus 500/hr each for assigned-issue and master-CI fetches (~1,750/hr total).
# Raising the defaults to 480s / 600s / 600s drops those lanes to ~375 / 300 /
# 300 fetches/hr (~975/hr total) without changing cadence.
#
# Override via env: GH_CACHE_TTL_PR / GH_CACHE_TTL_ISSUE / GH_CACHE_TTL_RUN /
# GH_CACHE_TTL_LIVE_PR / GH_CACHE_LOCK_TIMEOUT (seconds).
# Set any to 0 to bypass the cache (useful for diagnostics).
GH_CACHE_DIR="${GH_CACHE_DIR:-$STATE_DIR/gh-cache}"
# Increased from 240→480 and 300→600 (2026-05-21) after GraphQL rate-limit regression.
# At a 2-minute cadence, the PR-data lane drops from ~750 fetches/hr to ~375/hr
# (75% cache hit instead of 50%).
# GH_CACHE_TTL_LIVE_PR (default 180s) added 2026-07-08: the live-PR fetch lane for
# merge-sensitive checks (conflicts, merge-ready, review state) was unbounded (TTL=0),
# costing 1 extra GraphQL call per repo with open PRs per monitoring cycle. With a
# 180s TTL and 2-minute cadence, repos with PRs still get a fresh fetch every ~4
# minutes while halving live-PR GraphQL calls (~75/hr per repo vs ~150/hr).
# Set to 0 to restore the original uncached behaviour (useful for debugging).
# See: tasks/github-graphql-rate-limit-regression.md
GH_CACHE_TTL_PR="${GH_CACHE_TTL_PR:-480}"
GH_CACHE_TTL_ISSUE="${GH_CACHE_TTL_ISSUE:-600}"
GH_CACHE_TTL_RUN="${GH_CACHE_TTL_RUN:-600}"
GH_CACHE_TTL_LIVE_PR="${GH_CACHE_TTL_LIVE_PR:-180}"
# Per-PR/issue comments and reviews cache in GH_CACHE_DIR across runs.
# Defaults to GH_CACHE_TTL_LIVE_PR so freshness stays aligned and setting
# GH_CACHE_TTL_LIVE_PR=0 bypasses both. Set either to 0 to disable individually.
GH_CACHE_TTL_COMMENTS="${GH_CACHE_TTL_COMMENTS:-$GH_CACHE_TTL_LIVE_PR}"
GH_CACHE_TTL_REVIEWS="${GH_CACHE_TTL_REVIEWS:-$GH_CACHE_TTL_LIVE_PR}"
# Review-thread probe for merge_ready (see pr_has_unresolved_human_thread).
GH_CACHE_TTL_REVIEW_THREADS="${GH_CACHE_TTL_REVIEW_THREADS:-1800}"
# Non-comment-bump actor probe (see fetch_pr_noncomment_actor).
GH_CACHE_TTL_NONCOMMENT_ACTOR="${GH_CACHE_TTL_NONCOMMENT_ACTOR:-1800}"
GH_CACHE_LOCK_TIMEOUT="${GH_CACHE_LOCK_TIMEOUT:-30}"

gh_cache_fetch_and_store() {
    local producer="$1" cache_file="$2" safe_key="$3" has_fallback="$4" fallback="${5-}"
    local out tmp_file
    if out=$(eval "$producer"); then
        if [ -n "$out" ]; then
            tmp_file=$(mktemp "$GH_CACHE_DIR/${safe_key}.json.tmp.XXXXXX" 2>/dev/null || printf '')
            if [ -n "$tmp_file" ]; then
                # Write via temp file + rename so readers never observe partial JSON.
                if ! printf '%s' "$out" > "$tmp_file" || ! mv "$tmp_file" "$cache_file"; then
                    rm -f "$tmp_file"
                fi
            fi
        fi
        printf '%s' "$out"
        return 0
    fi
    if [ "$has_fallback" = "1" ]; then
        printf '%s' "$fallback"
        return 0
    fi
    return 1
}

# Read cached value if fresh enough, else run the producer command and cache its
# stdout. The producer is passed as a single shell-evaluated string so callers
# can include flags and pipes.
#
# Thundering-herd prevention: when the cache is stale, a flock-based lock
# serializes concurrent callers. The first caller acquires the lock, fetches,
# and writes the cache. Subsequent callers, after the lock is released,
# find the cache fresh via double-checked locking and return immediately
# without making another GitHub API call. Requires util-linux flock (Linux).
#
# Args:
#   $1 — cache key (filesystem-safe; will be normalized)
#   $2 — TTL seconds (0 = no cache)
#   $3 — producer command (eval'd in subshell)
#   $4 — fallback stdout to emit on producer failure (optional; not cached)
gh_cache_get_or_fetch() {
    local key="$1" ttl="$2" producer="$3" fallback="${4-}"
    if [ "$ttl" -le 0 ]; then
        # `gh api` prints the body of a refused call: only a success is an answer.
        local fetched
        if fetched=$(eval "$producer"); then
            printf '%s\n' "$fetched"
            return 0
        fi
        if [ $# -ge 4 ]; then
            printf '%s' "$fallback"
            return 0
        fi
        return 1
    fi
    mkdir -p "$GH_CACHE_DIR" 2>/dev/null || true
    # Normalize key: replace slashes with `-`
    local safe_key="${key//\//-}"
    local cache_file="$GH_CACHE_DIR/${safe_key}.json"
    # Fast path: cache is fresh — return without acquiring a lock
    if [ -f "$cache_file" ]; then
        local mtime
        mtime=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || echo "")
        if [ -n "$mtime" ]; then
            local age=$(( $(date +%s) - mtime ))
            if [ "$age" -lt "$ttl" ]; then
                cat "$cache_file"
                return 0
            fi
        fi
    fi
    # Slow path: cache is stale or missing. Serialize with flock to prevent the
    # thundering-herd pattern where N concurrent monitoring sessions simultaneously
    # see an expired cache and each fires a separate GitHub API call.
    # After acquiring the lock, re-check the cache (double-checked locking):
    # a sibling session may have populated it while we waited.
    local lock_file="$GH_CACHE_DIR/${safe_key}.lock"
    local has_fallback=0
    [ $# -ge 4 ] && has_fallback=1
    if command -v flock &>/dev/null; then
        {
        flock -w "$GH_CACHE_LOCK_TIMEOUT" -x 200 2>/dev/null || true
        # Double-check after waiting for the lock: another session may have populated cache.
        # If the lock timed out, the fetch below proceeds without blocking forever.
        if [ -f "$cache_file" ]; then
            local mtime2
            mtime2=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || echo "")
            if [ -n "$mtime2" ]; then
                local age2=$(( $(date +%s) - mtime2 ))
                if [ "$age2" -lt "$ttl" ]; then
                    cat "$cache_file"
                    return 0
                fi
            fi
        fi
        gh_cache_fetch_and_store "$producer" "$cache_file" "$safe_key" "$has_fallback" "$fallback"
    } 200>"$lock_file"
    else
        # flock not available (macOS, Alpine, minimal containers): direct fetch
        gh_cache_fetch_and_store "$producer" "$cache_file" "$safe_key" "$has_fallback" "$fallback"
    fi
}

# Raw GraphQL search for authored open PRs (task 2.23).
#
# `gh pr list --author` takes the search path, and gh resolves the SearchType
# enum with a per-invocation capability probe — a second POST its own response
# cache does not serve. Every `--author` list therefore costs 2 requests / 2
# points regardless of projection (measured: dropping statusCheckRollup is a
# no-op). Raw GraphQL issues the same search as a single 1-point request.
#
# The selection mirrors `gh pr list --json
# number,title,updatedAt,comments,latestReviews,statusCheckRollup,mergeable,mergeStateStatus,headRefOid,isDraft`
# so the downstream jq consumers are unchanged. statusCheckRollup is required by
# check_ci_failures (only .conclusion/.state are read).
#
# Page size stays 30 (matching the replaced `gh pr list` default) rather than
# asking for 100 in one shot: GitHub's point cost is a function of `first`, so
# `first: 30` measures 1 point while `first: 100` measures 3. The one-page case
# is the common one — authored open PR counts sit well under 30 — and pagination
# only spends additional points on repos that actually exceed a page.
PR_SEARCH_PAGE_SIZE=30
PR_SEARCH_GRAPHQL_QUERY='
fragment pr on PullRequest{number,title,updatedAt,comments(first: 100) {nodes {id,author{__typename,login,...on User{id,name}},authorAssociation,body,createdAt,includesCreatedEdit,isMinimized,minimizedReason,reactionGroups{content,users{totalCount}},url,viewerDidAuthor},pageInfo{hasNextPage,endCursor},totalCount},latestReviews(first: 100) {nodes {author{__typename,login},authorAssociation,submittedAt,body,state}},mergeable,mergeStateStatus,headRefOid,isDraft,statusCheckRollup{contexts(first:100){nodes{... on CheckRun{name,status,conclusion,startedAt,completedAt,detailsUrl,checkSuite{workflowRun{event,workflow{id,name}}}} ... on StatusContext{context,state,description,targetUrl,createdAt}}}}}
query PullRequestSearch($q: String!, $type: SearchType!, $limit: Int!, $endCursor: String) {
  search(query: $q, type: $type, first: $limit, after: $endCursor) {
    issueCount
    nodes { ...pr }
    pageInfo { hasNextPage endCursor }
  }
}
'

# Emit authored open-PR data for one repo in gh's `--json` shape.
# Prefers the raw GraphQL search (1 request / 1 point per page) and falls back to
# the legacy `gh pr list --author` command only on a hard failure or a non-search
# payload — never on a valid empty result (a repo with no authored PRs is the
# common case and must stay at 1 point).
#
# Follows `pageInfo.hasNextPage` so repos with more than one page of authored
# PRs are not silently truncated at 30. The one-page case — every repo we track
# today — issues a single request and never reads the cursor.
fetch_pr_data_search() {
    local repo=$1
    local cursor="" raw page pages="" failed=0
    while :; do
        if [ -n "$cursor" ]; then
            raw=$(gh api graphql \
                    -F q="author:$AUTHOR repo:$repo state:open type:pr" \
                    -F type=ISSUE_ADVANCED -F limit="$PR_SEARCH_PAGE_SIZE" \
                    -F endCursor="$cursor" \
                    -f query="$PR_SEARCH_GRAPHQL_QUERY" 2>/dev/null) || { failed=1; break; }
        else
            raw=$(gh api graphql \
                    -F q="author:$AUTHOR repo:$repo state:open type:pr" \
                    -F type=ISSUE_ADVANCED -F limit="$PR_SEARCH_PAGE_SIZE" \
                    -f query="$PR_SEARCH_GRAPHQL_QUERY" 2>/dev/null) || { failed=1; break; }
        fi
        page=$(printf '%s' "$raw" | jq -ce '
            if (.data.search.nodes | type) == "array" then
                .data.search.nodes
                | map(select((.isDraft // false) | not)
                      | .comments = ((.comments.nodes) // [])
                      | .latestReviews = ((.latestReviews.nodes) // [])
                      | .statusCheckRollup = ((.statusCheckRollup.contexts.nodes) // []))
            else empty end' 2>/dev/null) || { failed=1; break; }
        pages+="$page"$'\n'
        has_next=$(printf '%s' "$raw" | jq -r '.data.search.pageInfo.hasNextPage // false' 2>/dev/null) || has_next="false"
        cursor=$(printf '%s' "$raw" | jq -r '.data.search.pageInfo.endCursor // ""' 2>/dev/null) || cursor=""
        if [ "$has_next" != "true" ]; then
            break
        fi
        # hasNextPage with a missing/empty cursor: we cannot continue
        # pagination safely, but returning the accumulated pages as success
        # would silently truncate the list. Treat as failure so the caller
        # falls back to `gh pr list`, which paginates internally.
        [ -n "$cursor" ] || { failed=1; break; }
    done
    if [ "$failed" -eq 0 ] && [ -n "$pages" ]; then
        printf '%s' "$pages" | jq -sc 'add'
        return 0
    fi
    # Fallback: legacy search-backed list (2 requests / 2 points). Propagate a
    # failure exit so the cache layer treats it as a failed producer (emits its
    # `[]` default without caching) instead of caching a transient error.
    gh pr list --limit 1000 --repo "$repo" --author "$AUTHOR" --state open \
        --json number,title,updatedAt,comments,latestReviews,statusCheckRollup,mergeable,mergeStateStatus,headRefOid,isDraft \
        --jq '[.[] | select(.isDraft | not)]' 2>/dev/null
}

# Fetch all PR data once per repo, with all fields needed by every check
# function. Cache state-tracked checks, but let merge-sensitive callers use a
# short TTL (GH_CACHE_TTL_LIVE_PR, default 180s) instead of the generic 480s.
fetch_pr_data_with_ttl() {
    local repo=$1
    local ttl=$2
    # Filter out draft PRs — they're intentionally deprioritized/not on merge path
    gh_cache_get_or_fetch "pr-v2-${repo}" "$ttl" \
        "fetch_pr_data_search '$repo'" \
        "[]"
}

# Cached view for state-tracked checks; default TTL is tuned to the 2-minute gate
# cadence to cut GraphQL load roughly in half.
fetch_pr_data() {
    fetch_pr_data_with_ttl "$1" "$GH_CACHE_TTL_PR"
}

# Live view for merge-sensitive checks. Uses GH_CACHE_TTL_LIVE_PR (default 180s)
# to cache merge-status fetches across consecutive 2-minute monitoring cycles.
# Set GH_CACHE_TTL_LIVE_PR=0 to restore uncached behaviour for debugging.
fetch_live_pr_data() {
    fetch_pr_data_with_ttl "$1" "$GH_CACHE_TTL_LIVE_PR"
}

# Fetch the actor of the most recent non-comment event that bumped updatedAt.
# Called only in the ambiguous case: updatedAt > watermark but no new comment/review.
# Returns the actor login on stdout, or empty on error / when no recognized event found.
# Failure direction: empty output → caller falls through to existing emit behavior.
# Event types checked: regular push, force push, draft toggle, label/assignee/review-request changes.
# Args: <owner/repo> <pr_number> [updated_at]
#
# With updated_at, the result is cached per (repo, PR, updatedAt) in the
# persistent GH_CACHE_DIR for GH_CACHE_TTL_NONCOMMENT_ACTOR seconds (default
# 1800). The watermark cannot bound this probe on its own: when any item for
# the PR is dispatched and held, PM never promotes the pending pr-N.state, so
# the watermark rolls back every cycle and the probe re-ran for the same
# updatedAt on every 2-4 min cycle (~17 calls/PR/hr, 2026-09-26). A new
# updatedAt is a new key, so fresh events always re-probe.
fetch_pr_noncomment_actor() {
    local repo=$1
    local pr_number=$2
    local updated_at=${3:-}
    if [ -z "$updated_at" ]; then
        _fetch_pr_noncomment_actor_raw "$repo" "$pr_number" || true
        return 0
    fi
    local actor
    # "-" is a cacheable "no recognized actor"; gh failures are not cached.
    actor=$(gh_cache_get_or_fetch \
        "noncomment-actor-${repo}-${pr_number}-${updated_at//:/}" \
        "$GH_CACHE_TTL_NONCOMMENT_ACTOR" \
        "_fetch_pr_noncomment_actor_or_dash '$repo' '$pr_number'" \
        "") || true
    [ "$actor" = "-" ] || printf '%s' "$actor"
}

_fetch_pr_noncomment_actor_or_dash() {
    local out
    out=$(_fetch_pr_noncomment_actor_raw "$1" "$2") || return 1
    printf '%s' "${out:--}"
}

_fetch_pr_noncomment_actor_raw() {
    local repo=$1
    local pr_number=$2
    local owner="${repo%%/*}"
    local reponame="${repo##*/}"
    gh api graphql -f query="{
      repository(owner: \"${owner}\", name: \"${reponame}\") {
        pullRequest(number: ${pr_number}) {
          timelineItems(last: 3, itemTypes: [PULL_REQUEST_COMMIT, HEAD_REF_FORCE_PUSHED_EVENT, READY_FOR_REVIEW_EVENT, CONVERT_TO_DRAFT_EVENT, LABELED_EVENT, UNLABELED_EVENT, ASSIGNED_EVENT, UNASSIGNED_EVENT, REVIEW_REQUESTED_EVENT, REVIEW_REQUEST_REMOVED_EVENT]) {
            nodes {
              __typename
              ... on PullRequestCommit { commit { author { user { login } } } }
              ... on HeadRefForcePushedEvent { actor { login } }
              ... on ReadyForReviewEvent { actor { login } }
              ... on ConvertToDraftEvent { actor { login } }
              ... on LabeledEvent { actor { login } }
              ... on UnlabeledEvent { actor { login } }
              ... on AssignedEvent { actor { login } }
              ... on UnassignedEvent { actor { login } }
              ... on ReviewRequestedEvent { actor { login } }
              ... on ReviewRequestRemovedEvent { actor { login } }
            }
          }
        }
      }
    }" --jq \
        '.data.repository.pullRequest.timelineItems.nodes
         | map(
             if .actor != null and .actor.login != null then .actor.login
             elif .commit != null and .commit.author.user.login != null then .commit.author.user.login
             else null end
           )
         | map(select(. != null))
         | last // empty' \
        2>/dev/null
}

# Anyone can paste a review marker into a comment, so only the reviewer's own
# comments carry state. Lowercase, for the jq comparisons.
ai_review_login() {
    printf '%s' "${AI_REVIEW_REVIEWER_LOGIN:-${BOT_USERNAME:-${AUTHOR:-}}}" \
        | tr '[:upper:]' '[:lower:]'
}

# Check whether the last activity on a PR was from someone worth responding to.
# Returns 0 (true) if actionable, 1 if it should be skipped.
# Skips only two cases:
#   1. AUTHOR's own activity (self-triggered update)
#   2. Comments that @-mention someone else but NOT the AUTHOR
#      (e.g., "@greptileai review" — human talking to a bot, not to us)
# Bot reviews (Greptile, Codecov, etc.) are NOT filtered — they contain
# actionable feedback the agent should respond to.
#
# Checks both issue-style comments (.comments) and inline review comments
# (.latestReviews) since either can bump updatedAt.
has_actionable_update() {
    local pr_data=$1
    local repo=${2:-}
    # pr_data is a JSON object with comments and latestReviews already included

    # Standing AI-review findings at the CURRENT head are inbound work no
    # matter who acted last. The reviewer upserts its summary comment in
    # place, so a re-review with unaddressed findings moves nothing in
    # createdAt order — the newest-created comments can all be the agent's
    # own replies while a standing finding lives only in the marker JSON
    # (gptme/gptme#3638: a standing P1 at head sat undispatched ~2.5 days
    # behind three self-authored comments). A stale marker sha (the agent
    # pushed since the review) does not count: the push is fresh activity
    # and the review sweep re-reviews the new head.
    local standing_findings
    standing_findings=$(echo "$pr_data" | jq -r --arg me "$(ai_review_login)" '
        def by_reviewer($me; $who):
            ($who // "" | ascii_downcase) as $w
            | $w == $me or $w == ($me | sub("\\[bot\\]$"; ""));
        (.headRefOid // "") as $head
        | [ .comments[]? | select(by_reviewer($me; .author.login)) | (.body // "")
            | select(any(split("\n")[]; startswith("<!-- bob-ai-review {")))
            | (try (capture("<!-- bob-ai-review (?<j>\\{.*?\\}) -->"; "gs").j
                    | fromjson) catch empty) ]
        | last
        | if . == null then "no"
          else (.sha // "") as $sha
            | if (((.findings // []) | length) > 0)
                 and ($sha != "") and ($head | startswith($sha))
                 and (
                   (.dispositions // {}) as $d
                   | [.findings[] | select(
                       type != "object"
                       or (.fp | type) != "string"
                       or .fp == ""
                       or (($d[.fp] // null) | type) != "object"
                     )]
                     | length > 0
                 )
              then "yes" else "no" end
          end
    ' 2>/dev/null)
    if [ "$standing_findings" = "yes" ]; then
        return 0
    fi

    # Determine the most recent actor across both comments and reviews.
    # .comments are issue-style comments (chronological).
    # .latestReviews are the latest review per user (with submittedAt).
    # We use jq to find whichever is most recent by timestamp.
    local last_actor last_body
    last_actor=$(echo "$pr_data" | jq -r '
        [
            (.comments[-1] | select(. != null) | {login: .author.login, time: .createdAt, body: .body}),
            (.latestReviews | sort_by(.submittedAt) | last | select(. != null) | {login: .author.login, time: .submittedAt, body: .body})
        ]
        | sort_by(.time) | last | .login // empty
    ' 2>/dev/null)
    last_body=$(echo "$pr_data" | jq -r '
        [
            (.comments[-1] | select(. != null) | {time: .createdAt, body: .body}),
            (.latestReviews | sort_by(.submittedAt) | last | select(. != null) | {time: .submittedAt, body: .body})
        ]
        | sort_by(.time) | last | .body // empty
    ' 2>/dev/null)

    # If no activity found, this might be a push — allow it
    [ -z "$last_actor" ] && return 0

    # Skip if the last actor is the author (self-triggered update).
    #
    # EXCEPTION: Bob's self-hosted AI reviewer (ErikBjare/bob#1122) posts its
    # findings through Bob's *user* account, not a GitHub App, so its reviews
    # look exactly like the agent talking to itself and were silenced here.
    # Greptile appears ~70 times in this file; the replacement appeared zero
    # times, so PM listened to the reviewer we stopped paying for and ignored
    # the one we run. Reviews were posted and then dropped on the floor.
    #
    # Those comments carry a machine marker, so they are distinguishable from
    # Bob's genuine human-directed comments — which must STILL be silenced,
    # since those are the actual self-trigger loop this guard exists to stop.
    # Matching the marker rather than the login is what keeps both properties.
    #
    # Loop safety: this is the same cycle Greptile already drives (review ->
    # PM dispatches -> push -> re-review), and it terminates the same way, via
    # the fingerprint dedup below plus the per-PR attempt counters. It is
    # bounded by the PR being fixed or merged, not by the reviewer's identity.
    #
    # The marker must occupy a complete line. A normal reply that merely quotes
    # or inline-copies the marker remains self-chatter; the reviewer itself emits
    # the marker as a standalone HTML-comment line. The regex accepts only the
    # two formats emitted by the reviewer: `-finding` or a JSON state object.
    local is_ai_review=1
    if [ "$last_actor" = "$AUTHOR" ] && printf '%s\n' "$last_body" \
        | grep -qE "$AI_REVIEW_MARKER_RE"; then
        is_ai_review=0
        # A CLEAN pass is not inbound work. The summary marker's JSON carries
        # `findings` (posted findings, `[{"fp","severity"}, ...]`); an explicit
        # empty array means the reviewer found nothing. Each such comment used
        # to trigger a `pr_update` dispatch that ended noop (gptme/gptme#4380,
        # #4382, #4383, 2026-10-16). Fail open: only a parseable summary marker
        # whose `findings` is an array of length 0 at the current head is
        # treated as clean. A stale clean marker must not silence a later
        # collaborator push. Inline `-finding` markers, unparseable JSON,
        # or missing findings/head/sha all stay actionable.
        local summary_json current_head
        current_head=$(printf '%s' "$pr_data" | jq -r '.headRefOid // ""')
        summary_json=$(printf '%s\n' "$last_body" \
            | grep -E '^<!-- bob-ai-review \{.*\} -->$' | tail -n 1 \
            | sed -e 's/^<!-- bob-ai-review //' -e 's/ -->$//')
        if [ -n "$summary_json" ] && printf '%s' "$summary_json" \
            | jq -e --arg head "$current_head" '
                (.sha // "") as $sha
                | (.findings | type) == "array" and (.findings | length) == 0
                  and ($sha | type) == "string" and ($sha != "")
                  and ($head | startswith($sha))
            ' >/dev/null 2>&1; then
            is_ai_review=1
        fi
    fi
    # A fresh AI-review pass can be ENTIRELY invisible in pr_data: inline
    # findings are review comments (not in .comments), and GraphQL's
    # latestReviews omits the PR author's OWN reviews — on a Bob-authored PR
    # the reviewer's whole pass (an empty-body review wrapping the marked
    # inline comments) leaves no trace here. Live case gptme/gptme#3669: a
    # finding landed 15:58Z while the last VISIBLE activity was Bob's plain
    # "@greptileai review" comment from 14:37Z, so the update was silenced as
    # self-chatter. Before silencing a plain self last-activity, consult the
    # newest inline review comment (one extra gh call, only on this shape):
    # if it is NEWER and is either someone else's or carries the reviewer
    # marker, the update is inbound work. Bob's own inline thread replies
    # (self login, no marker) stay silenced.
    if [ "$is_ai_review" -ne 0 ] && [ "$last_actor" = "$AUTHOR" ] && [ -n "$repo" ]; then
        local pr_num_inline last_time inline_json inline_login inline_time inline_body
        pr_num_inline=$(echo "$pr_data" | jq -r '.number // empty' 2>/dev/null)
        last_time=$(echo "$pr_data" | jq -r '
            [
                (.comments[-1] | select(. != null) | .createdAt),
                (.latestReviews | sort_by(.submittedAt) | last | select(. != null) | .submittedAt)
            ]
            | map(select(. != null)) | max // ""
        ' 2>/dev/null)
        if [ -n "$pr_num_inline" ]; then
            inline_json=$(timeout 30 gh api \
                "repos/$repo/pulls/$pr_num_inline/comments?sort=created&direction=desc&per_page=1" \
                --jq '.[0] | {login: (.user.login // ""), time: (.created_at // ""), body: (.body // "")}' \
                2>/dev/null || true)
            inline_login=$(echo "$inline_json" | jq -r '.login // empty' 2>/dev/null)
            inline_time=$(echo "$inline_json" | jq -r '.time // empty' 2>/dev/null)
            inline_body=$(echo "$inline_json" | jq -r '.body // empty' 2>/dev/null)
            # ISO-8601 UTC "Z" timestamps compare correctly as strings.
            if [ -n "$inline_time" ] && { [ -z "$last_time" ] || [[ "$inline_time" > "$last_time" ]]; }; then
                if [ "$inline_login" != "$AUTHOR" ] \
                    || printf '%s\n' "$inline_body" | grep -qE "$AI_REVIEW_MARKER_RE"; then
                    is_ai_review=0
                fi
            fi
        fi
    fi
    if [ "$last_actor" = "$AUTHOR" ] && [ "$is_ai_review" -ne 0 ]; then
        return 1
    fi

    # Skip if the comment/review @-mentions someone else but NOT the AUTHOR.
    # This catches cases like "@greptileai review" or "@someone what do you think?"
    # where the commenter is clearly addressing someone other than the agent.
    if [ "$is_ai_review" -ne 0 ] && [ -n "$last_body" ]; then
        local mentions_anyone mentions_author
        # Match GitHub-style @mentions (start of line or after whitespace).
        # Avoids false positives from emails like user@example.com.
        mentions_anyone=$(echo "$last_body" | grep -cP '(^|\s)@\w+' || true)
        # Case-insensitive: GitHub usernames are case-insensitive
        mentions_author=$(echo "$last_body" | grep -ci "@${AUTHOR}" || true)
        if [ "${mentions_anyone:-0}" -gt 0 ] && [ "${mentions_author:-0}" -eq 0 ]; then
            # Mentions others but not us — not directed at AUTHOR
            return 1
        fi
    fi

    return 0
}

# --- Human-review dispatch priority tokens (§7b human > bot) ---
# Detect human (non-bot, non-AUTHOR) review activity on a PR so the dispatcher
# can prioritize it over bot-triggered backlog. Emits ;-joined detail tokens
# consumed by gptme_runloops.pm_dispatch (lane ordering) and the dispatcher's
# bounded cap-overflow rule:
#   human_changes_requested — a human's latest review state is CHANGES_REQUESTED
#                             (blocking merge; highest priority)
#   human_activity          — the most recent comment/review actor is human
# Bot detection prefers the GraphQL author `__typename` ("Bot" vs "User"),
# which is authoritative: GitHub App actors can carry a login with no "[bot]"
# suffix (e.g. "greptile-apps", "cloudflare-workers-and-pages") and would
# otherwise be misread as human — gptme-cloud#1065/#1067 were dispatched as
# human_activity priority off a Cloudflare Pages deploy comment alone. The
# login-shape regex stays as a fallback for REST-shaped / cached payloads that
# lack `__typename`: -bot/-apps suffixes plus well-known CI/review bots.
# Failure directions are safe: an unknown bot misread as human costs at most
# one bounded overflow slot on valid work; a human whose login matches a bot
# pattern just keeps today's (non-prioritized) behavior.
# Args: <pr_data_json>. Echoes "tok" / "tok; tok" or nothing.
pr_human_priority_tokens() {
    local pr_data=$1
    echo "$pr_data" | jq -r --arg author "$AUTHOR" '
        def is_bot_login:
            test("(\\[bot\\]$)|(-bot$)|(-apps$)|(^github-actions$)|(^dependabot)|(^renovate)|(^codecov)|(^coderabbitai$)|(^copilot)"; "i");
        # An actor is human when it is not the AUTHOR and neither the GraphQL
        # __typename nor the login shape marks it as a bot. GitHub App actors
        # fetched over GraphQL can carry a login with no "[bot]" suffix (e.g.
        # "cloudflare-workers-and-pages"), so __typename == "Bot" is the
        # reliable signal; the login regex stays as a fallback for REST-shaped
        # data / cached payloads that lack __typename.
        def is_human_actor:
            (.login != null and .login != "" and ((.login | ascii_downcase) != ($author | ascii_downcase)))
            and ((.bot // false) | not)
            and (((.login // "") | is_bot_login) | not);
        ([
            (.comments[-1] | select(. != null) | {login: .author.login, bot: ((.author.__typename // "") == "Bot"), time: .createdAt}),
            ((.latestReviews // []) | sort_by(.submittedAt) | last | select(. != null) | {login: .author.login, bot: ((.author.__typename // "") == "Bot"), time: .submittedAt})
         ] | sort_by(.time) | last // {login: "", bot: false}) as $last_actor
        | ([ (.latestReviews // [])[]
             | select(.state == "CHANGES_REQUESTED")
             | {login: .author.login, bot: ((.author.__typename // "") == "Bot")}
             | select(is_human_actor)
           ] | length > 0) as $human_changes_requested
        | [ (if $human_changes_requested then "human_changes_requested" else empty end),
            (if ($last_actor | is_human_actor) then "human_activity" else empty end) ]
        | join("; ")
    ' 2>/dev/null || true
}

# Check for PR updates since last check (state-tracked via updatedAt timestamps)
# Filters out self-triggered updates and comments directed at others.
# Accepts pre-fetched PR data from fetch_pr_data() to avoid redundant API calls.
check_pr_updates() {
    local repo=$1
    local prs=$2
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    # NUL fields, not tabs. A blank updatedAt must not swallow the PR JSON:
    # bash read merges consecutive IFS-tab delimiters.
    while IFS= read -r -d '' pr_number && IFS= read -r -d '' updated_at && IFS= read -r -d '' pr_data; do
        local state_file
        state_file="$STATE_DIR/${repo//\//-}-pr-${pr_number}.state"

        if [ -f "$state_file" ]; then
            local last_check
            last_check=$(cat "$state_file")
            if [[ "$updated_at" > "$last_check" ]]; then
                # Gap A: detect non-comment updatedAt bumps (push, draft toggle,
                # label/assignee change). If the most recent comment/review predates
                # the stored watermark, the bump came from a non-comment event.
                # Fetch timelineItems to check the actor; suppress if it is AUTHOR.
                # Failure direction: on error, fall through to has_actionable_update.
                local latest_comment_time
                latest_comment_time=$(echo "$pr_data" | jq -r '
                    [
                        (.comments[-1] | select(. != null) | .createdAt),
                        (.latestReviews | sort_by(.submittedAt) | last | select(. != null) | .submittedAt)
                    ]
                    | map(select(. != null)) | max // ""
                ' 2>/dev/null)
                if [ -z "$latest_comment_time" ] || ! [[ "$latest_comment_time" > "$last_check" ]]; then
                    local noncomment_actor
                    noncomment_actor=$(fetch_pr_noncomment_actor "$repo" "$pr_number" "$updated_at" 2>/dev/null || true)
                    if [ "$noncomment_actor" = "$AUTHOR" ]; then
                        # Self-triggered non-comment bump — skip, still advance watermark
                        echo "$updated_at" > "$state_file"
                        continue
                    fi
                fi

                # Check if the update was from someone we should respond to
                if has_actionable_update "$pr_data" "$repo"; then
                    local pr_title priority_tokens item_detail
                    pr_title=$(echo "$pr_data" | jq -r '.title')
                    # Human-priority tokens (§7b human > bot): let the
                    # dispatcher sort human review activity ahead of the
                    # bot backlog and grant bounded cap overflow.
                    priority_tokens=$(pr_human_priority_tokens "$pr_data")
                    item_detail="updated: $updated_at"
                    if [ -n "$priority_tokens" ]; then
                        item_detail="$item_detail; $priority_tokens"
                    fi
                    emit_item "pr_update" "$repo" "$pr_number" "$pr_title" "$item_detail"
                fi
                # Always advance state to avoid rechecking this timestamp
                echo "$updated_at" > "$state_file"
            fi
        else
            # First time seeing this PR — seed state, don't report
            echo "$updated_at" > "$state_file"
        fi
    done < <(printf '%s\n' "$prs" | jq -j '.[] | (.number | tostring), "\u0000", (.updatedAt // ""), "\u0000", tojson, "\u0000"')
}

# Check for CI failures on open PRs (state-tracked — only triggers on CI state change)
# Tracks a hash of check conclusions so the same persistent failure doesn't re-trigger.
# Accepts pre-fetched PR data from fetch_pr_data() to avoid redundant API calls.
check_ci_failures() {
    local repo=$1
    local prs=$2
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    # A PR whose checks sit in QUEUED/IN_PROGRESS with an unchanged hash for this
    # long is stuck, not progressing, and needs a re-trigger rather than patience.
    local stuck_secs="${CI_STUCK_SECS:-3600}"
    local now
    now=$(date +%s)

    echo "$prs" | jq -c '.[]' | while read -r pr_data; do
        local pr_number pr_title ci_hash state_file detail
        # Derived before the classification branches so the green path below can
        # clear the same file the stuck path writes — one naming site, no drift.
        pr_number=$(echo "$pr_data" | jq -r '.number')
        state_file="$STATE_DIR/${repo//\//-}-pr-${pr_number}-ci.state"

        # Three-way classification. Previously this matched only
        # `any(.conclusion == "FAILURE")`, which stranded two shapes the
        # 2026-08-06 GitHub Actions outage produced in bulk:
        #
        #   - terminal but not green (CANCELLED / TIMED_OUT / ACTION_REQUIRED and
        #     nothing left running). The PR sits UNSTABLE, so check_merge_ready
        #     (needs CLEAN) skips it, check_merge_conflicts (needs DIRTY) skips
        #     it, and once updatedAt stops moving check_pr_updates skips it too.
        #   - permanently QUEUED. Live example: gptme/gptme#3472 had 3 checks
        #     QUEUED for ~6h behind cancelled/orphaned jobs, matching no predicate.
        #
        # FAILURE still fires immediately even with other checks running, which
        # preserves the previous behaviour exactly. CANCELLED only counts once
        # nothing is in flight — otherwise every `cancel-in-progress` supersede
        # (which leaves CANCELLED behind while the new run starts) would fire.
        #
        # The in-flight arm covers both non-terminal StatusState values, not just
        # PENDING: EXPECTED is what a required status context reports before it
        # has run at all. An EXPECTED item has no `.status` and no `.conclusion`,
        # so without this it fell out of `$inflight` while `$bad` still saw a
        # non-green `.state` — i.e. an instant `ci_failure` on a PR whose checks
        # simply had not started yet.
        #
        # The `.status` list must be the FULL non-terminal half of GraphQL's
        # CheckStatusState enum (QUEUED, IN_PROGRESS, WAITING, PENDING,
        # REQUESTED) — COMPLETED is the only terminal member. Listing only the
        # first three silently mapped PENDING/REQUESTED CheckRuns to `green`:
        # they match no `.status` literal, and a CheckRun carries no `.state`,
        # so `$bad`'s `.conclusion // .state // ""` is "" and its `$c != ""`
        # guard fails too — every predicate false, falling through to `green`.
        # That deleted the stuck clock (`rm -f` below) on exactly the
        # not-yet-started shape this function exists to catch.
        local ci_state
        ci_state=$(echo "$pr_data" | jq -r '
            # Only comparable completion times establish a later result. Keep
            # fractional seconds; lexical ISO ordering misorders .5Z versus Z.
            def completed_epoch:
                (try ((.completedAt
                       | capture("^(?<whole>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?<fraction>\\.[0-9]+)?Z$"))
                      | ((.whole + "Z" | fromdateiso8601)
                         + (("0" + (.fraction // "")) | tonumber))) catch null) // null;
            # $old names the same job as $new. A matrix job cancelled before it
            # was expanded keeps its template as the name, "Test (${{ matrix.shard }}/4)",
            # while the run that replaced it reports "Test (1/4)": compare the
            # text around the placeholder. A name that starts with the
            # placeholder identifies nothing and matches only itself.
            def same_job($old; $new):
                $old == $new
                or (($old | contains("${{"))
                    and (($old | split("${{")[0]) as $head
                         | ($old | split("}}")[-1]) as $tail
                         | $head != "" and ($new | startswith($head) and endswith($tail))));
            select(.statusCheckRollup != null) | .statusCheckRollup
            # Drop a CANCELLED check-run that the SAME workflow later replaced
            # with a completed non-cancelled result for the SAME check name on
            # this head. A close/reopen retrigger (or a manual rerun) leaves the
            # abandoned attempt in the rollup forever, so without this a PR whose
            # every selected check is green still classifies as `bad` and re-emits
            # `ci_failure` on an unchanged head indefinitely —
            # ActivityWatch/aw-server#206 looped for hours this way on 2026-11-22
            # (macOS CANCELLED 11-18, macOS SUCCESS 11-22, same workflow "Build").
            # A check that failed is dropped only when the check of exactly the
            # same name passed in a newer run of the same workflow and event (a
            # push run tests another tree than a pull_request run). The run id
            # decides, not the time: an older run can finish last. Without this
            # a new run on an unchanged head stayed `bad` after it passed
            # (gptme/gptme#7872).
            # Conservative on purpose: a CANCELLED check is dropped only with
            # same-workflow provenance, only against a *later* result, and only
            # when that result is itself non-cancelled. A lone cancellation, a
            # later cancellation, or a same-name result from a different
            # workflow stays actionable (see tests/test_activity_gate_stuck_ci.py).
            # Workflow identity is the GraphQL workflow id. The `gh pr list`
            # fallback of fetch_pr_data_search carries no checkSuite, only a
            # top-level `workflowName`, so for entries without a checkSuite the
            # name is the best identity available (namespaced so it can never
            # equal an id). Where a checkSuite is present the display name is
            # still NOT identity: two workflows may share a name.
            | ([ .[]
                 | { e: ., n: (.name // .context // ""),
                     w: (if .checkSuite != null
                         then (.checkSuite.workflowRun.workflow.id // "")
                         else ((.workflowName // "")
                               | if . != "" then "name:" + . else "" end)
                         end),
                     t: completed_epoch,
                     v: (.checkSuite.workflowRun.event // ""),
                     r: ((.detailsUrl // "")
                         | [capture("/actions/runs/(?<r>[0-9]+)") | .r | tonumber]
                         | first),
                     c: ((.conclusion // .state // "") | ascii_upcase) } ]) as $tagged
            | [ $tagged[]
                | . as $x
                | select(($x.c != "CANCELLED")
                         or (any($tagged[];
                                 same_job($x.n; .n) and .w == $x.w and .w != ""
                                 and .t != null and $x.t != null and .t > $x.t
                                 and .c != "" and .c != "CANCELLED") | not))
                | select(($x.c | IN("", "SUCCESS", "SKIPPED", "NEUTRAL", "CANCELLED"))
                         or $x.r == null
                         or (any($tagged[];
                                 .c == "SUCCESS" and .n == $x.n
                                 and .w == $x.w and .w != ""
                                 and .v == $x.v and .v != ""
                                 and .r != null and .r > $x.r) | not))
                | .e ]
            | (any(.[]; ((.conclusion // .state // "") | ascii_upcase) == "FAILURE")) as $hard
            | (any(.[]; ((.status // "") | ascii_upcase) as $s
                   | $s == "QUEUED" or $s == "IN_PROGRESS" or $s == "WAITING"
                     or $s == "PENDING" or $s == "REQUESTED"
                     or (((.conclusion // "") == "")
                         and (((.state // "") | ascii_upcase) as $st
                              | $st == "PENDING" or $st == "EXPECTED")))) as $inflight
            | (any(.[]; ((.conclusion // .state // "") | ascii_upcase) as $c
                   | $c != "" and $c != "SUCCESS" and $c != "SKIPPED"
                     and $c != "NEUTRAL")) as $bad
            | if $hard then "bad"
              elif ($bad and ($inflight | not)) then "bad"
              elif $inflight then "inflight"
              else "green" end')

        [ -n "$ci_state" ] || continue
        if [ "$ci_state" = "green" ]; then
            # Close the episode. The stuck clock is the state file's mtime, so a
            # file left behind from an earlier in-flight sighting would make the
            # *next* run that happens to hash the same look hours old — and
            # "CI stuck: checks in flight" would fire on a run that started
            # minutes ago. Deleting on green makes the next in-flight sighting a
            # genuine first sighting.
            rm -f "$state_file"
            continue
        fi

        pr_title=$(echo "$pr_data" | jq -r '.title')
        # Hash the CI conclusions to detect state changes.
        # Note: in-progress checks have empty conclusions (mapped to "pending").
        # When they complete, the hash changes — this can cause a re-trigger even
        # if the final result matches the previous run. Acceptable trade-off vs
        # missing genuine state changes.
        #
        # `.state` is part of the hash because legacy StatusContext rollup items
        # carry no `.conclusion` at all — only `.state`. Hashing `.conclusion`
        # alone made every such item hash as "pending" forever, so a legacy
        # status going PENDING -> FAILURE left the hash unchanged and the
        # dedup below silently swallowed the `ci_failure` that the classifier
        # above had correctly identified as `bad`. Keep this field list in sync
        # with the `ci_state` classifier.
        #
        # `headRefOid` is part of the hash so a push starts a new episode
        # *explicitly*, rather than relying on the gate having observed the green
        # window in between. Green windows are easy to miss: the whole
        # pending -> green -> force-push -> pending cycle can fit between two
        # gate runs, leaving a "pending"-hashed file with an hours-old mtime that
        # the new run matches and is instantly declared stuck. Deleting the file
        # on green (above) fixes the observed case; keying on the head SHA fixes
        # the unobserved one. Trade-off: a force-push that reproduces the same
        # failure now re-emits `ci_failure`. That is the desired behaviour — new
        # commit, still red, is a fresh actionable signal, not a duplicate.
        ci_hash=$(echo "$pr_data" | jq -r '(.headRefOid // "") + ":" + ([.statusCheckRollup[] | .conclusion // .state // "pending"] | sort | join(","))' | portable_hash)
        detail="CI failing: state_hash=$ci_hash"
        # Dedup key for the terminal-failure path. `ci_hash` also folds in every
        # still-running check, so it changes each time a passing check finishes
        # and one red PR re-emitted once per completing check (28 of 348 audited
        # monitoring sessions). Only the failing conclusions and the head count
        # here: a passing check finishing is not a new signal, a second failing
        # check is. `ci_hash` stays the key for the in-flight/stuck clock and
        # the detail token, where pending state is the point.
        local fail_hash
        fail_hash=$(echo "$pr_data" | jq -r '(.headRefOid // "") + ":" + ([.statusCheckRollup[] | ((.conclusion // .state // "") | ascii_upcase) | select(. != "" and . != "SUCCESS" and . != "SKIPPED" and . != "NEUTRAL" and . != "PENDING" and . != "EXPECTED")] | sort | join(","))' | portable_hash)

        if [ "$ci_state" = "inflight" ]; then
            # Checks still running is normal. Only actionable once the state has
            # not moved for stuck_secs — the state file's mtime is the clock.
            if [ -f "$state_file" ] && [ "$(cat "$state_file")" = "$ci_hash" ]; then
                local mtime age
                mtime=$(stat -c %Y "$state_file" 2>/dev/null || stat -f %m "$state_file" 2>/dev/null) || continue
                age=$(( now - mtime ))
                [ "$age" -ge "$stuck_secs" ] || continue
                detail="CI stuck: checks in flight ${age}s with no state change; state_hash=$ci_hash"
                # Re-stamp so a still-stuck PR re-emits at most once per
                # stuck_secs rather than on every gate run.
                touch "$state_file"
            else
                # First sighting of this in-flight state: record and wait.
                echo "$ci_hash" > "$state_file"
                continue
            fi
        else
            if [ -f "$state_file" ] && [ "$(cat "$state_file")" = "$fail_hash" ]; then
                # Failing set unchanged since last check — don't re-trigger
                continue
            fi
            echo "$fail_hash" > "$state_file"
        fi

        emit_item "ci_failure" "$repo" "$pr_number" "$pr_title" "$detail"
    done
}

# Check for assigned issues with new activity (state-tracked like PRs).
# The issue list used to sit in GH_CACHE_TTL_ISSUE (default 600s), which is
# longer than the comments TTL. Last-actor decisions key the comments cache on
# updatedAt plus the comment count, so both have to be from this run: a reply
# that lands while the list still shows the old pair must not validate the old
# snapshot. Comment bodies stay cached while that pair matches, so this is one
# list call per repo per run, not one comments fetch per issue.
# GH_CACHE_TTL_ISSUE does not apply here.
check_assigned_issues() {
    local repo=$1
    local issues
    issues=$(gh_cache_get_or_fetch "issue-${repo}" 0 \
        "gh issue list --repo '$repo' --assignee '$AUTHOR' --state open \
            --json number,title,updatedAt,comments 2>/dev/null" \
        "[]")
    [ "$issues" = "[]" ] || [ -z "$issues" ] && return 0

    # Re-nag cooldown: when an issue is still awaiting our reply but its activity
    # hasn't advanced, re-emit at most this often so a dropped monitoring session
    # gets another chance without flooding every run.
    local now cooldown_seconds
    now=$(date +%s)
    cooldown_seconds=3600

    # NUL fields, not @tsv. @tsv escapes backslashes, and bash read merges a
    # blank updatedAt into the title. gh issue list exports `comments` as
    # objects, so the key uses the count only: a body containing '|' would
    # split the state file. The count is part of the key because updatedAt
    # has one-second precision.
    while IFS= read -r -d '' issue_number && IFS= read -r -d '' updated_at && IFS= read -r -d '' comment_count && IFS= read -r -d '' issue_title; do
        local state_file last_actor activity_key comments_json read_count
        state_file="$STATE_DIR/${repo//\//-}-issue-${issue_number}.state"
        case "$comment_count" in
            ""|*[!0-9]*) comment_count=0 ;;
        esac
        activity_key="$updated_at"
        if [ -n "$updated_at" ] && [ "$updated_at" != "null" ]; then
            activity_key="${updated_at}#${comment_count}"
        fi

        # Resolution is keyed on the LAST ACTOR, not a timestamp watermark. An
        # assigned issue is "handled" only once AUTHOR is the last commenter.
        # This self-heals dropped sessions: a pending non-AUTHOR comment keeps
        # surfacing until it's actually answered, instead of going permanently
        # silent the moment the gate first emits (or silently seeding on first
        # sight when someone else already holds the ball). See alice#55.
        # Validate the persistent comments cache by updatedAt plus count. Read
        # live when either is unknown: gh issue list returns at most 100
        # comments, so from there on the count no longer moves.
        if [ -n "$activity_key" ] && [ "$comment_count" -lt 100 ]; then
            comments_json=$(fetch_issue_comments_json "$repo" "$issue_number" "$activity_key" "$comment_count") \
                || continue
        else
            comments_json=$(ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1 fetch_issue_comments_json "$repo" "$issue_number") \
                || continue
        fi
        # A failed read (above) says nothing about who spoke last: leave the
        # state alone and retry next run. Record the number of comments read,
        # not the number listed: after a lagging read the next run then sees new
        # activity instead of waiting out the cooldown.
        if [ -n "$activity_key" ]; then
            read_count=$(printf '%s' "$comments_json" | jq 'length' 2>/dev/null) || continue
            activity_key="${updated_at}#${read_count}"
        fi
        last_actor=$(printf '%s' "$comments_json" | jq -r 'last.user.login // empty' 2>/dev/null || true)
        [ -z "$last_actor" ] && last_actor=$(gh api "repos/$repo/issues/$issue_number" \
            --jq '.user.login' 2>/dev/null || true)

        if [ "$last_actor" = "$AUTHOR" ]; then
            # Loop closed — record current activity so a future non-AUTHOR comment
            # re-triggers, and suppress emitting.
            echo "${activity_key}|${now}" > "$state_file"
            continue
        fi

        # Someone else is awaiting our reply. Emit on first sight or when activity
        # advances; otherwise re-nag once the cooldown elapses.
        if _activity_gate_assigned_in_cooldown "$state_file" "$updated_at" "$activity_key" "$now" "$cooldown_seconds"; then
            continue
        fi
        emit_item "assigned_issue" "$repo" "$issue_number" "$issue_title" "awaiting your reply (last: $last_actor)"
        echo "${activity_key}|${now}" > "$state_file"
    done < <(printf '%s\n' "$issues" | jq -j '.[] | (.number | tostring), "\u0000", (.updatedAt // ""), "\u0000", ((.comments | if type == "array" then length elif type == "number" then . else 0 end) | tostring), "\u0000", (.title // ""), "\u0000"')
}

# GitHub's branch-only Actions run index can lag days behind live runs.
# 2026-09-23 on ErikBjare/bob: `gh run list --branch master` returned
# 2026-09-12; `--status success --branch master` returned 2026-08-07;
# adding `--created '>=<3d>'` returned current Tests/Pre-commit verdicts.
# `--status` splits keep skipped issue-resolver runs from filling the window.
_master_ci_created_since() {
    # jq backstops the chain: it is a hard dependency of this script (the gate
    # pipes through it everywhere), unlike python3/date which may be absent.
    # An empty window silently restores the stale-branch-index behaviour this
    # change exists to fix, so a total failure is announced, not swallowed.
    local since
    since=$(python3 -c "from datetime import datetime, timedelta, timezone; print((datetime.now(timezone.utc)-timedelta(days=3)).strftime('%Y-%m-%d'))" 2>/dev/null \
        || date -u -d '3 days ago' +%Y-%m-%d 2>/dev/null \
        || date -u -v-3d +%Y-%m-%d 2>/dev/null \
        || jq -nr 'now - 259200 | strftime("%Y-%m-%d")' 2>/dev/null \
        || true)
    if [ -z "$since" ]; then
        echo "WARN: could not compute the master-CI --created window; fetching unfiltered (a stale branch index may hide a recovered failure)" >&2
    fi
    printf '%s\n' "$since"
}

# `gh api` instead of `gh run list`: a gh wrapper that sends the last ETag gets a
# free 304 while nothing changed, which is nearly always so in a quiet repository.
_list_default_branch_runs() {
    local repo=$1 branch=$2 extra=$3 cache_key=$4 since=$5
    local url="repos/$repo/actions/runs?branch=$branch&$extra&per_page=15&exclude_pull_requests=true"
    [ -n "$since" ] && url="$url&created=%3E%3D$since"
    gh_cache_get_or_fetch "$cache_key" "$GH_CACHE_TTL_RUN" \
        "gh api '$url' --jq '[.workflow_runs[]
            | {databaseId: .id, name, conclusion, createdAt: .created_at, event}]' 2>/dev/null" \
        "[]"
}

# shellcheck source=activity-gate-cancelled-only.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-cancelled-only.sh"

# Check for master/main branch CI failures (state-tracked by conclusion hash)
# These indicate regressions that slipped through — not tied to any specific PR.
check_master_ci() {
    local repo=$1
    local since fail_runs pass_runs push_runs runs
    since=$(_master_ci_created_since)
    fail_runs=$(_list_default_branch_runs "$repo" master "status=failure" "run-master-failure-${repo}" "$since")
    pass_runs=$(_list_default_branch_runs "$repo" master "status=success" "run-master-success-${repo}" "$since")
    # Fetch push runs separately so detached/manual runs cannot consume the
    # mixed-event result window and hide a real branch regression.
    push_runs=$(_list_default_branch_runs "$repo" master "event=push" "run-master-push-created-${repo}" "$since")
    [ -n "$fail_runs" ] || fail_runs='[]'
    [ -n "$pass_runs" ] || pass_runs='[]'
    [ -n "$push_runs" ] || push_runs='[]'
    runs=$(jq -cn --argjson fails "$fail_runs" --argjson passes "$pass_runs" --argjson pushes "$push_runs" \
        '$fails + $passes + $pushes | unique_by(.databaseId)')

    # Also try 'main' if master returned nothing.
    if [ "$runs" = "[]" ]; then
        fail_runs=$(_list_default_branch_runs "$repo" main "status=failure" "run-main-failure-${repo}" "$since")
        pass_runs=$(_list_default_branch_runs "$repo" main "status=success" "run-main-success-${repo}" "$since")
        push_runs=$(_list_default_branch_runs "$repo" main "event=push" "run-main-push-created-${repo}" "$since")
        [ -n "$fail_runs" ] || fail_runs='[]'
        [ -n "$pass_runs" ] || pass_runs='[]'
        [ -n "$push_runs" ] || push_runs='[]'
        runs=$(jq -cn --argjson fails "$fail_runs" --argjson passes "$pass_runs" --argjson pushes "$push_runs" \
            '$fails + $passes + $pushes | unique_by(.databaseId)')
    fi
    [ "$runs" = "[]" ] || [ -z "$runs" ] && return 0

    # Detached/manual and issue-triggered failures are unrelated to
    # default-branch health.
    # Nightly full-suite failures have their own handler/key — they must not
    # occupy the push-CI master_ci_failure slot after Tests has gone green.
    # A failure superseded by a newer success of the same workflow is recovered.
    # Suppression is event-consistent: manual/dispatch runs are excluded from
    # both sides, so a workflow_dispatch success cannot clear a push failure.
    # "Newer" is strict: the timestamp normalization below drops fractional
    # seconds, so a same-second success must not clear a failure (fail closed —
    # a hidden regression costs more than one re-emitted failure).
    local failures
    failures=$(echo "$runs" | jq -c '
        def detached:
          .event as $e | ["workflow_dispatch", "repository_dispatch", "dynamic",
                         "issues", "issue_comment"] | index($e);
        def nightly:
          ((.name // "") | ascii_downcase | contains("nightly"));
        [ .[] | select(.conclusion == "success") ] as $passes
        | [ .[]
            | select(.conclusion == "failure")
            | select(detached | not)
            | select(nightly | not)
            | select(
                . as $f
                | [$passes[]
                   | select(.name == $f.name
                       and .event == $f.event
                       and ((.createdAt
                             | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601)
                           > ($f.createdAt
                             | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601)))]
                  | length == 0
              )
          ]
    ')
    failures=$(_filter_cancelled_only_master_failures "$repo" "$failures")
    local state_file
    state_file="$STATE_DIR/${repo//\//-}-master-ci.state"

    # State-track by failure *signature*: the workflows currently red, not the
    # set of run IDs. The run window is a rolling 3 calendar days in whole
    # dates, so at 00:00 UTC the oldest run drops out and an ID-keyed hash
    # changed for every repo with an old failure in the window. 11 of 22
    # gptme-cloud cls-regression-check sessions started 00:03-00:29 UTC that
    # way. A workflow that is still red on a newer commit is the same open
    # signal; only a workflow absent from the state, or one with a success
    # newer than the failure we last saw, is new. The state records the newest
    # failure time per workflow/event (matching the recovery filter), so a
    # fail -> pass -> fail sequence that
    # completes between two gate runs still re-emits (the pass is newer than
    # the stored failure) even though the file is never empty in between.
    local seen_state newest_failures
    seen_state='{}'
    if [ -f "$state_file" ]; then
        # A legacy state file holds an ID hash or a name array, not an object:
        # treat as empty.
        seen_state=$(jq -c 'if type == "object" then . else {} end' "$state_file" 2>/dev/null || echo '{}')
        [ -n "$seen_state" ] || seen_state='{}'
    fi
    newest_failures=$(echo "$failures" | jq -c 'group_by([.name, .event]) | map(sort_by(.createdAt | sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601) | last)')
    # Absence from a bounded/partially cached result is not recovery. Retain
    # unseen signatures; only a strictly newer success of the same workflow
    # and event clears one, even when its old failure has left the window.
    # Keep failure timestamps monotonic across stale observations too.
    echo "$newest_failures" | jq -c --argjson seen "$seen_state" --argjson runs "$runs" '
        def ts: sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601;
        . as $failures
        | ($seen | with_entries(
            . as $entry
            | select([$runs[]
                      | select(.conclusion == "success"
                          and (([.name, .event] | tojson) == $entry.key)
                          and ((.createdAt | ts) > ($entry.value | ts)))]
                     | length == 0)))
        | reduce $failures[] as $f (.;
            ([$f.name, $f.event] | tojson) as $key
            | if .[$key] == null or (($f.createdAt | ts) > (.[$key] | ts))
              then .[$key] = $f.createdAt else . end)' > "$state_file"

    # Emit the newest failing run of each workflow not yet reported.
    echo "$newest_failures" | jq -c --argjson seen "$seen_state" --argjson runs "$runs" '
        def ts: sub("\\.[0-9]+Z$"; "Z") | fromdateiso8601;
        .[]
        | . as $f
        | select(
            ($seen[([$f.name, $f.event] | tojson)] // null) as $at
            | $at == null
              or ([$runs[]
                   | select(.conclusion == "success"
                       and .name == $f.name
                       and .event == $f.event
                       and ((.createdAt | ts) > ($at | ts)))]
                  | length > 0))' | while read -r run; do
        local run_id run_name
        run_id=$(echo "$run" | jq -r '.databaseId')
        run_name=$(echo "$run" | jq -r '.name')
        emit_item "master_ci_failure" "$repo" "$run_id" "$run_name" "master branch CI failing"
    done
}

# Check for merge conflicts on open PRs (DIRTY or CONFLICTING status).
# Intentionally NOT state-tracked — conflicts should nag every run until resolved.
# Callers should pass live PR data (fetch_live_pr_data), which uses a short TTL
# (~minutes) for reasonably current conflict status without uncached GraphQL calls.
check_merge_conflicts() {
    local repo=$1
    local prs=$2
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    echo "$prs" | jq -c '.[] | select(.mergeStateStatus == "DIRTY" or .mergeable == "CONFLICTING")' | while read -r pr_data; do
        local pr_number pr_title merge_status
        pr_number=$(echo "$pr_data" | jq -r '.number')
        pr_title=$(echo "$pr_data" | jq -r '.title')
        merge_status=$(echo "$pr_data" | jq -r '.mergeStateStatus')
        emit_item "merge_conflict" "$repo" "$pr_number" "$pr_title" "status: $merge_status"
    done
}

# Sweep open PRs for low Greptile review scores.
# Greptile updates review comments in-place, so updatedAt doesn't bump when the
# score changes. This function proactively finds PRs with low scores that need
# code fixes, even if no other activity has occurred.
#
# API cost: 1 REST call per open PR (issue comments endpoint), ONLY when the
# cached score is stale (> 60 min old) or a new HEAD SHA is detected. On quiet
# runs where no PRs have new commits, 0 API calls are made.
# HEAD SHA comes from fetch_pr_data() (headRefOid) — no extra API call needed.
#
# State tracking: $STATE_DIR/${repo_safe}-pr-${number}-greptile.state
#   Format: "score:timestamp:head_sha"
#   Re-emits when: (a) first time seeing a low score, or (b) new commits pushed
#   since last emission (fix attempt may have changed things).
#   Cooldown: 1 hour — won't re-emit the same PR within that window.
#   Score cache TTL: 60 min (= cooldown) — re-fetches after this window even if
#   HEAD unchanged (covers manual @greptileai triggers via greptile-helper.sh).
#
# Emits:
#   reviewer_needs_fix       — score < 4 (significant findings to address)
#   reviewer_needs_improvement — score = 4 (minor fixes needed)
# Both carry source (greptile|ai-review) and severity (major|minor) fields.
# Does our own AI reviewer still want changes on this PR?
#
# Why this exists: check_greptile_scores() reads Greptile's score and nothing
# else, so a PR sitting at Greptile 5/5 with unaddressed findings from our
# reviewer emits merge_ready and never enters the fix loop. Observed on
# gptme/gptme#3468 — 5/5 from Greptile, 4 of our findings open, PM silent, and a
# human triaging the PR reads those findings as blockers.
#
# The authoritative signal is the LATEST REVIEW AT THE CURRENT HEAD, not the
# state of comment threads.
#
# An earlier version counted unresolved threads and excluded GitHub's
# `isOutdated` ones, treating outdated as "addressed". Erik flagged that as a
# cheap heuristic, and he is right: GitHub marks a thread outdated whenever the
# lines it anchored to change — a rebase, a reformat, or an unrelated edit in the
# same hunk all do it, with the bug fully intact. Reading that as "fixed"
# produces a false clean, which is the one direction that costs an unreviewed
# merge rather than a wasted round.
#
# So we ask the reviewer instead of guessing. Our reviewer re-reviews on every
# head change and deliberately re-raises findings that were never fixed
# (suppression happens only on explicit dismissal), so the finding count it
# recorded FOR THE CURRENT HEAD is a measurement, not an inference.
#
# Echoes: "dirty" (findings at current head), "clean" (reviewed, none),
# "pending" (current head not reviewed yet — the sweep will get to it), or
# "none" (never reviewed).
ai_review_verdict() {
    local repo=$1 pr_number=$2 head_sha=$3
    local marker
    marker=$(fetch_issue_comments_json "$repo" "$pr_number" \
        | jq -r --arg me "$(ai_review_login)" '[.[]
            | select((.user.login // "" | ascii_downcase) == $me)
            | .body // "" | capture("<!-- bob-ai-review (?<j>\\{.*?\\}) -->"; "gs").j] | last // empty' \
        2>/dev/null || true)
    [ -z "$marker" ] && { echo "none"; return 0; }

    local reviewed_sha score findings
    reviewed_sha=$(printf '%s' "$marker" | jq -r '.sha // empty' 2>/dev/null)
    [ -z "$reviewed_sha" ] && { echo "none"; return 0; }

    # Marker records a short SHA.
    case "$head_sha" in
        "$reviewed_sha"*) ;;
        *) echo "pending"; return 0 ;;
    esac

    score=$(printf '%s' "$marker" | jq -r '.score // empty' 2>/dev/null)
    if [ -n "$score" ] && [ "$score" != "null" ]; then
        if [ "$score" -ge 5 ] 2>/dev/null; then
            echo "clean"
            return 0
        fi
        # Fully disposed findings at this head are not outstanding work.
        # The frozen `score` is the historical record of that pass and does
        # not move when a finding is rejected on its thread (rerender updates
        # the human header + dispositions map only). gptme/gptme#3755: score
        # 4, one P2 already rejected, threads resolved, still dispatched every
        # cooldown hour. Round cap (#3646) only fires after history length > 5,
        # so an explicit disposition must be enough on its own.
        # Old markers omit findings[]; do not treat that as "all disposed".
        local outstanding
        outstanding=$(printf '%s' "$marker" | jq -r '
            (.findings // null) as $f
            | if ($f | type) != "array" or ($f | length) == 0 then
                empty
              else
                (.dispositions // {}) as $d
                | [$f[] | select(
                    type != "object"
                    or (.fp | type) != "string"
                    or .fp == ""
                    or (($d[.fp] // null) | type) != "object"
                  )] | length
              end
        ' 2>/dev/null)
        if [ "$outstanding" = "0" ]; then
            echo "clean"
            return 0
        fi
        # Round cap: after 5 reviews, P2-only (score 4) is informational.
        # apply_round_cap uses review_round_count = len(history)+1 and fires
        # when that is > 5; the posted marker includes the current round, so
        # history length >= 6 means the cap has already been applied. Keep
        # P0/P1 (score <= 3) dirty so they still dispatch.
        # Incident: gptme/gptme#3646 — 23 PM sessions on a round-capped P2
        # that had already been rejected, no open threads, same head.
        if [ "$score" -eq 4 ] 2>/dev/null; then
            local n_rounds
            n_rounds=$(printf '%s' "$marker" | jq -r '(.history // []) | length' 2>/dev/null)
            if [ -n "$n_rounds" ] && [ "$n_rounds" -gt 5 ] 2>/dev/null; then
                echo "clean"
                return 0
            fi
        fi
        echo "dirty"
        return 0
    fi
    # Markers written before the score field shipped (2026-08-07/08) carry none,
    # and those are exactly the older PRs sitting in the backlog. Fall back to the
    # finding count the same review recorded.
    findings=$(printf '%s' "$marker" \
        | jq -r '(.history // []) | last | .findings // empty' 2>/dev/null)
    if [ -n "$findings" ] && [ "$findings" != "null" ]; then
        [ "$findings" -gt 0 ] 2>/dev/null && echo "dirty" || echo "clean"
        return 0
    fi
    echo "none"
}


check_greptile_scores() {
    local repo=$1
    local prs=$2
    # Do not stamp a disk-cached snapshot as a newly fetched hourly verdict:
    # Greptile edits its review comment in-place without bumping PR updatedAt,
    # and the dark branch requires a live AI verdict on every cycle.
    local ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    local repo_safe="${repo//\//-}"
    local cooldown_seconds=3600  # 1 hour
    local fetch_cache_ttl=3600   # 60 min (= cooldown) — skip API call if score is cached for current HEAD SHA

    while IFS= read -r -d '' pr_number && IFS= read -r -d '' head_sha && IFS= read -r -d '' pr_title; do
        [ -z "$head_sha" ] && head_sha="unknown"
        local state_file="$STATE_DIR/${repo_safe}-pr-${pr_number}-greptile.state"
        local now
        now=$(date +%s)
        local last_state last_score last_timestamp last_sha last_verdict last_reviewed_sha
        last_state="" last_score="" last_timestamp=0 last_sha="" last_verdict="" last_reviewed_sha=""
        if [ -f "$state_file" ]; then
            last_state=$(cat "$state_file")
            last_score=$(echo "$last_state" | cut -d: -f1)
            last_timestamp=$(echo "$last_state" | cut -d: -f2)
            last_sha=$(echo "$last_state" | cut -d: -f3)
            # 4th field added later; state files written before it yield "" here,
            # which reads as "no cached verdict" and simply costs one refetch.
            last_verdict=$(echo "$last_state" | cut -d: -f4)
            # Field 6: the commit Greptile's score covers ("Last reviewed commit").
            last_reviewed_sha=$(echo "$last_state" | cut -d: -f6)
        fi

        # The persisted timestamp means "when we last FETCHED", not "when we last
        # ran". Stamping it with $now on a cache hit refreshes the TTL on every
        # 2-minute cycle, so it never expires and neither the score nor the verdict
        # is ever refetched for that head — a PR whose verdict was 'pending'
        # (head not yet reviewed, the normal state right after a push) would stay
        # pending forever and never reach the fix arm.
        local fetched_at="$last_timestamp"

        # Skip the API call if we have a fresh cached score for the current HEAD SHA.
        # Greptile edits its review comment in-place (PR updatedAt doesn't bump), but
        # a re-review only occurs after new commits (→ head_sha changes, invalidates
        # cache) or a manual @greptileai trigger (greptile-helper.sh's 15-min guard
        # ensures any such review completes within the 30-min TTL).
        #
        # Require a non-empty last_score: if the previous cycle wrote an empty first
        # field (Greptile dark), we must re-fetch so a real score posted by Greptile
        # during the TTL window is not silently ignored.
        local greptile_score="" greptile_reviewed_sha=""
        if [ -n "$last_state" ] && [ -n "$last_score" ] && [ "$last_sha" = "$head_sha" ] \
                && [ $(( now - last_timestamp )) -lt "$fetch_cache_ttl" ]; then
            greptile_score="$last_score"
            greptile_reviewed_sha="$last_reviewed_sha"
        else
            # Fetch issue comments and find Greptile review comment with a score.
            # Uses --paginate to handle PRs with >30 comments (default page size).
            # Greptile's bot username contains "greptile" (case-insensitive).
            # Look for "Score: N/5" pattern, anchored to avoid matching prose/flowcharts.
            #
            # The filter runs over the flattened all-pages list, so `last` is the
            # most recent Greptile comment overall.
            fetched_at="$now"
            # Also capture the commit the score covers: the score persists across
            # pushes and rebases until Greptile re-reviews, so it is not evidence
            # about $head_sha (aw-android#387 cited a pre-rebase 5/5 as current).
            local greptile_line
            greptile_line=$(fetch_issue_comments_json "$repo" "$pr_number" \
                | jq -r '
                    [.[] | select(.user.login // "" | test("greptile"; "i"))] | last |
                    (.body // "") as $b |
                    ($b | capture("Score: (?<n>[0-9])/5") | .n) as $n |
                    (($b | capture("Last reviewed commit:[^\n]*/commit/(?<s>[0-9a-f]{7,40})") | .s) // "") as $s |
                    "\($n) \($s)"
                ' 2>/dev/null || true)
            greptile_score="${greptile_line%% *}"
            greptile_reviewed_sha=""
            [ "$greptile_line" != "${greptile_line#* }" ] && greptile_reviewed_sha="${greptile_line#* }"
        fi

        # No Greptile review or no score found — Greptile may be dark on this
        # repo (billing outage, initial indexing, etc.). Rather than skipping,
        # consult our own AI reviewer: if it has open findings, emit
        # reviewer_needs_fix so the fix loop can still dispatch.
        # The state file records an empty first field so later cycles that DO
        # get a real Greptile score are not confused by a poisoned cache.
        if [ -z "$greptile_score" ] || [ "$greptile_score" = "null" ]; then
            # P2 fix: always call ai_review_verdict — the previous cache used
            # last_timestamp (old state epoch), so a stale dirty verdict could
            # persist for up to fetch_cache_ttl even after all findings are
            # resolved.  We already made one API call to re-fetch Greptile
            # comments; paying for a second to get a fresh AI verdict is correct.
            local ai_verdict=""
            ai_verdict=$(ai_review_verdict "$repo" "$pr_number" "$head_sha") || ai_verdict="none"
            fetched_at="$now"
            # Field 1 is ALWAYS empty in dark-state writes (note the leading ":" below).
            # This is intentional: if field 1 held a non-empty score, the cache-hit
            # condition at line 1057 ([ -n "$last_score" ] && SHA matches && ts fresh)
            # would fire next cycle, bypassing the dark branch and leaving
            # ai_review_verdict uncalled until the 3600-s TTL expires — a stale verdict
            # would persist even after findings are resolved.
            # With field 1 empty: every cycle is a cache miss → dark branch re-runs →
            # ai_review_verdict is called fresh.  Regression guard:
            # test_dark_branch_preserved_score_does_not_cache_hit.
            #
            # A previously-cached real Greptile score (before Greptile went dark) is
            # preserved in field 5 so check_merge_ready can still block sub-5 merges.
            # State format: ":fetched_at:sha:verdict:preserved_score:reviewed_sha"
            # check_merge_ready reads field 5 when field 1 is empty, and needs
            # field 6 to avoid presenting a known stale score as legacy approval.
            local dark_score="" dark_reviewed_sha=""
            if [ "$last_sha" = "$head_sha" ]; then
                dark_reviewed_sha="$last_reviewed_sha"
                if [ -n "$last_score" ]; then
                    # Transitioning from a real Greptile state (non-empty field 1).
                    dark_score="$last_score"
                else
                    # Already in a dark state (field 1 empty) — carry forward field 5.
                    dark_score=$(echo "$last_state" | cut -d: -f5)
                fi
            fi
            if [ "$ai_verdict" = "dirty" ]; then
                local detail="our AI review has open findings (Greptile dark on this repo)"
                # First time seeing this PR with no Greptile score — seed state, don't emit.
                if [ -z "$last_state" ]; then
                    echo ":${fetched_at}:${head_sha}:${ai_verdict}:${dark_score}:${dark_reviewed_sha}" > "$state_file"
                    continue
                fi
                # Same head and same verdict — respect the cooldown before nagging.
                if [ "$head_sha" = "$last_sha" ] && [ "$ai_verdict" = "$last_verdict" ]; then
                    local elapsed=$(( now - last_timestamp ))
                    if [ "$elapsed" -lt "$cooldown_seconds" ]; then
                        continue
                    fi
                fi
                echo ":${fetched_at}:${head_sha}:${ai_verdict}:${dark_score}:${dark_reviewed_sha}" > "$state_file"
                # Always route dirty AI verdict to reviewer_needs_fix, matching the
                # non-dark path (which sets route_score=3 on dirty → always fix).
                # dark_score does not change the severity when our AI says fix it.
                emit_item "reviewer_needs_fix" "$repo" "$pr_number" "$pr_title" "$detail" "ai-review" "major"
            else
                # clean / pending / none — seed/update state, don't emit.
                echo ":${fetched_at}:${head_sha}:${ai_verdict}:${dark_score}:${dark_reviewed_sha}" > "$state_file"
            fi
            continue
        fi

        # Guard: score must be a single decimal digit [0-9]. Non-digit values
        # (e.g. "}" from a failed jq capture whose tail -1 picks up the closing
        # brace of an empty object, or quoted strings like "5" when jq lacks -r)
        # bypass all numeric comparisons and silently fall through to
        # reviewer_needs_improvement. Wipe the state file so the next sweep
        # re-fetches from the API instead of serving the corrupt cache forever.
        if ! [[ "$greptile_score" =~ ^[0-9]$ ]]; then
            rm -f "$state_file"
            continue
        fi

        # Score 5 = clean by Greptile's reckoning — but OUR reviewer may still
        # have open findings on the same PR, and those are invisible to the
        # score above. A PR is only clean when both reviewers are satisfied.
        # Routing may differ from what Greptile said, so it gets its own variable.
        # greptile_score MUST stay Greptile's real score: it is what we persist and
        # what every consumer reports. Overwriting it to steer one branch poisons
        # the state file, and the poison is self-sticking — a persisted 3 fails the
        # `-ge 5` test on the next cycle, so the AI verdict is never consulted again
        # and the PR cannot recover even after its findings are resolved.
        local route_score="$greptile_score"
        local ai_verdict=""
        if [ "$greptile_score" -ge 5 ] 2>/dev/null; then
            # ai_review_verdict() costs a paginated comments fetch, so it obeys the
            # same TTL as the score above rather than firing every 2-minute cycle.
            if [ -n "$last_verdict" ] && [ "$last_sha" = "$head_sha" ] \
                    && [ $(( now - last_timestamp )) -lt "$fetch_cache_ttl" ]; then
                ai_verdict="$last_verdict"
            else
                ai_verdict=$(ai_review_verdict "$repo" "$pr_number" "$head_sha")
                fetched_at="$now"
            fi
            if [ "$ai_verdict" = "dirty" ]; then
                # Route to the fix arm: unaddressed findings are work to do, not a
                # polish suggestion. Only the routing score moves.
                route_score=3
                pr_title="${pr_title} [our AI review wants changes]"
            else
                # clean / pending / none: nothing WE can say is outstanding.
                # 'pending' is deliberately not treated as dirty — the head is
                # simply unreviewed yet, and the sweep re-reviews within minutes.
                # Emitting a fix item off an unmeasured head would nag on PRs
                # that may well be clean.
                echo "${greptile_score}:${fetched_at}:${head_sha}:${ai_verdict}::${greptile_reviewed_sha}" > "$state_file"
                continue
            fi
        fi

        # Score >= 4 is minor, < 4 needs fix
        local item_type item_severity
        if [ "$route_score" -lt 4 ]; then
            item_type="reviewer_needs_fix"
            item_severity="major"
        else
            item_type="reviewer_needs_improvement"
            item_severity="minor"
        fi

        if [ -n "$last_state" ]; then
            # Same score, same verdict and same HEAD — check cooldown.
            # The verdict belongs in this test now that it, not the score, is what
            # moves when our review flips: without it a clean -> dirty flip on an
            # unchanged head would sit out the cooldown before anyone heard about it.
            if [ "$greptile_score" = "$last_score" ] && [ "$head_sha" = "$last_sha" ] \
                    && [ "$ai_verdict" = "$last_verdict" ]; then
                local elapsed=$(( now - last_timestamp ))
                if [ "$elapsed" -lt "$cooldown_seconds" ]; then
                    # Within cooldown — skip
                    continue
                fi
                # Cooldown expired — re-emit to nag (score still low, no fix attempted)
            fi
            # Otherwise: score changed or new commits pushed — always re-emit
        else
            # First time seeing this PR — seed state, don't report
            echo "${greptile_score}:${fetched_at}:${head_sha}:${ai_verdict}::${greptile_reviewed_sha}" > "$state_file"
            continue
        fi

        # Record state and emit. The detail names whichever reviewer is actually
        # asking for work: reporting "Greptile score: 5/5" on an item routed to
        # the fix arm by OUR findings reads as a contradiction.
        local detail="Greptile score: ${greptile_score}/5"
        local item_source="greptile"
        if [ "$ai_verdict" = "dirty" ]; then
            detail="${detail} · our AI review has open findings"
            # When Greptile is satisfied (score >= 5) but our reviewer is not,
            # the dispatch source is our reviewer, not Greptile.
            [ "$greptile_score" -ge 5 ] 2>/dev/null && item_source="ai-review"
        fi
        echo "${greptile_score}:${fetched_at}:${head_sha}:${ai_verdict}::${greptile_reviewed_sha}" > "$state_file"
        emit_item "$item_type" "$repo" "$pr_number" "$pr_title" "$detail" "$item_source" "$item_severity"
    done < <(printf '%s\n' "$prs" | jq -j '.[] | (.number | tostring), "\u0000", (.headRefOid // "unknown"), "\u0000", (.title // ""), "\u0000"')
}

# Surface own-PR Greptile review results that are invisible to the notification path.
#
# Bob opening his own PR and receiving a bot (Greptile/Codecov) review does NOT
# generate a review_requested/mention notification. check_greptile_scores seeds
# (and does NOT emit) on first discovery to avoid flooding when a repo is first
# onboarded — so a new PR's first Greptile result is silently recorded and only
# re-emitted after the 1-hour cooldown. This function closes that gap by emitting
# on first discovery of a changed signature for bot-authored PRs.
#
# Routing:
#   greptile < 4 (significant findings)   → reviewer_needs_fix
#   greptile = 4 (minor improvements)     → reviewer_needs_improvement
#   greptile >= 5                         → skip (perfect review is non-actionable here)
#   DIRTY / CONFLICTING                   → skip (check_merge_conflicts handles)
#   UNKNOWN                               → skip (GitHub still computing mergeability — transient)
#   BLOCKED                               → emit (stable "needs required review/checks" state;
#                                           a sub-5 Greptile score is actionable regardless of
#                                           merge-readiness — branch-protected green PRs sit here,
#                                           and skipping them left only the 1h-cooldown nag)
#
# State tracking: $STATE_DIR/${repo_safe}-pr-${number}-own-pr-review.state
#   Format: "${head_sha}:${greptile_score}:${merge_state}:${timestamp}"
#   Emit exactly once per (head_sha, greptile_score, merge_state) signature.
#   No timed cooldown re-emit — only re-emits when the signature changes.
#   Note: a BLOCKED→CLEAN transition changes merge_state, so a PR that emitted
#   at BLOCKED will emit again at CLEAN. This is intentional: the Greptile issue
#   is still unresolved after approval, and the duplicate is handled by the
#   downstream dispatcher's own dedup logic.
#
# API cost: zero — reads Greptile state files written by check_greptile_scores.
# Requires: live PR data (fresh mergeStateStatus/headRefOid).
check_own_pr_review_state() {
    local repo=$1
    local prs=$2  # live PR data (fetch_live_pr_data)
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    local repo_safe="${repo//\//-}"

    echo "$prs" | jq -c '.[]' | while read -r pr_data; do
        local pr_number pr_title head_sha merge_state
        pr_number=$(echo "$pr_data" | jq -r '.number')
        pr_title=$(echo "$pr_data" | jq -r '.title')
        head_sha=$(echo "$pr_data" | jq -r '.headRefOid // "unknown"')
        merge_state=$(echo "$pr_data" | jq -r '.mergeStateStatus // "UNKNOWN"')

        # Skip conflict / genuinely-transient states — handled elsewhere or not yet settled.
        # BLOCKED is intentionally NOT skipped: it is the stable state for a branch-protected
        # green PR awaiting required review/approval, where a sub-5 Greptile score is still
        # actionable. UNKNOWN means GitHub has not finished computing mergeability (transient).
        case "$merge_state" in
            DIRTY|CONFLICTING) continue ;;
            UNKNOWN) continue ;;
        esac

        # Read Greptile score and reviewed SHA from state file written by check_greptile_scores
        # Normal format: score:timestamp:sha
        # Dark-state format: :timestamp:sha:verdict:dark_score (field 1 empty, preserved score in field 5)
        local greptile_state_file="$STATE_DIR/${repo_safe}-pr-${pr_number}-greptile.state"
        local greptile_score="" greptile_reviewed_sha=""
        if [ -f "$greptile_state_file" ]; then
            greptile_score=$(cut -d: -f1 < "$greptile_state_file")
            greptile_reviewed_sha=$(cut -d: -f3 < "$greptile_state_file")
            # Dark-state format: field 1 is empty, preserved score is in field 5.
            if [ -z "$greptile_score" ] || [ "$greptile_score" = "null" ]; then
                greptile_score=$(cut -d: -f5 < "$greptile_state_file")
                # Dark state: if AI verdict (field 4) is dirty, check_greptile_scores
                # already emitted reviewer_needs_fix for this PR.  Emitting
                # reviewer_needs_improvement here too would double-dispatch.
                local dark_ai_verdict=""
                dark_ai_verdict=$(cut -d: -f4 < "$greptile_state_file")
                if [ "$dark_ai_verdict" = "dirty" ]; then
                    continue
                fi
            fi
        fi

        # No Greptile review on file yet — skip
        [ -z "$greptile_score" ] || [ "$greptile_score" = "null" ] && continue

        # Skip if the cached score is for a different SHA — Greptile hasn't reviewed
        # the current HEAD yet. Without this guard, a push within the 8-min pr_data
        # cache window produces a spurious dispatch pairing the new SHA with a stale score.
        if [ -n "$greptile_reviewed_sha" ] && [ "$greptile_reviewed_sha" != "$head_sha" ]; then
            continue
        fi

        # Greptile 5/5 is already a perfect review. Whether the PR is ready to
        # merge is handled separately by check_merge_ready / merge-status checks.
        if [ "$greptile_score" -ge 5 ] 2>/dev/null; then
            continue
        fi

        # Determine item type from Greptile score
        local item_type item_severity
        if [ "$greptile_score" -lt 4 ] 2>/dev/null; then
            item_type="reviewer_needs_fix"
            item_severity="major"
        else
            item_type="reviewer_needs_improvement"
            item_severity="minor"
        fi

        # Emit once per (head_sha, greptile_score, merge_state) signature.
        # The last colon-delimited field is the timestamp; strip it for comparison.
        local state_file="$STATE_DIR/${repo_safe}-pr-${pr_number}-own-pr-review.state"
        local signature="${head_sha}:${greptile_score}:${merge_state}"
        local now
        now=$(date +%s)

        if [ -f "$state_file" ]; then
            local last_state last_sig
            last_state=$(cat "$state_file")
            last_sig="${last_state%:*}"  # drop trailing :timestamp
            [ "$last_sig" = "$signature" ] && continue  # same state — already dispatched
        fi

        # New or changed signature — record and emit
        echo "${signature}:${now}" > "$state_file"
        emit_item "$item_type" "$repo" "$pr_number" "$pr_title" \
            "own-PR review: Greptile ${greptile_score}/5 (merge_state: ${merge_state})" \
            "greptile" "$item_severity"
    done
}

# --- Maintainer-forced fix requests (`@TimeToBuildBob fix`) ---
#
# `@TimeToBuildBob review` (ai-review-sweep.py) forces a fresh REVIEW of a PR.
# This is its sibling: it forces a WORKER to act on the PR's outstanding review
# findings, by emitting the item type that Project Monitoring already routes to
# the fix lane (reviewer_needs_fix → slow lane → greptile-fix bandit arm).
#
# It exists because every organic route into that lane is gated on a signal the
# maintainer may already disagree with: check_greptile_scores() only fires on a
# sub-5 Greptile score or a `dirty` verdict from our own reviewer, and then only
# once per hour per PR. A maintainer looking at a PR with findings they want
# addressed *now* had no way to say so.
#
# ANTI-SPAM (hard requirement — see memory/feedback_greptile_spam_bug.md, where a
# poll that waited for a reaction which could never appear posted `@greptileai
# review` 29 times on one PR):
#
#   * Served-ness is DERIVED FROM GITHUB, never from a state file: a request is
#     pending iff its comment carries no reaction from us. State files drift;
#     the reaction is on the same object as the request.
#   * The reaction is POSTED BEFORE the item is emitted, and a failed POST
#     suppresses the emit. A watermark written after the fact leaves a window in
#     which a concurrent (or retried) run re-emits — that is exactly the greptile
#     incident's shape.
#   * Every API failure is read as "no pending request". Guards that fail open
#     are how the 29x spam happened.
#
# Detection reads the already-fetched PR payload (`comments` is part of
# fetch_pr_data's GraphQL selection), so it costs ZERO extra API calls on PRs
# with no trigger comment. Only a comment that literally matches the trigger
# line costs a reactions lookup.
#
# SCOPE, inherited from that payload: fetch_pr_data() lists `--author $AUTHOR`
# and drops drafts, so the trigger reaches non-draft PRs authored by the bot —
# which is the case it exists for (a maintainer asking us to fix our own PR).
# On someone else's PR it is silently inert; widening it means widening the
# fetch, which is a separate cost decision.

#: The account the trigger addresses, and whose reactions are the watermark.
#: Resolved from $BOT_USERNAME (default: TimeToBuildBob) so another agent
#: responds to ``@<its-login> fix`` and not to the default login's trigger.
#: Matches the rest of this script, which already honors $BOT_USERNAME.
FIX_TRIGGER_LOGIN="${BOT_USERNAME:-TimeToBuildBob}"

#: Regex-escape a literal. The login is a literal token, not a pattern, so a
#: metacharacter from an env-supplied ``$BOT_USERNAME`` must not reach the
#: regex engine as syntax: ``my.bot`` would otherwise also match ``myXbot``,
#: and a login containing ``(`` would not compile at all. A non-compiling
#: regex is swallowed by pending_fix_request's ``2>/dev/null`` + fail-toward-
#: skip path, so the trigger would silently never fire for that agent.
regex_escape() {
    local s=$1 out='' i c
    for (( i = 0; i < ${#s}; i++ )); do
        c=${s:i:1}
        # Escape everything that is not provably literal in a regex.
        case $c in
            [!A-Za-z0-9_-]) out+="\\$c" ;;
            *) out+=$c ;;
        esac
    done
    printf '%s' "$out"
}

#: Whole-line trigger, case-insensitive. Same shape as ai-review-sweep.py's
#: ``TRIGGER_RE``: prose that merely mentions the phrase must not fire it.
#: Trailing ``\r`` is allowed because GitHub stores comment bodies CRLF.
FIX_TRIGGER_LINE_RE='^[ \t]*@'"$(regex_escape "$FIX_TRIGGER_LOGIN")"'[ \t]+fix[ \t\r]*$'

#: Anyone can comment on a public PR; only maintainers can spend worker budget.
FIX_TRUSTED_ASSOCIATIONS='["OWNER","MEMBER","COLLABORATOR"]'

#: Greptile's convention, reused: 👀 means "queued". Reactions do not touch the
#: comment body and do not bump ``updated_at``.
FIX_REACTION_QUEUED="eyes"

# The REST id of the newest UNSERVED `@TimeToBuildBob fix` comment on this PR,
# or nothing. Prints nothing on any failure (fail toward skip).
# Args: <owner/repo> <pr_json from fetch_pr_data>
pending_fix_request() {
    local repo=$1 pr_json=$2

    # jq's `^`/`$` anchor to the whole string, not to lines, so split first
    # rather than depending on an inline-modifier dialect.
    local comment_id
    comment_id=$(printf '%s' "$pr_json" | jq -r \
        --arg me "$FIX_TRIGGER_LOGIN" \
        --arg author "$AUTHOR" \
        --arg re "$FIX_TRIGGER_LINE_RE" \
        --argjson trusted "$FIX_TRUSTED_ASSOCIATIONS" '
        [ (.comments // [])[]
          # Self-trigger guard: a worker that quotes the trigger phrase in its
          # own reply (our review footer does exactly that) must never re-arm it.
          | select((((.author // {}).login) // "") as $l
                   | ($l | ascii_downcase) != ($me | ascii_downcase)
                     and ($l | ascii_downcase) != ($author | ascii_downcase))
          | select(((.authorAssociation) // "") | IN($trusted[]))
          | select(((.body) // "") | split("\n")
                   | any(test($re; "i")))
          | { id: (((.url // "") | capture("issuecomment-(?<n>[0-9]+)")) // {n:""} | .n),
              created: ((.createdAt) // "") }
          | select(.id != "")
        ] | sort_by(.created) | last | .id // empty
    ' 2>/dev/null) || return 0
    [ -z "$comment_id" ] && return 0
    # Defensive: only ever interpolate a bare number into an API path.
    [[ "$comment_id" =~ ^[0-9]+$ ]] || return 0

    # Served-ness: any reaction of ours on the trigger comment. Deliberately
    # broader than the 👀 we post — a superset can only suppress, never spam.
    local ours
    # Must paginate. If our reaction falls outside the first page, we would read
    # the comment as unserved and emit again on every cycle — an unbounded
    # dispatch loop, the exact shape of the 29x @greptileai incident. --slurp
    # wraps the pages in an outer array, hence the `.[][]` flatten.
    # $FIX_TRIGGER_LOGIN comes from $BOT_USERNAME, so it is interpolated via
    # jq --arg rather than into the filter text — a login containing a quote or
    # backslash would otherwise break the jq program (and is an injection
    # vector). ``gh api --jq`` has no --arg equivalent, hence the pipe.
    local ours_json
    # per_page goes in the query string: `-F per_page=100` without `-X GET`
    # makes gh send a POST, which fails and (via `|| return 0`) reads as
    # served, so no fix request ever fired.
    ours_json=$(gh api "repos/${repo}/issues/comments/${comment_id}/reactions?per_page=100" \
        --paginate --slurp 2>/dev/null) || return 0
    ours=$(printf '%s' "$ours_json" | jq -r --arg me "$FIX_TRIGGER_LOGIN" \
        '[.[][] | select(((.user // {}).login // "") == $me)] | length' 2>/dev/null) || return 0
    # Empty output means the call failed or returned something unparseable →
    # treat as served, same as a real reaction. Never as pending.
    [ -z "$ours" ] && return 0
    [ "$ours" = "0" ] || return 0

    printf '%s' "$comment_id"
}

# Emit reviewer_needs_fix for every PR carrying an unserved maintainer fix
# request. Exactly one emit per trigger comment.
# Args: <owner/repo> <prs json>
check_fix_requests() {
    local repo=$1
    local prs=$2
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    echo "$prs" | jq -c '.[]' | while read -r pr_data; do
        local pr_number pr_title comment_id
        pr_number=$(echo "$pr_data" | jq -r '.number')
        pr_title=$(echo "$pr_data" | jq -r '.title')

        comment_id=$(pending_fix_request "$repo" "$pr_data")
        [ -z "$comment_id" ] && continue

        # Consume BEFORE emitting. This reaction IS the watermark: if the POST
        # fails we must not emit, because nothing would stop the next cycle from
        # emitting again. Costs at most one deferred dispatch; the alternative
        # costs an unbounded dispatch loop.
        if ! gh api -X POST \
                "repos/${repo}/issues/comments/${comment_id}/reactions" \
                -f "content=${FIX_REACTION_QUEUED}" \
                >/dev/null 2>&1; then
            continue
        fi

        emit_item "reviewer_needs_fix" "$repo" "$pr_number" \
            "${pr_title} [maintainer fix request]" \
            "fix_request · maintainer asked us to act on outstanding review findings (comment ${comment_id})" \
            "greptile" "major"
    done
}

# Check if the bot account has already posted a maintainer-facing status comment
# on this PR indicating that the ball is in the maintainer's court.
#
# Signals the bot acknowledged it lacks merge permission on the target repo, so
# re-emitting merge_ready produces fake-ready churn (the same PR reappears every
# cooldown window despite nothing being actionable).
#
# We check the full comment history (not just the last comment) because later
# "CI is now green" status updates often overwrite the canonical waiting phrase,
# but the acknowledgment is still valid — subsequent re-emits would still
# produce the same "nothing changed" churn.
#
# Bot username is resolved from $BOT_USERNAME (defaults to --author) to keep
# the helper reusable across forks without extra configuration.
#
# Returns 0 when the maintainer-waiting signal is present (i.e. SUPPRESS),
# 1 otherwise (emit as normal).
has_maintainer_waiting_comment() {
    local repo=$1
    local number=$2
    local bot="${BOT_USERNAME:-$AUTHOR}"
    # The running identity (`--author`) is an accepted handoff author in
    # addition to $BOT_USERNAME. A harness that passes a non-default `--author`
    # but not the BOT_USERNAME override otherwise never recognises its own
    # handoff comment and re-posts it every cooldown cycle.
    local author="${AUTHOR:-$bot}"

    local comments_json bot_comments
    # This decision can arm a 12-hour cooldown, and deleting a handoff comment
    # does not bump PR updatedAt: require a live snapshot.
    comments_json=$(ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1 fetch_issue_comments_json "$repo" "$number") || return 1
    bot_comments=$(printf '%s' "$comments_json" | jq -r \
        --arg bot "$bot" --arg author "$author" '
        [.[] | select(
            (.user.login // "" | ascii_downcase) == ($bot | ascii_downcase)
            or (.user.login // "" | ascii_downcase) == ($author | ascii_downcase)
        ) | .body] | join("\n")' 2>/dev/null) || return 1

    [ -n "$bot_comments" ] || return 1

    # Match any of the canonical or real-world phrasings that signal "waiting
    # only on a maintainer click." Matching is case-insensitive on the anchor
    # word so minor capitalisation drift doesn't defeat the guard.
    local lower
    lower=$(printf '%s' "$bot_comments" | tr '[:upper:]' '[:lower:]')
    case "$lower" in
        *"waiting only on a maintainer click"*) return 0 ;;
        *"waiting only on a maintainer merge click"*) return 0 ;;
        *"ready to merge when convenient"*) return 0 ;;
        *"blocked by missing mergepullrequest permission"*) return 0 ;;
    esac
    # Canonical PM human-merge handoff marker (pm_dispatch_recovery.py
    # HUMAN_MERGE_COMMENT_MARKER). A path-policy head that PM itself
    # classified `human_merge_required` is terminal: the ball is with the
    # maintainer. Without this the marker is invisible to the suppression
    # set, so author notifications keep re-emitting on every Codecov/
    # Greptile re-unread and dispatch sessions that can only re-confirm the
    # existing handoff (same churn class as aw-server-rust#660).
    #
    # The marker is head-scoped (`head=<sha>`), so only treat it as a valid
    # handoff while it still refers to the PR's current head. A stale marker
    # for an older head must not suppress the updated head — new commits mean
    # the handoff no longer describes what the maintainer would be merging.
    # Matching mirrors pm_dispatch_recovery._sha_matches_head (prefix, min 7).
    if printf '%s' "$lower" | grep -q -- "$PM_HUMAN_MERGE_MARKER"; then
        local marker_sha head_sha
        marker_sha=$(printf '%s' "$lower" \
            | grep -oE -- "$PM_HUMAN_MERGE_MARKER head=[0-9a-f]+" \
            | tail -1 | cut -d= -f2)
        head_sha=$(gh api "repos/$repo/pulls/$number" --jq '.head.sha' 2>/dev/null) \
            || return 1
        if [ -n "$marker_sha" ] && [ "${#marker_sha}" -ge 7 ] \
                && [ "${#head_sha}" -ge 7 ] \
                && case "$head_sha" in "$marker_sha"*) true ;; *) false ;; esac; then
            return 0
        fi
        # Stale or unresolvable marker: not a valid handoff for this head.
        return 1
    fi
    # "ready (to|for) merge @<maintainer>" — the @-mention indicates the ball
    # is explicitly in the maintainer's court. Bare "ready to merge" is too
    # broad (Bob says it about his own PRs in unrelated contexts), so we
    # require the @-mention as the maintainer-handoff signal.
    if printf '%s' "$lower" | grep -qE 'ready (to|for) merge @[a-z0-9_-]+'; then
        return 0
    fi
    return 1
}

# Return 0 when the PR has a bot-authored waiting-for-maintainer handoff and no
# later human activity. Automation comments (Codecov, Greptile, etc.) do not
# reopen the handoff; a later issue comment or submitted review does.
latest_comment_is_bot_waiting() {
    local repo=$1 number=$2
    local bot="${BOT_USERNAME:-$AUTHOR}"
    # The running identity (`--author`) is a bot identity too: forks that pass
    # `--author` without a BOT_USERNAME override otherwise treat their own
    # handoff comment as anonymous human activity, which both fails to arm the
    # suppression and reopens the handoff on the next cycle.
    local author="${AUTHOR:-$bot}"

    # Fetch every page before finding the latest handoff. GitHub returns issue
    # comments oldest-first; both helpers return one flat array. Reviews are a
    # separate API surface, so include them explicitly.
    local comments_json reviews_json
    comments_json=$(fetch_issue_comments_json "$repo" "$number") || return 1
    reviews_json=$(fetch_pr_reviews_json "$repo" "$number") || return 1
    [ -n "$comments_json" ] && [ -n "$reviews_json" ] || return 1

    # The PM human-merge marker is head-scoped: a marker whose head sha no
    # longer prefixes the PR's current head is a stale handoff and must not
    # suppress the updated head (Greptile P1, gptme/gptme-contrib#1669).
    # Plain handoff phrases do not read the head. Avoid a charged pulls/N
    # lookup unless the fetched comments contain the head-scoped marker.
    # A here-string avoids grep -q closing a pipe early under pipefail when
    # the paginated comment history exceeds the pipe buffer.
    # A failed lookup must fall through, not report "not waiting": the same
    # comments still carry a plain handoff phrase, and the jq below ORs the
    # phrase against the head-scoped marker. Returning 1 here would emit the
    # author notification as new work and relaunch the NOOP sessions this
    # suppression exists to stop (aw-server-rust#660 class).
    local head_sha=""
    if grep -qi -- "$PM_HUMAN_MERGE_MARKER" <<< "$comments_json"; then
        head_sha=$(gh api "repos/$repo/pulls/$number" --jq '.head.sha' 2>/dev/null) || head_sha=""
    fi

    # `user` is nullable in GitHub's schema (deleted accounts), so every login
    # read is null-safe: one such comment must not crash the filter. jq -e
    # exits 0 (waiting) or 1 (not waiting); anything higher is a filter error,
    # which used to be swallowed by `>/dev/null 2>&1` and read as "not
    # waiting" on every cycle with no trace (gptme/gptme-contrib#2384, #1811).
    # Keep emitting on an error — dropping a possible human ask is worse than a
    # NOOP dispatch — but say so on stderr.
    local jq_err jq_rc=0
    jq_err=$(printf '%s\n' "$comments_json" "$reviews_json" \
        | jq -se --arg bot "$bot" --arg author "$author" --arg head "$head_sha" \
        --arg marker "$PM_HUMAN_MERGE_MARKER" '
        def login: (.user.login // "" | ascii_downcase);
        def is_bot_author:
            (login == ($bot | ascii_downcase))
            or (login == ($author | ascii_downcase));
        def is_waiting_handoff:
            is_bot_author
            and ((.body // "") | ascii_downcase | (
                contains("waiting only on a maintainer click")
                or contains("waiting only on a maintainer merge click")
                or contains("ready to merge when convenient")
                or contains("blocked by missing mergepullrequest permission")
                or test("ready (to|for) merge @[a-z0-9_-]+")
                or (test($marker + " head=[0-9a-f]{7,}")
                    and ((capture("head=(?<h>[0-9a-f]+)").h // "") as $mh
                         | ($mh | length >= 7) and ($head | startswith($mh))))
            ));
        def is_human:
            (.user.type // "") == "User"
            and (login != ($bot | ascii_downcase))
            and (login != ($author | ascii_downcase));
        (.[0] | flatten) as $comments
        | (.[1] | flatten) as $reviews
        | ($comments | map(select(is_waiting_handoff)) | first) as $handoff
        | $handoff != null
          and (([
              $comments[] | select(is_human and (.created_at > $handoff.created_at))
          ] + [
              $reviews[] | select(is_human and (.submitted_at > $handoff.created_at))
          ]) | length == 0)
    ' 2>&1 >/dev/null) || jq_rc=$?
    if [ "$jq_rc" -gt 1 ]; then
        echo "WARN: maintainer-waiting check failed for $repo#$number (jq exit $jq_rc): ${jq_err:-no stderr}; emitting the notification" >&2
    fi
    return "$jq_rc"
}

# Return 0 if $repo#$number has at least one UNRESOLVED review thread whose
# root comment was written by a human (not AUTHOR, not a bot), 1 otherwise
# (including on API failure — fail open, the merge gate downstream re-checks).
#
# Why this exists (gptme/gptme#3531, 2026-08-17..19): check_merge_ready only
# looked at mergeStateStatus + Greptile and re-emitted merge_ready every 12h
# for a PR whose maintainer had an open inline thread asking for a design
# change. Every merge_ready worker found it could not merge (merge_lifecycle
# classifies an unresolved human thread as OTHER), read "respond to every human
# comment", and posted yet another reply into the SAME thread — 10 replies over
# 3 days, graded effect=observed each time. A PR with an open human thread is
# not merge-ready by definition; the loop vehicle for "maintainer asked for
# changes" is pr_update (fresh human event), not merge_ready.
#
# Echoes the root author login of the first such thread on stdout (for logs).
#
# The thread list is cached per (repo, PR, HEAD) in the persistent GH_CACHE_DIR
# for GH_CACHE_TTL_REVIEW_THREADS seconds (default 1800). The merge-ready
# cooldown below cannot bound this probe on its own: a merge_ready item held by
# the dispatcher is never promoted out of the pending state dir, so its
# cooldown stamp is wiped every cycle and the probe re-ran for every held PR on
# every 2-4 min cycle (~480 GraphQL calls/hr for ~30 held PRs, 2026-09-26).
# The cache stays inside the staleness this probe already accepted (once per
# 12h per HEAD); new maintainer comments still reach PM through pr_update.
_fetch_review_thread_nodes() {
    local owner=$1 name=$2 number=$3
    # Paginate: large PRs carry dozens of bot threads ahead of the one human
    # thread, so first:100 alone could miss it and fall through to a merge_ready
    # emit. Bounded at 10 pages (1000 threads) — beyond that, fail open.
    local raw page=0 after="" nodes="[]"
    local -a cursor_args=()
    while [ "$page" -lt 10 ]; do
        cursor_args=()
        [ -n "$after" ] && cursor_args=(-F "after=$after")
        raw=$(gh api graphql \
            -f query='query($owner:String!,$name:String!,$number:Int!,$after:String){repository(owner:$owner,name:$name){pullRequest(number:$number){reviewThreads(first:100,after:$after){pageInfo{hasNextPage endCursor} nodes{isResolved comments(first:1){nodes{author{__typename,login}}}}}}}}' \
            -F owner="$owner" -F name="$name" -F number="$number" \
            "${cursor_args[@]}" 2>/dev/null) || return 1
        nodes=$(printf '%s\n%s' "$nodes" "$raw" | jq -s '.[0] + (.[1].data.repository.pullRequest.reviewThreads.nodes // [])') || return 1
        if [ "$(printf '%s' "$raw" | jq -r '.data.repository.pullRequest.reviewThreads.pageInfo.hasNextPage // false')" != "true" ]; then
            break
        fi
        after=$(printf '%s' "$raw" | jq -r '.data.repository.pullRequest.reviewThreads.pageInfo.endCursor')
        page=$((page + 1))
    done
    printf '%s' "$nodes"
}

pr_has_unresolved_human_thread() {
    local repo=$1
    local number=$2
    local head_sha=${3:-unknown}
    local owner=${repo%%/*}
    local name=${repo#*/}
    local author="${AUTHOR:-$BOT_USERNAME}"
    local nodes result
    # Cache schema version: bump when the thread payload shape changes so
    # entries written by an older query are not parsed under the new schema.
    # v2 adds `author.__typename` to the review-thread query — without the
    # bump a payload cached before the change (up to the 1800s TTL) would lack
    # it, silently degrading a Cloudflare-style App bot back to "human" and
    # suppressing merge_ready. A fresh key misses the stale entries instead.
    nodes=$(gh_cache_get_or_fetch "review-threads-v2-${repo}-${number}-${head_sha}" \
        "$GH_CACHE_TTL_REVIEW_THREADS" \
        "_fetch_review_thread_nodes '$owner' '$name' '$number'") || return 1
    # gh's --jq has no --arg; run jq itself so AUTHOR can be bound safely.
    result=$(printf '%s' "$nodes" | jq -r --arg author "$author" '
            def is_bot_login:
                test("(\\[bot\\]$)|(-bot$)|(-apps$)|(^github-actions$)|(^dependabot)|(^renovate)|(^codecov)|(^coderabbitai$)|(^copilot)|(^greptile)"; "i");
            # Same bot test as pr_human_priority_tokens: prefer the GraphQL
            # __typename, fall back to login shape for payloads without it.
            def is_human_actor:
                (.login != null and .login != "" and ((.login | ascii_downcase) != ($author | ascii_downcase)))
                and ((.bot // false) | not)
                and (((.login // "") | is_bot_login) | not);
            [ .[]?
              | select(.isResolved == false)
              | (.comments.nodes[0].author // {} | {login: (.login // ""), bot: ((.__typename // "") == "Bot")})
              | select(is_human_actor)
              | .login ] | first // empty
        ' 2>/dev/null) || return 1
    [ -n "$result" ] || return 1
    printf '%s\n' "$result"
    return 0
}

# Print whether the bot account lacks merge permission on $repo: "0" (it can
# merge), "1" (it cannot) or "unknown" (the call failed). Always exits 0.
#
# A bot contributing to an external/upstream repo via a fork typically has
# pull-only access — it can open PRs but can NEVER self-merge. Dispatching a
# monitoring session for a merge-ready PR on such a repo is always a NOOP (the
# session can't merge and has nothing else to do), so merge_ready should be
# suppressed there and handed to a maintainer instead.
#
# FAIL-OPEN: the caller emits on "unknown", so an API failure doesn't silently
# suppress a genuinely mergeable PR. It must not take it as proof that a handoff
# note needs no refresh. Stderr is swallowed intentionally — API blips are
# transient, and noise on every cycle is worse than a missed permission downgrade
# (the next cycle retries).
# Cost: one bounded gh call per repo per cycle (cached by the caller).
bot_lacks_merge_permission() {
    local repo=$1
    local can
    can=$(gh api "repos/$repo" \
        --jq '.permissions | ((.push // false) or (.maintain // false) or (.admin // false))' \
        2>/dev/null) || { echo unknown; return 0; }
    if [ "$can" = "true" ]; then echo 0; else echo 1; fi
}

# Post a one-time "waiting only on a maintainer click" status comment on a
# merge-ready PR the bot cannot self-merge (pull-only access to an external
# repo). This does two things at once:
#   1. Surfaces the ready PR to the maintainer (optionally @-mentioning
#      $MAINTAINER_HANDLE) so the ready-to-merge backlog is visible.
#   2. Arms has_maintainer_waiting_comment (the comment contains the canonical
#      anchor phrase), so subsequent cycles suppress the re-emit churn.
#   3. Ends with the head-scoped PM merge-handoff marker, which is the durable
#      evidence project-monitoring's dispatch recovery reads back. Without it a
#      pull-only PR was handed off but recovery kept re-arming the slot: the
#      anchor only suppresses THIS gate, and every relaunched worker found
#      nothing to do (ActivityWatch/aw-webui#1604, 2026-12-29; 28 of 29 sampled
#      ActivityWatch handoffs lacked the marker).
# Best-effort: a failed comment post is non-fatal (the next cycle retries).
post_maintainer_waiting_comment() {
    local repo=$1 number=$2 body
    shift 2
    body=$(maintainer_waiting_body "$@")
    gh pr comment "$number" --repo "$repo" --body "$body" >/dev/null 2>&1 || true
}

# The note's text, also used to rewrite it for a new head: what it says about CI
# and the review score holds only for the head it was written for.
maintainer_waiting_body() {
    local score=$1 ready=${2:-CI-green and mergeable} head_sha=${3:-}
    local mention=""
    [ -n "${MAINTAINER_HANDLE:-}" ] && mention="@${MAINTAINER_HANDLE} "
    local greptile_note=""
    [ -n "$score" ] && [ "$score" != "null" ] && greptile_note=" (Greptile ${score}/5)"
    local marker=""
    if printf '%s' "$head_sha" | grep -Eq '^[0-9a-f]{40}$'; then
        marker="

<!-- ${PM_HUMAN_MERGE_MARKER} head=${head_sha} -->"
    fi
    printf '%s' "${ready}${greptile_note} — **waiting only on a maintainer click**.

${mention}This PR is ready to merge, but the bot has pull-only access to this repo and can't self-merge — surfacing it here so it isn't lost. The monitoring loop will stop re-flagging it now that this note is posted.${marker}"
}

# shellcheck source=activity-gate-handoff-refresh.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-handoff-refresh.sh"

# Find PRs that are ready to merge: CI green, no conflicts, and Greptile score
# is acceptable (>= 5/5, or no Greptile review at all for simple PRs).
#
# Unlike most checks, first-time discovery DOES emit — a merge-ready PR should
# be acted on immediately rather than silently seeded.
#
# State tracking: $STATE_DIR/${repo_safe}-pr-${number}-merge-ready.state
#   Cooldown: 12 hours — merge decisions shouldn't be nagged frequently.
#   Re-emits when HEAD SHA changes (new commits may change merge readiness).
#
# Suppression: If the bot already left a "waiting only on a maintainer click"
# status comment (see has_maintainer_waiting_comment), we skip emitting for
# that HEAD even after the cooldown expires. The state file is still bumped so
# subsequent runs follow the normal cooldown path once a new HEAD arrives.
#
# Permission suppression: If the bot lacks merge permission on the repo (pull-only
# access to an external/upstream repo), it can never self-merge, so a dispatched
# session is always a NOOP. Instead of emitting (and re-emitting every cooldown),
# we post a one-time maintainer-waiting comment (see post_maintainer_waiting_comment)
# to surface the ready PR to a human, then suppress — the comment arms
# has_maintainer_waiting_comment so future cycles take the suppression path above.
#
# CI evidence: GitHub reports mergeStateStatus CLEAN when no CI has registered yet,
# so on a repo without required checks a delayed Actions run looks green. A head
# with no Actions run or commit status is deferred while the PR is recently
# updated (MERGE_READY_NO_CI_GRACE, default 1800s), without writing state so the
# next cycle re-reads it. After that it is handed over, but never as "CI green".
#
# API cost: +1 comments fetch per CLEAN/MERGEABLE candidate that passes the
# Greptile and cooldown gates, plus +1 permissions fetch per repo (once per cycle,
# only when the repo has such a candidate). Typical workload is a handful of PRs
# per cycle, so the added cost is negligible compared to the existing PR search calls.
check_merge_ready() {
    local repo=$1
    local prs=$2
    [ "$prs" = "[]" ] || [ -z "$prs" ] && return 0

    local repo_safe="${repo//\//-}"
    local cooldown_seconds=43200  # 12 hours

    # Resolve merge permission once per repo (not per PR): pull-only repos can
    # never self-merge, so their ready PRs are handed to a maintainer instead of
    # dispatched as NOOP sessions. Computed lazily below on first candidate so a
    # repo with zero merge-ready PRs pays no permission-check cost.
    local bot_lacks_merge=""  # "": not asked yet, else bot_lacks_merge_permission

    # Filter to PRs with CLEAN merge state and MERGEABLE status
    echo "$prs" | jq -c '.[] | select(.mergeStateStatus == "CLEAN" and .mergeable == "MERGEABLE")' | while read -r pr_data; do
        local pr_number="" pr_title="" head_sha=""
        { IFS= read -r -d '' pr_number && IFS= read -r -d '' head_sha && IFS= read -r -d '' pr_title; } < <(
            printf '%s\n' "$pr_data" | jq -j '(.number | tostring), "\u0000", (.headRefOid // "unknown"), "\u0000", (.title // ""), "\u0000"'
        ) || true
        [ -z "$head_sha" ] && head_sha="unknown"

        # App checks such as Greptile's have no workflow run and are not CI evidence.
        # The raw search carries checkSuite.workflowRun, `gh pr list` workflowName.
        local ci_reported updated_at
        ci_reported=$(echo "$pr_data" | jq -r 'any(.statusCheckRollup[]?;
            .context != null or .checkSuite.workflowRun != null or (.workflowName // "") != "")')
        if [ "$ci_reported" != "true" ]; then
            updated_at=$(echo "$pr_data" | jq -r '(.updatedAt | fromdateiso8601) // 0' 2>/dev/null) || updated_at=0
            if [ $(( $(date +%s) - updated_at )) -lt "${MERGE_READY_NO_CI_GRACE:-1800}" ]; then
                continue
            fi
        fi

        # Check Greptile score from state file (written by check_greptile_scores).
        # No API call needed — reuse the score already fetched.
        # If no state file exists, there's no Greptile review — OK to merge.
        local greptile_state_file="$STATE_DIR/${repo_safe}-pr-${pr_number}-greptile.state"
        local greptile_score=""
        if [ -f "$greptile_state_file" ]; then
            greptile_score=$(cut -d: -f1 < "$greptile_state_file")
            # Dark-state format: field 1 is empty, preserved score is in field 5.
            if [ -z "$greptile_score" ] || [ "$greptile_score" = "null" ]; then
                greptile_score=$(cut -d: -f5 < "$greptile_state_file")
            fi
            # Must be perfect score (>= 5) to be merge-ready
            if [ -n "$greptile_score" ] && [ "$greptile_score" -lt 5 ] 2>/dev/null; then
                continue
            fi
            # ...and OUR reviewer must have nothing open either. Before the score
            # stopped being overwritten, a dirty verdict reached here disguised as
            # a Greptile 3 and was filtered by the check above; now that the real 5
            # is persisted, that accidental filter is gone and a PR with open AI
            # findings would emit reviewer_needs_fix AND merge_ready in the same
            # run — the dispatcher could merge exactly what the fix arm is queued
            # to repair. Only "dirty" blocks: clean/pending/none/"" all mean we
            # have nothing to say, and blocking on an unmeasured head would stall
            # every merge behind a review that has not happened yet.
            local greptile_state_verdict
            greptile_state_verdict=$(cut -d: -f4 < "$greptile_state_file")
            if [ "$greptile_state_verdict" = "dirty" ]; then
                continue
            fi
            # The score survives pushes and rebases until Greptile re-reviews
            # (field 6 is the commit it covers). It may still gate above, but the
            # maintainer note must not present it as current-head approval:
            # aw-android#387 was told "Greptile 5/5" for a pre-rebase head.
            local greptile_reviewed_sha
            greptile_reviewed_sha=$(cut -d: -f6 < "$greptile_state_file")
            if [ -n "$greptile_reviewed_sha" ] && [[ "$head_sha" != "$greptile_reviewed_sha"* ]]; then
                greptile_score=""
            fi
        fi

        # State tracking with cooldown
        local state_file="$STATE_DIR/${repo_safe}-pr-${pr_number}-merge-ready.state"
        local now
        now=$(date +%s)

        if [ -f "$state_file" ]; then
            local last_state last_sha last_timestamp
            last_state=$(cat "$state_file")
            last_sha=$(echo "$last_state" | cut -d: -f1)
            last_timestamp=$(echo "$last_state" | cut -d: -f2)

            # Same HEAD — check cooldown
            if [ "$head_sha" = "$last_sha" ]; then
                local elapsed=$(( now - last_timestamp ))
                if [ "$elapsed" -lt "$cooldown_seconds" ]; then
                    continue
                fi
            fi
            # HEAD changed or cooldown expired — re-emit
        fi
        # First-time discovery OR state change — emit immediately (no seed-only behavior)

        # A PR with an unresolved human-authored review thread is not merge-ready:
        # the worker cannot merge it and has no merge work to do, so emitting
        # merge_ready only buys a reply-spam session (gptme/gptme#3531). Keep the
        # cooldown armed so the GraphQL probe runs at most once per 12h per HEAD;
        # a new maintainer comment still reaches PM through pr_update.
        local human_thread_author
        if human_thread_author=$(pr_has_unresolved_human_thread "$repo" "$pr_number" "$head_sha"); then
            echo "${head_sha}:${now}" > "$state_file"
            echo "  [merge_ready] skip $repo#$pr_number: unresolved review thread by @${human_thread_author}" >&2
            continue
        fi

        local ready="CI-green and mergeable" detail="CI green, mergeable"
        if [ "$ci_reported" != "true" ]; then
            ready="Mergeable, with no Actions run or commit status on this head"
            detail="mergeable, no CI reported"
        fi

        # Suppress re-emits when the bot already signalled it is waiting only on
        # a maintainer merge click. The state file is still updated so we stay
        # on the normal cooldown schedule once the situation changes (new HEAD,
        # new review, CI change that forces the "waiting" comment to be
        # refreshed into a different status).
        if has_maintainer_waiting_comment "$repo" "$pr_number"; then
            if [ "$FORMAT" = "jsonl" ]; then
                if [ -z "$bot_lacks_merge" ]; then
                    bot_lacks_merge=$(bot_lacks_merge_permission "$repo")
                fi
                if [ "$bot_lacks_merge" = "1" ]; then
                    # Only arm cooldown once the marker is current or refresh was
                    # intentionally skipped; a transient API/PATCH failure retries
                    # on the next cycle instead of locking out for 12 hours.
                    if refresh_maintainer_waiting_comment_marker "$repo" "$pr_number" "$head_sha" \
                        "$(maintainer_waiting_body "$greptile_score" "$ready" "$head_sha")"; then
                        echo "${head_sha}:${now}" > "$state_file"
                    fi
                elif [ "$bot_lacks_merge" = "0" ]; then
                    echo "${head_sha}:${now}" > "$state_file"
                fi
            fi
            continue
        fi

        # Permission suppression: if the bot can't self-merge this repo (pull-only
        # access), emitting merge_ready only dispatches a NOOP session. Instead,
        # surface the ready PR to a maintainer once (which also arms the comment
        # suppression above for future cycles), then skip the emit. Permission is
        # per-repo, so resolve it lazily on the first candidate and reuse.
        if [ -z "$bot_lacks_merge" ]; then
            bot_lacks_merge=$(bot_lacks_merge_permission "$repo")
        fi
        if [ "$bot_lacks_merge" = "1" ]; then
            # Only post from a real (jsonl) dispatch pass, not a markdown preview.
            # Only write the state file when the comment is actually posted: in
            # markdown mode we skip without writing, so the next jsonl run still
            # sees this PR as fresh and can post the maintainer-waiting comment.
            if [ "$FORMAT" = "jsonl" ]; then
                # A note with only the marker is no handoff once its head is old,
                # so it gets here: edit it instead of adding a second one.
                refresh_maintainer_waiting_comment_marker "$repo" "$pr_number" "$head_sha" \
                    "$(maintainer_waiting_body "$greptile_score" "$ready" "$head_sha")" || continue
                if [ "$HANDOFF_NOTE_CURRENT" = "0" ]; then
                    post_maintainer_waiting_comment "$repo" "$pr_number" "$greptile_score" "$ready" "$head_sha"
                fi
                echo "${head_sha}:${now}" > "$state_file"
            fi
            continue
        fi

        echo "${head_sha}:${now}" > "$state_file"

        if [ -n "$greptile_score" ] && [ "$greptile_score" != "null" ]; then
            detail="${detail}, Greptile ${greptile_score}/5"
        fi
        emit_item "merge_ready" "$repo" "$pr_number" "$pr_title" "$detail"
    done
}

# Returns exit 0 (true) when the notification's subject issue/PR is already
# closed/merged. GitHub's issues API covers both issues and PRs (merged PRs
# have .state == "closed"). Used for the `mention` and `author` reasons.
# Fails open (return 1) on API error so we never accidentally suppress a live
# thread.
notification_subject_is_closed() {
    local repo="$1" number="$2"
    local state
    state=$(gh api "repos/${repo}/issues/${number}" --jq '.state' 2>/dev/null) || return 1
    [ "$state" = "closed" ]
}

# Returns exit 0 when a `comment`-reason notification is pure noise: the
# subject is closed/merged AND the latest comment/review is automation or the
# running identity. A human comment on a closed thread stays emit-eligible
# (it may be a reopen request). Without this, a bot/self comment on an
# already-closed issue re-armed PM dispatches (upstream issue #1335, 2026-10-05).
# Fails open: any API error or unknown actor keeps today's emit behaviour.
# Args: <owner/repo> <number> <subject_type>
#       <previous_notification_timestamp> <notification_snapshot_timestamp>.
notification_comment_is_closed_noise() {
    local repo="$1" number="$2" subject_type="$3" prior="$4" until="$5"
    local kind=pr-all actor
    notification_subject_is_closed "$repo" "$number" || return 1
    [ "$subject_type" = "Issue" ] && kind=issue
    actor=$(notification_latest_actor_class "$repo" "$number" "$kind" "$prior" "$until")
    [ "$actor" = "bot" ] || [ "$actor" = "self" ]
}

# Returns exit 0 when a PR notification classed "self" leaves nothing to do: a
# repeat bump, or a first sight of a closed/merged PR with every review thread
# resolved ("self" on first sight means no human ever wrote there). An open PR
# or an unresolved finding still emits. Fails open on any lookup error.
notification_self_echo_is_done() {
    local repo="$1" number="$2" prior="$3" nodes
    [ -n "$prior" ] && return 0
    notification_subject_is_closed "$repo" "$number" || return 1
    nodes=$(_fetch_review_thread_nodes "${repo%%/*}" "${repo#*/}" "$number") || return 1
    printf '%s' "$nodes" | jq -e 'all(.[]; .isResolved)' >/dev/null 2>&1
}

# Collect comment/review actors in timestamp order, bounded to a notification
# snapshot. Shared by noise classification and mention attribution so pagination
# and post-snapshot edits have the same semantics in both paths.
# Args: <owner/repo> <number> [kind: pr|pr-all|issue|commit] [until].
# kind=commit takes the commit SHA as <number> and reads its commit comments.
notification_activity_json() {
    local repo=$1 number=$2 kind="${3:-pr}" until="${4:-}"
    local comments_json reviews_json review_comments_json
    local comments_path="repos/$repo/issues/$number/comments"
    [ "$kind" = "commit" ] && comments_path="repos/$repo/commits/$number/comments"
    comments_json=$(gh api --paginate --slurp \
        -H "Accept: application/vnd.github+json" \
        -H "X-GitHub-Api-Version: 2022-11-28" \
        "$comments_path?per_page=100" 2>/dev/null) || return 1
    if [ "$kind" = "issue" ] || [ "$kind" = "commit" ]; then
        reviews_json='[[]]'
        review_comments_json='[[]]'
    else
        reviews_json=$(gh api --paginate --slurp \
            -H "Accept: application/vnd.github+json" \
            -H "X-GitHub-Api-Version: 2022-11-28" \
            "repos/$repo/pulls/$number/reviews?per_page=100" 2>/dev/null) || return 1
        if [ "$kind" = "pr-all" ]; then
            review_comments_json=$(gh api --paginate --slurp \
                -H "Accept: application/vnd.github+json" \
                -H "X-GitHub-Api-Version: 2022-11-28" \
                "repos/$repo/pulls/$number/comments?per_page=100" 2>/dev/null) || return 1
        else
            review_comments_json='[[]]'
        fi
    fi
    # Histories contain full bodies and can exceed execve's per-argument limit.
    # Feed them on stdin, then retain only actor/timing fields.
    printf '%s\n' "$comments_json" "$reviews_json" "$review_comments_json" \
        | jq -sc --arg until "$until" \
            --arg bot "${BOT_USERNAME:-$AUTHOR}" --arg author "$AUTHOR" '
        [ ((.[0] | flatten)[]
              | {login: (.user.login // ""), type: (.user.type // ""),
                 body: (.body // ""),
                 created: (.created_at // ""), updated: (.updated_at // .created_at // "")}),
           ((.[1] | flatten)[]
              | {login: (.user.login // ""), type: (.user.type // ""),
                 body: (.body // ""),
                 created: (.submitted_at // ""), updated: (.submitted_at // "")}),
           ((.[2] | flatten)[]
              | {login: (.user.login // ""), type: (.user.type // ""),
                 body: (.body // ""),
                 created: (.created_at // ""), updated: (.updated_at // .created_at // "")}) ]
         | map(.mentions_agent = ([.body | ascii_downcase | scan("@[a-z0-9_-]+")]
                   | any(. == ("@" + ($bot | ascii_downcase))
                         or . == ("@" + ($author | ascii_downcase))))
               | del(.body))
         # A post-snapshot edit must not erase activity that was already present
         # in the notification snapshot. Use the edit time only when it falls
         # inside the snapshot; otherwise retain the creation/submission time.
         | map(.time = (if $until != "" and .updated > $until
                        then .created else .updated end))
         | map(select(.time != "" and ($until == "" or .time <= $until)))
         | sort_by(.time)
    ' 2>/dev/null
}

# Return the actor class of the most recent comment/review on a PR subject:
# "bot" (automation), "human", "self" (the running identity), or "unknown"
# (no activity or API error — fail open). Used to decide whether an
# author/comment notification's trigger is bot-only automation with no later
# human handoff (see check_notifications).
#
# Bot detection is heuristic on login shape because gh's comment/review author
# objects carry only .login: the same pattern used by pr_human_priority_tokens
# and pr_has_unresolved_human_thread. GitHub Apps appear WITHOUT the "[bot]"
# suffix here (e.g. "greptile-apps"), so -bot/-apps suffixes and well-known
# CI/review bots are matched too. Failure direction is safe: an unknown actor
# class returns "unknown" and the caller keeps today's emit behavior.
# Args: <owner/repo> <number> [kind] [since] [until]. kind=issue skips PR-only
# activity; kind=commit takes a SHA; kind=pr-all also reads inline comments.
# With since, any later human activity wins even if automation commented
# afterward. With until, activity newer than the notification snapshot is left
# for the next poll.
notification_latest_actor_class() {
    local repo=$1 number=$2 kind="${3:-pr}" since="${4:-}" until="${5:-}"
    local bot="${BOT_USERNAME:-$AUTHOR}"
    local author="${AUTHOR:-$bot}"
    local activity_json
    activity_json=$(notification_activity_json "$repo" "$number" "$kind" "$until") || { printf 'unknown'; return 0; }
    printf '%s' "$activity_json" | jq -r --arg bot "$bot" --arg author "$author" \
        --arg since "$since" '
        def is_self_login:
            (ascii_downcase == ($bot | ascii_downcase))
            or (ascii_downcase == ($author | ascii_downcase));
        def is_bot_login:
            test("(\\[bot\\]$)|(-bot$)|(-apps$)|(^github-actions$)|(^dependabot)|(^renovate)|(^codecov)|(^coderabbitai$)|(^copilot)|(^greptile)"; "i");
        def is_bot_actor:
            .type == "Bot"
            or ((.type == "") and (.login | is_bot_login));
        def is_human_actor:
            .type == "User"
            or ((.type == "") and (.login | is_bot_login | not));
        . as $activity | ($activity | last) as $latest
        # GitHub timestamps have one-second precision. A comment created in the
        # same second as the prior notification watermark may still be unseen,
        # so ties must fail open for non-self human activity.
        | if ($since != "" and any($activity[];
                .time >= $since
                and (.login | is_self_login | not)
                and is_human_actor)) then "human"
          elif $latest == null then "unknown"
          elif ($latest.login | is_self_login) then "self"
          elif ($latest | is_bot_actor) then "bot"
          elif ($latest | is_human_actor) then "human"
          else "unknown" end
    ' 2>/dev/null || printf 'unknown'
}

# shellcheck source=activity-gate-commit-notif.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-commit-notif.sh"
# shellcheck source=activity-gate-mention-actor.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-mention-actor.sh"

# Check for actionable unread notifications (review requests, mentions, assigns, author, comments)
# State-tracked by notification ID to avoid re-triggering for the same unread notification.
# Returns individual notification items in jsonl mode, count in markdown mode.
check_notifications() {
    local notifs
    notifs=$(gh api notifications \
        --jq '
def notification_priority:
  if .reason == "mention" then 0
  elif .reason == "assign" then 1
  elif .reason == "review_requested" then 2
  elif .reason == "comment" then 3
  elif .reason == "author" then 4
  else 5 end;
[.[] | select(.reason == "review_requested" or .reason == "mention" or .reason == "assign" or .reason == "author" or .reason == "comment")]
# Mentions first (contrib#1572), then oldest unanswered within each reason.
# Newest-first starved MENTION-SLO: a 16-mention flood vs this cap kept
# emitting 08:50 threads while 07:11 @-asks never left the inbox.
| sort_by([notification_priority, (.updated_at | fromdateiso8601)])
| .[]' \
        2>/dev/null) || return 0
    [ -z "$notifs" ] && return 0

    # Cap emitted notifications per run to avoid flooding the dispatcher when
    # a filter change (e.g. adding new reasons) unlocks a large backlog.
    # The cap only gates emit-eligible items: those skipped by the cap get
    # neither emitted nor persisted, so they retry next run. Combined with
    # oldest-first above, the next cycle drains the remaining oldest asks
    # instead of re-selecting whatever arrived last.
    local max_notif_per_run=5

    # Established-state detection: seed-on-first-sight (record without emitting)
    # is only correct when the notification state itself is fresh — first run,
    # or recovery after the state dir was reset/wiped. Once ANY notif-*.state
    # exists, the state is established, and a thread with no prior state file is
    # a genuinely NEW notification thread (e.g. a maintainer @-mentioning AUTHOR
    # on a third-party PR for the first time). Silently seeding those swallows
    # the mention forever: the seed records the current updated_at, so the item
    # never becomes emit-eligible unless the thread is updated AGAIN. Incident:
    # ActivityWatch/aw-watcher-afk#82 (2026-07-22) — Erik's follow-up-PR request
    # was seeded, promoted, and never dispatched. With established state,
    # first-seen threads are emit-eligible (still subject to the cap above).
    local _notif_state_established=0
    if compgen -G "$STATE_DIR/notif-*.state" > /dev/null; then
        _notif_state_established=1
    fi

    # Notification state files store the most recently seen `updated_at`. GitHub
    # re-uses the same notification ID across follow-up comments on the same
    # thread (only `updated_at` advances), so a presence-only check would dedupe
    # legitimate follow-up activity. Re-emit when `updated_at` is strictly newer
    # than the stored timestamp.
    if [ "$FORMAT" = "jsonl" ]; then
        local _notif_emitted=0
        echo "$notifs" | jq -c '{
            id: .id,
            updated_at: .updated_at,
            type: "notification",
            repo: .repository.full_name,
            number: (.subject.url // "" | split("/") | last | tonumber? // 0),
            title: .subject.title,
            detail: .reason,
            subject_type: (.subject.type // ""),
            subject_id: (.subject.url // "" | split("/") | last // ""),
            latest_comment_url: (.subject.latest_comment_url // "")
        }' 2>/dev/null | while IFS= read -r item; do
            local notif_id notif_updated state_file map_file prior repo number
            notif_id=$(echo "$item" | jq -r '.id')
            notif_updated=$(echo "$item" | jq -r '.updated_at')
            repo=$(echo "$item" | jq -r '.repo')
            number=$(echo "$item" | jq -r '.number')
            state_file="$STATE_DIR/notif-${notif_id}.state"
            map_file="$STATE_DIR/notif-${notif_id}.map"
            prior=""
            [ -f "$state_file" ] && prior=$(cat "$state_file" 2>/dev/null || true)
            # Seed-on-first-sight applies ONLY to a fresh state dir (first run, or
            # after the state dir is reset/cleaned): record the timestamp but do NOT
            # emit, matching the documented contract ("On first run, all items are
            # seeded but NOT reported") — without it, a wiped state dir makes the
            # whole unread backlog look "new" and fires a noop session investigating
            # already-resolved threads. With established state (see
            # _notif_state_established above), a first-seen thread is genuinely new
            # activity and emits like a strictly-newer updated_at. String comparison
            # works on ISO-8601 timestamps.
            if [ -z "$prior" ] && [ "$_notif_state_established" -eq 0 ]; then
                printf '%s' "$notif_updated" > "$state_file"
                write_notif_map "$map_file" "$repo" "$number"
            elif [ -z "$prior" ] || [ "$prior" \< "$notif_updated" ]; then
                # Author-reason PR notifications on a PR that already has a
                # maintainer-waiting comment are Codecov/Greptile re-unreads,
                # not new work. Emitting them dispatched NOOP sessions until
                # retry-budget exhaustion (ActivityWatch/aw-server-rust#660).
                # mention/assign/review_requested stay emit-eligible — those
                # are human asks. Persist so we don't retry until updated_at
                # advances, but do not count against the per-run cap.
                local _subj_type _notif_reason _actor_class="" _last_commenter="" _comment_kind=""
                _subj_type=$(echo "$item" | jq -r '.subject_type // ""')
                _notif_reason=$(echo "$item" | jq -r '.detail // ""')
                if [ "$_subj_type" = "Commit" ] \
                        && notification_commit_is_noise "$repo" \
                            "$(echo "$item" | jq -r '.subject_id // ""')" \
                            "$_notif_reason" "$prior" "$notif_updated"; then
                    printf '%s' "$notif_updated" > "$state_file"
                    continue
                fi
                if [ "$_subj_type" = "PullRequest" ] \
                        && [ "$_notif_reason" = "author" ] \
                        && [ "$number" -gt 0 ] 2>/dev/null \
                        && latest_comment_is_bot_waiting "$repo" "$number"; then
                    printf '%s' "$notif_updated" > "$state_file"
                    printf '%s#%s' "$repo" "$number" > "$map_file"
                    continue
                fi
                # Drop-only staleness filter for reason=mention/author: if the
                # subject issue/PR is already closed/merged, PM has nothing
                # actionable — a dispatch produces a NOOP session and may prompt
                # a spurious comment on a closed thread. An `author` notification
                # is bumped by the merge/close event itself, so a merged PR of
                # Bob's re-emitted on every sweep (gptme/gptme#3894 re-dispatched
                # NOOP sessions after Erik merged it) unless the subject state is
                # consulted. Persist the updated_at so the item is not retried
                # until the thread is updated again.
                if { [ "$_notif_reason" = "mention" ] || [ "$_notif_reason" = "author" ]; } \
                        && [ "$number" -gt 0 ] 2>/dev/null \
                        && notification_subject_is_closed "$repo" "$number"; then
                    printf '%s' "$notif_updated" > "$state_file"
                    write_notif_map "$map_file" "$repo" "$number"
                    continue
                fi
                # `comment` on a closed thread whose latest actor is bot/self:
                # same drop-only staleness, but a human comment still emits.
                if [ "$_notif_reason" = "comment" ] \
                        && [ -n "$prior" ] \
                        && [ "$number" -gt 0 ] 2>/dev/null \
                        && notification_comment_is_closed_noise \
                            "$repo" "$number" "$_subj_type" "$prior" "$notif_updated"; then
                    printf '%s' "$notif_updated" > "$state_file"
                    printf '%s#%s' "$repo" "$number" > "$map_file"
                    continue
                fi
                # Bot-only author/comment PR notifications: the trigger was
                # automation (Codecov/Greptile/Dependabot) and no later human
                # comment or review exists, so there is no human handoff to act
                # on. The audit attributes 47% of PM equivalent dispatches to the
                # undifferentiated notification class (2026-09-27); this is its
                # reason+actor-aware slice. mention/assign/review_requested stay
                # emit-eligible — those are human asks. Persist so the bump is not
                # retried until updated_at advances, but do not count against the
                # per-run cap.
                #
                # Always fetch the actor class for PR author/comment notifications
                # so the detail string is enriched even on first sight. With no
                # watermark, inspect all human activity rather than blindly emit
                # a routine coverage report. An earlier human comment or inline
                # review still wins over a later bot bump. Repeat self-only bumps
                # are consumed too; first-sight self activity remains eligible
                # unless the PR is closed with no unresolved review thread.
                # Issues with a prior watermark get the same treatment for
                # reason=comment; first sight stays eligible because there is no
                # previously dispatched window to consume. A nightly
                # workflow comment ("CLS regression still present") is not a
                # handoff, and leaving it unconsumed starved newer threads
                # (gptme/gptme-cloud#1506 NOTIF-STARVED, 2026-12-12).
                if { { [ "$_subj_type" = "PullRequest" ] \
                            && { [ "$_notif_reason" = "author" ] || [ "$_notif_reason" = "comment" ]; }; } \
                        || { [ "$_subj_type" = "Issue" ] && [ "$_notif_reason" = "comment" ] && [ -n "$prior" ]; }; } \
                        && [ "$number" -gt 0 ] 2>/dev/null; then
                    _actor_since=${prior:-0000-01-01T00:00:00Z}
                    _actor_kind=pr-all
                    [ "$_subj_type" = "Issue" ] && _actor_kind=issue
                    _actor_class=$(notification_latest_actor_class \
                        "$repo" "$number" "$_actor_kind" "$_actor_since" "$notif_updated")
                    if [ "$_actor_class" = "bot" ] \
                            || { [ "$_actor_class" = "self" ] \
                                && notification_self_echo_is_done "$repo" "$number" "$prior"; }; then
                        printf '%s' "$notif_updated" > "$state_file"
                        printf '%s#%s' "$repo" "$number" > "$map_file"
                        continue
                    fi
                fi
                _notif_emitted=$((_notif_emitted + 1))
                if [ "$_notif_emitted" -le "$max_notif_per_run" ]; then
                    # The notification reason alone does not say *who* mentioned or
                    # assigned: the asks projection then falls back to the generic
                    # human budget, so a principal's mention was classed
                    # human/medium. Resolve the author of the
                    # comment the notification points at and carry the login on
                    # the detail. Restrict activity fallback to mentions: an
                    # assignment or review request is not authored by a commenter.
                    if [ "$_notif_reason" = "mention" ]; then
                        case "$_subj_type" in
                            PullRequest) _comment_kind=pr-all ;;
                            Issue) _comment_kind=issue ;;
                        esac
                    fi
                    _last_commenter=$(notification_latest_commenter_login \
                        "$(printf '%s' "$item" | jq -r '.latest_comment_url // ""')" \
                        "$repo" "$number" "$_comment_kind" "$prior" "$notif_updated")
                    # Emit first so a jq failure leaves the state file untouched and the
                    # notification is retried on the next run (emit-before-persist semantics).
                    # carry the actor class on the detail string so reason + actor
                    # survive into the grouped work file and the dispatch ledger.
                    printf '%s' "$item" | jq -c \
                        --arg detail "$_notif_reason${_actor_class:+; actor_class=$_actor_class}${_last_commenter:+; last_commenter: $_last_commenter}" \
                        '.notification_state = {
                            id: (.id | tostring),
                            updated_at: (.updated_at | tostring)
                        }
                        | del(.id, .updated_at, .subject_type, .subject_id, .latest_comment_url)
                        | .detail = $detail'
                    printf '%s' "$notif_updated" > "$state_file"
                    write_notif_map "$map_file" "$repo" "$number"
                fi
            fi
        done
    else
        # Count new notifications and create state files (process substitution avoids subshell)
        local new_count=0
        while IFS= read -r line; do
            local notif_id notif_updated state_file map_file prior repo number notif_reason notif_subject_type notif_subject_id
            notif_id=${line%%$'\t'*}
            remaining=${line#*$'\t'}
            notif_updated=${remaining%%$'\t'*}
            remaining=${remaining#*$'\t'}
            repo=${remaining%%$'\t'*}
            remaining=${remaining#*$'\t'}
            number=${remaining%%$'\t'*}
            remaining=${remaining#*$'\t'}
            notif_reason=${remaining%%$'\t'*}
            remaining=${remaining#*$'\t'}
            notif_subject_type=${remaining%%$'\t'*}
            notif_subject_id=${remaining#*$'\t'}
            state_file="$STATE_DIR/notif-${notif_id}.state"
            map_file="$STATE_DIR/notif-${notif_id}.map"
            prior=""
            [ -f "$state_file" ] && prior=$(cat "$state_file" 2>/dev/null || true)
            # Seed-on-first-sight applies only to a fresh state dir (see jsonl
            # branch above for rationale): recorded but not counted, so a reset
            # state dir doesn't report the whole unread backlog as "new" and
            # trigger a noop session. With established state, first-seen threads
            # count as new activity.
            if [ -z "$prior" ] && [ "$_notif_state_established" -eq 0 ]; then
                printf '%s' "$notif_updated" > "$state_file"
                write_notif_map "$map_file" "$repo" "$number"
            elif [ -z "$prior" ] || [ "$prior" \< "$notif_updated" ]; then
                printf '%s' "$notif_updated" > "$state_file"
                write_notif_map "$map_file" "$repo" "$number"
                if [ "$notif_subject_type" = "Commit" ] \
                        && notification_commit_is_noise "$repo" "$notif_subject_id" \
                            "$notif_reason" "$prior" "$notif_updated"; then
                    continue
                fi
                # Mirror the jsonl branch's drop-only staleness filter: a
                # mention/author notification on a closed/merged thread has
                # nothing actionable — suppress it without counting it as new
                # (state already persisted above).
                if { [ "$notif_reason" = "mention" ] || [ "$notif_reason" = "author" ]; } \
                        && [ "$number" -gt 0 ] 2>/dev/null \
                        && notification_subject_is_closed "$repo" "$number"; then
                    continue
                fi
                if [ "$notif_reason" = "comment" ] \
                        && [ -n "$prior" ] \
                        && [ "$number" -gt 0 ] 2>/dev/null \
                        && notification_comment_is_closed_noise \
                            "$repo" "$number" "$notif_subject_type" "$prior" "$notif_updated"; then
                    continue
                fi
                # Mirror the jsonl branch's bot/self-only author/comment filter so
                # the reported count matches what would actually be dispatched.
                # Inspect all human activity on first sight, matching jsonl:
                # bot-only coverage reports are not work, earlier human asks are.
                if { { [ "$notif_subject_type" = "PullRequest" ] \
                            && { [ "$notif_reason" = "author" ] || [ "$notif_reason" = "comment" ]; }; } \
                        || { [ "$notif_subject_type" = "Issue" ] && [ "$notif_reason" = "comment" ] && [ -n "$prior" ]; }; } \
                        && [ "$number" -gt 0 ] 2>/dev/null; then
                    _actor_since=${prior:-0000-01-01T00:00:00Z}
                    _actor_kind=pr-all
                    [ "$notif_subject_type" = "Issue" ] && _actor_kind=issue
                    local _actor_class
                    _actor_class=$(notification_latest_actor_class "$repo" "$number" "$_actor_kind" "$_actor_since" "$notif_updated")
                    if [ "$_actor_class" = "bot" ] \
                            || { [ "$_actor_class" = "self" ] \
                                && notification_self_echo_is_done "$repo" "$number" "$prior"; }; then
                        continue
                    fi
                fi
                new_count=$((new_count + 1))
            fi
        done < <(echo "$notifs" | jq -r '"\(.id)\t\(.updated_at)\t\(.repository.full_name)\t\(.subject.url // "" | split("/") | last | tonumber? // 0)\t\(.reason // "")\t\(.subject.type // "")\t\(.subject.url // "" | split("/") | last // "")"' 2>/dev/null)
        echo "$new_count"
    fi
}

# --- Main ---

# shellcheck source=activity-gate-exit.sh
. "$(dirname "${BASH_SOURCE[0]}")/activity-gate-exit.sh"

# Deduplicate repos (EXTRA_REPOS may overlap with org repos)
all_repos=$(discover_repos | sort -u)
all_items=""

# Process repos in parallel — each repo's checks are independent (state files
# are repo-prefixed, no cross-repo contention). Collect output via temp files.
# Cap concurrency at 8 to avoid GitHub API rate limits.
PARALLEL_TMPDIR=$(mktemp -d)
MAX_PARALLEL=8
running=0

for repo in $all_repos; do
    repo_safe="${repo//\//-}"
    (
        # Cached PR data drives the state-tracked checks.
        pr_data=$(fetch_pr_data "$repo")
        # Always fetch live PR data for merge-sensitive checks (conflicts,
        # merge-ready, review state). The live lane uses GH_CACHE_TTL_LIVE_PR
        # (default 180s) to cap GraphQL calls to ~20/hr per repo.
        #
        # Previously this was gated on pr_data.length > 0: when the 480s cache
        # showed [], we hardcoded live_pr_data=[] instead of calling
        # fetch_live_pr_data. That assumption was wrong: a PR opened after the
        # last 480s cache write is invisible for up to 480s, even though the
        # 180s live cache would re-fetch and find it. Removing the gate fixes
        # the fresh-PR detection gap (contrib#1259 sat at CLEAN+MERGEABLE+5/5
        # for ~1h because the stale [] cache skipped the live fetch).
        live_pr_data=$(fetch_live_pr_data "$repo")
        repo_items=""

        items=$(check_pr_updates "$repo" "$pr_data" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        items=$(check_ci_failures "$repo" "$pr_data" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        items=$(check_assigned_issues "$repo" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        items=$(check_master_ci "$repo" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        items=$(check_merge_conflicts "$repo" "$live_pr_data" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        # Use live_pr_data as fallback when cached data is empty: ensures
        # check_greptile_scores seeds its state file even for PRs discovered only
        # by the live fetch, so check_merge_ready can't bypass the Greptile floor
        # on a PR whose greptile.state file was never written.
        greptile_input="$pr_data"
        if [ "$greptile_input" = "[]" ] || [ -z "$greptile_input" ]; then
            greptile_input="$live_pr_data"
        fi
        items=$(check_greptile_scores "$repo" "$greptile_input" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        # Must run AFTER check_greptile_scores (reads its state files) and with
        # live_pr_data (needs fresh mergeStateStatus for routing decisions).
        items=$(check_own_pr_review_state "$repo" "$live_pr_data" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        items=$(check_merge_ready "$repo" "$live_pr_data" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        # Maintainer-forced `@TimeToBuildBob fix`. Uses the live lane (180s TTL)
        # so a maintainer's comment is picked up in minutes rather than after the
        # 480s cached lane; falls back to the cached lane when live returns [].
        fix_input="$live_pr_data"
        if [ "$fix_input" = "[]" ] || [ -z "$fix_input" ]; then
            fix_input="$pr_data"
        fi
        items=$(check_fix_requests "$repo" "$fix_input" 2>/dev/null || true)
        [ -n "$items" ] && repo_items+="$items"$'\n'

        [ -n "$repo_items" ] && printf '%s' "$repo_items" > "$PARALLEL_TMPDIR/$repo_safe"
    ) &
    running=$((running + 1))
    if [ "$running" -ge "$MAX_PARALLEL" ]; then
        # wait -n (bash 4.3+) waits for any single child; fall back to wait-all
        if wait -n 2>/dev/null; then
            running=$((running - 1))
        else
            # wait -n not available (bash <4.3): wait for all, reset counter
            wait
            running=0
        fi
    fi
done
wait

# Collect results from all repos
shopt -s nullglob
for f in "$PARALLEL_TMPDIR"/*; do
    all_items+="$(cat "$f")"$'\n'
done
shopt -u nullglob

# A notification is consumed on what its thread says, so a comment newer than
# the repo checks' copy must be seen: read those threads again.
rm -f "$PARALLEL_TMPDIR"/.comments-*
rm -f "$PARALLEL_TMPDIR"/.reviews-*
export ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1

if [ "$FORMAT" = "jsonl" ]; then
    notif_items=$(check_notifications)
    [ -n "$notif_items" ] && all_items+="$notif_items"$'\n'
else
    notif_count=$(check_notifications)
    if [ "$notif_count" -gt 0 ] 2>/dev/null; then
        all_items+="notifications — $notif_count actionable (review requests, mentions, assigns, author, comments)"$'\n'
    fi
fi

# Trim trailing newlines and check if we found anything
all_items=$(echo "$all_items" | sed '/^$/d')
_scan_finished=1

if [ -n "$all_items" ]; then
    if [ "$FORMAT" = "markdown" ]; then
        # Group by repo for readable output
        # (items already have repo context in emit_item output)
        echo "$all_items"
    else
        # jsonl: one JSON object per line, ready for iteration
        echo "$all_items"
    fi
    exit 0
else
    exit 1
fi
