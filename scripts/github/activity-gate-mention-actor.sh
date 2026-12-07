#!/usr/bin/env bash
# Mention attribution helpers sourced by activity-gate.sh.

# Direct comment/review URLs identify their author. GitHub also returns null
# or a PR URL for inline-review notifications; a PR's .user is its author, not
# the actor. For mentions only, fall back to matching activity in the poll window.
# Lookup failures leave attribution unknown and never suppress dispatch.
# Args: <comment_api_url> [repo] [number] [kind: pr-all|issue] [since] [until].
notification_latest_commenter_login() {
    local comment_url="$1" repo="${2:-}" number="${3:-}" kind="${4:-}"
    local since="${5:-}" until="${6:-}" path activity_json
    path="${comment_url#https://api.github.com/}"
    case "$path" in *"://"*) return 0 ;; esac
    if [[ "$path" =~ ^repos/[^/]+/[^/]+/((issues/|pulls/)?comments/[0-9]+|pulls/[0-9]+/reviews/[0-9]+)$ ]]; then
        gh api "$path" --jq '.user.login // ""' 2>/dev/null || true
        return 0
    fi
    [ -n "$repo" ] && [ -n "$number" ] && [ -n "$kind" ] || return 0
    activity_json=$(notification_activity_json "$repo" "$number" "$kind" "$until") || return 0
    # Later automation or our own reply must not replace the human asking.
    # Keep the same identity and bot heuristics as actor classification.
    # Unlike actor identity, the current body cannot prove a historical mention
    # after a post-snapshot edit. Leave that activity unattributed, not backdated.
    printf '%s' "$activity_json" | jq -r --arg since "$since" --arg until "$until" \
        --arg bot "${BOT_USERNAME:-$AUTHOR}" --arg author "$AUTHOR" '
        def is_self_login:
            (ascii_downcase == ($bot | ascii_downcase))
            or (ascii_downcase == ($author | ascii_downcase));
        def is_bot_login:
            test("(\\[bot\\]$)|(-bot$)|(-apps$)|(^github-actions$)|(^dependabot)|(^renovate)|(^codecov)|(^coderabbitai$)|(^copilot)|(^greptile)"; "i");
        def is_human_actor:
            .type == "User"
            or ((.type == "") and (.login | is_bot_login | not));
        map(select(.login != "" and ($since == "" or .time >= $since)
                   and ($until == "" or .updated <= $until)
                   and .mentions_agent
                   and (.login | is_self_login | not) and is_human_actor))
        | last | .login // ""
    ' 2>/dev/null || true
}
