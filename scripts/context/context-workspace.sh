#!/bin/bash

# Output workspace structure context for gptme agents
# Usage: ./scripts/context/context-workspace.sh [AGENT_DIR]
#
# Generates tree-based overview of key workspace directories.
# If AGENT_DIR is not provided, uses parent of the script's directory.

set -e

export LANG=en_US.UTF-8
export LC_ALL=en_US.UTF-8

if [ -n "${1:-}" ]; then
    AGENT_DIR="$1"
else
    AGENT_DIR="$(git rev-parse --show-toplevel 2>/dev/null || (cd "$(dirname "$0")/.." && pwd))"
fi
pushd "$AGENT_DIR" > /dev/null

echo -e "# Workspace structure\n"

# `tree` is recommended, not required (the agent template's install-deps.sh),
# and stock Debian/Ubuntu/Docker images lack it. Fall back to `find` so a fresh
# agent keeps its workspace overview, and only report a directory as missing
# when it actually is.
list_dir() {
    local dir="$1" depth="$2" missing="$3"
    if [ ! -d "$dir" ]; then
        echo "$missing"
    elif command -v tree > /dev/null 2>&1; then
        LANG=C tree -a --dirsfirst --noreport ${depth:+-L "$depth"} "$dir" || true
    else
        # -H follows a symlinked starting point, as `tree` and the -d guard do.
        find -H "$dir" ${depth:+-maxdepth "$depth"} | LC_ALL=C sort || true
    fi
}

TREE_HARNESS="$(list_dir . 1 '')"
TREE_TASKS="$(list_dir ./tasks '' '(no tasks directory)')"
TREE_PROJECTS="$(list_dir ./projects 1 '(no projects directory)')"
TREE_JOURNAL="$(list_dir ./journal '' '(no journal directory)')"
TREE_KNOWLEDGE="$(list_dir ./knowledge 2 '(no knowledge directory)')"
TREE_PEOPLE="$(list_dir ./people '' '(no people directory)')"

cat << EOF
\`\`\`tree $AGENT_DIR
$TREE_HARNESS
$TREE_TASKS
$TREE_PROJECTS
$TREE_JOURNAL
$TREE_KNOWLEDGE
$TREE_PEOPLE
\`\`\`
EOF

# Surface Tier-0 alerts from principal_notify so the agent sees them next session.
if [ -d ./state/alerts ]; then
    alert_files=( ./state/alerts/*.txt )
    if [ -f "${alert_files[0]}" ]; then
        echo -e "\n## Pending Alerts (state/alerts/)"
        for f in "${alert_files[@]}"; do
            [ -f "$f" ] && echo "### $(basename "$f")" && cat "$f" && echo
        done
    fi
fi

popd > /dev/null
