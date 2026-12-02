#!/usr/bin/env bash
# Helpers for check_master_ci: classify queued-and-superseded cancelled-only runs.
# Sourced from activity-gate.sh. Uses gh_cache_get_or_fetch and GH_CACHE_TTL_RUN.
#
# GitHub concludes a superseded concurrency-group run as `failure` when
# unstarted jobs cancel while started jobs finish. Those runs verified
# nothing but a queued runner; they are infra, not a master regression.

# True when every non-success job is `cancelled`, at least one job succeeded,
# and no cancelled job ran a step. Skipped/neutral jobs do not count as red.
# Fail closed (return 1) on empty/malformed jobs payloads so a jobs-API miss
# cannot hide a real regression.
_master_ci_is_cancelled_only() {
    local repo=$1 run_id=$2
    local jobs verdict
    jobs=$(gh_cache_get_or_fetch \
        "run-jobs-${repo}-${run_id}" \
        "$GH_CACHE_TTL_RUN" \
        "gh api 'repos/${repo}/actions/runs/${run_id}/jobs'" \
        "") || jobs=""
    [ -n "$jobs" ] || return 1
    verdict=$(printf '%s' "$jobs" | jq -r '
        def jobs:
          if type == "array" then .
          elif type == "object" then (.jobs // [])
          else [] end;
        def benign:
          (.conclusion // "") as $c
          | ($c == "success" or $c == "skipped" or $c == "neutral" or $c == "cancelled");
        jobs
        | if length == 0 then "no"
          elif any(.conclusion == "success")
               and any(.conclusion == "cancelled")
               and all(benign)
               and (map(select(.conclusion == "cancelled"))
                    | all((.steps // []) | all((.conclusion // "") == "")))
          then "yes"
          else "no" end
    ' 2>/dev/null) || return 1
    [ "$verdict" = "yes" ]
}

# Drop cancelled-only runs from the unrecovered-failure set *before* state
# tracking. Recording one as a reported workflow would occupy the slot and hide
# a later real failure of the same workflow (no intervening success).
_filter_cancelled_only_master_failures() {
    local repo=$1 failures=$2
    local kept='[]' run run_id
    if [ -z "$failures" ] || [ "$failures" = "[]" ]; then
        printf '%s' "${failures:-[]}"
        return 0
    fi
    while IFS= read -r run; do
        [ -n "$run" ] || continue
        run_id=$(printf '%s' "$run" | jq -r '.databaseId')
        if _master_ci_is_cancelled_only "$repo" "$run_id"; then
            echo "activity-gate: $repo run $run_id is cancelled-only (never started); skipping master_ci_failure" >&2
            continue
        fi
        kept=$(jq -cn --argjson k "$kept" --argjson r "$run" '$k + [$r]')
    done < <(printf '%s' "$failures" | jq -c '.[]')
    printf '%s' "$kept"
}
