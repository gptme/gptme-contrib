#!/usr/bin/env bash
# Persistent GH_CACHE_DIR helpers for per-PR/issue comments and reviews in
# activity-gate.sh. Sourced by activity-gate.sh; safe when sourced in isolation.
# Callers promoting a response into longer-lived state must set
# ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1, not re-stamp a disk snapshot as live,
# unless they pass an updatedAt observed on this run. The payload and that
# updatedAt are published under one lock.
# Bypass-mode per-run memos must likewise stay separate from disk-backed ones.

_activity_gate_cache_path() {
    local prefix=$1 repo=$2 number=$3 updated_at=${4:-}
    # Separate paired entries from single-file entries: an unlocked ordinary
    # writer must never replace a payload underneath a validated sidecar.
    [ -z "$updated_at" ] || prefix="${prefix}-validated"
    printf '%s/%s-%s-%s.json' "$GH_CACHE_DIR" "$prefix" "${repo//\//__}" "$number"
}

# Hold the per-entry lock for the whole command. A cache miss is a normal
# return, so callers invoke this from `||` and set -e stays off inside it.
# The payload and sidecar are two renames. Without flock, or when the lock
# times out, skip the operation: an unlocked publish can label one writer's
# payload with the other's updatedAt.
_activity_gate_cache_locked() {
    local lock_file=$1
    shift
    command -v flock >/dev/null 2>&1 || return 1
    {
        flock -w "${GH_CACHE_LOCK_TIMEOUT:-30}" -x 200 2>/dev/null || return 1
        "$@"
    } 200>"$lock_file"
}

_activity_gate_cache_read_locked() {
    local cache_file=$1 ttl=$2 memo=$3 expected_updated_at=$4
    local mtime age cached_updated_at
    [ -s "$cache_file" ] || return 1
    mtime=$(stat -c %Y "$cache_file" 2>/dev/null || stat -f %m "$cache_file" 2>/dev/null || echo "")
    [ -n "$mtime" ] || return 1
    age=$(( $(date +%s) - mtime ))
    [ "$age" -lt "$ttl" ] || return 1
    if [ -n "$expected_updated_at" ]; then
        IFS= read -r cached_updated_at < "${cache_file}.updated_at" 2>/dev/null || return 1
        [ "$cached_updated_at" = "$expected_updated_at" ] || return 1
    fi
    if [ -n "$memo" ]; then
        { cp "$cache_file" "$memo.$BASHPID" && mv "$memo.$BASHPID" "$memo"; } 2>/dev/null \
            || rm -f "$memo.$BASHPID" 2>/dev/null || true
    fi
    cat "$cache_file"
}

# Echo cached JSON and return 0 when fresh within TTL, else return 1.
# Args: prefix repo number ttl [memo_file] [expected_updated_at]
_activity_gate_cache_read() {
    local prefix=$1 repo=$2 number=$3 ttl=$4 memo=${5:-} expected_updated_at=${6:-}
    [ "${ACTIVITY_GATE_BYPASS_COMMENTS_CACHE:-0}" != "1" ] || return 1
    [ -n "${GH_CACHE_DIR:-}" ] && [ "${ttl:-0}" -gt 0 ] || return 1
    local cache_file
    cache_file=$(_activity_gate_cache_path "$prefix" "$repo" "$number" "$expected_updated_at")
    [ -e "$cache_file" ] || [ -e "${cache_file}.updated_at" ] || return 1
    if [ -z "$expected_updated_at" ]; then
        _activity_gate_cache_read_locked "$cache_file" "$ttl" "$memo" ""
        return $?
    fi
    mkdir -p "$GH_CACHE_DIR" 2>/dev/null || return 1
    _activity_gate_cache_locked "${cache_file}.lock" \
        _activity_gate_cache_read_locked "$cache_file" "$ttl" "$memo" "$expected_updated_at" \
        || return 1
}

# Publish a payload and its updatedAt sidecar as one pair. The sidecar temp
# already exists, or is empty when this write is unvalidated. On a sidecar
# rename failure the previous sidecar is removed: a reader must not accept the
# new payload under the old updatedAt.
_activity_gate_cache_publish_unlocked() {
    local cache_file=$1 temp_file=$2 temp_meta=$3
    if ! mv "$temp_file" "$cache_file"; then
        rm -f "$temp_file" "$temp_meta"
        return 0
    fi
    if [ -n "$temp_meta" ]; then
        if ! mv "$temp_meta" "${cache_file}.updated_at"; then
            rm -f "$temp_meta"
            rm -rf "${cache_file}.updated_at"
        fi
    else
        rm -rf "${cache_file}.updated_at"
    fi
}

# Atomically write JSON to GH_CACHE_DIR when caching is enabled.
# Args: prefix repo number ttl payload [updated_at]
_activity_gate_cache_write() {
    local prefix=$1 repo=$2 number=$3 ttl=$4 payload=$5 updated_at=${6:-}
    [ "${ACTIVITY_GATE_BYPASS_COMMENTS_CACHE:-0}" != "1" ] || return 0
    [ -n "${GH_CACHE_DIR:-}" ] && [ "${ttl:-0}" -gt 0 ] || return 0
    local cache_file temp_file temp_meta=""
    cache_file=$(_activity_gate_cache_path "$prefix" "$repo" "$number" "$updated_at")
    mkdir -p "$GH_CACHE_DIR" 2>/dev/null || return 0
    # Comment and review bodies may be private; mktemp keeps them owner-only.
    # Build both temps before either rename. A sidecar mktemp failure must
    # leave the previous pair in place, not the new payload beside the old label.
    temp_file=$(mktemp "$cache_file.XXXXXX" 2>/dev/null) || return 0
    if [ -n "$updated_at" ]; then
        temp_meta=$(mktemp "${cache_file}.updated_at.XXXXXX" 2>/dev/null) || {
            rm -f "$temp_file"
            return 0
        }
        if ! printf '%s\n' "$updated_at" > "$temp_meta"; then
            rm -f "$temp_file" "$temp_meta"
            return 0
        fi
    fi
    if ! printf '%s\n' "$payload" > "$temp_file"; then
        rm -f "$temp_file" "$temp_meta"
        return 0
    fi
    if [ -z "$updated_at" ]; then
        mv "$temp_file" "$cache_file" 2>/dev/null || rm -f "$temp_file"
        return 0
    fi
    if ! _activity_gate_cache_locked "${cache_file}.lock" \
        _activity_gate_cache_publish_unlocked "$cache_file" "$temp_file" "$temp_meta"; then
        rm -f "$temp_file" "$temp_meta"
    fi
}
