#!/usr/bin/env bash
# Mass-deletion guard for git hooks.
# Blocks operations that would delete a dangerous number of tracked files.
# Shared by pre-commit and pre-push hooks.
#
# Usage:
#   source scripts/git/guard-mass-delete.sh
#   guard_mass_delete_staged        # For pre-commit: checks staged deletions
#   guard_mass_delete_commit <sha>  # For pre-push: checks a specific commit
#
# Bypass: ALLOW_MASS_DELETE=1 git commit ... (mass-deletion limit)
#         ALLOW_UNTRACK=1 git commit ... (explicit staged untracks)
# Thresholds: MASS_DELETE_THRESHOLD (default 50), PHANTOM_DELETE_THRESHOLD (100)
# Pre-push checks commit trees, not local files: intentional large untrack
# commits still require ALLOW_MASS_DELETE=1 git push ... after inspection.
#
# Why this exists: An agent accidentally staged 11,632 file deletions (1.3M lines)
# due to a prek stash/restore bug that corrupted the working tree. The inline
# "50% of tracked files" check in the pre-commit hook didn't catch it because
# the threshold was too high. This library uses a low absolute threshold (50 files)
# and filters submodule paths to avoid false positives.

# Submodule paths to exclude (prek stash/restore can corrupt submodule entries,
# causing phantom "mass deletions" of entire submodule trees).
_guard_get_submodule_filter() {
    local repo_root="${1:-.}"
    local submodule_paths
    submodule_paths=$(git config --file "$repo_root/.gitmodules" --get-regexp path 2>/dev/null | awk '{print $2}' || true)
    if [ -n "$submodule_paths" ]; then
        echo "$submodule_paths" | sed 's|^|^|; s|$|/|' | paste -sd'|'
    fi
}

# _guard_staged_deletions: NUL-separated staged deletions to check.
# A scoped commit (git-safe-commit --scope-only) commits from a private index
# while hooks still read the shared one. When the wrapper exports its scope
# (GIT_SAFE_COMMIT_SCOPED_FILES set, even empty), check only the deletions it
# declares in GIT_SAFE_COMMIT_SCOPED_DELETIONS (newline-separated), so another
# session's staged deletions in the shared index do not block an unrelated
# scoped commit. An empty declaration means the commit deletes nothing.
_guard_staged_deletions() {
    local repo_root="$1" path
    if [ -n "${GIT_SAFE_COMMIT_SCOPED_FILES+x}" ]; then
        while IFS= read -r path; do
            [ -n "$path" ] && printf '%s\0' "$path"
        done <<< "${GIT_SAFE_COMMIT_SCOPED_DELETIONS:-}"
        return 0
    fi
    # -z preserves literal paths (including quotes, backslashes and newlines).
    # -M excludes pure renames even when diff.renames is disabled in user config.
    git -C "$repo_root" diff --cached --name-only --diff-filter=D -M -z
}

# guard_mass_delete_staged: Check staged deletions (for pre-commit hook).
# Returns 0 on pass, exits 1 on block.
guard_mass_delete_staged() {
    local threshold="${MASS_DELETE_THRESHOLD:-50}"
    local phantom_threshold="${PHANTOM_DELETE_THRESHOLD:-100}"
    local repo_root
    repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || return 0

    local submodule_filter
    submodule_filter=$(_guard_get_submodule_filter "$repo_root")

    # Phantom deletions: staged as deleted but still on disk. A large set of
    # these is index corruption (e.g. an interrupted stash/restore), not an
    # intentional delete. An intentional large untrack (git rm --cached)
    # looks the same; opt in with ALLOW_UNTRACK=1.
    # Unless untracking is explicitly approved, phantoms also count toward the
    # ordinary deletion limit: they remove tracked files from the commit tree.
    local phantom_count=0 deleted_count=0 deleted_files="" file
    while IFS= read -r -d '' file; do
        if [ -n "$submodule_filter" ] && [[ "$file" =~ $submodule_filter ]]; then
            continue
        fi
        if [ -e "$repo_root/$file" ] || [ -L "$repo_root/$file" ]; then
            phantom_count=$((phantom_count + 1))
            [ "${ALLOW_UNTRACK:-0}" = "1" ] && continue
        fi
        deleted_count=$((deleted_count + 1))
        # Render only the diagnostic list as quoted, newline-separated paths.
        printf -v file '%q' "$file"
        deleted_files="${deleted_files}${file}
"
    done < <(_guard_staged_deletions "$repo_root")

    if [ "$phantom_count" -gt "$phantom_threshold" ] && [ "${ALLOW_UNTRACK:-0}" != "1" ]; then
        echo "" >&2
        echo "============================================================" >&2
        echo "  GIT INDEX CORRUPTION SUSPECTED ($phantom_count phantom deletions)" >&2
        echo "============================================================" >&2
        echo "" >&2
        echo "  $phantom_count files are staged as deleted but still exist on disk." >&2
        echo "  Inspect: git diff --cached --name-only --diff-filter=D" >&2
        echo "  Restore index entries: git restore --staged -- <paths>" >&2
        echo "  If this is an intentional untrack: ALLOW_UNTRACK=1 git commit ..." >&2
        echo "============================================================" >&2
        exit 1
    fi

    # Explicit mass-deletion bypass does not bypass the phantom-specific limit.
    if [ "${ALLOW_MASS_DELETE:-0}" = "1" ]; then
        return 0
    fi

    if [ "$deleted_count" -gt "$threshold" ]; then
        local total_tracked
        total_tracked=$(git ls-files | wc -l)
        local delete_pct=0
        if [ "$total_tracked" -gt 0 ]; then
            delete_pct=$((deleted_count * 100 / total_tracked))
        fi

        echo "" >&2
        echo "============================================================" >&2
        echo "  MASS DELETION BLOCKED ($deleted_count files, ${delete_pct}% of repo)" >&2
        echo "============================================================" >&2
        echo "" >&2
        echo "  This commit would delete $deleted_count of $total_tracked tracked files." >&2
        echo "  This is almost certainly accidental." >&2
        echo "" >&2
        echo "  Sample deleted files:" >&2
        echo "$deleted_files" | head -10 | sed 's/^/    /' >&2
        if [ "$deleted_count" -gt 10 ]; then
            echo "    ... and $((deleted_count - 10)) more" >&2
        fi
        echo "" >&2
        echo "  To recover:" >&2
        echo "    git restore --staged -- <paths>  # unstage only affected paths" >&2
        echo "" >&2
        echo "  If intentional untracks: ALLOW_UNTRACK=1 git commit ..." >&2
        echo "  If intentional deletions: ALLOW_MASS_DELETE=1 git commit ..." >&2
        echo "============================================================" >&2
        exit 1
    fi

    return 0
}

# guard_mass_delete_commit: Check a specific commit for mass deletions (for pre-push hook).
# Usage: guard_mass_delete_commit <commit_sha>
# Returns 0 on pass, exits 1 on block.
guard_mass_delete_commit() {
    # Allow explicit bypass
    if [ "${ALLOW_MASS_DELETE:-0}" = "1" ]; then
        return 0
    fi

    local commit="$1"
    local threshold="${MASS_DELETE_THRESHOLD:-50}"
    local repo_root
    repo_root="$(git rev-parse --show-toplevel 2>/dev/null)" || return 0

    local deleted_files
    # -M: diff-tree is plumbing and does not detect renames by default, so a
    # pure-rename commit would otherwise count every old path as deleted.
    deleted_files=$(git diff-tree --no-commit-id -r --name-only --diff-filter=D -M "$commit" 2>/dev/null)

    # Filter out submodule paths
    local submodule_filter
    submodule_filter=$(_guard_get_submodule_filter "$repo_root")
    if [ -n "$submodule_filter" ]; then
        deleted_files=$(echo "$deleted_files" | grep -Ev "$submodule_filter" || true)
    fi

    local deleted_count=0
    [ -n "$deleted_files" ] && deleted_count=$(echo "$deleted_files" | wc -l | tr -d ' ')

    if [ "$deleted_count" -gt "$threshold" ]; then
        local commit_msg
        commit_msg=$(git log -1 --format='%s' "$commit" 2>/dev/null || echo "unknown")
        local commit_short
        commit_short=$(git rev-parse --short "$commit" 2>/dev/null || echo "$commit")

        echo "" >&2
        echo "============================================================" >&2
        echo "  PUSH BLOCKED: commit $commit_short deletes $deleted_count files" >&2
        echo "============================================================" >&2
        echo "" >&2
        echo "  Commit: $commit_short $commit_msg" >&2
        echo "  This commit deletes $deleted_count tracked files." >&2
        echo "  Pushing this would be catastrophic." >&2
        echo "" >&2
        echo "  Sample deleted files:" >&2
        echo "$deleted_files" | head -10 | sed 's/^/    /' >&2
        if [ "$deleted_count" -gt 10 ]; then
            echo "    ... and $((deleted_count - 10)) more" >&2
        fi
        echo "" >&2
        echo "  To fix:" >&2
        echo "    git reset --soft HEAD~1     # undo the commit, keep changes staged" >&2
        echo "    git reset HEAD              # unstage everything" >&2
        echo "    git checkout -- .           # restore working tree" >&2
        echo "" >&2
        echo "  If intentional: ALLOW_MASS_DELETE=1 git push ..." >&2
        echo "============================================================" >&2
        exit 1
    fi

    return 0
}
