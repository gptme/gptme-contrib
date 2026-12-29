#!/usr/bin/env bash
# Helper sourced by scripts/github/activity-gate.sh.
# Refreshes the head-scoped PM merge-handoff marker on an existing bot-authored
# "waiting only on a maintainer click" comment in place (PATCH, no second
# comment) when the PR is ready at a newer head and no human has commented or
# submitted a review or inline reply after the note. API failures are non-fatal.
# HANDOFF_NOTE_CURRENT tells the caller that a note for this head exists. Such a
# note is finished: a later human reply does not reopen it, so the caller arms the
# cooldown instead of repeating the review and inline-comment reads every cycle.
# Returns 0 on success/absence, 1 on failure, or 2 when human activity blocks
# the handoff. Nonzero results must not post a new note or arm the cooldown.
# shellcheck shell=bash

refresh_maintainer_waiting_comment_marker() {
    local repo=$1 number=$2 head_sha=${3:-} current_note=${4:-}
    HANDOFF_NOTE_CURRENT=0
    printf '%s' "$head_sha" | grep -Eq '^[0-9a-f]{40}$' || return 0

    local bot="${BOT_USERNAME:-$AUTHOR}"
    local author="${AUTHOR:-$bot}"
    local marker_tag="<!-- ${PM_HUMAN_MERGE_MARKER} head=${head_sha} -->"

    local comments_json reviews_json inline_json match_json
    comments_json=$(fetch_issue_comments_json "$repo" "$number") || return 1
    # Already stamped for this head: nothing to edit, and no more reads needed.
    if printf '%s' "$comments_json" | jq -e --arg bot "$bot" --arg author "$author" --arg tag "$marker_tag" '
            any(.[]; (.user.login // "" | ascii_downcase) as $login
                | ($login == ($bot | ascii_downcase) or $login == ($author | ascii_downcase))
                and (.body // "" | contains($tag)))' >/dev/null 2>&1; then
        HANDOFF_NOTE_CURRENT=1
        return 0
    fi
    reviews_json=$(fetch_pr_reviews_json "$repo" "$number") || return 1
    # Replies to an existing review do not advance its submitted_at timestamp.
    inline_json=$(gh api "repos/$repo/pulls/$number/comments?per_page=100" --paginate 2>/dev/null) || return 1
    inline_json=$(printf '%s' "$inline_json" | jq -cs 'flatten' 2>/dev/null) || return 1
    match_json=$(printf '%s\n' "$comments_json" "$reviews_json" "$inline_json" | jq -sc \
        --arg bot "$bot" --arg author "$author" --arg marker "$PM_HUMAN_MERGE_MARKER" '
            def is_self($b; $a):
                ((.user.login // "" | ascii_downcase) == ($b | ascii_downcase))
                or ((.user.login // "" | ascii_downcase) == ($a | ascii_downcase));
            def is_handoff($m):
                ((.body // "" | ascii_downcase) as $low |
                    ($low | contains("waiting only on a maintainer click"))
                    or ($low | contains("waiting only on a maintainer merge click"))
                    or ($low | contains("ready to merge when convenient"))
                    or ($low | contains("blocked by missing mergepullrequest permission"))
                    or ($low | test("ready (to|for) merge @[a-z0-9_-]+"))
                    or ($low | contains($m | ascii_downcase)));
            def is_human($b; $a):
                ((.user.type // "") == "User")
                and (is_self($b; $a) | not)
                and (((.user.login // "" | ascii_downcase) | endswith("[bot]")) | not);
            .[0] as $all | .[1] as $reviews | .[2] as $inline
            | [range(0; ($all | length)) | select($all[.] | (is_self($bot; $author) and is_handoff($marker)))]
            | if length == 0 then empty
              else
                last as $idx
                | ($all[$idx].created_at // "") as $handoff_at
                | if ([
                    $all[$idx + 1:][] | select(is_human($bot; $author))
                  ] + [
                    $all[] | select(is_human($bot; $author)
                        and .updated_at != null and (.updated_at >= $handoff_at))
                  ] + [
                    $reviews[] | select(is_human($bot; $author)
                        and (.updated_at // .submitted_at) != null
                        and ((.updated_at // .submitted_at) >= $handoff_at))
                  ] + [
                    $inline[] | select(is_human($bot; $author)
                        and (.updated_at // .created_at) != null
                        and ((.updated_at // .created_at) >= $handoff_at))
                  ] | length) > 0 then {blocked: true}
                  else {id: $all[$idx].id, body: ($all[$idx].body // "")}
                  end
              end
        ' 2>/dev/null) || return 1

    [ -n "$match_json" ] || return 0
    if printf '%s' "$match_json" | jq -e '.blocked == true' >/dev/null; then
        return 2
    fi

    local comment_id old_body
    comment_id=$(printf '%s' "$match_json" | jq -r '.id // empty' 2>/dev/null) || return 1
    [ -n "$comment_id" ] || return 0
    old_body=$(printf '%s' "$match_json" | jq -r '.body // ""' 2>/dev/null) || return 1

    # Only a note with nothing else in it may be replaced: the gate's own text, or
    # the older one-line form without the pull-only footer. Their CI and score
    # claims are about the old head. Any other bot comment that reads as a handoff
    # may explain what changed, so it keeps its text and only gets the marker.
    local visible own_line
    visible=$(printf '%s' "$old_body" | sed -E "s|<!--[[:space:]]*${PM_HUMAN_MERGE_MARKER}[^>]*-->||g" | tr -d '\r' | sed '/^[[:space:]]*$/d')
    own_line='^ci[- ]green( and mergeable)?( \(greptile [0-9]+/5\))?(,| —| -) (\*\*)?(waiting only on a maintainer (merge )?click|ready to merge when convenient|blocked by missing mergepullrequest permission|ready (to|for) merge @[a-z0-9_-]+)(\*\*)?\.?[[:space:]]*$'

    local new_body
    if [ -n "$current_note" ] && [[ "$old_body" == *"but the bot has pull-only access to this repo"* || "${visible,,}" =~ $own_line ]]; then
        new_body=$current_note
    elif printf '%s' "$old_body" | grep -Eq "<!--[[:space:]]*${PM_HUMAN_MERGE_MARKER}[[:space:]]+head=[0-9a-f]+[[:space:]]*-->"; then
        new_body=$(printf '%s' "$old_body" | sed -E "s|<!--[[:space:]]*${PM_HUMAN_MERGE_MARKER}[[:space:]]+head=[0-9a-f]+[[:space:]]*-->|${marker_tag}|g")
    else
        new_body="${old_body}

${marker_tag}"
    fi

    gh api -X PATCH "repos/$repo/issues/comments/$comment_id" -f "body=$new_body" >/dev/null 2>&1 || return 1
    # shellcheck disable=SC2034  # read by activity-gate.sh
    HANDOFF_NOTE_CURRENT=1
}
