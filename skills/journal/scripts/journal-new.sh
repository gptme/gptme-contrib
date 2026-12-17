#!/usr/bin/env bash

# Create a journal entry under its work day without imposing a body format.
# The entry body is read from stdin and written verbatim.

set -euo pipefail

usage() {
    cat <<'EOF'
Usage: journal-new.sh <name>
       journal-new.sh --started

Create journal/YYYY-MM-DD/<name>.md from stdin without overwriting a file.
--started prints the work-start timestamp the entry would be dated by (empty if
unknown) and exits, so wrappers can put the same value in their own metadata.

Environment:
  JOURNAL_STARTED  ISO-8601 timestamp for when the work began. Its date is used.
                   Unset (and no JOURNAL_DATE): taken from the harness session
                   when known (Claude Code: the CLAUDE_CODE_SESSION_ID transcript,
                   start of its latest stretch of activity), so a session that
                   crossed midnight is filed under the day it started and one
                   resumed days later under the day of the resume.
  JOURNAL_SESSION_GAP_H  Idle hours that start a new stretch (default 6).
  JOURNAL_DATE     Explicit work date (YYYY-MM-DD). Must agree with STARTED.
  JOURNAL_ROOT     Journal directory (default: <git root>/journal).
  CLAUDE_CONFIG_DIR  Claude Code config dir (default: ~/.claude).
EOF
}

# Start of the current stretch of the harness session as local ISO-8601, or nothing.
# A stretch ends at a gap of more than JOURNAL_SESSION_GAP_H hours (default 6) between
# transcript records: an overnight session keeps its start, while one resumed days later
# is dated by the resume, not by when the transcript was first created.
session_started() {
    [[ -n "${CLAUDE_CODE_SESSION_ID:-}" ]] || return 0
    local transcript
    transcript=$(compgen -G "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/*/${CLAUDE_CODE_SESSION_ID}.jsonl" | head -n 1) || true
    [[ -n "$transcript" ]] || return 0
    # Validated only here, where it is used: a typo must not break --help or explicit-date
    # calls, but must not silently fall back to today either.
    local gap_h=${JOURNAL_SESSION_GAP_H:-6}
    if ! [[ "$gap_h" =~ ^[0-9]+([.][0-9]+)?$ ]] || [[ "$gap_h" =~ ^0+([.]0+)?$ ]]; then
        echo "journal-new: JOURNAL_SESSION_GAP_H must be a positive number of hours, got: $gap_h" >&2
        return 2
    fi
    python3 - "$transcript" "$gap_h" <<'PY' 2>/dev/null || true
import datetime
import json
import sys

gap = datetime.timedelta(hours=float(sys.argv[2]))
start = prev = None
with open(sys.argv[1], errors="replace") as f:
    for line in f:
        if '"timestamp"' not in line:  # cheap prefilter; parse only candidate lines
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        # The record's own top-level field only: tool inputs and results nest
        # unrelated "timestamp" keys inside the same line.
        ts = record.get("timestamp") if isinstance(record, dict) else None
        if not isinstance(ts, str):
            continue
        try:
            t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if t.tzinfo is None:
            continue
        if start is None or t - prev > gap:
            start = t
        prev = max(prev, t) if prev else t
if start:
    print(start.astimezone().isoformat(timespec="minutes"))
PY
}

if [[ $# -eq 1 && "$1" == "--started" ]]; then
    if [[ -n "${JOURNAL_STARTED:-}" || -n "${JOURNAL_DATE:-}" ]]; then
        printf '%s\n' "${JOURNAL_STARTED:-}"
    else
        session_started
    fi
    exit 0
fi

if [[ $# -ne 1 || "$1" == "-h" || "$1" == "--help" ]]; then
    usage
    [[ $# -eq 1 ]] && exit 0
    exit 2
fi

name=${1%.md}
if [[ -z "$name" || "$name" == "." || "$name" == ".." || "$name" == */* ]]; then
    echo "journal-new: name must be a single non-empty filename" >&2
    exit 2
fi

started=${JOURNAL_STARTED:-}
if [[ -z "$started" && -z "${JOURNAL_DATE:-}" ]]; then
    started=$(session_started)
fi
started_date=${started:0:10}
work_date=${JOURNAL_DATE:-$started_date}
if [[ -z "$work_date" ]]; then
    work_date=$(date +%F)
fi

if ! python3 - "$work_date" <<'PY'
import datetime
import sys

try:
    parsed = datetime.date.fromisoformat(sys.argv[1])
except ValueError:
    raise SystemExit(1)
raise SystemExit(0 if parsed.isoformat() == sys.argv[1] else 1)
PY
then
    echo "journal-new: invalid JOURNAL_DATE: $work_date" >&2
    exit 2
fi

if [[ -n "$started" ]]; then
    if ! python3 - "$started" <<'PY'
import datetime
import sys

value = sys.argv[1]
try:
    datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
except ValueError:
    raise SystemExit(1)
PY
    then
        echo "journal-new: invalid JOURNAL_STARTED: $started" >&2
        exit 2
    fi
    if [[ -n "${JOURNAL_DATE:-}" && "$started_date" != "$work_date" ]]; then
        echo "journal-new: JOURNAL_DATE ($work_date) disagrees with JOURNAL_STARTED ($started_date)" >&2
        exit 2
    fi
fi

if [[ -n "${JOURNAL_ROOT:-}" ]]; then
    journal_root=$JOURNAL_ROOT
else
    repo_root=$(git rev-parse --show-toplevel 2>/dev/null) || {
        echo "journal-new: not in a Git repository; set JOURNAL_ROOT" >&2
        exit 2
    }
    journal_root=$repo_root/journal
fi

target=$journal_root/$work_date/$name.md
mkdir -p "$(dirname "$target")"

if ! (set -o noclobber; cat > "$target") 2>/dev/null; then
    echo "journal-new: refusing to overwrite existing entry: $target" >&2
    exit 1
fi

printf '%s\n' "$target"
