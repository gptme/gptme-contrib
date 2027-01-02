#!/usr/bin/env bash
# Persistent GH_CACHE_DIR helpers for per-PR/issue comments and reviews in
# activity-gate.sh. Sourced by activity-gate.sh; safe when sourced in isolation.
# Callers promoting a response into longer-lived state must set
# ACTIVITY_GATE_BYPASS_COMMENTS_CACHE=1, not re-stamp a disk snapshot as live.
# Bypass-mode per-run memos must likewise stay separate from disk-backed ones.

_activity_gate_cache_path() {
    local prefix=$1 repo=$2 number=$3
    printf '%s/%s-%s-%s.json' "$GH_CACHE_DIR" "$prefix" "${repo//\//__}" "$number"
}

# Echo cached JSON and return 0 when fresh within TTL, else return 1.
# Args: prefix repo number ttl [memo_file] [expected_updated_at]
_activity_gate_cache_read() {
    local prefix=$1 repo=$2 number=$3 ttl=$4 memo=${5:-} expected_updated_at=${6:-}
    [ "${ACTIVITY_GATE_BYPASS_COMMENTS_CACHE:-0}" != "1" ] || return 1
    [ -n "${GH_CACHE_DIR:-}" ] && [ "${ttl:-0}" -gt 0 ] || return 1
    local cache_file mtime age cached_updated_at
    cache_file=$(_activity_gate_cache_path "$prefix" "$repo" "$number")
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

# Atomically write JSON to GH_CACHE_DIR when caching is enabled.
# Args: prefix repo number ttl payload [updated_at]
_activity_gate_cache_write() {
    local prefix=$1 repo=$2 number=$3 ttl=$4 payload=$5 updated_at=${6:-}
    [ "${ACTIVITY_GATE_BYPASS_COMMENTS_CACHE:-0}" != "1" ] || return 0
    [ -n "${GH_CACHE_DIR:-}" ] && [ "${ttl:-0}" -gt 0 ] || return 0
    local cache_file temp_file temp_meta
    cache_file=$(_activity_gate_cache_path "$prefix" "$repo" "$number")
    mkdir -p "$GH_CACHE_DIR" 2>/dev/null || true
    # Comment and review bodies may be private; mktemp keeps them owner-only.
    temp_file=$(mktemp "$cache_file.XXXXXX" 2>/dev/null) || return 0
    if { printf '%s\n' "$payload" > "$temp_file" && mv "$temp_file" "$cache_file"; } 2>/dev/null; then
        if [ -n "$updated_at" ]; then
            temp_meta=$(mktemp "${cache_file}.updated_at.XXXXXX" 2>/dev/null) || return 0
            { printf '%s\n' "$updated_at" > "$temp_meta" && mv "$temp_meta" "${cache_file}.updated_at"; } 2>/dev/null \
                || rm -f "$temp_meta" 2>/dev/null || true
        else
            rm -f "${cache_file}.updated_at" 2>/dev/null || true
        fi
    else
        rm -f "$temp_file" 2>/dev/null || true
    fi
}
