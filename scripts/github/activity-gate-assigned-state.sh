#!/usr/bin/env bash
# Assigned-issue cooldown state, sourced by activity-gate.sh.

# Return success only when unchanged activity is still inside the cooldown.
_activity_gate_assigned_in_cooldown() {
    local state_file=$1 updated_at=$2 activity_key=$3 now=$4 cooldown=$5
    [ -f "$state_file" ] || return 1
    local last_updated last_emit stored_key
    IFS='|' read -r last_updated last_emit < "$state_file"
    stored_key=$last_updated
    # The old jq extraction persisted JSON null as the literal string "null".
    if [ "$last_updated" = "null" ] && [ -z "$updated_at" ]; then
        last_updated=""
    fi
    if [ "$activity_key" != "$last_updated" ] && [ "$updated_at" != "$last_updated" ]; then
        return 1
    fi
    local elapsed=$(( now - ${last_emit:-0} ))
    [ "$elapsed" -lt "$cooldown" ] || return 1
    # Migrate timestamp-only state without restarting its cooldown. A subsequent
    # count change (even within this second) must still be new activity.
    if [ "$activity_key" != "$stored_key" ]; then
        echo "${activity_key}|${last_emit}" > "$state_file"
    fi
    return 0
}
