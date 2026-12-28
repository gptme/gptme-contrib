#!/usr/bin/env bash
# Exit handling for activity-gate.sh, sourced right before its first scan step.
# The gate sets _scan_finished=1 once it has collected everything.

# `set -e` ends a crashed scan with the failed command's status, usually 1,
# which callers read as "no work". Report any unfinished scan as 2.
_scan_finished=0
# Never delete a directory named by the caller's environment.
PARALLEL_TMPDIR=""
on_exit() {
    local rc=$?
    [ -z "${PARALLEL_TMPDIR:-}" ] || rm -rf "$PARALLEL_TMPDIR"
    if [ "$_scan_finished" -eq 0 ]; then
        echo "activity-gate: scan ended early (exit $rc)" >&2
        exit 2
    fi
}
trap on_exit EXIT
