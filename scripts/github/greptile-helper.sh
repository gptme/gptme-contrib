#!/usr/bin/env bash
# greptile-helper.sh — Safe Greptile trigger with anti-spam guards
#
# Usage:
#   greptile-helper.sh check <repo> <pr_number>   # Check status, exit 0=ok-to-trigger 1=skip
#   greptile-helper.sh trigger <repo> <pr_number> # Trigger once if safe, else skip
#   greptile-helper.sh status <repo> <pr_number>  # Print status string:
#     already-reviewed | needs-re-review | in-progress | awaiting-initial-review | stale | backoff | error
#
# Exit codes for 'check':
#   0 = safe to trigger (re-review needed: new commits since the last Greptile review)
#   1 = skip: no review yet (awaiting Greptile auto-review), re-review trigger in-flight,
#       or Greptile is not reviewing this repo now (see GREPTILE_AVAILABILITY_FILE)
#   2 = skip: reviewed by greptile-apps[bot], and no new commits since review (or ceiling hit)
#   3 = api error (fail-safe = skip)
#
# Erik's requests (ErikBjare/bob#434):
#   1. Reduce 30min age guard → 15min (reviews complete in 5-15min)
#   2. Re-request after addressing feedback once new commits land after a Greptile review
#
# Initial review policy: Greptile automatically reviews new PRs (drafts included —
# verified 2026-08-08 across gptme/gptme, gptme-contrib and gptme-cloud: bot reviews
# land 1-9 min after a draft PR opens, with no trigger comment). So we do not race it;
# re-reviews (new commits after the latest Greptile review) are the normal trigger path.
#
# Exception: auto-review is not guaranteed. On 2026-08-06/07 Greptile stopped reviewing
# gptme-contrib entirely (#1380-#1383, ~9h) while still reviewing other repos in minutes,
# leaving every affected PR permanently self-merge ineligible. So after
# GREPTILE_INITIAL_GRACE_MINS (default 45) with no review, `trigger` posts exactly one
# initial-review request. See the fallback block in the `trigger` command.
#
# NOTE: `check` and `status` still encode the older never-trigger policy — `check` exits 1
# and `status` prints 'awaiting-initial-review' for ALL unreviewed PRs regardless of age.
# The fallback is reached via the self-merge path, which calls `trigger` directly when
# self-merge-check.py reports "Greptile review not found"; via direct manual invocation;
# and since 2026-11-22 via pr-greptile-trigger.py, which treats an unreviewed PR older
# than GREPTILE_INITIAL_GRACE_MINS as actionable instead of skipping it forever.
# project-monitoring-lib.sh's cross-repo `none|stale` case still skips.
#
# Root cause of spam incidents:
#   Multiple concurrent sessions each check "any trigger comments?" → all see 0
#   (due to API latency or concurrent execution) → all trigger.
#   Bot ack check is more reliable: Greptile reacts within ~5-10s of trigger.

set -euo pipefail

# Anchored trigger-comment matcher: a real trigger body starts with the command,
# so a reply that merely quotes it must not count as a trigger. Keep every
# consumer (per-cycle cap, no-new-commit guard, marker scan, minimize sweep) on
# this one regex so they cannot disagree about which comment was our last trigger.
_TRIGGER_BODY_RE='^@greptileai review( comment)?(\s|$)'

REPO="${2:-}"
PR_NUMBER="${3:-}"
TRIGGER_GRACE_SECONDS="${TRIGGER_GRACE_SECONDS:-900}"
ACK_GRACE_SECONDS="${ACK_GRACE_SECONDS:-7200}"  # 2h — Greptile can be slow; only flag as stuck after this long
MAX_RE_TRIGGERS="${MAX_RE_TRIGGERS:-3}"  # Max re-review triggers per review cycle before backing off
# Hard ceiling on TOTAL trigger comments we've ever posted on a PR, independent of
# review cycles. MAX_RE_TRIGGERS resets to 0 every time Greptile posts a fresh review,
# so a PR stuck in a fix→re-review→trigger loop (e.g. a mergeable-but-human-gated
# product PR that keeps getting polish commits) can be triggered unboundedly — one per
# PM run, indefinitely. This cap counts our lifetime triggers and backs off + escalates
# once exceeded. Incident: 2026-06-16, cloud#401 hit 25 triggers, #2906 25, #408 19.
# Incident 2026-07-09: lowered from 8 → 5; multiple PRs hit 4+ triggers before the
# cap fired, which Erik flagged as spam. Lower cap + stale-bypass fix below.
# Restored to 8 on 2026-07-20 per Erik's request (gptme/gptme#3206 comment).
MAX_TOTAL_TRIGGERS="${MAX_TOTAL_TRIGGERS:-8}"
# A trigger comment that got no Greptile ack/reaction AND no Greptile comment or
# review within this window is "unanswered" and does NOT consume a slot in
# MAX_TOTAL_TRIGGERS. Without this, triggers fired into a Greptile dark window
# (e.g. 2026-08-10..08-28) permanently burn the lifetime cap even though Greptile
# never looked — gptme/gptme#3620 hit 8/8 lifetime triggers from 3 re-triggers that
# landed in the dark window plus normal answered triggers, leaving a stale 4/5
# score on an old head with no way to get a fresh review.
# See tasks/greptile-post-recovery-retrigger-sweep.md.
UNANSWERED_GRACE_SECONDS="${UNANSWERED_GRACE_SECONDS:-1800}"  # 30 min
# When set to 1, `check`/`trigger`/`status` allow exactly ONE trigger past the
# lifetime cap if scripts/monitoring/greptile-repo-darkness.py's persisted
# availability state (GREPTILE_AVAILABILITY_FILE) shows this repo flipped
# dark->responding AFTER our last trigger, and no such bonus trigger has been
# posted yet (detected via a marker embedded in the trigger body). This is a
# distinct mechanism from UNANSWERED_GRACE_SECONDS: it also unsticks a PR whose
# triggers WERE acked (so they still count) but never got a real review.
GREPTILE_POST_RECOVERY="${GREPTILE_POST_RECOVERY:-0}"
# No default path: this script is shared (gptme-contrib), so it must not guess
# a caller's directory layout. Callers that want --post-recovery must point
# this at their own persisted availability state (Bob's is
# state/greptile-availability.json, written by
# scripts/monitoring/greptile-repo-darkness.py --record-state). Unset ->
# GREPTILE_POST_RECOVERY has no effect even if =1.
#
# With the file set, `trigger` also posts nothing in a repo it records as "dark"
# (Greptile paused or not answering there). A row not checked for 24 h is ignored.
GREPTILE_AVAILABILITY_FILE="${GREPTILE_AVAILABILITY_FILE:-}"
GITHUB_AUTHOR="${GITHUB_AUTHOR:-$(gh api user --jq .login 2>/dev/null || echo "")}"

if [ -z "$REPO" ] || [ -z "$PR_NUMBER" ]; then
    echo "Usage: $0 <check|trigger|status> <repo> <pr_number>" >&2
    exit 1
fi

if [ -z "$GITHUB_AUTHOR" ]; then
    echo "Error: GITHUB_AUTHOR not set and gh api user failed" >&2
    exit 3
fi

_json_field() {
    # Reset EXIT trap — this runs in a subshell (right side of pipe) that
    # inherits the parent's trap, which would delete the cache file.
    trap - EXIT
    local field="$1"
    python3 -c "import json, sys; data = json.load(sys.stdin); v = data.get('$field'); print(v if v is not None else '')" 2>/dev/null
}

_no_new_commit_since_our_last_trigger() {
    # Returns 0 (true) when the PR head commit is NOT newer than our most recent
    # `@greptileai review` trigger IN THE CURRENT REVIEW CYCLE — i.e. we already
    # triggered for the current head and nothing has been pushed since. Re-triggering
    # then is exactly the "re-reviewing without pushing anything" spam Erik flagged on
    # gptme#2908: the SHA-based _needs_re_review stays true forever when Greptile acks a
    # trigger but never advances its review commit_id to head, so without this guard each
    # grace window re-fires.
    #
    # IMPORTANT: Only triggers AFTER review_cutoff are in-scope (current review cycle).
    # Pre-review triggers are "spent" — Greptile already responded to them. When Greptile
    # updates its review comment in-place (advancing reviewed_at), old triggers become spent
    # and must NOT gate the next re-review. Root cause: gptme/gptme#2987 commit e07b1a4b
    # had committer.date 10s before our last trigger (written locally, then pushed). The
    # pre-cutoff trigger made last_trigger_date land after the commit date, so the guard
    # incorrectly suppressed a legitimate re-review. Fix: compare only within-cycle triggers.
    #
    # Fail-OPEN to 1 (allow) when there's no in-cycle trigger or head can't be read, so a
    # transient API failure never permanently suppresses a legitimate re-review.
    #
    # Head evidence: when our in-cycle trigger carries a head marker, compare it with the
    # live REST head (the same read the review decision uses). Equal → nothing pushed
    # since that trigger → suppress. Different → the head moved → allow. Commit dates are
    # only the legacy fallback (marker-less triggers), and only when the commit list
    # describes the same head as REST; a lagging list can only look OLDER, which would
    # wrongly suppress a new head.
    local review_cutoff="${1:-}"
    local head_sha last_trigger last_trigger_date trig_sha
    local cycle_filter=""
    if [ -n "$review_cutoff" ]; then
        cycle_filter="| select(.created_at > \"$review_cutoff\")"
    fi
    last_trigger=$(_issue_comments_json \
        | jq -c --arg re "$_TRIGGER_BODY_RE" "[.[][] | select(.user.login == \"$GITHUB_AUTHOR\" and (.body | test(\$re))) $cycle_filter] | sort_by(.created_at) | last // {}" 2>/dev/null) || last_trigger="{}"
    last_trigger_date=$(printf '%s' "$last_trigger" | jq -r '.created_at // ""' 2>/dev/null) || last_trigger_date=""
    [ -z "$last_trigger_date" ] && return 1   # no in-cycle trigger → allow (nothing to gate against)
    head_sha=$(_current_head_sha) || return 1 # can't read head → allow (fail-open)
    trig_sha=$(printf '%s' "$last_trigger" | _marker_sha_from_body) || trig_sha=""
    if [ -n "$trig_sha" ] && [ -n "$head_sha" ]; then
        # Same head as our trigger → nothing pushed since (suppress); otherwise the head moved.
        if [ "$trig_sha" = "$head_sha" ]; then return 0; fi
        return 1
    fi
    local commit_info head_date
    commit_info=$(_pr_commit_info)
    if _commit_info_disagrees_with_head "$commit_info"; then
        return 1   # commit dates describe a different head → cannot prove nothing new
    fi
    head_date=$(printf '%s' "$commit_info" | jq -r '.dates | sort | last // ""' 2>/dev/null) || head_date=""
    [ -z "$head_date" ] && return 1           # can't read dates → allow (fail-open)
    if _timestamp_gt "$head_date" "$last_trigger_date" 2>/dev/null; then
        return 1   # a commit landed AFTER our in-cycle trigger → re-review is legitimate
    fi
    return 0       # nothing pushed since our in-cycle trigger → suppress
}

_timestamp_gt() {
    python3 - "$1" "$2" <<'PY'
from datetime import datetime
import sys

lhs = datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
rhs = datetime.fromisoformat(sys.argv[2].replace("Z", "+00:00"))
raise SystemExit(0 if lhs > rhs else 1)
PY
}

_age_seconds() {
    python3 - "$1" <<'PY'
from datetime import datetime, timezone
import sys

created = datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00"))
now = datetime.now(timezone.utc)
print(int((now - created).total_seconds()))
PY
}

# --- Helper: get greptile review info (score + timestamp of latest review) ---
# Returns JSON: {"has_review": bool, "score": int|null, "reviewed_at": str|null}
# IMPORTANT: Uses updated_at (not created_at) because Greptile updates its review
# comment in-place on re-reviews. Using created_at caused infinite re-trigger loops
# since commits always appeared "new" relative to the original post date.
# Cache review info via temp file to avoid redundant API calls.
# Shell variable caching doesn't work here because callers use $() subshells.
_REVIEW_CACHE_FILE="${TMPDIR:-/tmp}/greptile-review-cache-$$.json"
_ISSUE_COMMENTS_CACHE_FILE="${TMPDIR:-/tmp}/greptile-issue-comments-$$.json"
_ISSUE_COMMENTS_ERROR_FILE="${TMPDIR:-/tmp}/greptile-issue-comments-error-$$"
_PR_REVIEWS_CACHE_FILE="${TMPDIR:-/tmp}/greptile-pr-reviews-$$.json"
_ACTIVITY_CACHE_FILE="${TMPDIR:-/tmp}/greptile-activity-$$.json"
_COMMIT_INFO_LIVE_FILE="${TMPDIR:-/tmp}/greptile-commit-info-$$.json"
_REST_HEAD_CACHE_FILE="${TMPDIR:-/tmp}/greptile-rest-head-$$.txt"
trap 'rm -f "$_REVIEW_CACHE_FILE" "$_ISSUE_COMMENTS_CACHE_FILE" "$_ISSUE_COMMENTS_ERROR_FILE" "$_PR_REVIEWS_CACHE_FILE" "$_ACTIVITY_CACHE_FILE" "$_COMMIT_INFO_LIVE_FILE" "$_REST_HEAD_CACHE_FILE"' EXIT

# Shared hash for per-PR state files (lock + trigger timestamp).
# Used across trigger and _our_trigger_status to coordinate without the GitHub API.
_PR_HASH=$(printf '%s#%s' "$REPO" "$PR_NUMBER" | (md5sum 2>/dev/null || md5 -q) | cut -c1-12)
# Local trigger timestamp file: written when a trigger is posted.
# Checked in _our_trigger_status as a fast-path BEFORE querying GitHub API.
# Guards against API propagation delay (comments posted can take minutes to appear
# in the API, causing sequential post-session pipeline calls to re-trigger).
# See: 2026-03-19 INCIDENT #5 (gptme-contrib#504/#505 got 2-3 triggers each
# because the 00:15Z trigger wasn't visible in API at 00:20Z check).
_TRIGGER_TS_FILE="${TMPDIR:-/tmp}/greptile-trigger-ts-${_PR_HASH}.txt"
_issue_comments_json() {
    # Cache the paginated issue-comments payload once per process; several guards
    # derive different fields from the same endpoint and should not each spend a
    # separate full traversal of the PR comment history.
    trap - EXIT
    if [ -f "$_ISSUE_COMMENTS_CACHE_FILE" ]; then
        cat "$_ISSUE_COMMENTS_CACHE_FILE"
        return
    fi
    if ! gh api "repos/$REPO/issues/$PR_NUMBER/comments" --paginate 2>/dev/null \
        | jq -s '.' > "$_ISSUE_COMMENTS_CACHE_FILE" 2>/dev/null; then
        echo '[]' > "$_ISSUE_COMMENTS_CACHE_FILE"
        : > "$_ISSUE_COMMENTS_ERROR_FILE"
    fi
    cat "$_ISSUE_COMMENTS_CACHE_FILE"
}

_pr_reviews_json() {
    # One page covers the review histories this helper operates on and keeps the
    # request eligible for the gh wrapper's ETag cache.  `--paginate` bypasses
    # that cache and was costing roughly 150 core REST calls/hour at wide fanout.
    # Reviews come back oldest-first, so a full page may have dropped the newest
    # ones: only then fall back to the full traversal.  A failed read is returned
    # as '[]' but not cached, so a later call in this process can retry.
    trap - EXIT
    if [ -f "$_PR_REVIEWS_CACHE_FILE" ]; then
        cat "$_PR_REVIEWS_CACHE_FILE"
        return
    fi
    local page
    if ! page=$(gh api "repos/$REPO/pulls/$PR_NUMBER/reviews?per_page=100" 2>/dev/null); then
        echo '[]'
        return
    fi
    if [ "$(jq 'length' <<<"$page" 2>/dev/null)" = "100" ]; then
        if ! page=$(gh api "repos/$REPO/pulls/$PR_NUMBER/reviews" --paginate 2>/dev/null \
            | jq -s 'add // []' 2>/dev/null); then
            echo '[]'
            return
        fi
    fi
    printf '%s\n' "$page" > "$_PR_REVIEWS_CACHE_FILE"
    cat "$_PR_REVIEWS_CACHE_FILE"
}

# --- Helper: PR head SHA + committer dates of every PR commit ---
# Prints {"head_sha": str, "dates": [iso8601, ...]} ("" / [] on API failure).
#
# Rate-limit budget: this used to be a paginated REST `pulls/N/commits` traversal
# (twice per run) plus a REST `pulls/N` head read. At wide fanout that was one of
# the largest consumers of the shared 5000/h core REST budget (~250-450 calls/h
# fleet-wide, none of them conditional). Now:
#   1. One GraphQL query returns the head SHA and all commit dates (GraphQL has a
#      separate, mostly idle budget). REST pagination is only the fallback.
#   2. Results are shared across helper processes for GREPTILE_COMMITS_CACHE_TTL
#      seconds (default 120; 0 disables), since PM/status/trigger callers query the
#      same PR several times within seconds. The cache lives next to the other
#      per-PR state files in TMPDIR (override: GREPTILE_HELPER_CACHE_DIR).
#
# A live read is memoized for the rest of this process. A shared cache describing
# a different head from REST is refreshed before using its dates. Even a live
# GraphQL read can lag, so REST remains the head authority and callers still check
# _commit_info_disagrees_with_head before trusting the refreshed dates.
GREPTILE_COMMITS_CACHE_TTL="${GREPTILE_COMMITS_CACHE_TTL:-120}"
_COMMIT_INFO_CACHE_DIR="${GREPTILE_HELPER_CACHE_DIR:-${TMPDIR:-/tmp}/greptile-helper-cache}"
_COMMIT_INFO_CACHE_FILE="$_COMMIT_INFO_CACHE_DIR/pr-commits-${_PR_HASH}.json"
_file_age_seconds() {
    local mtime
    mtime=$(stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null) || return 1
    echo $(( $(date +%s) - mtime ))
}
_fetch_pr_commit_info() {
    local owner="${REPO%%/*}" name="${REPO#*/}" out head
    # shellcheck disable=SC2016  # $vars are GraphQL variables, not shell
    out=$(gh api graphql --paginate \
        -f query='query($owner: String!, $name: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      commits(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { commit { committedDate } }
      }
    }
  }
}' -f owner="$owner" -f name="$name" -F number="$PR_NUMBER" 2>/dev/null \
        | jq -cs '{head_sha: ([.[].data.repository.pullRequest.headRefOid // empty] | first // ""),
                   dates: [.[].data.repository.pullRequest.commits.nodes[]?.commit.committedDate]}' \
        2>/dev/null) || out=""
    if [ -n "$out" ] && [ -n "$(printf '%s' "$out" | jq -r '.head_sha' 2>/dev/null)" ]; then
        printf '%s\n' "$out"
        return 0
    fi
    # Fallback: REST (same data, but paginated and billed to the core budget).
    head=$(_current_head_sha 2>/dev/null) || head=""
    out=$(gh api --paginate "repos/$REPO/pulls/$PR_NUMBER/commits" 2>/dev/null \
        | jq -cs --arg head "$head" '{head_sha: $head, dates: [.[][] | .commit.committer.date]}' \
        2>/dev/null) || out=""
    if [ -n "$out" ]; then
        printf '%s\n' "$out"
        return 0
    fi
    return 1
}
_pr_commit_info() {
    trap - EXIT
    local age info tmp
    if [ -f "$_COMMIT_INFO_LIVE_FILE" ]; then
        cat "$_COMMIT_INFO_LIVE_FILE"
        return
    fi
    if [ "$GREPTILE_COMMITS_CACHE_TTL" -gt 0 ] 2>/dev/null \
        && [ -s "$_COMMIT_INFO_CACHE_FILE" ]; then
        age=$(_file_age_seconds "$_COMMIT_INFO_CACHE_FILE") || age=""
        if [ -n "$age" ] && [ "$age" -ge 0 ] && [ "$age" -lt "$GREPTILE_COMMITS_CACHE_TTL" ]; then
            info=$(cat "$_COMMIT_INFO_CACHE_FILE")
            # A head mismatch invalidates the shared snapshot, not the review.
            # Refresh once so a footerless review newer than the current commits
            # can still suppress a duplicate trigger. The live result is memoized
            # even if GraphQL itself lags; callers retain the disagreement guard.
            if ! _commit_info_disagrees_with_head "$info"; then
                printf '%s\n' "$info"
                return
            fi
        fi
    fi
    if info=$(_fetch_pr_commit_info); then
        printf '%s\n' "$info" > "$_COMMIT_INFO_LIVE_FILE"
        # Share with sibling helper processes; failures here are non-fatal.
        if [ "$GREPTILE_COMMITS_CACHE_TTL" -gt 0 ] 2>/dev/null \
            && mkdir -p "$_COMMIT_INFO_CACHE_DIR" 2>/dev/null \
            && tmp=$(mktemp "$_COMMIT_INFO_CACHE_DIR/.pr-commits.XXXXXX" 2>/dev/null); then
            printf '%s\n' "$info" > "$tmp" && mv -f "$tmp" "$_COMMIT_INFO_CACHE_FILE" 2>/dev/null \
                || rm -f "$tmp"
        fi
        printf '%s\n' "$info"
    else
        # Failures are neither memoized nor shared: callers fail open/closed exactly
        # as they did when the raw REST call failed (empty head / no dates).
        echo '{"head_sha": "", "dates": []}'
    fi
}

# --- Helper: live PR head SHA from REST (one read per process, failures included) ---
# Prints the head SHA and returns 0 when the read succeeded. Returns 1, printing
# nothing, when the REST read FAILED. An empty SHA on a successful read is a
# legitimate answer (partial PR data), not an error.
#
# This is the authority for every head decision: the review comparison, trigger
# markers and the no-new-commit guard. The GraphQL/cached commit info can lag the
# real head, so it must never decide what the head is. `gh pr view` is GraphQL-
# backed, hence the explicit REST endpoint.
#
# Memoized through a temp file because callers use $() subshells. The negative
# result is memoized too, so a process makes at most one REST head request.
_current_head_sha() {
    trap - EXIT
    local state head
    if [ ! -f "$_REST_HEAD_CACHE_FILE" ]; then
        if head=$(gh api "repos/$REPO/pulls/$PR_NUMBER" --jq '.head.sha // ""' 2>/dev/null); then
            printf 'ok %s\n' "$head" > "$_REST_HEAD_CACHE_FILE"
        else
            echo 'error' > "$_REST_HEAD_CACHE_FILE"
        fi
    fi
    state=$(cat "$_REST_HEAD_CACHE_FILE" 2>/dev/null) || state=""
    case "$state" in
        "ok "*) printf '%s\n' "${state#ok }"; return 0 ;;
        *) return 1 ;;
    esac
}

# True (0) when a commit-info payload ($1 from _pr_commit_info) describes a different
# head than the live REST head. Its dates are then stale evidence and must not
# suppress a re-review. Unknown on either side is not a disagreement, so the legacy
# date behaviour is kept when REST legitimately reports no SHA or the commit read
# failed. Takes the payload so callers fetch it once: a failed fetch is not memoized.
_commit_info_disagrees_with_head() {
    local rest_head info_head
    rest_head=$(_current_head_sha) || return 1
    [ -n "$rest_head" ] || return 1
    info_head=$(printf '%s' "$1" | jq -r '.head_sha // ""' 2>/dev/null) || return 1
    [ -n "$info_head" ] && [ "$info_head" != "$rest_head" ]
}

_greptile_activity_times() {
    # All Greptile-authored timestamps on this PR: issue-comment created_at
    # (incl. reviews Greptile posts as a plain comment) plus formal PR-review
    # submitted_at. Used by _trigger_answered to tell "Greptile responded to
    # this trigger" from "Greptile was dark". Cached once per process.
    trap - EXIT
    if [ -f "$_ACTIVITY_CACHE_FILE" ]; then
        cat "$_ACTIVITY_CACHE_FILE"
        return
    fi
    {
        _issue_comments_json | jq -c '[.[][] | select(.user.login // "" | test("greptile"; "i")) | .created_at]'
        _pr_reviews_json \
            | jq -c '[.[] | select((.user.login // "") | test("greptile"; "i")) | .submitted_at]' 2>/dev/null
    } | jq -cs 'add // [] | map(select(. != null))' > "$_ACTIVITY_CACHE_FILE" 2>/dev/null \
        || echo '[]' > "$_ACTIVITY_CACHE_FILE"
    cat "$_ACTIVITY_CACHE_FILE"
}

_trigger_answered() {
    # Args: <comment_id> <created_at>. True (0) when Greptile answered this
    # specific trigger: either it reacted to the comment, or SOME Greptile
    # activity (comment or review) landed within UNANSWERED_GRACE_SECONDS
    # after it. False (1) = unanswered — excluded from _total_trigger_count.
    local comment_id="$1" created_at="$2"
    # _greptile_activity_times writes/reads _ACTIVITY_CACHE_FILE as a side
    # effect; call it once (in a subshell — it resets the EXIT trap on the
    # assumption it always runs in one) to populate the cache, then hand
    # python the FILE (not a pipe — a pipe's stdin would be shadowed by the
    # heredoc below).
    (_greptile_activity_times >/dev/null)
    if python3 - "$_ACTIVITY_CACHE_FILE" "$created_at" "${UNANSWERED_GRACE_SECONDS:-1800}" 2>/dev/null <<'PY'
import json, sys
from datetime import datetime, timedelta

with open(sys.argv[1]) as f:
    data = json.load(f)
after = datetime.fromisoformat(sys.argv[2].replace("Z", "+00:00"))
grace = timedelta(seconds=int(sys.argv[3]))
for t in data:
    try:
        ts = datetime.fromisoformat(str(t).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        continue
    if after < ts <= after + grace:
        sys.exit(0)
sys.exit(1)
PY
    then
        return 0
    fi
    # No in-window Greptile comment/review — fall back to a direct reaction
    # check on the trigger comment itself (costs one extra API call, only
    # reached when the cheap timeline check above found nothing).
    local ack
    ack=$(gh api -H "Accept: application/vnd.github+json" "repos/$REPO/issues/comments/$comment_id/reactions" \
        --jq '[.[] | select(.user.login == "greptile-apps[bot]")] | length' 2>/dev/null) || ack=0
    [ "${ack:-0}" -gt 0 ]
}

_total_trigger_count() {
    # Count our actual `@greptileai review` trigger commands over the PR lifetime
    # that Greptile actually answered. This count backs the helper's spam
    # ceiling, so another maintainer's manual trigger must not consume one of
    # our slots, and neither should a trigger fired into a Greptile dark
    # window that never got a response (see UNANSWERED_GRACE_SECONDS above).
    # A trigger still inside its grace window (age < UNANSWERED_GRACE_SECONDS)
    # is counted conservatively — it may yet be answered, so it is not (yet)
    # known-unanswered.
    local triggers count=0 id created_at age
    triggers=$(_issue_comments_json \
        | jq -c --arg re "$_TRIGGER_BODY_RE" '[.[][] | select(.user.login == "'"${GITHUB_AUTHOR}"'" and (.body | test($re))) | {id, created_at}]' 2>/dev/null) || triggers='[]'
    while IFS=$'\t' read -r id created_at; do
        [ -z "$id" ] && continue
        age=$(_age_seconds "$created_at" 2>/dev/null) || age=0
        if [ "${age:-0}" -lt "${UNANSWERED_GRACE_SECONDS:-1800}" ]; then
            count=$((count + 1))
            continue
        fi
        if _trigger_answered "$id" "$created_at"; then
            count=$((count + 1))
        fi
    done < <(printf '%s' "$triggers" | jq -r '.[] | [.id, .created_at] | @tsv' 2>/dev/null)
    printf '%s\n' "$count"
}

_any_trigger_count() {
    # Initial-review deduplication is per PR, not per author: a maintainer's
    # manual trigger must suppress our fallback too.
    local count
    count=$(_issue_comments_json \
        | jq -r --arg re "$_TRIGGER_BODY_RE" '[.[][] | select(.body | test($re))] | length' 2>/dev/null) || count=0
    printf '%s\n' "${count:-0}"
}

_greptile_review_info() {
    # Reset EXIT trap in subshell context — callers use $() which inherits
    # the parent trap and would delete the cache file immediately on return.
    trap - EXIT
    if [ -f "$_REVIEW_CACHE_FILE" ]; then
        cat "$_REVIEW_CACHE_FILE"
        return
    fi
    # Paginate first, then apply jq filter (--paginate + --jq applies per-page,
    # producing multiple JSON objects that break downstream json.load).
    gh api "repos/$REPO/issues/$PR_NUMBER/comments" --paginate 2>/dev/null \
        | jq -s '[.[][] | select(.user.login // "" | test("greptile"; "i"))] | sort_by(.updated_at) | last |
              if . == null then {"has_review": false, "score": null, "reviewed_at": null}
              else {
                "has_review": true,
                "reviewed_at": .updated_at,
                "score": (.body | [capture("Score[*:]*\\s*(?<n>[0-9])/5")] | if length == 0 then null else .[0].n | tonumber end)
              }
              end' > "$_REVIEW_CACHE_FILE" 2>/dev/null || echo '{"has_review": false, "score": null, "reviewed_at": null}' > "$_REVIEW_CACHE_FILE"
    cat "$_REVIEW_CACHE_FILE"
}

# --- Helper: check if greptile-apps[bot] has already reviewed ---
_has_greptile_review() {
    local info
    info=$(_greptile_review_info) || return 3
    echo "$info" | python3 -c "import sys,json; d=json.load(sys.stdin); exit(0 if d.get('has_review') else 1)" 2>/dev/null
}

# --- Helper: extract the head-SHA marker from a trigger comment body ---
# Trigger comments embed the PR head SHA they were posted for (see trigger command):
#   @greptileai review\n\n<!-- greptile-helper head-sha: <sha> -->
# Reads a comment JSON object on stdin, prints the marker SHA or "".
_marker_sha_from_body() {
    # Reset EXIT trap — runs in a $() subshell that inherits the parent's trap.
    trap - EXIT
    jq -r '.body // "" | [capture("greptile-helper head-sha: (?<s>[0-9a-fA-F]{7,40})")] | if length == 0 then "" else .[0].s end' 2>/dev/null
}

# --- Helper: our most recent @greptileai trigger comment (JSON object or {}) ---
_our_last_trigger_json() {
    trap - EXIT
    _issue_comments_json | jq --arg re "$_TRIGGER_BODY_RE" "[.[][] | select(.user.login == \"$GITHUB_AUTHOR\" and (.body | test(\$re)))] | sort_by(.created_at) | last // {}" 2>/dev/null || echo "{}"
}

# --- Helper: collapse our superseded trigger comments ---
# Each review cycle leaves one more `@greptileai review` comment on the thread
# (up to 9 on one PR; 42 of Bob's 159 comments on eight unanswered PRs on
# 2026-11-12), which reads as a bot monologue. Called right after a new trigger
# posts: every earlier helper trigger by this identity is now superseded, so it
# is minimized as OUTDATED. Minimize, not delete: the per-cycle count, the
# MAX_TOTAL_TRIGGERS lifetime cap and the post-recovery bonus marker are all
# derived from these comments, and minimized comments still come back from the
# REST comments API, so none of those guards change. Only comments carrying the
# helper's head-sha marker are touched, never a manual `@greptileai review`.
# Uses the comments cache filled before the post, so the new trigger is excluded.
# Best-effort: any failure is ignored. Opt out with GREPTILE_MINIMIZE_SUPERSEDED=0.
_minimize_superseded_triggers() {
    [ "${GREPTILE_MINIMIZE_SUPERSEDED:-1}" = "1" ] || return 0
    local node_id
    while IFS= read -r node_id; do
        [ -n "$node_id" ] || continue
        # shellcheck disable=SC2016  # $id is a GraphQL variable, not shell
        gh api graphql \
            -f query='mutation($id: ID!) { minimizeComment(input: {subjectId: $id, classifier: OUTDATED}) { minimizedComment { isMinimized } } }' \
            -f id="$node_id" --silent >/dev/null 2>&1 || true
    done < <(_issue_comments_json | jq -r --arg re "$_TRIGGER_BODY_RE" '
        .[][] | select(.user.login == "'"${GITHUB_AUTHOR}"'"
            and ((.body // "") | test($re))
            and ((.body // "") | test("greptile-helper head-sha: "))
            and (.node_id // "") != "")
        | .node_id' 2>/dev/null)
    return 0
}

# --- Helper: sha named by the Greptile summary's "Last reviewed commit" footer ---
# Greptile does not always post a formal PR review object; on many PRs the only
# artifact is an issue comment whose footer names the commit it actually read.
# That footer is the same provenance self-merge-check.py gates on, so the helper
# must read it from the same place or the two tools disagree about staleness.
# Delegates to the sibling greptile-merge-signal.py rather than re-implementing
# its parser here — one regex, already covered by
# tests/test_greptile_merge_signal_provenance.py.
# Prints the sha, or nothing when there is no summary/footer (caller falls back).
_greptile_summary_reviewed_sha() {
    local signal_py out
    signal_py="$(dirname "${BASH_SOURCE[0]}")/greptile-merge-signal.py"
    [ -f "$signal_py" ] || return 0
    # The self-merge gate owns the enable/disable policy for the merge signal;
    # don't let that tool's disable flag silently drop provenance here (same
    # reasoning as self-merge-check.py, which pops the var before invoking).
    # NOTE: a non-zero exit here is NOT a failure. greptile-merge-signal.py uses
    # its exit code to report *merge eligibility* (e.g. exit 1 = "safe to merge"
    # marker absent), and still prints a complete JSON payload. Gating on the
    # exit status would silently drop provenance for every PR that is merely
    # ineligible — which is most of the PRs this staleness check exists to serve.
    out=$(env -u GREPTILE_MERGE_SIGNAL_DISABLED python3 "$signal_py" \
        --repo "$REPO" "$PR_NUMBER" 2>/dev/null) || true
    [ -n "$out" ] || return 0
    printf '%s' "$out" | jq -r '.reviewed_commit // ""' 2>/dev/null || true
}

# --- Helper: check if re-review is needed (new commits since latest review) ---
# Returns 0 = re-review needed, 1 = no re-review needed
#
# PRIMARY (robust): compare the commit Greptile actually reviewed against the
# current PR head SHA. Provenance order:
#   1. Summary footer "Last reviewed commit" — the SHA self-merge-check.py
#      gates on, and the SHA of the code Greptile scored. Prefer this even
#      when a later formal PR-review object carries a newer commit_id.
#      Thread-reply reviews (withdrawals, "I'll withdraw this finding") stamp
#      the current HEAD without rewriting the summary; taking that commit_id
#      reported already-reviewed while the gate called the review stale
#      (gptme/gptme#4494, 2026-10-25: withdrawals at 8dc0cb69b hid a 4/5
#      summary of e78b820).
#   2. Latest greptile PR-review commit_id, when the footer is absent.
# A SHA mismatch is unambiguous and loop-safe: once Greptile reviews the head
# (footer or formal review), reviewed_sha == head_sha → it stops re-triggering.
# On SHA mismatch, one more server-side check runs before declaring "re-review
# needed": Greptile often responds to triggers via in-place issue-comment update
# (never advancing the formal review's commit_id) — see the marker check inline.
#
# FALLBACK (date-based): when neither the footer nor a PR-review object names
# a commit, fall back to the original committer.date heuristic.
_needs_re_review() {
    local reviewed_sha head_sha info reviewed_at new_commits commit_info
    # Footer first: same provenance as self-merge-check.py. Without this the
    # two tools deadlock when a thread-reply review stamps HEAD (helper says
    # current) while the summary still names the previous commit (gate says
    # stale). Observed on gptme/gptme-cloud#892 as the inverse (footer stale,
    # no formal review) and gptme/gptme#4494 (footer stale, formal review on
    # HEAD from thread replies).
    reviewed_sha=$(_greptile_summary_reviewed_sha) || reviewed_sha=""
    if [ -z "$reviewed_sha" ]; then
        reviewed_sha=$(_pr_reviews_json \
            | jq -r '[.[]
                  | select((.user.login // "") | test("greptile"; "i"))
                  | select((.commit_id // "") != "")]
                | sort_by(.submitted_at) | last | (.commit_id // "")' 2>/dev/null) || reviewed_sha=""
    fi

    if [ -n "$reviewed_sha" ]; then
        # The head comes from the REST read, never the cached or GraphQL commit info.
        # Those can lag the real head: a stale cache (gptme/gptme#4226, 2026-10-07)
        # or a successful but lagging GraphQL response can match
        # reviewed_sha and suppress a legitimate re-review for a just-pushed head.
        # A failed read returns 3 (no verdict). Callers gate on it before this point.
        head_sha=$(_current_head_sha) || return 3
        if [ -n "$head_sha" ]; then
            if [ "$reviewed_sha" = "$head_sha" ]; then
                return 1  # Formal PR review is on the current head — no re-review needed.
            fi
            # SHA mismatch: Greptile's formal PR review is on a stale commit. However,
            # Greptile often responds to re-review triggers via in-place issue comment
            # update rather than a new formal PR review, so the formal review's commit_id
            # can stay stale forever while Greptile is in fact up to date.
            # Root cause of #1246 spam (3 triggers in 2.5h, 2026-07-09): SHA mismatch kept
            # returning "re-review needed" indefinitely, while in-place comment updates
            # advanced review_cutoff past the in-cycle trigger, causing
            # _no_new_commit_since_our_last_trigger to fail open on every PM cycle.
            #
            # Detection uses server-side data ONLY: our trigger comments embed the head
            # SHA they were posted for (see trigger command). If our latest trigger was
            # for the CURRENT head and Greptile's issue comment was updated after that
            # trigger, Greptile already processed this head — suppress the re-trigger.
            # Deliberately NOT a committer.date comparison: commit dates lag push time
            # (written locally, pushed later — gptme#2987), so a date compare masks
            # genuinely-new heads (Greptile P1 on #1247). SHA equality plus comment
            # timestamps are both server-side and unambiguous.
            # Legacy triggers without the marker fall through to "re-review needed"
            # (pre-#1247 behavior); the next marker-carrying trigger self-heals the PR.
            local _last_trigger _trig_sha _trig_created _sha_info _sha_reviewed_at
            _last_trigger=$(_our_last_trigger_json)
            _trig_sha=$(echo "$_last_trigger" | _marker_sha_from_body) || _trig_sha=""
            if [ -n "$_trig_sha" ] && [ "$_trig_sha" = "$head_sha" ]; then
                _trig_created=$(echo "$_last_trigger" | _json_field "created_at") || _trig_created=""
                _sha_info=$(_greptile_review_info) || _sha_info=""
                _sha_reviewed_at=$(echo "$_sha_info" | _json_field "reviewed_at") || _sha_reviewed_at=""
                if [ -n "$_trig_created" ] \
                    && [ -n "$_sha_reviewed_at" ] && [ "$_sha_reviewed_at" != "null" ] \
                    && _timestamp_gt "$_sha_reviewed_at" "$_trig_created" 2>/dev/null; then
                    return 1  # Greptile responded (in-place) after our trigger for this exact head.
                fi
            fi
            return 0  # Re-review needed: formal review is stale, no confirmed response for this head.
        fi
    fi

    # Fallback: no PR-review commit_id available → use the date heuristic.
    info=$(_greptile_review_info) || return 1
    reviewed_at=$(echo "$info" | _json_field "reviewed_at") || reviewed_at=""
    # Defense-in-depth: jq outputs literal "null" on null JSON via -r flag.
    # _json_field uses Python (handles None correctly), but guard against
    # future refactors that switch to jq-based extraction.
    if [ "$reviewed_at" = "null" ]; then reviewed_at=""; fi
    if [ -z "$reviewed_at" ]; then
        return 1
    fi
    # Stale commit dates for a head REST no longer shows cannot prove "no new commits":
    # re-review (the trigger guards below still apply).
    commit_info=$(_pr_commit_info)
    if _commit_info_disagrees_with_head "$commit_info"; then
        return 0
    fi
    new_commits=$(printf '%s' "$commit_info" \
        | jq "[.dates[] | select(. > \"$reviewed_at\")] | length" \
        2>/dev/null) || new_commits="0"
    [ "${new_commits:-0}" -gt 0 ]
}

# --- Helper: check our last trigger comment + its reactions ---
# Returns: "none" | "in-progress" | "stale" | "stale-acked" | "capped"
# "in-progress"  = recent trigger (< 15min), or Greptile acked it within ACK_GRACE_SECONDS and hasn't reviewed yet
# "stale"        = trigger was never acked by Greptile; old (> TRIGGER_GRACE_SECONDS). Apply no-new-commit guard.
# "stale-acked"  = Greptile acked our trigger but never posted a review after ACK_GRACE_SECONDS. Truly stuck;
#                  callers should bypass the no-new-commit guard to unstick it.
# "capped"       = would be stale or stale-acked, but this review cycle already used MAX_RE_TRIGGERS.
#                  Never trigger again; nothing is running, so callers must not wait either.
_our_trigger_status() {
    local review_cutoff="${1:-}"

    # Fast-path: check local timestamp file before hitting the GitHub API.
    # The trigger command writes this file when posting a comment.  GitHub API
    # can take several minutes to surface new comments (propagation delay), so
    # sequential callers that run within TRIGGER_GRACE_SECONDS of a successful
    # trigger would otherwise see "no trigger found" and fire again.
    if [ -f "$_TRIGGER_TS_FILE" ]; then
        local _local_ts
        _local_ts=$(cat "$_TRIGGER_TS_FILE" 2>/dev/null || true)
        if [ -n "$_local_ts" ]; then
            # Only count this entry if it's from the CURRENT review cycle
            # (i.e., the timestamp is after the last Greptile review).
            # When review_cutoff is EMPTY there is no prior Greptile review at all,
            # so there is only one cycle and any timestamp in the file is in it by
            # definition. The fast-path must apply there too: the trigger command
            # also writes this file on the initial-review fallback path, and skipping
            # the guard for an empty cutoff would let two sequential runs both miss
            # the (not-yet-propagated) comment via the API and both post.
            local _ts_in_cycle=0  # 1 = TS is from current review cycle; 0 = skip fast-path
            if [ -n "$review_cutoff" ]; then
                if _timestamp_gt "$_local_ts" "$review_cutoff" 2>/dev/null; then
                    _ts_in_cycle=1
                fi
            else
                _ts_in_cycle=1
            fi
            if [ "$_ts_in_cycle" -eq 1 ]; then
                local _local_age
                _local_age=$(_age_seconds "$_local_ts" 2>/dev/null) || _local_age=9999
                if [ "${_local_age:-9999}" -lt "$TRIGGER_GRACE_SECONDS" ]; then
                    echo "in-progress"
                    return 0
                fi
            fi
        fi
    fi

    # Get our latest @greptileai trigger comment ID and timestamp
    # On API error: return "in-progress" (fail-safe) rather than "none" (fail-open),
    # to prevent rate-limit-caused spam. See: 2026-03-17 (root cause #1) and 2026-03-18 incidents.
    local comment_info
    # Paginate first, then filter (--paginate + --jq applies per-page).
    # Also compute count_since_review = number of our triggers after review_cutoff (for max-retries guard).
    # Match the anchored trigger regex, not any comment mentioning "greptileai".
    # The loose match counted our own replies (which quote the command) and other
    # mentions, so three of those could exhaust MAX_RE_TRIGGERS without a single
    # real trigger. _total_trigger_count already uses this anchored form.
    comment_info=$(_issue_comments_json | jq --arg re "$_TRIGGER_BODY_RE" '
          [.[][] | select(.user.login == "'"${GITHUB_AUTHOR}"'" and (.body | test($re)))]
          | sort_by(.created_at)
          | {
              last: last,
              count_since_review: ([.[] | select(.created_at > "'"${review_cutoff}"'")] | length)
            }
          | if .last == null then {} else {id: .last.id, created_at: .last.created_at, count_since_review: .count_since_review} end
        ' \
        2>/dev/null) || { echo "in-progress"; return 0; }

    if [ -z "$comment_info" ] || [ "$comment_info" = "{}" ]; then
        echo "none"
        return 0
    fi

    local comment_id comment_age_seconds
    comment_id=$(echo "$comment_info" | _json_field "id") || comment_id=""
    local created_at
    created_at=$(echo "$comment_info" | _json_field "created_at") || created_at=""
    local count_since_review
    count_since_review=$(echo "$comment_info" | _json_field "count_since_review")

    if [ -z "$comment_id" ]; then
        echo "none"
        return 0
    fi

    # If Greptile has already reviewed after this trigger, the trigger is spent.
    if [ -n "$review_cutoff" ] && [ -n "$created_at" ]; then
        if ! _timestamp_gt "$created_at" "$review_cutoff" 2>/dev/null; then
            echo "none"
            return 0
        fi
    fi

    # Max-retries guard: if we've already triggered N times since the last Greptile review
    # without a new review landing, stop retrying. Prevents infinite loops when Greptile
    # acks (reacts with +1) but never posts a review (e.g., gptme#1651: 7 triggers, 0 reviews).
    # The grace checks below still apply first: the newest trigger may really be in flight.
    # Once they expire this is "capped", not "in-progress", or merge gates wait forever
    # for a review that nobody is running (gptme-contrib#3334).
    local capped=0
    if [ -n "$review_cutoff" ] && [ "${count_since_review:-0}" -ge "${MAX_RE_TRIGGERS:-3}" ]; then
        capped=1
    fi

    # Check age of trigger comment
    if [ -n "$created_at" ]; then
        comment_age_seconds=$(_age_seconds "$created_at" 2>/dev/null) || comment_age_seconds=9999

        # Comment < 15 minutes old → treat as in-progress (reviews complete in 5-15min)
        if [ "${comment_age_seconds:-9999}" -lt "$TRIGGER_GRACE_SECONDS" ]; then
            echo "in-progress"
            return 0
        fi
    fi

    # Past ACK_GRACE_SECONDS a used-up cap is "capped" whether or not Greptile
    # acked, so skip the reactions lookup: an API error there would otherwise
    # report "in-progress" and block callers again.
    if [ "$capped" -eq 1 ] && [ "${comment_age_seconds:-9999}" -ge "$ACK_GRACE_SECONDS" ]; then
        echo "capped"
        return 0
    fi

    # Comment is older — check for any Greptile bot acknowledgement.
    # Greptile has used different reactions over time ("eyes", "+1"); match the bot, not the emoji.
    local bot_ack_count
    bot_ack_count=$(gh api -H "Accept: application/vnd.github+json" "repos/$REPO/issues/comments/$comment_id/reactions" \
        --jq '[.[] | select(.user.login == "greptile-apps[bot]")] | length' 2>/dev/null) || {
        echo "in-progress"
        return 0
    }

    if [ "${bot_ack_count:-0}" -gt 0 ]; then
        if [ "${comment_age_seconds:-9999}" -lt "$ACK_GRACE_SECONDS" ]; then
            # Greptile acked and review is still in progress (within 2h grace window).
            echo "in-progress"
        else
            # Greptile acked our trigger (👀/+1) but never posted a review after a long
            # wait — truly stuck. Return "stale-acked" so callers can bypass the
            # no-new-commit guard and re-trigger to unstick it.
            echo "stale-acked"
        fi
    elif [ "$capped" -eq 1 ]; then
        echo "capped"
    else
        # Greptile never acked this trigger. Return plain "stale" so callers still
        # apply the no-new-commit guard — only re-trigger if a new commit exists.
        # Without this distinction, every PM session firing 15+ min after the last
        # trigger re-triggers even when nothing was pushed (root cause: 2026-07-09,
        # gptme-contrib#1246 got 4 triggers in <3h with no new commits).
        echo "stale"
    fi
}

# --- Helper: post-recovery bonus trigger (see GREPTILE_POST_RECOVERY above) ---

# Prints the ISO timestamp this repo's Greptile availability last flipped to
# "responding" per GREPTILE_AVAILABILITY_FILE, or nothing if the file is
# unset/missing/unparseable, the repo is absent from it, or it is still dark.
# The file is written by scripts/monitoring/greptile-repo-darkness.py
# --record-state as {"repos": {"<repo>": {"status": "dark"|"responding",
# "since": "<iso8601>", "checked_at": "<iso8601>"}, ...}}.
_repo_recovery_since() {
    [ -n "$GREPTILE_AVAILABILITY_FILE" ] && [ -f "$GREPTILE_AVAILABILITY_FILE" ] || return 0
    python3 - "$GREPTILE_AVAILABILITY_FILE" "$REPO" <<'PY' 2>/dev/null
import json, sys

try:
    with open(sys.argv[1]) as f:
        data = json.load(f)
except (OSError, json.JSONDecodeError):
    sys.exit(0)
repo = (data.get("repos") or {}).get(sys.argv[2]) or {}
if repo.get("status") == "responding" and repo.get("since"):
    print(repo["since"])
PY
}

# True (0) when GREPTILE_AVAILABILITY_FILE says Greptile doesn't review this repo
# now. Anything unreadable, unset or older than 24 h is "not known", so we trigger.
_repo_is_dark() {
    [ -n "$GREPTILE_AVAILABILITY_FILE" ] && [ -f "$GREPTILE_AVAILABILITY_FILE" ] || return 1
    python3 - "$GREPTILE_AVAILABILITY_FILE" "$REPO" <<'PY' 2>/dev/null
import json, sys
from datetime import datetime, timedelta, timezone

with open(sys.argv[1]) as f:
    repo = json.load(f)["repos"][sys.argv[2]]
checked = datetime.fromisoformat(repo["checked_at"].replace("Z", "+00:00"))
age = datetime.now(timezone.utc) - checked
sys.exit(0 if repo["status"] == "dark" and age < timedelta(hours=24) else 1)
PY
}

# True (0) when we have already spent this PR's one post-recovery bonus
# trigger (marked in the trigger body — see the marker embedded below).
_post_recovery_bonus_used() {
    _issue_comments_json | jq -e '
        any(.[][]; .user.login == "'"${GITHUB_AUTHOR}"'" and ((.body // "") | test("greptile-helper post-recovery")))
        ' >/dev/null 2>&1
}

# True (0) when GREPTILE_POST_RECOVERY=1, the repo's Greptile availability
# flipped dark->responding AFTER our most recent trigger on this PR, and the
# one-time bonus has not already been spent. Callers gate the lifetime-cap
# backoff on this to allow exactly one extra trigger.
_post_recovery_allows_trigger() {
    [ "${GREPTILE_POST_RECOVERY:-0}" = "1" ] || return 1
    local recovered_at last_trigger last_trigger_created
    recovered_at=$(_repo_recovery_since) || recovered_at=""
    [ -n "$recovered_at" ] || return 1
    last_trigger=$(_our_last_trigger_json)
    last_trigger_created=$(echo "$last_trigger" | _json_field "created_at") || last_trigger_created=""
    [ -n "$last_trigger_created" ] || return 1
    _timestamp_gt "$recovered_at" "$last_trigger_created" 2>/dev/null || return 1
    ! _post_recovery_bonus_used
}

# --- Main commands ---
case "${1:-}" in
check)
    # Check if safe to trigger
    if _has_greptile_review; then
        # Every head decision needs the REST head. If that read failed, report an API
        # error (exit 3 = skip) rather than a verdict or a trigger. Run the
        # helper in a subshell: its trap reset must not clear parent cleanup.
        if ! ( _current_head_sha >/dev/null ); then
            echo "  [greptile] Could not read PR head for $REPO#$PR_NUMBER via REST. Skipping." >&2
            exit 3
        fi
        # Already reviewed — check if re-review is needed (new commits since review)
        if _needs_re_review; then
            # Hard lifetime ceiling: if hit, skip just like "no new commits" (exit 2)
            # — unless the post-recovery bonus applies (repo recovered from a
            # dark window after our last trigger; see GREPTILE_POST_RECOVERY).
            _total_triggers=$(_total_trigger_count)
            if [ "${_total_triggers:-0}" -ge "$MAX_TOTAL_TRIGGERS" ] && ! _post_recovery_allows_trigger; then
                echo "  [greptile] BACKOFF: $REPO#$PR_NUMBER has $_total_triggers lifetime triggers (cap $MAX_TOTAL_TRIGGERS). Skipping." >&2
                exit 2  # Ceiling hit — skip (same as "already reviewed, nothing to do")
            fi
            reviewed_at=$( _greptile_review_info | _json_field "reviewed_at") || reviewed_at=""
            # Check trigger status BEFORE the no-new-commit guard. If stale-acked (Greptile
            # acked but never posted a review after a long wait), allow re-trigger even
            # without new commits so the acked-but-not-reviewed failure mode (gptme#1651)
            # can escape. Plain "stale" (never acked) still applies the no-new-commit guard.
            trigger_status=$(_our_trigger_status "$reviewed_at" || echo "in-progress")
            # Closed set: none | in-progress | stale | stale-acked | capped. An
            # unrecognized value must never fall through to "ok to trigger", so the
            # case has an explicit fail-closed arm.
            case "$trigger_status" in
                in-progress)
                    exit 1 ;;  # Re-review trigger in-flight
                capped)
                    echo "  [greptile] BACKOFF: $REPO#$PR_NUMBER used all $MAX_RE_TRIGGERS triggers since the last review. Skipping." >&2
                    exit 2 ;;  # Ceiling hit — skip
                none|stale|stale-acked)
                    : ;;
                *)
                    echo "  [greptile] Unknown trigger status '$trigger_status' for $REPO#$PR_NUMBER — skipping (fail closed)." >&2
                    exit 2 ;;
            esac
            # Root guard: no new commit since our last in-cycle trigger → not safe to trigger.
            # ONLY bypass for "stale-acked" (Greptile acked but never reviewed = truly stuck).
            # "stale" (never acked) must NOT bypass this guard: re-trigger only with new commits.
            # Root cause of 2026-07-09 spam (gptme-contrib#1246): "stale" (no ack, old trigger)
            # bypassed this guard, causing re-triggers every 15+ min with zero new commits.
            if [ "$trigger_status" != "stale-acked" ] && _no_new_commit_since_our_last_trigger "$reviewed_at"; then
                exit 2  # Nothing pushed since our last in-cycle trigger — treat as up-to-date.
            fi
            if _repo_is_dark; then
                echo "  [greptile] Greptile is not reviewing $REPO at the moment ($GREPTILE_AVAILABILITY_FILE). Skipping." >&2
                exit 1
            fi
            exit 0  # Re-review needed
        fi
        exit 2  # Reviewed and no new commits since latest review
    fi
    # No review yet — Greptile auto-reviews new PRs. Never manually trigger initial review.
    exit 1
    ;;

trigger)
    if _repo_is_dark; then
        echo "  [greptile] Greptile is not reviewing $REPO at the moment ($GREPTILE_AVAILABILITY_FILE). Not triggering."
        exit 0
    fi

    # Exclusive file lock — prevents concurrent sessions from racing on the same PR.
    # Root cause of 2026-03-18 spam on gptme-agent-template#72,#73: multiple sessions
    # each called `gh api` for comments, all saw 0, all posted. flock makes check+post
    # atomic: the second session immediately fails the lock (-n = non-blocking), then sees the
    # first session's comment via the 15-min age guard and skips.
    # Use the shared _PR_HASH (computed at script start) for the lock file name
    _LOCK_FILE="${TMPDIR:-/tmp}/greptile-lock-${_PR_HASH}.lock"
    exec 9>"$_LOCK_FILE"
    # flock: use flock if available, otherwise skip locking (macOS without GNU coreutils)
    if command -v flock >/dev/null 2>&1 && ! flock -n 9; then
        echo "  [greptile] Another session is handling $REPO#$PR_NUMBER trigger. Skipping."
        exit 0
    fi
    # FD 9 held (lock) until script exits

    if _has_greptile_review; then
        # REST head unreadable → refuse to trigger (no verdict, no post). The lock is held,
        # so no concurrent session is racing us for this PR either.
        if ! ( _current_head_sha >/dev/null ); then
            echo "  [greptile] Could not read PR head for $REPO#$PR_NUMBER via REST. Not triggering."
            exit 3
        fi
        if _needs_re_review; then
            # Hard total-trigger ceiling (does NOT reset per review cycle). A PR that keeps
            # accruing commits → re-reviews can otherwise be triggered forever. Past this cap,
            # the PR is pathological (stuck loop, or mergeable-but-human-gated) — stop
            # triggering and escalate to a human instead of adding more spam.
            _total_triggers=$(_total_trigger_count)
            _post_recovery_used=0
            if [ "${_total_triggers:-0}" -ge "$MAX_TOTAL_TRIGGERS" ]; then
                if _post_recovery_allows_trigger; then
                    _post_recovery_used=1
                    echo "  [greptile] Post-recovery bonus: $REPO#$PR_NUMBER is at cap ($_total_triggers/$MAX_TOTAL_TRIGGERS) but Greptile recovered after our last trigger — allowing one extra."
                else
                    echo "  [greptile] BACKOFF: $REPO#$PR_NUMBER already has $_total_triggers lifetime triggers (cap $MAX_TOTAL_TRIGGERS). Not re-triggering — this PR is stuck or human-gated; escalate to merge/close/intervene."
                    exit 0
                fi
            fi
            reviewed_at=$( _greptile_review_info | _json_field "reviewed_at") || reviewed_at=""
            # Check trigger status BEFORE the no-new-commit guard. If stale-acked (Greptile
            # acked but never posted a review after a long wait), allow re-trigger even
            # without new commits so the acked-but-not-reviewed failure mode (gptme#1651)
            # can escape. Plain "stale" (never acked) still applies the no-new-commit guard.
            trigger_status=$(_our_trigger_status "$reviewed_at" || echo "in-progress")
            # Closed set: none | in-progress | stale | stale-acked | capped. Every arm
            # that must not post exits 0 (the documented "handled, possibly skipped"
            # trigger contract) and prints why, so an unrecognized value cannot fall
            # through to a post.
            case "$trigger_status" in
                in-progress)
                    echo "  [greptile] Re-review trigger in-flight on $REPO#$PR_NUMBER. Skipping."
                    exit 0 ;;
                capped)
                    echo "  [greptile] BACKOFF: $REPO#$PR_NUMBER used all $MAX_RE_TRIGGERS triggers since the last review. Not re-triggering."
                    exit 0 ;;
                none|stale|stale-acked)
                    : ;;
                *)
                    echo "  [greptile] Unknown trigger status '$trigger_status' for $REPO#$PR_NUMBER — not re-triggering (fail closed)."
                    exit 0 ;;
            esac
            # ROOT GUARD: never re-review without a new commit since OUR last in-cycle trigger.
            # _needs_re_review (SHA-based) stays true when Greptile acks but doesn't advance
            # its review commit_id to head, so this catches the "re-reviewing without pushing"
            # spam (gptme#2908). Exception: trigger_status=stale-acked means Greptile acked
            # our trigger but never posted a review — skip the guard to escape that stuck state.
            # Plain "stale" (trigger was never acked) must NOT bypass the guard — only re-trigger
            # when new commits exist. Root cause of 2026-07-09 spam (gptme-contrib#1246):
            # "stale" (no ack) bypassed this guard, causing triggers every 15+ min with no pushes.
            if [ "$trigger_status" != "stale-acked" ] && _no_new_commit_since_our_last_trigger "$reviewed_at"; then
                echo "  [greptile] SKIP: $REPO#$PR_NUMBER has no new commits since our last @greptileai review trigger. Not re-reviewing (nothing was pushed)."
                exit 0
            fi
            # A merged or closed PR gets no review. Checked last, so the extra
            # read only happens when we would otherwise post (gptme/gptme#5121:
            # re-triggered 3 minutes after Erik merged it). Unreadable → skip.
            _pr_state=$(gh api "repos/$REPO/pulls/$PR_NUMBER" --jq '.state // ""' 2>/dev/null) || _pr_state=""
            if [ "$_pr_state" != "open" ]; then
                echo "  [greptile] PR $REPO#$PR_NUMBER is ${_pr_state:-unavailable}, not open. Skipping re-review trigger."
                exit 0
            fi
            echo "  [greptile] Re-triggering @greptileai review on $REPO#$PR_NUMBER (new commits landed after the last review)..."
            # Embed the current head SHA so _needs_re_review can later tell whether an
            # in-place Greptile comment update was a response to a trigger for THIS head
            # (SHA equality instead of committer.date heuristics — see gptme#2987).
            # If the head can't be read, post a plain trigger: the marker is an
            # optimization, and _needs_re_review treats marker-less triggers as legacy.
            _head_sha=$(_current_head_sha) || _head_sha=""
            _trigger_body="@greptileai review"
            if [ -n "$_head_sha" ]; then
                _trigger_body="$_trigger_body

<!-- greptile-helper head-sha: $_head_sha -->"
            fi
            if [ "$_post_recovery_used" -eq 1 ]; then
                _trigger_body="$_trigger_body
<!-- greptile-helper post-recovery -->"
            fi
            # Use REST API instead of `gh pr comment` (GraphQL) — REST has a
            # separate 5000/hour quota that's rarely exhausted.
            if BOB_GREPTILE_HELPER=1 gh api "repos/$REPO/issues/$PR_NUMBER/comments" -f body="$_trigger_body" --silent 2>/dev/null; then
                # Record trigger timestamp locally — fast-path guard against GitHub API
                # propagation delay that causes sequential callers to see "no trigger"
                # and re-trigger. See: 2026-03-19 INCIDENT #5.
                if ! date -u +%Y-%m-%dT%H:%M:%SZ > "$_TRIGGER_TS_FILE" 2>/dev/null; then
                    echo "  [greptile] Warning: could not write trigger-timestamp file; propagation-delay guard disabled for this trigger."
                fi
                echo "  [greptile] Re-triggered successfully."
                _minimize_superseded_triggers
            else
                echo "  [greptile] Trigger failed (non-fatal)."
            fi
        else
            echo "  [greptile] Already reviewed on $REPO#$PR_NUMBER (no new commits since latest review). Skipping."
        fi
        exit 0
    fi

    # No review yet. Normally let Greptile auto-review: manually triggering the
    # first review races the bot and produces two reviews.
    #
    # But auto-review is not guaranteed to arrive, and this branch used to be an
    # unconditional dead end. Observed 2026-08-06/07: Greptile stopped
    # auto-reviewing gptme-contrib entirely (#1380-#1383, zero reviews across
    # ~9h) while still reviewing gptme and aw-server-rust within ~2 minutes. With
    # no path to a first review, every affected PR is permanently self-merge
    # ineligible, because the self-merge gate requires a Greptile review — and
    # the symptom reads as "PRs aren't ready" rather than "the reviewer never came".
    #
    # So after a grace period, trigger once. Every existing protection still
    # applies: the flock above, the local in-flight check, the lifetime cap, and
    # the trigger-timestamp record.
    _initial_grace="${GREPTILE_INITIAL_GRACE_MINS:-45}"
    case "$_initial_grace" in
        ''|*[!0-9]*)
            echo "  [greptile] Invalid GREPTILE_INITIAL_GRACE_MINS=$_initial_grace; using 45 minutes." >&2
            _initial_grace=45
            ;;
    esac

    # "trigger once" means exactly once. Two guards, in order:
    #
    #   1. A fresh local trigger timestamp means a post is in flight but may not
    #      be visible through GitHub's comments API yet (INCIDENT #5). The flock
    #      handles concurrent runs; this guard handles sequential runs. Do not
    #      reuse _our_trigger_status here: it broadly matches any of our comments
    #      containing "greptileai", so fresh review-feedback prose can delay the
    #      fallback even though no trigger was posted.
    #   2. lifetime trigger count >= 1 — we already posted our one `@greptileai review`
    #      on this PR. The re-review path deliberately permits later attempts after
    #      new commits or a stuck acknowledgement; this path has no such escape hatch.
    _initial_ts_in_flight=0
    if [ -f "$_TRIGGER_TS_FILE" ]; then
        _local_ts=$(cat "$_TRIGGER_TS_FILE" 2>/dev/null || true)
        if [ -n "$_local_ts" ]; then
            _local_age=$(_age_seconds "$_local_ts" 2>/dev/null) || _local_age=9999
            if [ "${_local_age:-9999}" -lt "$TRIGGER_GRACE_SECONDS" ]; then
                _initial_ts_in_flight=1
            fi
        fi
    fi
    if [ "$_initial_ts_in_flight" -eq 1 ]; then
        echo "  [greptile] Initial-review trigger already in flight on $REPO#$PR_NUMBER (local timestamp is fresh). Not triggering again."
        exit 0
    fi
    _total_triggers=$(_total_trigger_count)
    _any_triggers=$(_any_trigger_count)
    if [ -f "$_ISSUE_COMMENTS_ERROR_FILE" ]; then
        echo "  [greptile] Could not read PR comments for $REPO#$PR_NUMBER. Refusing to trigger an initial review without duplicate-check data."
        exit 3
    fi
    # The exactly-once guard below is stricter than the general lifetime cap,
    # but keep the cap explicit: it remains a hard backstop if that policy is
    # relaxed later and makes the protection promised by this helper auditable.
    if [ "${_total_triggers:-0}" -ge "$MAX_TOTAL_TRIGGERS" ]; then
        echo "  [greptile] BACKOFF: $REPO#$PR_NUMBER has $_total_triggers helper trigger(s) (cap $MAX_TOTAL_TRIGGERS). Not triggering an initial review — escalate to a human."
        exit 0
    fi
    if [ "${_any_triggers:-0}" -ge 1 ]; then
        echo "  [greptile] Initial-review trigger already attempted on $REPO#$PR_NUMBER ($_any_triggers trigger comment(s), any author). Not triggering again — escalate to a human if Greptile never reviews."
        exit 0
    fi

    _pr_info=$(gh api "repos/$REPO/pulls/$PR_NUMBER" --jq '{state: (.state // ""), created_at: (.created_at // "")}' 2>/dev/null) || _pr_info=""
    _pr_state=$(printf '%s' "$_pr_info" | _json_field "state") || _pr_state=""
    _created=$(printf '%s' "$_pr_info" | _json_field "created_at") || _created=""
    if [ "$_pr_state" != "open" ]; then
        echo "  [greptile] PR $REPO#$PR_NUMBER is ${_pr_state:-unavailable}, not open. Skipping initial-review trigger."
        exit 0
    fi
    _age_seconds=$(_age_seconds "$_created" 2>/dev/null) || _age_seconds=""
    if [ -z "$_age_seconds" ]; then
        echo "  [greptile] Could not parse PR creation timestamp for $REPO#$PR_NUMBER. Refusing to trigger an initial review."
        exit 3
    fi
    _age_mins=$(( _age_seconds / 60 ))

    if [ "$_age_mins" -lt "$_initial_grace" ]; then
        echo "  [greptile] No review yet on $REPO#$PR_NUMBER (${_age_mins}m old, grace ${_initial_grace}m). Awaiting Greptile auto-review."
        exit 0
    fi

    # Do not spend the one-time fallback or its local intent guard on unknown
    # head transport. Retry on a later cycle, just as for re-review failures.
    if ! _head_sha=$(_current_head_sha); then
        echo "  [greptile] Could not read PR head for $REPO#$PR_NUMBER via REST. Not triggering."
        exit 3
    fi
    echo "  [greptile] No auto-review on $REPO#$PR_NUMBER after ${_age_mins}m (grace ${_initial_grace}m) — triggering initial review..."
    _trigger_body="@greptileai review"
    if [ -n "$_head_sha" ]; then
        _trigger_body="$_trigger_body

<!-- greptile-helper head-sha: $_head_sha -->"
    fi
    # Record the intent BEFORE posting, and refuse to post if it cannot be
    # recorded.
    #
    # Writing the timestamp after a successful post leaves a window with no
    # guard at all: if the write fails (read-only TMPDIR, full disk), the next
    # invocation inside TRIGGER_GRACE_SECONDS finds no TS file, and the GitHub
    # comments API can take minutes to surface the comment we just made — so
    # `_our_trigger_status` says "none" and we post a second `@greptileai
    # review`. That is INCIDENT #5 (2026-03-19) exactly, and a warning saying
    # "the guard is disabled" does not prevent it.
    #
    # So: write first, and treat a failed write as fatal for this trigger. Not
    # triggering costs one cycle; double-triggering is the incident. If the post
    # fails, keep the provisional timestamp for the bounded grace window. A failed
    # client response is ambiguous: GitHub may have committed the comment before a
    # timeout, and deleting the guard would let the next invocation duplicate it
    # before the comments API catches up.
    if ! date -u +%Y-%m-%dT%H:%M:%SZ > "$_TRIGGER_TS_FILE" 2>/dev/null; then
        echo "  [greptile] Could not write trigger-timestamp file ($_TRIGGER_TS_FILE); refusing to trigger without the propagation-delay guard. Retrying next cycle."
        exit 0
    fi
    if BOB_GREPTILE_HELPER=1 gh api "repos/$REPO/issues/$PR_NUMBER/comments" -f body="$_trigger_body" --silent 2>/dev/null; then
        echo "  [greptile] Initial review triggered."
        _minimize_superseded_triggers
    else
        echo "  [greptile] Trigger failed or its result was ambiguous; retaining the propagation-delay guard for this grace window."
    fi
    exit 0
    ;;

status)
    if _has_greptile_review; then
        # REST head unreadable → "error", never an authoritative already-reviewed.
        if ! ( _current_head_sha >/dev/null ); then
            echo "  [greptile] Could not read PR head for $REPO#$PR_NUMBER via REST." >&2
            echo "error"
            exit 0
        fi
        if _needs_re_review; then
            # Hard lifetime ceiling: report "backoff" so callers/dashboards see the true state
            # — unless the post-recovery bonus applies, in which case this is
            # reported like any other stuck-but-actionable PR ("stale").
            _total_triggers=$(_total_trigger_count)
            if [ "${_total_triggers:-0}" -ge "$MAX_TOTAL_TRIGGERS" ] && ! _post_recovery_allows_trigger; then
                echo "backoff"
            else
                reviewed_at=$(_greptile_review_info | _json_field "reviewed_at") || reviewed_at=""
                # Check trigger status BEFORE the no-new-commit guard (mirrors check/trigger ordering).
                trigger_status=$(_our_trigger_status "$reviewed_at" || echo "in-progress")
                # Closed set: none | in-progress | stale | stale-acked | capped, as in
                # check/trigger. An unrecognized value must not read as actionable or as
                # already-reviewed; report an error state so callers skip.
                case "$trigger_status" in
                    in-progress) echo "in-progress" ;;
                    capped) echo "backoff" ;;
                    # Greptile acked but never reviewed: actionable even with no new commit.
                    # "stale-acked" is internal; callers see "stale" (ACTIONABLE_STATES in
                    # pr-greptile-trigger.py).
                    stale-acked) echo "stale" ;;
                    none|stale)
                        # Root guard: no new commit since our last in-cycle trigger.
                        if _no_new_commit_since_our_last_trigger "$reviewed_at"; then
                            echo "already-reviewed"
                        else
                            echo "needs-re-review"
                        fi
                        ;;
                    *) echo "error" ;;
                esac
            fi
        else
            echo "already-reviewed"
        fi
    else
        # Keep the public status contract stable for unreviewed PRs. The trigger
        # command itself owns in-flight deduplication via the timestamp and comment
        # guards above; callers use this state to distinguish initial-review waits
        # from re-review work.
        echo "awaiting-initial-review"
    fi
    ;;

*)
    echo "Usage: $0 <check|trigger|status> <repo> <pr_number>" >&2
    exit 1
    ;;
esac
