#!/usr/bin/env bash

# build-system-prompt.sh — Build a system prompt file for non-gptme harnesses
#
# Loads the gptme.toml [prompt] files via `gptme-util context files` and runs
# context_cmd.
# Output is suitable for --append-system-prompt-file with Claude Code or similar.
#
# Usage:
#   ./scripts/context/build-system-prompt.sh [WORKSPACE]
#   WORKSPACE=/path/to/agent ./scripts/context/build-system-prompt.sh

set -euo pipefail

if [ -n "${1:-}" ]; then
    WORKSPACE="$1"
elif [ -n "${WORKSPACE:-}" ]; then
    : # Use existing WORKSPACE
else
    # Find agent root (directory with gptme.toml) via shared helper
    # shellcheck source=scripts/context/find-agent-root.sh
    . "$(dirname "$0")/find-agent-root.sh"
    WORKSPACE="$(find_agent_root)" || {
        echo "Error: Could not find gptme.toml in any parent directory of $PWD" >&2
        echo "Run from your agent workspace directory, or pass WORKSPACE=/path/to/agent" >&2
        exit 1
    }
fi

# --- Read gptme.toml config ---
read_toml_config() {
    WORKSPACE="$WORKSPACE" python3 -c "
import tomllib, json, sys, os
with open(os.environ['WORKSPACE'] + '/gptme.toml', 'rb') as f:
    cfg = tomllib.load(f)
prompt = cfg.get('prompt', {})
json.dump({
    'context_cmd': prompt.get('context_cmd', ''),
}, sys.stdout)
"
}

CONFIG=$(read_toml_config)
CONTEXT_CMD=$(echo "$CONFIG" | python3 -c "import json,sys; print(json.load(sys.stdin)['context_cmd'])")

# --- Bootstrap identity files ---
# gptme-util resolves [prompt] files exactly as gptme does: glob entries,
# [prompt] exclude and both gptme.toml schemas. gptme is a hard dependency of
# an agent workspace (`pipx install gptme` provides gptme-util).
if ! command -v gptme-util >/dev/null 2>&1; then
    echo "Error: gptme-util not found on PATH (install gptme: pipx install gptme)" >&2
    exit 1
fi

echo "# Bootstrap Identity Files"
echo ""

# "No prompt files configured" exits 1 with a stderr note; that is an empty
# section, not a build failure. But exit 1 is also what Python uses for an
# unhandled exception, so the status alone cannot tell the two apart — and a
# missing `context` subcommand on gptme < 0.32, an unsupported --config, or a
# crash inside context_files must propagate: swallowing it would build a prompt
# with no identity files and exit 0. Only the documented message is benign;
# anything else fails loudly. "No gptme.toml found" is NOT benign: the config
# was already opened by read_toml_config, so that message means `--config` was
# not honoured.
util_err=$(mktemp)
rc=0
gptme-util context files --config "$WORKSPACE/gptme.toml" 2>"$util_err" || rc=$?
cat "$util_err" >&2
if [ "$rc" -eq 1 ] && grep -q 'No prompt files configured' "$util_err"; then
    rc=0 # benign: no prompt files configured
fi
rm -f "$util_err"
if [ "$rc" -ne 0 ]; then
    echo "Error: gptme-util context files failed (exit $rc)" >&2
    exit "$rc"
fi

# --- Dynamic context (context_cmd from gptme.toml) ---
echo "# Dynamic Context"
echo ""

if [ -n "$CONTEXT_CMD" ]; then
    # Same semantics as gptme: a shell command run from the workspace (cwd), so
    # relative paths, pipelines, arguments and a workspace path with spaces all
    # work. No argument is appended (that would bind to the last command of a
    # pipeline); scripts find the workspace from $PWD or $WORKSPACE.
    (cd "$WORKSPACE" && WORKSPACE="$WORKSPACE" bash -c "$CONTEXT_CMD") 2>/dev/null ||
        echo "(context generation failed)"
else
    echo "(no context_cmd configured in gptme.toml)"
fi
