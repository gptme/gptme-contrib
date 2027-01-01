#!/bin/bash
# Multi-repository CI status checker
# Shows status of GitHub Actions workflows across multiple repositories

set -euo pipefail

# gh colorizes --json/--jq output whenever it thinks stdout is a TTY, which
# breaks downstream jq. GH_FORCE_TTY is NOT a boolean: gh treats ANY set value
# (including "0") as "force TTY output" (optionally parsed as display width),
# so exporting GH_FORCE_TTY=0 (#1266) caused the exact corruption it meant to
# prevent. Unset it, and set NO_COLOR so a real PTY (context pipelines capture
# through one) cannot re-enable colorized JSON either.
unset GH_FORCE_TTY
export NO_COLOR=1

# Get GitHub user (from auth or env var)
GH_USER="${GH_USER:-$(gh api user -q .login 2>/dev/null || echo "")}"

# Resolve symlinks: agent workspaces link this script without its siblings.
# shellcheck source=activity-gate-cancelled-only.sh
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/activity-gate-cancelled-only.sh"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

# --- default_branch cache ---
# `api repos/<REPO> .default_branch` was the single largest REST consumer in this
# script (512 calls/window, ~38% of its traffic) even though a repo's default
# branch is effectively immutable — it changes only via a rare manual rename.
# Cache it to disk with a 6-hour TTL (self-heals if a branch rename occurs;
# clear immediately with `rm -rf "${XDG_CACHE_HOME:-$HOME/.cache}/repo-status"`)
# so it is fetched once and reused across every subsequent run and session.
# 6h (not 7d): if a branch is renamed but the old branch kept alive, gh run list
# succeeds on the stale name (no error → no self-heal). Shorter TTL bounds the
# stale window while still eliminating the vast majority of repeated API calls.
_DB_CACHE_DIR="${BOB_DEFAULT_BRANCH_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/repo-status/default-branch}"
_DB_CACHE_TTL=21600  # 6 hours — reduces stale window for rename-with-old-branch-kept scenarios

_default_branch() {
    local repo="$1"
    local cache_file now mtime age
    cache_file="$_DB_CACHE_DIR/${repo//\//__}"
    if [ -f "$cache_file" ]; then
        now=$(date +%s)
        mtime=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || printf '0')
        age=$(( now - mtime ))
        if [ "$age" -lt "$_DB_CACHE_TTL" ]; then
            cat "$cache_file"
            return 0
        fi
    fi
    local db
    db=$(gh api "repos/$repo" --jq '.default_branch' 2>/dev/null || true)
    if [ -n "$db" ]; then
        mkdir -p "$_DB_CACHE_DIR" 2>/dev/null || true
        # Atomic write so a concurrent check_repo can never read a torn file.
        printf '%s' "$db" > "$cache_file.tmp.$$" 2>/dev/null \
            && mv "$cache_file.tmp.$$" "$cache_file" 2>/dev/null \
            || rm -f "$cache_file.tmp.$$" 2>/dev/null
        printf '%s' "$db"
    else
        printf 'master'
    fi
}

# The disabled-workflow set (`gh workflow list --all`) was ~540 calls/window —
# comparable to default_branch. Unlike default_branch it *can* change in either
# direction (operator disables *or* re-enables a workflow). Re-enabling within
# the TTL window would hide real CI failures (the re-enabled workflow's failing
# runs get filtered out because the cache still lists it as disabled). Use a
# short 5-minute TTL so both directions of change self-heal quickly.
_WF_CACHE_DIR="${BOB_DISABLED_WORKFLOW_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/repo-status/disabled-workflows}"
_WF_CACHE_TTL=300  # 5 minutes — bounds re-enabled workflow staleness

_disabled_workflows() {
    local repo="$1"
    local cache_file now mtime age wf
    cache_file="$_WF_CACHE_DIR/${repo//\//__}"
    if [ -f "$cache_file" ]; then
        now=$(date +%s)
        mtime=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || printf '0')
        age=$(( now - mtime ))
        if [ "$age" -lt "$_WF_CACHE_TTL" ]; then
            cat "$cache_file"
            return 0
        fi
    fi
    wf=$(gh workflow list --repo "$repo" --all --json name,state --jq '[.[] | select(.state == "disabled_manually") | .name]' 2>/dev/null || true)
    # Only cache when the API returned a valid non-empty JSON array.
    # An empty/missing response (transient error, rate limit) must not be cached
    # as '[]' for an hour — that would hide disabled workflows until TTL expires.
    if [ -n "$wf" ]; then
        mkdir -p "$_WF_CACHE_DIR" 2>/dev/null || true
        printf '%s' "$wf" > "$cache_file.tmp.$$" 2>/dev/null \
            && mv "$cache_file.tmp.$$" "$cache_file" 2>/dev/null \
            || rm -f "$cache_file.tmp.$$" 2>/dev/null
    else
        wf='[]'
    fi
    printf '%s' "$wf"
}

# Current HEAD SHA (`gh api repos/<REPO>/commits .[0].sha`) was ~151 calls/window.
# Unlike default_branch it *does* change (on every commit push), but it changes
# infrequently enough that a 5-minute TTL prevents redundant fetches during a
# session without introducing problematic staleness. If the script runs multiple
# times within a stale-run's 5-minute window, HEAD detection still works; if it
# misses a very recent push, it will report stale for one run, then auto-correct
# on the next refresh cycle. This is acceptable for stale-run *annotation*, not
# control flow.
_HEAD_SHA_CACHE_DIR="${BOB_HEAD_SHA_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/repo-status/head-sha}"
_HEAD_SHA_CACHE_TTL=300  # 5 minutes

_current_head_sha() {
    local repo="$1"
    local cache_file now mtime age sha
    cache_file="$_HEAD_SHA_CACHE_DIR/${repo//\//__}"
    if [ -f "$cache_file" ]; then
        now=$(date +%s)
        mtime=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || printf '0')
        age=$(( now - mtime ))
        if [ "$age" -lt "$_HEAD_SHA_CACHE_TTL" ]; then
            cat "$cache_file"
            return 0
        fi
    fi
    # Use `// empty` so jq emits nothing (not the string "null") for repos with no commits.
    sha=$(gh api "repos/$repo/commits" --jq '.[0].sha // empty' 2>/dev/null || echo "")
    if [ -n "$sha" ]; then
        mkdir -p "$_HEAD_SHA_CACHE_DIR" 2>/dev/null || true
        # Atomic write so concurrent checks never read a torn file.
        printf '%s' "$sha" > "$cache_file.tmp.$$" 2>/dev/null \
            && mv "$cache_file.tmp.$$" "$cache_file" 2>/dev/null \
            || rm -f "$cache_file.tmp.$$" 2>/dev/null
    fi
    printf '%s' "$sha"
}

check_repo() {
    local repo=$1
    local label=${2:-$repo}

    # Scope all run queries to the default branch so feature-branch runs do not
    # appear in the list and trigger false-positive stale annotations (a
    # feature-branch headSha is always different from the default-branch HEAD).
    local default_branch
    default_branch=$(_default_branch "$repo")

    # Fetch last 5 runs on the default branch so we can skip disabled-workflow
    # runs and still have a fallback.  headSha is needed so we can detect when
    # the most recent run lives on an older commit than the current
    # default-branch HEAD — a common case when path filters skip CI on
    # journal-only / docs-only commits.  event is needed so Dependabot's
    # `dynamic` runs can be dropped without hiding product CI.
    local run_json run_err_file run_err run_rc
    local run_fields="conclusion,status,url,name,headSha,event"
    run_err_file=$(mktemp)
    # Capture the exit status separately from stdout: `|| echo error` appended
    # the sentinel to any partial stdout, corrupting it.
    run_json=$(gh run list --repo "$repo" --branch "$default_branch" --limit 20 --json "$run_fields" 2>"$run_err_file") && run_rc=0 || run_rc=$?
    run_err=$(cat "$run_err_file"); rm -f "$run_err_file"
    [ "$run_rc" -ne 0 ] && run_json="error"

    if [ "$run_json" = "error" ]; then
        # A cached default branch can go stale if the repo renamed it (7-day TTL) —
        # `gh run list --branch <stale-name>` errors on a branch that no longer
        # exists. Drop the cache and retry once with a fresh fetch so a rename
        # self-heals immediately instead of showing "No Actions" for up to 7 days.
        # Only invalidate the cache on branch-not-found errors; transient failures
        # (network, rate-limit) should not discard a possibly-correct cached branch.
        if echo "$run_err" | grep -qiE "not found|no commit|does not exist|unknown ref|no ref|could not resolve|no such branch"; then
            rm -f "$_DB_CACHE_DIR/${repo//\//__}" 2>/dev/null || true
            default_branch=$(_default_branch "$repo")
            # Keep the retry's stderr: reporting the *first* failure's text
            # beside a retry that failed for a different reason (network,
            # rate limit) misleads the operator about the actual failure.
            run_err_file=$(mktemp)
            run_json=$(gh run list --repo "$repo" --branch "$default_branch" --limit 20 --json "$run_fields" 2>"$run_err_file") || run_json="error"
            run_err=$(cat "$run_err_file"); rm -f "$run_err_file"
        fi
    fi

    if [ "$run_json" = "error" ]; then
        # A failed `gh run list` (rate limit, network, auth) is not the same as
        # a repo with no workflows. The old "- ... No Actions" row parsed as a
        # neutral skip downstream, so a fully failed collection read as a
        # definitive ci_failing=0 and left the delivery tile green (2026-11-28
        # operator finding). Emit the explicit Unavailable marker the consumer
        # already understands as unknown.
        local err_detail
        # Collapse newlines and drop remaining control bytes (CR, backspace,
        # ANSI escapes) before printing: a stderr relayed from a proxy can
        # overwrite or hide the row on a terminal.
        err_detail=$(printf '%s' "$run_err" | tr '\n' ' ' \
            | tr -d '\000-\011\013-\037\177' | cut -c1-200)
        # Print the untrusted detail with %s, not echo -e: a literal `\n` or
        # `\c` in gh's stderr (JSON-escaped API bodies carry them) would
        # otherwise split or truncate the single Unavailable row.
        printf '%b?%b %s: Unavailable (gh run list: %s)\n' "${YELLOW}" "${NC}" "$label" "${err_detail:-unknown error}"
        return
    fi

    # A successful exit can still carry empty stdout or non-array JSON (e.g.
    # `null`); report that explicitly instead of letting jq/arithmetic below
    # emit diagnostics and drop the row.
    if ! echo "$run_json" | jq -e 'type == "array"' >/dev/null 2>&1; then
        echo -e "${YELLOW}?${NC} $label: Unavailable (invalid gh run list response)"
        return
    fi

    if [ "$(echo "$run_json" | jq 'length')" -eq 0 ]; then
        echo -e "${YELLOW}-${NC} $label: No runs"
        return
    fi

    # `--branch` matches the run's head branch, so a fork PR opened from the
    # fork's own `master` lands in this list with the fork's headSha
    # (ActivityWatch/aw-qt 2026-10-19: 0xbrayo/aw-qt PR runs reported as
    # master CI, flagged stale against HEAD). A same-repo PR cannot have the
    # default branch as its head, so these rows never describe default-branch
    # health. GitHub also files every issue-triggered run under the default
    # branch, though it tests no commit: a failed issue-resolver run reported
    # ErikBjare/bob as Failing with all code checks green (2027-01-01).
    # Drop both without fallback; the push fallback below still runs.
    run_json=$(echo "$run_json" | jq '[.[] | select(
        (.event // "") | IN("pull_request", "pull_request_target",
                            "issues", "issue_comment") | not
    )]')

    # Filter out runs from manually disabled workflows (e.g. stale fork workflows)
    local disabled_json
    disabled_json=$(_disabled_workflows "$repo")
    if [ "$disabled_json" != "[]" ]; then
        run_json=$(echo "$run_json" | jq --argjson disabled "$disabled_json" '[.[] | select(.name as $n | $disabled | index($n) | not)]')
    fi

    # Filter out startup_failure runs from deleted/ghost workflows. GitHub keeps
    # historical check-suite records for workflows that were added with invalid YAML
    # and then deleted (state=deleted, path=BuildFailed). These fire as push-event
    # startup_failure runs with an EMPTY NAME on every commit and mask real CI
    # status (ErikBjare/bob workflow_id 365726176, path=BuildFailed). Match on the
    # empty-name shape, not the conclusion alone: a real broken workflow that is
    # still present reports startup_failure with its own name and must keep
    # surfacing even alongside passing workflows. Always drop the ghost shape
    # with no fallback: the runs window is --limit 20 and ghost fires (push +
    # schedule + issues) can crowd it out entirely, in which case keeping them
    # would mask the real runs that fell outside the window. A repo left with
    # only ghost runs reports "No runs", which is accurate.
    # Drop them before fallback decisions: they cannot provide a reportable
    # alternative to skipped, Dependabot, or pull_request runs.
    run_json=$(echo "$run_json" | jq '[.[] | select(
        (.conclusion != "startup_failure")
        or ((.name // "") != "")
    )]')
    # An empty filtered window must still reach the push fallback below.

    # Filter out runs with "skipped" conclusion — conditional workflows that don't apply
    # to the current event type (e.g. gptme-bot only runs on PR/issue events, gets
    # "skipped" on master pushes and otherwise masks the passing build/test runs).
    # Only filter if there are non-skipped runs to fall back to.
    local non_skipped_json
    non_skipped_json=$(echo "$run_json" | jq '[.[] | select(.conclusion != "skipped")]')
    if [ "$(echo "$non_skipped_json" | jq 'length')" -gt 0 ]; then
        run_json="$non_skipped_json"
    fi

    # Filter out non-product CI that otherwise masks real build health.
    # Dependabot version updates fire as event=dynamic on the default branch
    # (gptme-cloud 2026-09-08: Dependabot red, Pre-commit green on the same
    # SHA → compact context reported the repo Failing). operator-health.py
    # already excludes event=dynamic from master-red escalation
    # (MASTER_CI_NONBLOCKING_EVENTS). Do not drop workflow_dispatch here —
    # nightly full-suite failures are still useful status. workflow_run can
    # also trigger product CI (e.g. chained Integration Tests), so exclude only
    # the known "Comment" follow-up, not the event as a whole. That bot kept
    # the push fallback from firing on ActivityWatch/aw-webui 2026-10-26 while
    # Build/Lint had fallen out of the window. Only drop these non-product
    # rows when a product-CI run remains to report.
    local product_json
    product_json=$(echo "$run_json" | jq '[.[] | select(
        (.conclusion != "skipped")
        and ((.event // "") != "dynamic")
        and (((.event // "") == "workflow_run" and .name == "Comment") | not)
        and ((.name // "") | test("[Dd]ependabot") | not)
        and ((.conclusion != "startup_failure") or ((.name // "") != ""))
    )]')
    # Dependabot churn can fill the whole --limit 20 window (aw-server
    # 2026-10-23: 28 dynamic + 45 "Dependabot Auto-merge" workflow_run rows
    # in the last 100, push CI green) — the fallback below then reported the
    # Dependabot update job as the repo's master CI. Before falling back,
    # look for product CI once more, scoped to push events. An all-skipped
    # window is also unusable; retain it only if the push query finds no CI.
    if [ "$(echo "$product_json" | jq 'length')" -eq 0 ]; then
        local push_json
        push_json=$(gh run list --repo "$repo" --branch "$default_branch" --event push --limit 20 --json "$run_fields" 2>/dev/null) || push_json="[]"
        # As with the initial query, a successful exit need not return an array.
        # An unusable fallback must quietly preserve the original run window.
        if ! echo "$push_json" | jq -e 'type == "array"' >/dev/null 2>&1; then
            push_json="[]"
        fi
        product_json=$(echo "$push_json" | jq --argjson disabled "$disabled_json" '[.[]? | select(
            (.name as $n | $disabled | index($n) | not)
            and (.conclusion != "skipped")
            and ((.event // "") != "dynamic")
            and ((.name // "") | test("[Dd]ependabot") | not)
            and ((.conclusion != "startup_failure") or ((.name // "") != ""))
        )]' 2>/dev/null) || product_json="[]"
    fi
    if [ "$(echo "$product_json" | jq 'length')" -gt 0 ]; then
        run_json="$product_json"
    fi

    # Both run windows exclude ghosts; an empty result after the push fallback
    # must report No runs rather than falling through to Unknown ().
    if [ "$(echo "$run_json" | jq 'length')" -eq 0 ]; then
        echo -e "${YELLOW}-${NC} $label: No runs (only fork PR runs, issue-triggered runs or ghost startup_failure runs from deleted workflows)"
        return
    fi

    # Report a red workflow even when a newer run of a DIFFERENT workflow passed.
    # Taking only the newest run let a green per-push workflow mask a red
    # cron-only one (ErikBjare/bob 2026-10-09: Pre-commit red for 1h+ while a
    # later "Isolated hook sandbox" run reported the repo Passing). Keep each
    # workflow's newest completed run (input is newest-first); if any failed,
    # report the newest such run. A later green run of the same workflow still
    # clears it.
    #
    # A "failure" whose only non-success jobs were cancelled before running a
    # step verified nothing (gptme/gptme 2026-12-03: no macOS runner acquired).
    # Drop it and look again, so the workflow's previous run decides. With no
    # earlier verdict for that workflow, keep the run as cancelled: another
    # workflow's success must not turn an unverified one into Passing.
    local failing_json newest_failing_url newest_jobs unverified_json
    while :; do
        # Keep failures first (newest-first within each group): a timeout must
        # neither hide a real red nor prevent checking cancelled-only failures.
        failing_json=$(echo "$run_json" | jq '[
            reduce (.[] | select(.status == "completed")) as $r
                ({seen: {}, out: []};
                 if .seen[$r.name // ""] then . else
                     .seen[$r.name // ""] = true | .out += [$r] end)
            | .out[]
            | select(.conclusion == "failure" or .conclusion == "startup_failure" or .conclusion == "timed_out")
        ] | sort_by(.conclusion != "failure", .conclusion == "timed_out")')
        newest_failing_url=$(echo "$failing_json" | jq -r '.[0] | select(.conclusion == "failure") | .url // ""')
        [[ "$newest_failing_url" =~ /runs/[0-9]+$ ]] || break
        newest_jobs=$(gh api "repos/$repo/actions/runs/${newest_failing_url##*/}/jobs?per_page=100" 2>/dev/null) || break
        _jobs_are_cancelled_only "$newest_jobs" || break
        run_json=$(echo "$run_json" | jq --arg url "$newest_failing_url" '
            (first(.[] | select(.url == $url)) | .name // "") as $name
            | ([.[] | select(.url != $url and (.name // "") == $name
                             and .status == "completed")][0].conclusion // "") as $previous
            | if ($previous | IN("success", "failure", "startup_failure", "timed_out"))
              then map(select(.url != $url))
              else map(if .url == $url then .conclusion = "cancelled" | .unverified = true else . end)
              end')
    done
    unverified_json=$(echo "$run_json" | jq '[.[] | select(.unverified)]')
    if [ "$(echo "$failing_json" | jq 'length')" -gt 0 ]; then
        run_json=$(echo "$run_json" | jq --argjson failing "$failing_json" '[.[0] | select(.status != "completed")] + $failing')
    elif [ "$(echo "$unverified_json" | jq 'length')" -gt 0 ]; then
        # Keep a newest in-progress run in front so its suffix still shows.
        run_json=$(echo "$run_json" | jq '[.[0] | select(.status != "completed")] + map(select(.unverified))')
    fi

    local conclusion status in_progress="" idx=0
    conclusion=$(echo "$run_json" | jq -r '.[0].conclusion // ""')
    status=$(echo "$run_json" | jq -r '.[0].status // ""')

    # If the latest run is in-progress, report the newest COMPLETED run instead.
    # Not simply .[1]: a backed-up runner queue leaves several runs queued at
    # once (ActivityWatch/aw-server-rust 2026-10-10: Build+Lint queued on three
    # pushes for 90 min), and .[1] being queued too printed
    # "In progress (no previous run)" despite completed runs further down.
    if [ -z "$conclusion" ] && [[ "$status" =~ ^(in_progress|queued|waiting|pending|requested)$ ]]; then
        in_progress=1
        idx=$(echo "$run_json" | jq '[.[] | (.conclusion // "") != ""] | index(true) // 0')
        conclusion=$(echo "$run_json" | jq -r ".[$idx].conclusion // \"\"")
    fi

    local suffix=""
    [ -n "$in_progress" ] && suffix=" (run in progress)"

    # Stale-SHA detection: if the reported run was on a commit that is no longer HEAD
    # (e.g. because path filters skipped CI on newer commits), annotate the output so
    # we don't treat a stale red/green as authoritative for HEAD.
    # Skipped entirely when latest run is in-progress — caller already signaled that
    # fresh CI is running, so "stale" would be noise.
    # Also skipped for schedule runs: a cron run's SHA is whatever HEAD was when
    # it fired, so in a busy repo it never matches HEAD, and the run is already
    # its workflow's newest completed result (see failing_json above). A SHA
    # mismatch there measures commit cadence, not whether a newer result exists.
    local stale_suffix="" run_event
    run_event=$(echo "$run_json" | jq -r ".[$idx].event // \"\"")
    if [ -z "$in_progress" ] && [ "$run_event" != "schedule" ]; then
        local run_head_sha
        run_head_sha=$(echo "$run_json" | jq -r ".[$idx].headSha // \"\"")
        if [ -n "$run_head_sha" ]; then
            local current_head_sha
            current_head_sha=$(_current_head_sha "$repo")
            if [ -n "$current_head_sha" ] && [ "$run_head_sha" != "$current_head_sha" ]; then
                stale_suffix=" (stale; HEAD=${current_head_sha:0:7}, run=${run_head_sha:0:7})"
            fi
        fi
    fi

    case "$conclusion" in
        "success")
            echo -e "${GREEN}✓${NC} $label: Passing${suffix}${stale_suffix}"
            ;;
        "failure")
            echo -e "${RED}✗${NC} $label: Failing${suffix}${stale_suffix}"
            # Show URL for the failing run, then which workflow/trigger/jobs
            # failed: a red cron-only monitor (e.g. a production conformance
            # probe) otherwise reads like red code CI. Keep the line starting
            # with "  http" — consumers key on that prefix.
            local workflow_url run_name failed_jobs detail
            workflow_url=$(echo "$run_json" | jq -r ".[$idx].url // \"\"")
            if [ -n "$workflow_url" ]; then
                run_name=$(echo "$run_json" | jq -r ".[$idx].name // \"\"")
                detail="${run_name:-unnamed workflow}"
                [ -n "$run_event" ] && detail="$detail · $run_event"
                failed_jobs=$(gh run view "${workflow_url##*/}" --repo "$repo" --json jobs \
                    --jq '[.jobs[] | select(.conclusion == "failure" or .conclusion == "timed_out") | .name] | join(", ")' \
                    2>/dev/null | tr -d '\000-\037\177' | cut -c1-160) || failed_jobs=""
                [ -n "$failed_jobs" ] && detail="$detail · failed: $failed_jobs"
                printf '  %s (%s)\n' "$workflow_url" "$detail"
            fi
            ;;
        "cancelled")
            echo -e "${YELLOW}⚠${NC} $label: Cancelled${suffix}${stale_suffix}"
            ;;
        "skipped")
            echo -e "${YELLOW}⊘${NC} $label: Skipped${suffix}${stale_suffix}"
            ;;
        "")
            # No previous run to fall back on
            if [ -n "$in_progress" ]; then
                echo -e "${YELLOW}⏳${NC} $label: In progress (no previous run)"
            else
                echo "? $label: Unknown ($status)"
            fi
            ;;
        *)
            echo "? $label: $conclusion${suffix}"
            ;;
    esac
}

# The user's recently pushed source repos, as [{nameWithOwner, pushedAt}].
_personal_repos() {
    local user="$1" repos auth_user public_repos
    if repos=$(gh repo list "$user" --no-archived --source --json nameWithOwner,pushedAt --limit 10 2>/dev/null); then
        printf '%s' "$repos"
        return
    fi
    auth_user=$(gh api user -q .login 2>/dev/null || true)
    if [ -n "$auth_user" ] && jq -ne --arg auth_user "$auth_user" --arg user "$user" \
        '($auth_user | ascii_downcase) == ($user | ascii_downcase)' >/dev/null; then
        repos=$(gh api --paginate 'user/repos?affiliation=owner&sort=pushed&per_page=100' \
            | jq -s 'add') || return
    else
        # Keep accessible private repos even for another target or an unknown
        # identity. Paginate so unrelated collaborations cannot crowd them out.
        repos=$(gh api --paginate 'user/repos?affiliation=owner,collaborator&sort=pushed&per_page=100' \
            | jq -s 'add') || {
            echo "Warning: authenticated listing failed; personal repository list may be incomplete" >&2
            repos='[]'
        }
        # The authenticated listing need not contain all of the target's public
        # repos. Merge those in, then deduplicate and filter by target ownership.
        # A failed source must not discard the other source's successful results.
        if public_repos=$(gh api --paginate "users/${user}/repos?type=owner&sort=pushed&per_page=100" \
            | jq -s 'add'); then
            repos=$(printf '%s\n' "$repos" "$public_repos" | jq -s 'add') || return
        else
            echo "Warning: public listing failed for $user; personal repository list may be incomplete" >&2
        fi
    fi
    jq --arg user "$user" '[.[]
        | select((.owner.login | ascii_downcase) == ($user | ascii_downcase))
        | select((.archived or .fork) | not)
        | {nameWithOwner: .full_name, pushedAt: (.pushed_at // "")}]
        | unique_by(.nameWithOwner)' <<< "$repos"
}

echo "=== Repository CI Status ==="
echo

# If arguments provided, use them as repos
if [ $# -gt 0 ]; then
    # Process repos from arguments in parallel, collect output
    # Format: "owner/repo:label" or just "owner/repo" (label defaults to repo name)
    TMPDIR=$(mktemp -d)
    trap 'rm -rf "$TMPDIR"' EXIT

    i=0
    for arg in "$@"; do
        if [[ "$arg" == *":"* ]]; then
            repo="${arg%:*}"
            label="${arg#*:}"
            check_repo "$repo" "$label" > "$TMPDIR/$i.txt" 2>&1 &
        else
            check_repo "$arg" > "$TMPDIR/$i.txt" 2>&1 &
        fi
        i=$((i + 1))
    done
    wait  # Wait for all parallel checks to complete

    # Print results in order (iterate by index to handle 10+ repos correctly)
    for j in $(seq 0 $((i - 1))); do
        [ -f "$TMPDIR/$j.txt" ] && cat "$TMPDIR/$j.txt"
    done
else
    # Dynamically build repo list: gptme org (non-archived) + recently updated personal repos
    # Both calls are fast (~1s each) and run in parallel
    TMPDIR=$(mktemp -d)
    trap 'rm -rf "$TMPDIR"' EXIT

    # Fetch repo lists in parallel
    # GitHub lists each security advisory's temporary private fork
    # (<repo>-ghsa-xxxx-xxxx-xxxx) as an org repo. Those forks run no Actions
    # (404, shown as Unavailable) and, under a fixed limit, pushed real repos
    # out of the list, so drop them before the limit applies.
    #
    # `gh repo list` is GraphQL. When that quota is spent it lists nothing,
    # although every CI read below is REST and still works, so the org list is
    # REST and the personal list falls back to it. For the authenticated user's
    # repos, use user/repos: users/X/repos leaves out private repos.
    gh api --paginate 'orgs/gptme/repos?per_page=100' \
        --jq '.[] | select(.archived | not) | .full_name | select(test("-ghsa(-[a-z0-9]{4}){3}$") | not)' > "$TMPDIR/org_repos.txt" 2>/dev/null &
    _personal_repos "${GH_USER:-ErikBjare}" > "$TMPDIR/personal_repos.json" &
    wait

    # Get 5 most recently pushed personal repos
    python3 -c "
import json, sys
try:
    repos = json.load(open('$TMPDIR/personal_repos.json'))
    repos.sort(key=lambda r: r['pushedAt'], reverse=True)
    for r in repos[:5]:
        print(r['nameWithOwner'])
except Exception:
    pass
" > "$TMPDIR/personal_repos.txt" 2>/dev/null

    # Combine and deduplicate
    all_repos=$(cat "$TMPDIR/org_repos.txt" "$TMPDIR/personal_repos.txt" 2>/dev/null | sort -u)

    if [ -z "$all_repos" ]; then
        echo "Unable to fetch repo list"
        exit 1
    fi

    # Check all repos in parallel
    i=0
    while read -r repo; do
        [ -n "$repo" ] && check_repo "$repo" > "$TMPDIR/$i.txt" 2>&1 &
        i=$((i + 1))
    done <<< "$all_repos"
    wait

    # Print results in order (iterate by index to handle 10+ repos correctly)
    for j in $(seq 0 $((i - 1))); do
        [ -f "$TMPDIR/$j.txt" ] && cat "$TMPDIR/$j.txt"
    done
fi
