#!/usr/bin/env bash
# Prints `true` when the merge queue already tested everything this master push
# adds, so the workflow need not repeat it; otherwise `false`.
#
# Usage, on a push event: push-passed-in-queue.sh WORKFLOW_FILE
#
# The queue tests the exact commit that later lands, but each queue run covers
# only its own change. So every commit since the last push that WORKFLOW_FILE
# passed on needs its own green queue run. A direct push, a bypassed queue, a
# merge commit's inner commits or a failed lookup leave one without: `false`,
# and the push is tested as before.
set -euo pipefail

runs="repos/${GITHUB_REPOSITORY}/actions/workflows/$1/runs"

queue_passed() {
    local base commits green sha
    base=$(gh api "$runs?branch=${GITHUB_REF_NAME}&event=push&status=success&per_page=50" \
        --jq '[.workflow_runs[] | select(.id < (env.GITHUB_RUN_ID | tonumber) and .conclusion == "success")][0].head_sha // empty') || return 1
    [[ -n "$base" ]] || return 1
    # `ahead` rules out a rewritten branch and an empty range; the API returns
    # at most 250 commits, so a longer range is not fully known.
    commits=$(gh api "repos/${GITHUB_REPOSITORY}/compare/${base}...${GITHUB_SHA}" \
        --jq 'select(.status == "ahead" and .total_commits == (.commits | length)) | .commits[].sha') || return 1
    [[ -n "$commits" ]] || return 1
    green=$(gh api "$runs?event=merge_group&status=success&per_page=100" \
        --jq '.workflow_runs[] | select(.conclusion == "success") | .head_sha') || return 1
    for sha in $commits; do
        if ! grep -qxF "$sha" <<< "$green"; then
            echo "No green merge queue run of $1 for $sha; testing this push" >&2
            return 1
        fi
    done
    echo "The merge queue passed every commit since $base" >&2
}

if queue_passed "$1"; then echo true; else echo false; fi
