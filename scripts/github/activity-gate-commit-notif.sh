#!/usr/bin/env bash
# Notifications whose subject has no thread number (commits, advisories).
# Sourced by activity-gate.sh, which defines notification_latest_actor_class.

# Record which thread a notification belongs to; a subject without a number
# (commit, advisory) has none. Must return 0 either way: as the last command of
# the notification loop, a failed test ended the whole gate with exit 1 ("no
# work") and dropped every item of that run.
# Args: <map_file> <owner/repo> <number>
write_notif_map() {
    if [ "$3" -gt 0 ] 2>/dev/null; then
        printf '%s#%s' "$2" "$3" > "$1"
    fi
}

# Returns exit 0 when an author/comment notification on a commit has only
# automation behind it (aw-webui's CI posts a screenshot link on every master
# commit). A commit has no thread number, so each one launched a worker on slot
# REPO#0, and those over the per-run cap read as starved. Any human comment
# since the prior watermark, no comment at all, or a failed lookup still emits.
# Args: <owner/repo> <sha> <reason> <prior> <until>
notification_commit_is_bot_only() {
    local repo="$1" sha="$2" reason="$3" prior="$4" until="$5"
    [ "$reason" = "author" ] || [ "$reason" = "comment" ] || return 1
    [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || return 1
    [ "$(notification_latest_actor_class "$repo" "$sha" commit \
        "${prior:-0000-01-01T00:00:00Z}" "$until")" = "bot" ]
}
